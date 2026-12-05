from datetime import date
from unittest.mock import MagicMock, patch

from django.test import SimpleTestCase
from rest_framework.test import APITestCase

from AuthManagement.models import PushDevice, User
from AuthManagement.push import eligible_topics, mess_topic, season_topic
from MessManagement.models import Mess, MessMemberShip, MessSeason


class NoticePushTests(APITestCase):
    def setUp(self):
        self.manager = User.objects.create_user(email='manager@push.test', phone='01711111111', full_name='Manager', password='pass12345')
        self.mess = Mess.objects.create(name='Mess', manager=self.manager)
        self.season = MessSeason.objects.create(mess=self.mess, name='Current', start_date=date.today())
        self.topic = season_topic(self.season.id)
        self.mess_topic = mess_topic(self.mess.id)
        self.manager.current_season = self.season
        self.manager.save(update_fields=['current_season'])
        self.client.force_authenticate(self.manager)
        self.messaging = MagicMock()
        self.messaging.subscribe_to_topic.return_value.failure_count = 0
        self.messaging.unsubscribe_from_topic.return_value.failure_count = 0
        self.patcher = patch('AuthManagement.push.firebase_messaging', return_value=self.messaging)
        self.patcher.start()
        self.addCleanup(self.patcher.stop)

    def member(self, name, status='active', **extra):
        user = User.objects.create_user(email=f'{name}@push.test', phone=f'017{User.objects.count():08d}', full_name=name, password='pass12345')
        MessMemberShip.objects.create(user=user, mess=self.mess, season=self.season, status=status, **extra)
        user.current_season = self.season
        user.save(update_fields=['current_season'])
        return user

    def test_only_usable_memberships_have_topics(self):
        from django.utils import timezone
        active = self.member('active')
        inactive = self.member('inactive', 'inactive')
        left = self.member('left', 'left')
        departed = self.member('departed', left_at=timezone.now())
        self.assertEqual(eligible_topics(active.id), {self.topic, self.mess_topic})
        for user in (inactive, left, departed):
            self.assertEqual(eligible_topics(user.id), set())
        self.season.is_disabled = True
        self.season.save()
        self.assertEqual(eligible_topics(active.id), set())

    def test_subscription_uses_server_membership_not_supplied_topic(self):
        user = self.member('active')
        self.client.force_authenticate(user)
        response = self.client.post('/api/v1/auth/push-device', {'token': 'device', 'topics': ['topic_seasonId_9999']}, format='json')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(set(response.data['topics']), {self.topic, self.mess_topic})
        self.messaging.subscribe_to_topic.assert_any_call(['device'], self.topic)
        self.messaging.subscribe_to_topic.assert_any_call(['device'], self.mess_topic)

    def test_shared_device_removes_previous_account_topics(self):
        previous = self.member('previous')
        PushDevice.objects.create(user=previous, token='shared', topics=[self.topic])
        self.client.post('/api/v1/auth/push-device', {'token': 'shared'}, format='json')
        self.messaging.unsubscribe_from_topic.assert_called_once_with(['shared'], self.topic)
        device = PushDevice.objects.get(token='shared')
        self.assertEqual(device.user_id, self.manager.id)
        self.assertEqual(device.topics, [])

    def test_unregister_is_scoped_to_device_owner(self):
        user = self.member('active')
        PushDevice.objects.create(user=user, token='device', topics=[self.topic])
        self.client.delete('/api/v1/auth/push-device', {'token': 'device'}, format='json')
        self.assertTrue(PushDevice.objects.filter(token='device').exists())
        self.client.force_authenticate(user)
        self.client.delete('/api/v1/auth/push-device', {'token': 'device'}, format='json')
        self.assertFalse(PushDevice.objects.filter(token='device').exists())

    def test_creation_notifies_once_after_commit_but_edit_does_not(self):
        member = self.member('active')
        PushDevice.objects.create(user=member, token='device')
        self.messaging.send_each.side_effect = lambda messages: MagicMock(responses=[MagicMock(success=True) for _ in messages])
        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.post('/api/v1/admin/notices', {'title': 'Meals', 'description': 'No meals today'}, format='json')
            self.assertEqual(response.status_code, 201, response.data)
            self.messaging.send_each.assert_not_called()
        self.messaging.send_each.assert_called_once()
        self.assertEqual(self.messaging.Message.call_args.kwargs['token'], 'device')
        self.client.patch(f"/api/v1/admin/notices/{response.data['id']}", {'description': 'Updated'}, format='json')
        self.assertEqual(self.messaging.send_each.call_count, 1)


    def test_permission_failure_returns_safe_503_and_rolls_back_device(self):
        user = self.member('active')
        self.client.force_authenticate(user)
        self.messaging.subscribe_to_topic.return_value.failure_count = 1
        self.messaging.subscribe_to_topic.return_value.errors = [MagicMock(reason='PERMISSION_DENIED')]
        response = self.client.post('/api/v1/auth/push-device', {'token': 'private-device-token'}, format='json')
        self.assertEqual(response.status_code, 503)
        self.assertIn('PERMISSION_DENIED', str(response.data))
        self.assertNotIn('private-device-token', str(response.data))
        self.assertFalse(PushDevice.objects.filter(token='private-device-token').exists())

    def test_arbitrary_provider_error_is_not_exposed(self):
        user = self.member('active')
        self.client.force_authenticate(user)
        self.messaging.subscribe_to_topic.return_value.failure_count = 1
        self.messaging.subscribe_to_topic.return_value.errors = [MagicMock(reason='secret-provider-message')]
        response = self.client.post('/api/v1/auth/push-device', {'token': 'device'}, format='json')
        self.assertEqual(response.status_code, 503)
        self.assertIn('UNKNOWN_ERROR', str(response.data))
        self.assertNotIn('secret-provider-message', str(response.data))

    def test_v1_unregistered_device_returns_expired_registration(self):
        user = self.member('active')
        self.client.force_authenticate(user)
        self.messaging.subscribe_to_topic.return_value.failure_count = 1
        self.messaging.subscribe_to_topic.return_value.errors = [MagicMock(reason='UNREGISTERED')]
        response = self.client.post('/api/v1/auth/push-device', {'token': 'expired'}, format='json')
        self.assertEqual(response.status_code, 400)
        self.assertFalse(PushDevice.objects.filter(token='expired').exists())

    def test_registration_keeps_only_current_season_and_mess_after_switch(self):
        user = self.member('active')
        other_mess = Mess.objects.create(name='Other')
        other_season = MessSeason.objects.create(mess=other_mess, name='Other season', start_date=date.today())
        MessMemberShip.objects.create(user=user, mess=other_mess, season=other_season)
        device = PushDevice.objects.create(user=user, token='device', topics=[self.topic, self.mess_topic])
        user.current_season = other_season
        user.save(update_fields=['current_season'])
        self.client.force_authenticate(user)
        response = self.client.post('/api/v1/auth/push-device', {'token': 'device'}, format='json')
        expected = {season_topic(other_season.id), mess_topic(other_mess.id)}
        self.assertEqual(set(response.data['topics']), expected)
        device.refresh_from_db()
        self.assertEqual(set(device.topics), expected)
        self.messaging.unsubscribe_from_topic.assert_any_call(['device'], self.topic)
        self.messaging.unsubscribe_from_topic.assert_any_call(['device'], self.mess_topic)

    def test_no_selected_season_does_not_subscribe_other_memberships(self):
        user = self.member('active')
        user.current_season = None
        user.save(update_fields=['current_season'])
        self.assertEqual(eligible_topics(user.id), set())


class FirebaseCredentialTests(SimpleTestCase):
    def test_inline_json_is_passed_as_certificate_dictionary(self):
        import json
        from django.test import override_settings
        from AuthManagement.push import firebase_messaging
        admin = MagicMock()
        admin.get_app.side_effect = ValueError
        account = {'type': 'service_account', 'private_key': 'key\nline', 'project_id': 'test'}
        with override_settings(FIREBASE_SERVICE_ACCOUNT_JSON=json.dumps(account)):
            with patch.dict('sys.modules', {'firebase_admin': admin}):
                self.assertIs(firebase_messaging(), admin.messaging)
        admin.credentials.Certificate.assert_called_once_with(account)
        admin.initialize_app.assert_called_once_with(admin.credentials.Certificate.return_value)

    def test_empty_json_uses_default_credentials(self):
        from django.test import override_settings
        from AuthManagement.push import firebase_messaging
        admin = MagicMock()
        admin.get_app.side_effect = ValueError
        with override_settings(FIREBASE_SERVICE_ACCOUNT_JSON=''):
            with patch.dict('sys.modules', {'firebase_admin': admin}):
                firebase_messaging()
        admin.initialize_app.assert_called_once_with()

    def test_escaped_single_string_is_decoded_with_private_key_newlines(self):
        import json
        from io import StringIO
        from dotenv import dotenv_values
        from django.test import override_settings
        from AuthManagement.push import firebase_messaging
        admin = MagicMock()
        admin.get_app.side_effect = ValueError
        account = {'type': 'service_account', 'private_key': 'key\nline', 'project_id': 'test'}
        encoded = json.dumps(json.dumps(account, indent=2))
        env = dotenv_values(stream=StringIO("FIREBASE_SERVICE_ACCOUNT_JSON='" + encoded.replace(chr(92), chr(92) * 2) + "'"))
        with override_settings(FIREBASE_SERVICE_ACCOUNT_JSON=env['FIREBASE_SERVICE_ACCOUNT_JSON']):
            with patch.dict('sys.modules', {'firebase_admin': admin}):
                firebase_messaging()
        admin.credentials.Certificate.assert_called_once_with(account)

    def test_malformed_string_does_not_expose_credentials_in_error(self):
        from django.core.exceptions import ImproperlyConfigured
        from django.test import override_settings
        from AuthManagement.push import firebase_messaging
        admin = MagicMock()
        admin.get_app.side_effect = ValueError
        with override_settings(FIREBASE_SERVICE_ACCOUNT_JSON='invalid-secret-value'):
            with patch.dict('sys.modules', {'firebase_admin': admin}):
                with self.assertRaises(ImproperlyConfigured) as error:
                    firebase_messaging()
        self.assertNotIn('invalid-secret-value', str(error.exception))
        admin.initialize_app.assert_not_called()

    def test_base64_value_works_identically_from_dotenv_and_server_environment(self):
        import base64
        import json
        from io import StringIO
        from dotenv import dotenv_values
        from django.test import override_settings
        from AuthManagement.push import firebase_messaging
        account = {'type': 'service_account', 'private_key': 'key\nline', 'project_id': 'test'}
        encoded = base64.b64encode(json.dumps(account, indent=2).encode()).decode()
        local = dotenv_values(stream=StringIO('FIREBASE_SERVICE_ACCOUNT_JSON=' + encoded))
        for value in (encoded, local['FIREBASE_SERVICE_ACCOUNT_JSON']):
            with self.subTest(source=value == encoded):
                admin = MagicMock()
                admin.get_app.side_effect = ValueError
                with override_settings(FIREBASE_SERVICE_ACCOUNT_JSON=value):
                    with patch.dict('sys.modules', {'firebase_admin': admin}):
                        firebase_messaging()
                admin.credentials.Certificate.assert_called_once_with(account)

    def test_base64_invalid_json_is_rejected_without_exposing_value(self):
        import base64
        from django.core.exceptions import ImproperlyConfigured
        from django.test import override_settings
        from AuthManagement.push import firebase_messaging
        for raw in (b'not-json-secret', b'\xff', b'[]'):
            admin = MagicMock()
            admin.get_app.side_effect = ValueError
            value = base64.b64encode(raw).decode()
            with override_settings(FIREBASE_SERVICE_ACCOUNT_JSON=value):
                with patch.dict('sys.modules', {'firebase_admin': admin}):
                    with self.assertRaises(ImproperlyConfigured) as error:
                        firebase_messaging()
            self.assertNotIn(value, str(error.exception))
            admin.initialize_app.assert_not_called()
