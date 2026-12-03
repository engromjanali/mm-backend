import json
import re
from datetime import timedelta
from unittest.mock import MagicMock, patch
from urllib.error import URLError
from urllib.parse import parse_qs

from django.core import mail
from django.core.exceptions import ValidationError as DjangoValidationError
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone
from rest_framework import status
from rest_framework.test import APITestCase

from .models import PasswordResetOTP, SmsGateway, User
from .sms import SmsUnavailable, local_number, send_sms

PASSWORD = "StrongPass!234"
NEW_PASSWORD = "AnotherStrong!234"
FORGOT = reverse("auth_management:forgot-password")
CHANGE = reverse("auth_management:change-password")


def code_in(text):
    return re.search(r"\b\d{6}\b", text).group()


@override_settings(EMAIL_BACKEND='django.core.mail.backends.locmem.EmailBackend')
class EmailResetCodeTests(APITestCase):
    """The emailed code works only for its own account and dies after too many wrong guesses."""

    def setUp(self):
        self.user = User.objects.create_user(email="owner@example.com", phone="+8801711111111", full_name="Owner", password=PASSWORD)
        self.other = User.objects.create_user(email="other@example.com", phone=None, full_name="Other", password=PASSWORD)

    def request_code(self):
        response = self.client.post(FORGOT, {"type": "email", "email": self.user.email}, format="json")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        return code_in(mail.outbox[-1].body)

    def change(self, otp, **identifier):
        return self.client.post(CHANGE, {"otp": otp, "password": NEW_PASSWORD, **identifier}, format="json")

    def test_identifier_is_required(self):
        otp = self.request_code()
        response = self.client.post(CHANGE, {"otp": otp, "password": NEW_PASSWORD}, format="json")
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_code_does_not_work_for_another_account(self):
        otp = self.request_code()
        response = self.change(otp, type="email", email=self.other.email)
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.other.refresh_from_db()
        self.assertTrue(self.other.check_password(PASSWORD))

    def test_code_dies_after_max_wrong_guesses(self):
        otp = self.request_code()
        wrong = "000000" if otp != "000000" else "111111"
        for _ in range(PasswordResetOTP.MAX_ATTEMPTS):
            response = self.change(wrong, type="email", email=self.user.email)
            self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("Too many wrong codes", str(response.data))
        # The right code no longer works either.
        self.assertEqual(self.change(otp, type="email", email=self.user.email).status_code, status.HTTP_400_BAD_REQUEST)


@override_settings(EMAIL_BACKEND='django.core.mail.backends.locmem.EmailBackend')
class SmsResetCodeTests(APITestCase):
    """type=phone texts the code through SendMySMS; the same change-password endpoint uses it."""

    phone = "+8801712345678"

    def setUp(self):
        self.user = User.objects.create_user(email=None, phone=self.phone, full_name="Phone User", password=PASSWORD)

    def request_code(self, phone=None):
        with patch("AuthManagement.views.send_sms") as send:
            response = self.client.post(FORGOT, {"type": "phone", "phone": phone or self.phone}, format="json")
        return response, send

    def test_phone_only_account_resets_with_the_texted_code(self):
        response, send = self.request_code()
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        to, text = send.call_args.args
        self.assertEqual(to, self.phone)
        self.assertEqual(len(mail.outbox), 0)

        change = self.client.post(CHANGE, {"type": "phone", "phone": self.phone, "otp": code_in(text), "password": NEW_PASSWORD}, format="json")
        self.assertEqual(change.status_code, status.HTTP_200_OK)
        self.user.refresh_from_db()
        self.assertTrue(self.user.check_password(NEW_PASSWORD))

    def test_unknown_phone_gets_the_same_answer_and_no_sms(self):
        known, _ = self.request_code()
        unknown, send = self.request_code("+8801899999999")
        self.assertEqual(known.data, unknown.data)
        send.assert_not_called()

    def test_number_saved_with_trunk_zero_still_matches(self):
        legacy = User.objects.create_user(email=None, phone="+88001900000000", full_name="Legacy", password=PASSWORD)
        response, send = self.request_code("+8801900000000")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        send.assert_called_once()
        self.assertTrue(PasswordResetOTP.objects.filter(user=legacy).exists())

    def test_second_request_within_cooldown_sends_nothing(self):
        self.request_code()
        response, send = self.request_code()
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        send.assert_not_called()

    @override_settings(PASSWORD_RESET_SMS_COOLDOWN_SECONDS=0)
    def test_daily_limit_stops_sending(self):
        for _ in range(5):
            self.request_code()
        _, send = self.request_code()
        send.assert_not_called()
        self.assertEqual(PasswordResetOTP.objects.filter(user=self.user).count(), 5)

    @override_settings(PASSWORD_RESET_SMS_COOLDOWN_SECONDS=0)
    def test_gateway_failure_is_503_and_keeps_the_previous_code(self):
        previous = PasswordResetOTP.objects.create(user=self.user, otp_digest=PasswordResetOTP.digest("123456"), expires_at=timezone.now() + timedelta(minutes=10))
        PasswordResetOTP.objects.filter(pk=previous.pk).update(created_at=timezone.now() - timedelta(minutes=5))
        with patch("AuthManagement.views.send_sms", side_effect=SmsUnavailable("private gateway reason")):
            response = self.client.post(FORGOT, {"type": "phone", "phone": self.phone}, format="json")
        self.assertEqual(response.status_code, status.HTTP_503_SERVICE_UNAVAILABLE)
        self.assertNotIn("private", str(response.data))
        previous.refresh_from_db()
        self.assertIsNone(previous.used_at)
        self.assertEqual(PasswordResetOTP.objects.filter(user=self.user).count(), 1)


class SmsGatewayTests(TestCase):
    """send_sms uses the gateway an admin marked active in the Django admin."""

    def gateway_reply(self, payload):
        reply = MagicMock()
        reply.__enter__.return_value.read.return_value = json.dumps(payload).encode()
        return reply

    def activate(self, provider, **fields):
        return SmsGateway.objects.create(provider=provider, is_active=True, username="messpilot", api_key="secret-key", **fields)

    def test_sendmysms_posts_the_documented_form_fields(self):
        self.activate(SmsGateway.SENDMYSMS)
        with patch("AuthManagement.sms.urlopen", return_value=self.gateway_reply({"status": "OK", "response": "The SMS has been sent successfully."})) as urlopen:
            send_sms("+8801712345678", "Code 123456")
        request = urlopen.call_args.args[0]
        self.assertEqual((request.get_method(), request.full_url), ("POST", "https://sendmysms.net/api.php"))
        self.assertEqual(parse_qs(request.data.decode()), {"user": ["messpilot"], "key": ["secret-key"], "to": ["01712345678"], "msg": ["Code 123456"]})

    def test_ssl_wireless_sends_its_json_payload(self):
        self.activate(SmsGateway.SSL_WIRELESS)
        with patch("AuthManagement.sms.urlopen", return_value=self.gateway_reply({"status": "SUCCESS"})) as urlopen:
            send_sms("+8801712345678", "Code 123456")
        body = json.loads(urlopen.call_args.args[0].data)
        self.assertEqual((body["api_token"], body["sid"], body["msisdn"], body["sms"]), ("secret-key", "messpilot", "8801712345678", "Code 123456"))

    def test_custom_api_url_is_used(self):
        self.activate(SmsGateway.SENDMYSMS, api_url="https://sms.example.com/send")
        with patch("AuthManagement.sms.urlopen", return_value=self.gateway_reply({"status": "OK"})) as urlopen:
            send_sms("+8801712345678", "Code")
        self.assertEqual(urlopen.call_args.args[0].full_url, "https://sms.example.com/send")

    def test_activating_a_gateway_turns_the_others_off(self):
        first = self.activate(SmsGateway.SENDMYSMS)
        second = self.activate(SmsGateway.SSL_WIRELESS)
        first.refresh_from_db()
        self.assertFalse(first.is_active)
        self.assertEqual(SmsGateway.active(), second)

    def test_active_gateway_needs_credentials(self):
        with self.assertRaises(DjangoValidationError):
            SmsGateway(provider=SmsGateway.SENDMYSMS, is_active=True).full_clean()

    def test_error_status_raises(self):
        self.activate(SmsGateway.SENDMYSMS)
        with patch("AuthManagement.sms.urlopen", return_value=self.gateway_reply({"status": "ERROR", "response": "You do not have enough SMS credit"})):
            with self.assertLogs("AuthManagement.sms", "ERROR"), self.assertRaises(SmsUnavailable):
                send_sms("+8801712345678", "Code")

    def test_unreachable_gateway_raises(self):
        self.activate(SmsGateway.SENDMYSMS)
        with patch("AuthManagement.sms.urlopen", side_effect=URLError("down")), self.assertRaises(SmsUnavailable):
            send_sms("+8801712345678", "Code")

    @override_settings(DEBUG=False)
    def test_no_active_gateway_refuses_in_production(self):
        SmsGateway.objects.create(provider=SmsGateway.SENDMYSMS, is_active=False, username="u", api_key="k")
        with self.assertRaises(SmsUnavailable):
            send_sms("+8801712345678", "Code")

    @override_settings(DEBUG=True)
    def test_no_active_gateway_only_logs_in_debug(self):
        with patch("AuthManagement.sms.urlopen") as urlopen, self.assertLogs("AuthManagement.sms", "WARNING"):
            send_sms("+8801712345678", "Code")
        urlopen.assert_not_called()

    def test_local_number_format(self):
        self.assertEqual(local_number("+8801712345678"), "01712345678")
        self.assertEqual(local_number("+88001712345678"), "01712345678")
        self.assertEqual(local_number("+1 415-555-0100"), "14155550100")
