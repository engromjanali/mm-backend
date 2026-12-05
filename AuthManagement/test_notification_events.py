from datetime import timedelta
from unittest.mock import MagicMock, patch

from django.db import connection
from django.test import override_settings
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from rest_framework.test import APITestCase

from AuthManagement.models import Notification, PushDevice, User
from MealManagement.models import MealRequestCampaign
from MessManagement.models import Mess, MessMemberShip, MessMemberShipRequest, MessSeason
from MessManagement.utils import mess_today
from PollManagement.models import Poll, PollVote


class EventNotificationTests(APITestCase):
    def setUp(self):
        self.manager = self.user('manager')
        self.mess = Mess.objects.create(name='Mess', manager=self.manager)
        self.today = timezone.localdate()
        self.season = MessSeason.objects.create(mess=self.mess, name='Now', start_date=self.today - timedelta(days=30))
        self.manager_membership = self.join(self.manager)
        self.rahim, self.karim = self.user('rahim'), self.user('karim')
        self.rahim_membership, self.karim_membership = self.join(self.rahim), self.join(self.karim)
        self.client.force_authenticate(self.manager)

    def user(self, name):
        return User.objects.create_user(email=f'{name}@events.test', phone=f'017{User.objects.count():08d}', full_name=name, password='pass12345')

    def join(self, user):
        membership = MessMemberShip.objects.create(user=user, mess=self.mess, season=self.season)
        user.current_season = self.season
        user.current_membership = membership
        user.save()
        return membership

    def post(self, url, data, expected=201):
        response = self.client.post(url, data, format='json')
        self.assertEqual(response.status_code, expected, response.data)
        return response.data

    def received(self, user):
        return list(Notification.objects.filter(user=user).order_by('id').values_list('type', flat=True))

    def row(self, membership, **counts):
        return {'member_id': membership.id, 'breakfast': 0, 'lunch': 1, 'dinner': 0.5, **counts}

    def test_meals_notify_only_the_member_concerned(self):
        day = self.today.isoformat()
        self.post('/api/v1/admin/meals/bulk', {'date': day, 'meals': [self.row(self.rahim_membership), self.row(self.manager_membership)]})
        self.assertEqual(self.received(self.rahim), ['meal.added'])
        self.assertEqual(self.received(self.karim), [])
        # The manager entered it, so isn't told about their own meal.
        self.assertEqual(self.received(self.manager), [])
        added = Notification.objects.get(user=self.rahim)
        self.assertEqual(added.params, {'date': f'{day}T00:00:00Z', 'breakfast': '0', 'lunch': '1', 'dinner': '0.5'})

        body = {'member_id': self.rahim_membership.id, 'date': day, 'lunch': 1}
        self.assertEqual(self.client.patch('/api/v1/admin/meals', body, format='json').status_code, 200)
        self.assertEqual(self.received(self.rahim), ['meal.added'], 'saving the same counts says nothing')
        self.assertEqual(self.client.patch('/api/v1/admin/meals', {**body, 'lunch': 2}, format='json').status_code, 200)
        self.assertEqual(self.client.delete('/api/v1/admin/meals', {'member_id': self.rahim_membership.id, 'date': day}, format='json').status_code, 200)
        self.assertEqual(self.received(self.rahim), ['meal.added', 'meal.updated', 'meal.deleted'])

    def test_applying_meal_requests_notifies_added_and_changed_meals_once(self):
        campaign = MealRequestCampaign.objects.create(mess_season=self.season, date=self.today, end_at=timezone.now() + timedelta(hours=1))
        payload = {'date': self.today.isoformat(), 'request_ids': [campaign.id], 'meals': [self.row(self.rahim_membership)]}
        self.post('/api/v1/admin/meal-requests/apply', payload, 200)
        self.post('/api/v1/admin/meal-requests/apply', payload, 200)
        payload['meals'] = [self.row(self.rahim_membership, dinner=1)]
        self.post('/api/v1/admin/meal-requests/apply', payload, 200)
        self.assertEqual(self.received(self.rahim), ['meal.added', 'meal.updated'])

    def test_deposits_reach_only_their_member(self):
        created = self.post('/api/v1/admin/deposits', {'member_id': self.rahim_membership.id, 'amount': '1500', 'date': self.today.isoformat()})
        self.assertEqual(self.client.patch(f"/api/v1/admin/deposits/{created['id']}", {'amount': '1600'}, format='json').status_code, 200)
        self.assertEqual(self.client.delete(f"/api/v1/admin/deposits/{created['id']}").status_code, 200)
        self.assertEqual(self.received(self.rahim), ['deposit.added', 'deposit.updated', 'deposit.deleted'])
        self.assertEqual(Notification.objects.exclude(user=self.rahim).count(), 0)
        amounts = [item.params['amount'] for item in Notification.objects.order_by('id')]
        self.assertEqual(amounts, ['1,500.00', '1,600.00', '1,600.00'])

        # The entry is gone, but its list is still worth opening.
        deleted = Notification.objects.get(type='deposit.deleted')
        self.client.force_authenticate(self.rahim)
        opened = self.client.post(f'/api/v1/user/notifications/{deleted.id}/open').data
        self.assertEqual((opened['status'], opened['route']), ('ready', '/deposits'))

    def test_fund_entries_notify_the_season(self):
        self.post('/api/v1/admin/funds', {'amount': '-200'})
        self.assertEqual(self.received(self.rahim), ['fund.added'])
        self.assertEqual(self.received(self.karim), ['fund.added'])
        self.assertEqual(self.received(self.manager), [])
        self.assertEqual(Notification.objects.first().params['amount'], '-200.00')

    def test_every_cost_entry_notifies(self):
        cost = {'member_id': self.rahim_membership.id, 'items': [{'product': 'Rice', 'price': '500'}]}
        self.post('/api/v1/admin/costs', cost)
        self.post('/api/v1/admin/costs', cost)
        self.assertEqual(self.received(self.karim), ['cost.added', 'cost.added'])
        self.assertEqual(self.received(self.rahim), ['cost.added', 'cost.added'])

    def test_cost_changes_and_deletions_notify(self):
        entry = {'member_id': self.rahim_membership.id, 'items': [{'product': 'Rice', 'price': '500'}]}
        created = self.post('/api/v1/admin/costs', entry)
        url = f"/api/v1/admin/costs/{created['id']}"
        self.assertEqual(self.client.patch(url, entry, format='json').status_code, 200)
        self.assertEqual(self.received(self.karim), ['cost.added'], 'saving it as it was says nothing')
        self.assertEqual(self.client.patch(url, {'items': [{'product': 'Rice', 'price': '550'}]}, format='json').status_code, 200)
        self.assertEqual(self.client.patch(url, {'note': 'Market'}, format='json').status_code, 200)
        self.assertEqual(self.client.delete(url).status_code, 200)
        self.assertEqual(self.received(self.karim), ['cost.added', 'cost.updated', 'cost.updated', 'cost.deleted'])
        self.assertEqual(self.received(self.manager), [])

        # The entry is gone, but the list is still worth opening.
        self.client.force_authenticate(self.karim)
        deleted = Notification.objects.get(user=self.karim, type='cost.deleted')
        opened = self.client.post(f'/api/v1/user/notifications/{deleted.id}/open').data
        self.assertEqual((opened['status'], opened['route']), ('ready', '/costs'))

    def test_a_rejected_write_notifies_nobody(self):
        response = self.client.post('/api/v1/admin/deposits', {'member_id': 999999, 'amount': '10'}, format='json')
        self.assertEqual(response.status_code, 400)
        self.assertEqual(Notification.objects.count(), 0)

    def test_each_event_leads_to_its_screen(self):
        self.post('/api/v1/admin/meals/bulk', {'date': self.today.isoformat(), 'meals': [self.row(self.rahim_membership)]})
        self.post('/api/v1/admin/deposits', {'member_id': self.rahim_membership.id, 'amount': '10'})
        self.post('/api/v1/admin/funds', {'amount': '10'})
        self.post('/api/v1/admin/costs', {'member_id': self.rahim_membership.id, 'items': [{'product': 'Oil', 'price': '5'}]})
        self.client.force_authenticate(self.rahim)
        routes = {}
        for item in Notification.objects.filter(user=self.rahim):
            routes[item.entity_type] = self.client.post(f'/api/v1/user/notifications/{item.id}/open').data['route']
        self.assertEqual(routes, {'meal': '/meals/mine', 'deposit': '/deposits', 'fund': '/funds', 'cost': '/costs'})


class ManagementEventNotificationTests(APITestCase):
    """Polls, meal requests, membership and season news."""
    setUp = EventNotificationTests.setUp
    user = EventNotificationTests.user
    join = EventNotificationTests.join
    post = EventNotificationTests.post
    received = EventNotificationTests.received

    def open_as(self, user, type):
        self.client.force_authenticate(user)
        item = Notification.objects.filter(user=user, type=type).latest('id')
        data = self.client.post(f'/api/v1/user/notifications/{item.id}/open').data
        self.client.force_authenticate(self.manager)
        return data

    def poll(self):
        return self.post('/api/v1/admin/polls', {'title': 'Friday menu', 'poll_date': self.today.isoformat(), 'closes_at': (timezone.now() + timedelta(days=1)).isoformat(), 'options': ['Fish', 'Beef']})

    def test_polls(self):
        poll = self.poll()
        self.assertEqual(self.received(self.rahim), ['poll.created'])
        self.assertEqual(self.received(self.manager), [])
        self.assertEqual(self.open_as(self.rahim, 'poll.created')['route'], f"/polls/{poll['id']}")
        url = f"/api/v1/admin/polls/{poll['id']}/close"
        for closed in (True, True, False):
            self.post(url, {'closed': closed}, 200)
        self.assertEqual(self.received(self.rahim), ['poll.created', 'poll.closed'], 'closing twice or reopening says nothing more')
        self.assertEqual(self.client.delete(f"/api/v1/admin/polls/{poll['id']}").status_code, 200)
        # Deleted outright (nobody voted): the old notification says so.
        self.assertEqual(self.open_as(self.rahim, 'poll.created')['reason'], 'This poll is no longer available.')

    def test_cancelling_a_voted_poll(self):
        poll = Poll.objects.get(pk=self.poll()['id'])
        PollVote.objects.create(poll=poll, option=poll.options.first(), membership=self.rahim_membership)
        self.assertEqual(self.client.delete(f'/api/v1/admin/polls/{poll.id}').status_code, 200)
        self.assertEqual(self.received(self.karim), ['poll.created', 'poll.cancelled'])

    def test_meal_requests(self):
        request = self.post('/api/v1/admin/meal-requests', {'date': self.today.isoformat(), 'end_at': (timezone.now() + timedelta(days=1)).isoformat()})
        url = f"/api/v1/admin/meal-requests/{request['id']}/close"
        self.post(url, {}, 200)
        self.post(url, {}, 200)
        self.assertEqual(self.received(self.rahim), ['meal_request.opened', 'meal_request.closed'])
        self.assertEqual(self.open_as(self.rahim, 'meal_request.opened')['route'], '/meals/request')

    def test_join_request_decisions(self):
        accepted, rejected = self.user('newcomer'), self.user('refused')
        for applicant, decision in ((accepted, 'accepted'), (rejected, 'rejected')):
            request = MessMemberShipRequest.objects.create(user=applicant, mess=self.mess)
            self.post('/api/v1/admin/join-requests/decision', {'request_id': request.id, 'decision': decision}, 200)
        self.assertEqual(self.received(accepted), ['join.approved'])
        self.assertEqual(self.received(rejected), ['join.rejected'])
        self.assertEqual(self.open_as(accepted, 'join.approved')['route'], '/mess')
        refused = self.open_as(rejected, 'join.rejected')
        self.assertEqual((refused['status'], refused['route'], refused['mess_name']), ('ready', '/mess/join/requests', 'Mess'))

    def test_roles(self):
        url = f'/api/v1/admin/members/{self.rahim_membership.id}/acting-manager'
        self.post(url, {}, 200)
        self.post(f'/api/v1/admin/members/{self.karim_membership.id}/acting-manager', {}, 200)
        self.assertEqual(self.received(self.rahim), ['role.acting_assigned', 'role.acting_removed'])
        self.assertEqual(self.client.delete(f'/api/v1/admin/members/{self.karim_membership.id}/acting-manager').status_code, 200)
        self.assertEqual(self.received(self.karim), ['role.acting_assigned', 'role.acting_removed'])
        self.post(f'/api/v1/admin/members/{self.rahim_membership.id}/transfer-ownership', {}, 200)
        self.assertEqual(self.received(self.rahim)[-1], 'role.manager')

    def test_disabled_and_enabled_member(self):
        base = f'/api/v1/admin/members/{self.rahim_membership.id}'
        self.post(f'{base}/disable', {}, 200)
        disabled = self.open_as(self.rahim, 'member.disabled')
        self.assertEqual(disabled['status'], 'unavailable')
        self.assertIn('until a manager enables you', disabled['reason'])
        self.post(f'{base}/enable', {}, 200)
        self.assertEqual(self.received(self.rahim), ['member.disabled', 'member.enabled'])
        self.assertEqual(self.received(self.karim), [])

    def test_new_and_ended_seasons(self):
        created = self.post('/api/v1/admin/seasons', {'name': 'Next'})['season']
        self.assertEqual(self.received(self.rahim), ['season.created'])
        opened = self.open_as(self.rahim, 'season.created')
        self.assertEqual((opened['status'], opened['route'], opened['season_id']), ('change_season', '/', created['id']))
        self.post(f'/api/v1/admin/seasons/{self.season.id}/end', {}, 200)
        self.assertEqual(self.received(self.karim), ['season.created', 'season.ended'])
        self.assertEqual(self.open_as(self.karim, 'season.ended')['route'], '/season-summary')

    @override_settings(CRON_SECRET='secret')
    def test_scheduled_season_notifies_every_member(self):
        self.mess.auto_create_season = True
        self.mess.auto_create_season_day = mess_today().day
        self.mess.save()
        response = self.client.get('/api/v1/cron/create-scheduled-seasons', HTTP_AUTHORIZATION='Bearer secret')
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(self.received(self.rahim), ['season.created'])
        self.assertEqual(self.received(self.manager), ['season.created'])


class ReviewFixTests(APITestCase):
    setUp = EventNotificationTests.setUp
    user = EventNotificationTests.user
    join = EventNotificationTests.join
    post = EventNotificationTests.post
    received = EventNotificationTests.received

    def test_a_days_meals_are_pushed_in_one_batch(self):
        members = [self.rahim_membership, self.karim_membership]
        for number in range(8):
            members.append(self.join(self.user(f'extra{number}')))
        self.client.force_authenticate(self.manager)
        for membership in members:
            PushDevice.objects.create(user=membership.user, token=f'token-{membership.id}')
        messaging = MagicMock()
        messaging.send_each.side_effect = lambda messages: MagicMock(responses=[MagicMock(success=True) for _ in messages])
        with patch('AuthManagement.push.firebase_messaging', return_value=messaging):
            with CaptureQueriesContext(connection) as queries, self.captureOnCommitCallbacks(execute=True) as callbacks:
                self.post('/api/v1/admin/meals/bulk', {'date': self.today.isoformat(), 'meals': [self.row(m) for m in members]})
        self.assertEqual((len(callbacks), messaging.send_each.call_count, len(messaging.send_each.call_args.args[0])), (1, 1, 10))
        # Saved and read back together, however many members there are.
        saved = [q for q in queries.captured_queries if q['sql'].lower().startswith('insert into "authmanagement_notification"')]
        self.assertEqual(len(saved), 1)

    row = EventNotificationTests.row

    def test_ending_a_season_by_its_date_notifies_once(self):
        url = f'/api/v1/admin/seasons/{self.season.id}'
        later = (mess_today() + timedelta(days=10)).isoformat()
        self.assertEqual(self.client.patch(url, {'end_date': later}, format='json').status_code, 200)
        self.assertEqual(self.received(self.rahim), [], 'a future end has not happened yet')
        self.client.patch(url, {'end_date': None}, format='json')
        self.assertEqual(self.client.patch(url, {'end_date': mess_today().isoformat()}, format='json').status_code, 200)
        self.client.patch(url, {'name': 'Renamed'}, format='json')
        self.assertEqual(self.received(self.rahim), ['season.ended'])
