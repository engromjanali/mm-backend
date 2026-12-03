"""
Text messages through the SMS gateway an admin marked active
(``SmsGateway`` in the Django admin): SendMySMS or SSL Wireless.

No active gateway: DEBUG prints the message to the server log (like Django's
console email backend) and production refuses with ``SmsUnavailable``.
"""
import json
import logging
import uuid
from urllib.error import URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

from django.conf import settings

from .models import SmsGateway

logger = logging.getLogger(__name__)

TIMEOUT_SECONDS = 15


class SmsUnavailable(Exception):
    """The SMS could not be handed to the gateway."""


def send_sms(phone, message):
    gateway = SmsGateway.active()
    if gateway is None or not (gateway.username and gateway.api_key):
        if settings.DEBUG:
            logger.warning("SMS to %s (no active SMS gateway): %s", phone, message)
            return
        raise SmsUnavailable("No SMS gateway is active.")
    send, default_url = PROVIDERS[gateway.provider]
    send(gateway, gateway.api_url or default_url, phone, message)


def local_number(phone):
    """``+8801712345678`` → ``01712345678`` (SendMySMS). Other numbers keep their digits."""
    digits = _digits(phone)
    return "0" + digits[3:].lstrip("0") if digits.startswith("880") else digits


def _send_sendmysms(gateway, url, phone, message):
    # POST form body, not the documented GET query, so the API key stays out of URLs and logs.
    body = urlencode({"user": gateway.username, "key": gateway.api_key, "to": local_number(phone), "msg": message}).encode()
    result = _post(gateway, url, body, "application/x-www-form-urlencoded")
    if result.get("status") != "OK":
        _refused(gateway, result.get("response") or result)


def _send_ssl_wireless(gateway, url, phone, message):
    body = json.dumps({
        "api_token": gateway.api_key,
        "sid": gateway.username,
        "msisdn": _digits(phone),
        "sms": message,
        # Our reference for the message; the gateway requires it to be unique.
        "csms_id": uuid.uuid4().hex[:20],
    }).encode()
    result = _post(gateway, url, body, "application/json")
    if result.get("status") != "SUCCESS":
        _refused(gateway, result.get("error_message") or result)


# provider → (sender, standard endpoint)
PROVIDERS = {
    SmsGateway.SENDMYSMS: (_send_sendmysms, "https://sendmysms.net/api.php"),
    SmsGateway.SSL_WIRELESS: (_send_ssl_wireless, "https://smsplus.sslwireless.com/api/v3/send-sms"),
}


def _post(gateway, url, body, content_type):
    request = Request(url, data=body, headers={"Content-Type": content_type, "Accept": "application/json"})
    try:
        with urlopen(request, timeout=TIMEOUT_SECONDS) as response:
            return json.loads(response.read() or b"{}")
    except (URLError, OSError, ValueError) as exc:
        raise SmsUnavailable(f"{gateway} could not be reached.") from exc


def _refused(gateway, reason):
    # The gateway's reason (wrong key, low credit, ...) is for us, never for the client.
    logger.error("%s refused an SMS: %s", gateway, reason)
    raise SmsUnavailable(f"{gateway} refused the message.")


def _digits(phone):
    return "".join(ch for ch in phone if ch.isdigit())
