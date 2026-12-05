import json
from types import SimpleNamespace

from django.test import SimpleTestCase, override_settings
from firebase_admin import _messaging_encoder, messaging

from AuthManagement.push import delivery_options, notification_push_data


@override_settings(WEB_APP_URL='')
class SilentPushTests(SimpleTestCase):
    """Built with the real Firebase types, so a wrong field name fails here."""

    def encoded(self, type):
        item = SimpleNamespace(id=1, type=type, season_id=2, entity_type=type.split('.')[0], entity_id=3)
        message = messaging.Message(token='t', notification=messaging.Notification(title='T', body='B'),
                                    data=notification_push_data(item), **delivery_options(messaging, item))
        return json.loads(json.dumps(message, cls=_messaging_encoder.MessageEncoder))

    def test_cost_pushes_are_silent_on_both_platforms(self):
        for type in ('cost.updated', 'cost.deleted'):
            self.assertEqual(self.encoded(type)['data']['silent'], 'true', type)
        sent = self.encoded('cost.added')
        self.assertEqual(sent['android'], {'priority': 'normal', 'notification': {'channel_id': 'quiet'}})
        self.assertEqual(sent['apns']['payload']['aps'], {'interruption-level': 'passive'})
        self.assertEqual(sent['data']['silent'], 'true')
        self.assertEqual(sent['webpush'], {'notification': {'silent': True}})

    def test_other_pushes_are_unchanged(self):
        sent = self.encoded('deposit.added')
        self.assertNotIn('android', sent)
        self.assertNotIn('apns', sent)
        self.assertNotIn('webpush', sent)
        self.assertNotIn('silent', sent['data'])

    @override_settings(WEB_APP_URL='https://mess.example')
    def test_a_browser_tap_opens_the_notification_in_the_web_app(self):
        web = self.encoded('deposit.added')['webpush']
        self.assertEqual(web['fcm_options'], {'link': 'https://mess.example/notifications?notification_id=1'})
        self.assertEqual(web['notification'], {'icon': 'https://mess.example/icons/Icon-192.png'})
        quiet = self.encoded('cost.added')['webpush']['notification']
        self.assertEqual(quiet, {'icon': 'https://mess.example/icons/Icon-192.png', 'silent': True})

    @override_settings(WEB_APP_URL='http://localhost:5000')
    def test_an_insecure_address_is_never_sent_to_firebase(self):
        self.assertNotIn('webpush', self.encoded('deposit.added'))
