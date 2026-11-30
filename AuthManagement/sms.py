"""
Text messages through the SSL Wireless SMS gateway (https://sslwireless.com).

Settings: ``SSL_WIRELESS_API_TOKEN`` and ``SSL_WIRELESS_SID``. Without them,
DEBUG prints the message to the server log (like Django's console email
backend) and production refuses with ``SmsUnavailable``.
"""
import json
import logging
import uuid
from urllib.error import URLError
from urllib.request import Request, urlopen

from django.conf import settings

logger = logging.getLogger(__name__)


class SmsUnavailable(Exception):
    """The SMS could not be handed to the gateway."""


def msisdn(phone):
    """``+8801712345678`` → ``8801712345678``, the number format the gateway expects."""
    return "".join(ch for ch in phone if ch.isdigit())


def send_sms(phone, message):
    token, sid = settings.SSL_WIRELESS_API_TOKEN, settings.SSL_WIRELESS_SID
    if not token or not sid:
        if settings.DEBUG:
            logger.warning("SMS to %s (SSL Wireless not configured): %s", phone, message)
            return
        raise SmsUnavailable("SSL Wireless is not configured.")

    body = json.dumps({
        "api_token": token,
        "sid": sid,
        "msisdn": msisdn(phone),
        "sms": message,
        # Our reference for the message; the gateway requires it to be unique.
        "csms_id": uuid.uuid4().hex[:20],
    }).encode()
    request = Request(settings.SSL_WIRELESS_URL, data=body, headers={"Content-Type": "application/json", "Accept": "application/json"})
    try:
        with urlopen(request, timeout=settings.SSL_WIRELESS_TIMEOUT) as response:
            result = json.loads(response.read() or b"{}")
    except (URLError, OSError, ValueError) as exc:
        raise SmsUnavailable("SSL Wireless could not be reached.") from exc
    if result.get("status") != "SUCCESS":
        # Log the gateway's reason (bad token, no balance, ...) for us, never for the client.
        logger.error("SSL Wireless refused an SMS: %s", result.get("error_message") or result)
        raise SmsUnavailable("SSL Wireless refused the message.")
