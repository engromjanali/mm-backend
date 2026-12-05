from datetime import date
from unittest.mock import MagicMock, patch

from rest_framework.test import APITestCase

from AuthManagement.models import Notification, PushDevice, User
from AuthManagement.notifications import notify, notify_notice_created
from AuthManagement.push import notice_notification_content, send_notifications_push
from MessManagement.models import Mess, MessMemberShip, MessSeason, Notices


class NotificationInboxTests(APITestCase):
    def setUp(self):
        self.user = User.objects.create_user(email='inbox@test.com', phone='01711111111', full_name='Inbox', password='pass12345')
        self.other = User.objects.create_user(email='other@test.com', phone='01711111112', full_name='Other', password='pass12345')
        self.mess = Mess.objects.create(name='Inbox mess', manager=self.user)
        self.season = MessSeason.objects.create(mess=self.mess, name='First', start_date=date.today())
        MessMemberShip.objects.create(user=self.user, mess=self.mess, season=self.season)
        self.user.current_season = self.season
        self.user.save()
        self.notice = Notices.objects.create(mess=self.mess, title='Dinner', content='Dinner at eight')
        notify_notice_created(self.notice, self.season)
        self.item = Notification.objects.get(user=self.user)
        self.client.force_authenticate(self.user)

    def open(self):
        return self.client.post(f'/api/v1/user/notifications/{self.item.id}/open')

    def test_persists_once_and_opens_current_season(self):
        notify_notice_created(self.notice, self.season)
        self.assertEqual(Notification.objects.count(), 1)
        content = notice_notification_content(self.notice.title)
        self.assertEqual(self.item.title, content['title'])
        self.assertEqual(self.item.description, content['body'])
        self.assertNotEqual(self.item.description, self.notice.content)
        response = self.open()
        self.assertEqual(response.data['status'], 'ready')
        self.assertEqual(response.data['route'], f'/notices/{self.notice.id}')
        self.item.refresh_from_db()
        self.assertIsNotNone(self.item.read_at)

    def test_other_account_cannot_list_or_open(self):
        self.client.force_authenticate(self.other)
        self.assertEqual(self.client.get('/api/v1/user/notifications').data['data'], [])
        self.assertEqual(self.open().status_code, 404)

    def test_requires_season_change_and_keeps_snapshot(self):
        second = MessSeason.objects.create(mess=self.mess, name='Second', start_date=date.today())
        self.user.current_membership = None
        self.user.current_season = second
        self.user.save()
        response = self.open()
        self.assertEqual(response.data['status'], 'change_season')
        # Where to go once the season is switched, and what to switch to.
        self.assertEqual(response.data['route'], f'/notices/{self.notice.id}')
        self.assertEqual(response.data['season_id'], self.season.id)
        self.assertEqual((response.data['mess_id'], response.data['mess_name'], response.data['season_name']), (self.mess.id, 'Inbox mess', 'First'))
        self.assertEqual(response.data['membership_id'], MessMemberShip.objects.get(user=self.user, season=self.season).id)
        self.assertEqual(response.data['title'], 'New Notice')
        self.assertEqual(response.data['description'], 'Dinner')

    def test_disabled_season_and_deleted_destination_are_unavailable(self):
        self.notice.delete()
        deleted = self.open().data
        self.assertEqual(deleted['status'], 'unavailable')
        self.assertEqual(deleted['reason'], 'This notice is no longer available.')
        self.season.is_disabled = True
        self.season.save()
        disabled = self.open().data
        self.assertEqual(disabled['status'], 'unavailable')
        self.assertEqual(disabled['reason'], 'You no longer have access to this season.')

    def test_publish_saves_even_when_push_fails(self):
        member = User.objects.create_user(email='reader@test.com', phone='01711111113', full_name='Reader', password='pass12345')
        MessMemberShip.objects.create(user=member, mess=self.mess, season=self.season)
        with patch('AuthManagement.push.firebase_messaging', side_effect=RuntimeError('offline')):
            with self.captureOnCommitCallbacks(execute=True):
                response = self.client.post('/api/v1/admin/notices', {'title': 'New', 'description': 'Saved'}, format='json')
        self.assertEqual(response.status_code, 201)
        self.assertTrue(Notification.objects.filter(user=member, title='New Notice', description='New').exists())
        # The manager who published it is not told about their own notice.
        self.assertFalse(Notification.objects.filter(user=self.user, title='New Notice', description='New').exists())

    def test_list_is_paginated(self):
        Notification.objects.bulk_create([Notification(user=self.user, season=self.season, type='notice.created', entity_type='notice', entity_id=1000+i, dedupe_key=f'notice:{1000+i}', title='Title', description='Body') for i in range(35)])
        response = self.client.get('/api/v1/user/notifications')
        self.assertEqual(len(response.data['data']), 30)
        next_page = self.client.get('/api/v1/user/notifications', {'before': response.data['next']})
        self.assertEqual(len(next_page.data['data']), 6)

    def test_unread_indicator_is_account_scoped_and_clears_when_read(self):
        self.assertTrue(self.client.get('/api/v1/user/notifications', {'unread_only': 'true'}).data['has_unread'])
        self.client.force_authenticate(self.other)
        self.assertFalse(self.client.get('/api/v1/user/notifications', {'unread_only': 'true'}).data['has_unread'])
        self.client.force_authenticate(self.user)
        self.open()
        self.assertFalse(self.client.get('/api/v1/user/notifications', {'unread_only': 'true'}).data['has_unread'])


    def test_unknown_entity_type_is_unavailable_with_a_reason(self):
        self.item.entity_type = 'from_a_newer_server'
        self.item.save()
        data = self.open().data
        self.assertEqual(data['status'], 'unavailable')
        self.assertIn('not supported', data['reason'])

    def test_list_and_open_describe_what_happened(self):
        data = self.client.get('/api/v1/user/notifications').data['data'][0]
        self.assertEqual((data['type'], data['entity_type'], data['entity_id']), ('notice.created', 'notice', self.notice.id))
        self.assertEqual(data['mess_id'], self.mess.id)


class NotifyServiceTests(APITestCase):
    def setUp(self):
        self.manager = User.objects.create_user(email='m@notify.test', phone='01711111111', full_name='Manager', password='pass12345')
        self.mess = Mess.objects.create(name='Mess', manager=self.manager)
        self.season = MessSeason.objects.create(mess=self.mess, name='Now', start_date=date.today())
        self.other_season = MessSeason.objects.create(mess=self.mess, name='Later', start_date=date.today())
        self.member = self.add_member('member', self.season)
        self.elsewhere = self.add_member('elsewhere', self.season)
        # This member is looking at another season: still notified about this one.
        self.elsewhere.current_season = self.other_season
        self.elsewhere.save()
        MessMemberShip.objects.create(user=self.manager, mess=self.mess, season=self.season)

    def add_member(self, name, season, status='active', **extra):
        user = User.objects.create_user(email=f'{name}@notify.test', phone=f'017{User.objects.count():08d}', full_name=name, password='pass12345')
        MessMemberShip.objects.create(user=user, mess=self.mess, season=season, status=status, **extra)
        return user

    def send(self, **kwargs):
        values = dict(type='deposit.added', entity_type='deposit', entity_id=7, season=self.season, title='Deposit', body='500 added')
        values.update(kwargs)
        return notify(**values)

    def test_whole_season_gets_it_except_the_actor_and_other_seasons(self):
        outsider = self.add_member('outsider', self.other_season)
        created = self.send(actor=self.manager)
        users = {item.user_id for item in created}
        self.assertEqual(users, {self.member.id, self.elsewhere.id})
        self.assertNotIn(outsider.id, users)
        item = created[0]
        self.assertEqual((item.season_id, item.mess_id, item.actor_id, item.type), (self.season.id, self.mess.id, self.manager.id, 'deposit.added'))

    def test_only_active_members_of_active_accounts_are_eligible(self):
        from django.utils import timezone
        self.add_member('inactive', self.season, status='inactive')
        self.add_member('left', self.season, status='left')
        self.add_member('departed', self.season, left_at=timezone.now())
        closed = self.add_member('closed', self.season)
        closed.is_active = False
        closed.save()
        self.assertEqual({item.user_id for item in self.send()}, {self.member.id, self.elsewhere.id, self.manager.id})

    def test_recipients_are_limited_to_the_season(self):
        stranger = self.add_member('stranger', self.other_season)
        created = self.send(recipients={self.member.id, stranger.id})
        self.assertEqual([item.user_id for item in created], [self.member.id])

    def test_same_dedupe_key_notifies_each_user_once(self):
        self.assertEqual(len(self.send(dedupe_key='deposit:7')), 3)
        self.assertEqual(self.send(dedupe_key='deposit:7'), [])
        self.assertEqual(Notification.objects.count(), 3)
        # Without a key, a new event is always a new notification.
        self.send()
        self.send()
        self.assertEqual(Notification.objects.count(), 9)

    def test_push_goes_to_each_device_directly_with_the_notification_id(self):
        PushDevice.objects.create(user=self.member, token='phone')
        PushDevice.objects.create(user=self.member, token='tablet')
        PushDevice.objects.create(user=self.elsewhere, token='other')
        messaging = MagicMock()
        messaging.send_each.side_effect = lambda messages: MagicMock(responses=[MagicMock(success=True) for _ in messages])
        with patch('AuthManagement.push.firebase_messaging', return_value=messaging):
            with self.captureOnCommitCallbacks(execute=True):
                created = self.send(recipients={self.member.id, self.elsewhere.id})
        sent = [call.kwargs for call in messaging.Message.call_args_list]
        self.assertEqual(sorted(kwargs['token'] for kwargs in sent), ['other', 'phone', 'tablet'])
        by_user = {item.user_id: item for item in created}
        for kwargs in sent:
            owner = PushDevice.objects.get(token=kwargs['token']).user_id
            self.assertEqual(kwargs['data'], {'notification_id': str(by_user[owner].id), 'notification_type': 'deposit.added', 'season_id': str(self.season.id)})
        self.assertNotIn('topic', sent[0])

    def test_notice_push_keeps_the_keys_older_apps_read(self):
        PushDevice.objects.create(user=self.member, token='phone')
        notice = Notices.objects.create(mess=self.mess, title='Dinner', content='Eight')
        messaging = MagicMock()
        messaging.send_each.return_value = MagicMock(responses=[MagicMock(success=True)])
        with patch('AuthManagement.push.firebase_messaging', return_value=messaging):
            with self.captureOnCommitCallbacks(execute=True):
                notify_notice_created(notice, self.season, actor=self.manager)
        data = messaging.Message.call_args.kwargs['data']
        self.assertEqual((data['type'], data['notice_id']), ('notice', str(notice.id)))
        self.assertEqual(data['notification_type'], 'notice.created')

    def test_dead_tokens_are_removed_and_the_rest_still_sent(self):
        PushDevice.objects.create(user=self.member, token='expired')
        PushDevice.objects.create(user=self.elsewhere, token='fine')
        class UnregisteredError(Exception):
            pass
        messaging = MagicMock()
        messaging.send_each.side_effect = lambda messages: MagicMock(responses=[
            MagicMock(success=False, exception=UnregisteredError()) if call_token == 'expired' else MagicMock(success=True)
            for call_token in [m.kwargs['token'] for m in messaging.Message.call_args_list[-len(messages):]]
        ])
        created = self.send(recipients={self.member.id, self.elsewhere.id}, push=False)
        with patch('AuthManagement.push.firebase_messaging', return_value=messaging):
            send_notifications_push([item.id for item in created])
        self.assertFalse(PushDevice.objects.filter(token='expired').exists())
        self.assertTrue(PushDevice.objects.filter(token='fine').exists())
        self.assertEqual(messaging.send_each.call_count, 1)

    def test_large_sends_are_split_into_batches(self):
        for number in range(5):
            PushDevice.objects.create(user=self.member, token=f'device-{number}')
        messaging = MagicMock()
        messaging.send_each.side_effect = lambda messages: MagicMock(responses=[MagicMock(success=True) for _ in messages])
        created = self.send(recipients={self.member.id}, push=False)
        with patch('AuthManagement.push.NOTIFICATION_BATCH', 2), patch('AuthManagement.push.firebase_messaging', return_value=messaging):
            send_notifications_push([item.id for item in created])
        self.assertEqual([len(call.args[0]) for call in messaging.send_each.call_args_list], [2, 2, 1])

    def test_provider_failure_never_raises_and_keeps_the_saved_notification(self):
        PushDevice.objects.create(user=self.member, token='phone')
        with patch('AuthManagement.push.firebase_messaging', side_effect=RuntimeError('offline')):
            with self.captureOnCommitCallbacks(execute=True):
                created = self.send(recipients={self.member.id})
        self.assertEqual(len(created), 1)
        self.assertTrue(Notification.objects.filter(user=self.member).exists())

    def test_push_is_not_sent_if_the_transaction_rolls_back(self):
        from django.db import transaction
        PushDevice.objects.create(user=self.member, token='phone')
        messaging = MagicMock()
        with patch('AuthManagement.push.firebase_messaging', return_value=messaging):
            with self.captureOnCommitCallbacks(execute=True) as callbacks:
                try:
                    with transaction.atomic():
                        self.send(recipients={self.member.id})
                        raise RuntimeError('rolled back')
                except RuntimeError:
                    pass
        self.assertEqual(callbacks, [])
        messaging.send_each.assert_not_called()

    def test_long_bengali_title_fits_the_push_payload(self):
        body = notice_notification_content('আজকে মিল হয় নাই ' * 400)['body']
        self.assertLessEqual(len(body.encode('utf-8')), 3003)
