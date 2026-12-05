from datetime import date
from unittest.mock import MagicMock, patch

from django.test import SimpleTestCase
from rest_framework.test import APITestCase

from AuthManagement.models import PushDevice, User
from MessManagement.models import Mess, MessMemberShip, MessSeason


class PushDeviceTests(APITestCase):
    URL = '/api/v1/auth/push-device'

    def setUp(self):
        self.manager = User.objects.create_user(email='manager@push.test', phone='01711111111', full_name='Manager', password='pass12345')
        self.member = User.objects.create_user(email='member@push.test', phone='01711111112', full_name='Member', password='pass12345')
        self.mess = Mess.objects.create(name='Mess', manager=self.manager)
        self.season = MessSeason.objects.create(mess=self.mess, name='Current', start_date=date.today())
        for user in (self.manager, self.member):
            membership = MessMemberShip.objects.create(user=user, mess=self.mess, season=self.season)
            user.current_season, user.current_membership = self.season, membership
            user.save()
        self.messaging = MagicMock()
        self.messaging.send_each.side_effect = lambda messages: MagicMock(responses=[MagicMock(success=True) for _ in messages])
        self.patcher = patch('AuthManagement.push.firebase_messaging', return_value=self.messaging)
        self.firebase = self.patcher.start()
        self.addCleanup(self.patcher.stop)
        self.client.force_authenticate(self.member)

    def test_registering_saves_the_device_without_calling_the_provider(self):
        response = self.client.post(self.URL, {'token': 'device', 'topics': ['topic_seasonId_9999']}, format='json')
        self.assertEqual((response.status_code, response.data), (200, {'topics': []}))
        self.assertEqual(PushDevice.objects.get(token='device').user_id, self.member.id)
        self.firebase.assert_not_called()

    def test_a_shared_phone_moves_to_the_account_that_signed_in_last(self):
        PushDevice.objects.create(user=self.manager, token='shared')
        self.client.post(self.URL, {'token': 'shared'}, format='json')
        self.assertEqual(PushDevice.objects.get(token='shared').user_id, self.member.id)
        self.assertEqual(PushDevice.objects.count(), 1)

    def test_unregister_is_scoped_to_device_owner(self):
        PushDevice.objects.create(user=self.member, token='device')
        self.client.force_authenticate(self.manager)
        self.client.delete(self.URL, {'token': 'device'}, format='json')
        self.assertTrue(PushDevice.objects.filter(token='device').exists())
        self.client.force_authenticate(self.member)
        self.client.delete(self.URL, {'token': 'device'}, format='json')
        self.assertFalse(PushDevice.objects.filter(token='device').exists())

    def test_creation_notifies_once_after_commit_but_edit_does_not(self):
        PushDevice.objects.create(user=self.member, token='device')
        self.client.force_authenticate(self.manager)
        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.post('/api/v1/admin/notices', {'title': 'Meals', 'description': 'No meals today'}, format='json')
            self.assertEqual(response.status_code, 201, response.data)
            self.messaging.send_each.assert_not_called()
        self.messaging.send_each.assert_called_once()
        self.assertEqual(self.messaging.Message.call_args.kwargs['token'], 'device')
        self.client.patch(f"/api/v1/admin/notices/{response.data['id']}", {'description': 'Updated'}, format='json')
        self.assertEqual(self.messaging.send_each.call_count, 1)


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
