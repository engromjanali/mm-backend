from datetime import date, timedelta
from unittest.mock import MagicMock, patch

from django.test import override_settings
from django.utils import timezone
from rest_framework.test import APITestCase

from AuthManagement.models import Notification, PushDevice, User
from AuthManagement.notifications import delete_old_notifications, notify
from AuthManagement.push import push_category
from MessManagement.models import Mess, MessMemberShip, MessSeason

SETTINGS = '/api/v1/user/notifications/settings'
READ_ALL = '/api/v1/user/notifications/read-all'


class NotificationSettingsTests(APITestCase):
    def setUp(self):
        self.user = User.objects.create_user(email='s@test.com', phone='01711111111', full_name='S', password='pass12345')
        self.other = User.objects.create_user(email='o@test.com', phone='01711111112', full_name='O', password='pass12345')
        self.mess = Mess.objects.create(name='Mess', manager=self.other)
        self.season = MessSeason.objects.create(mess=self.mess, name='Now', start_date=date.today())
        for user in (self.user, self.other):
            MessMemberShip.objects.create(user=user, mess=self.mess, season=self.season)
        self.client.force_authenticate(self.user)

    def send(self, type, **kwargs):
        return notify(type=type, entity_type=type.split('.')[0], entity_id=1, season=self.season, title='T', body='B', **kwargs)

    def enabled(self, data):
        return {item['key']: item['enabled'] for item in data['categories']}

    def test_everything_is_on_until_turned_off(self):
        self.assertEqual(self.enabled(self.client.get(SETTINGS).data), {'notice': True, 'meal': True, 'money': True, 'poll': True, 'season': True})
        data = self.client.patch(SETTINGS, {'category': 'money', 'enabled': False}, format='json').data
        self.assertFalse(self.enabled(data)['money'])
        self.client.patch(SETTINGS, {'category': 'poll', 'enabled': False}, format='json')
        self.client.patch(SETTINGS, {'category': 'money', 'enabled': True}, format='json')
        self.user.refresh_from_db()
        self.assertEqual(self.user.muted_notifications, ['poll'])

    def test_bad_settings_are_explained(self):
        for body, field in (({'category': 'role', 'enabled': False}, 'category'), ({'category': 'poll', 'enabled': 'no'}, 'enabled')):
            response = self.client.patch(SETTINGS, body, format='json')
            self.assertEqual(response.status_code, 400)
            self.assertIn(field, response.data)

    def test_muted_kinds_stay_in_the_inbox_without_a_push(self):
        self.user.muted_notifications = ['money', 'meal']
        self.user.save()
        PushDevice.objects.create(user=self.user, token='muted')
        PushDevice.objects.create(user=self.other, token='listening')
        messaging = MagicMock()
        messaging.send_each.side_effect = lambda messages: MagicMock(responses=[MagicMock(success=True) for _ in messages])
        with patch('AuthManagement.push.firebase_messaging', return_value=messaging):
            with self.captureOnCommitCallbacks(execute=True):
                self.send('deposit.added')
                self.send('meal_request.opened')
        self.assertEqual({call.kwargs['token'] for call in messaging.Message.call_args_list}, {'listening'})
        self.assertEqual(Notification.objects.filter(user=self.user).count(), 2)

    def test_membership_news_cannot_be_muted(self):
        for type in ('role.manager', 'member.disabled', 'join.rejected'):
            self.assertIsNone(push_category(type))
        self.assertEqual(push_category('meal_request.closed'), 'meal')

    def test_read_all_touches_only_the_callers(self):
        self.send('poll.created')
        self.send('fund.added')
        self.assertEqual(self.client.post(READ_ALL).data, {'updated': 2})
        self.assertEqual(self.client.post(READ_ALL).data, {'updated': 0})
        self.assertEqual(Notification.objects.filter(user=self.other, read_at__isnull=True).count(), 2)

    def age(self, item, days, read=False):
        Notification.objects.filter(pk=item.pk).update(created_at=timezone.now() - timedelta(days=days), read_at=timezone.now() if read else None)

    def test_old_notifications_are_deleted_read_ones_sooner(self):
        recent_read, old_read, old_unread, ancient = [self.send('poll.created', recipients={self.user.id})[0] for _ in range(4)]
        self.age(recent_read, 89, read=True)
        self.age(old_read, 91, read=True)
        self.age(old_unread, 91)
        self.age(ancient, 181)
        self.assertEqual(delete_old_notifications(), 2)
        self.assertEqual(set(Notification.objects.values_list('pk', flat=True)), {recent_read.pk, old_unread.pk})

    @override_settings(CRON_SECRET='secret')
    def test_the_nightly_job_deletes_them(self):
        self.age(self.send('poll.created', recipients={self.user.id})[0], 200)
        response = self.client.get('/api/v1/cron/expire-invites-and-requests', HTTP_AUTHORIZATION='Bearer secret')
        self.assertEqual(response.data['notifications_deleted'], 1)
