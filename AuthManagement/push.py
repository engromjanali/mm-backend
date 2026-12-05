import base64
import binascii
import json
import logging

from django.conf import settings
from django.core.exceptions import ImproperlyConfigured

from rest_framework import serializers
from rest_framework.response import Response
from rest_framework.views import APIView

from AuthManagement.models import Notification, PushDevice

logger = logging.getLogger(__name__)


def firebase_messaging():
    import firebase_admin
    from firebase_admin import credentials, messaging
    try:
        firebase_admin.get_app()
    except ValueError:
        service_account_json = settings.FIREBASE_SERVICE_ACCOUNT_JSON
        if service_account_json:
            try:
                value = service_account_json.strip()
                if not value.startswith(('{', '"')):
                    value = base64.b64decode(value, validate=True).decode('utf-8')
                service_account = json.loads(value)
                if isinstance(service_account, str):
                    service_account = json.loads(service_account)
                if not isinstance(service_account, dict):
                    raise ValueError
            except (ValueError, TypeError, binascii.Error):
                raise ImproperlyConfigured('FIREBASE_SERVICE_ACCOUNT_JSON must contain valid service-account JSON, a JSON-encoded string, or base64-encoded JSON.') from None
            firebase_admin.initialize_app(credentials.Certificate(service_account))
        else:
            firebase_admin.initialize_app()
    return messaging


class PushDeviceSerializer(serializers.Serializer):
    token = serializers.CharField(max_length=512, trim_whitespace=True)


class PushDeviceView(APIView):
    """
    POST /api/v1/auth/push-device    {token}  saves this device for the caller
    DELETE /api/v1/auth/push-device  {token}  forgets it

    Notifications go straight to the saved tokens, so nothing is registered
    with the provider here; a token it rejects is removed when a push is sent.
    """

    def post(self, request):
        serializer = PushDeviceSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        # A shared phone belongs to whoever signed in on it last.
        PushDevice.objects.update_or_create(token=serializer.validated_data['token'], defaults={'user': request.user})
        # Apps released before direct delivery expect the list of topics.
        return Response({'topics': []})

    def delete(self, request):
        serializer = PushDeviceSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        PushDevice.objects.filter(user=request.user, token=serializer.validated_data['token']).delete()
        return Response(status=204)


def notice_notification_content(notice_title):
    body = (notice_title.encode('utf-8')[:3000].decode('utf-8', errors='ignore') + '…') if len(notice_title.encode('utf-8')) > 3000 else notice_title
    return {'title': 'New Notice', 'body': body}


NOTIFICATION_BATCH = 500
# Pushed without sound, vibration or a pop-up: they only appear in the tray.
# By the first part of the type, as below.
SILENT_TYPES = ('cost',)
# The Android channel the app creates for them.
SILENT_CHANNEL = 'quiet'
# Kinds of notification a user can turn push off for: category -> the first part
# of its types. News about the user's own membership and role isn't listed, so
# it is always pushed.
PUSH_CATEGORIES = {
    'notice': ('notice',),
    'meal': ('meal', 'meal_request'),
    'money': ('deposit', 'fund', 'cost'),
    'poll': ('poll',),
    'season': ('season',),
}
DEAD_TOKEN_ERRORS = {'UnregisteredError', 'SenderIdMismatchError'}


def push_category(type):
    """The category [type] can be muted under, or None when it can't be."""
    prefix = type.split('.', 1)[0]
    return next((category for category, prefixes in PUSH_CATEGORIES.items() if prefix in prefixes), None)


def is_silent(type):
    return type.split('.', 1)[0] in SILENT_TYPES


def delivery_options(messaging, item):
    """The platform settings of [item]'s push. A device only reads its own platform's."""
    options = {}
    silent = is_silent(item.type)
    if silent:
        options['android'] = messaging.AndroidConfig(priority='normal', notification=messaging.AndroidNotification(channel_id=SILENT_CHANNEL))
        # iOS plays no sound unless one is named; `passive` also keeps the screen dark.
        options['apns'] = messaging.APNSConfig(payload=messaging.APNSPayload(aps=messaging.Aps(custom_data={'interruption-level': 'passive'})))
    web = web_push_options(messaging, item, silent)
    if web:
        options['webpush'] = web
    return options


def web_push_options(messaging, item, silent):
    """Browser settings: the app's icon and the address a tap opens, once
    `WEB_APP_URL` says where the web app is, and no sound for silent kinds."""
    # Firebase only accepts https links.
    base = settings.WEB_APP_URL if settings.WEB_APP_URL.startswith('https://') else ''
    notification, options = {}, None
    if base:
        notification['icon'] = f'{base}/icons/Icon-192.png'
        options = messaging.WebpushFCMOptions(link=f'{base}/notifications?notification_id={item.id}')
    if silent:
        notification['silent'] = True
    if not notification:
        return None
    return messaging.WebpushConfig(notification=messaging.WebpushNotification(**notification), fcm_options=options)


def notification_push_data(item):
    """What the app gets with a push: enough to open the notification, nothing private."""
    data = {'notification_id': str(item.id), 'notification_type': item.type, 'season_id': str(item.season_id or '')}
    if is_silent(item.type):
        # Tells the app to show it quietly while it is open.
        data['silent'] = 'true'
    if item.entity_type == 'notice':
        # What apps released before the notification inbox rewrite read.
        data.update(type='notice', notice_id=str(item.entity_id))
    return data


def send_notifications_push(notification_ids):
    """Sends each saved notification straight to its user's devices.

    Not through topics: a topic can be joined by any client, and a notification
    can carry one member's amounts. Never raises, so the action that caused the
    notification is not undone when the push provider is down.
    """
    try:
        items = list(Notification.objects.filter(pk__in=notification_ids).select_related('user'))
        # A muted kind stays in the inbox; only its push is left out.
        items = [item for item in items if push_category(item.type) not in item.user.muted_notifications]
        tokens_by_user = {}
        for user_id, token in PushDevice.objects.filter(user_id__in={item.user_id for item in items}).order_by('pk').values_list('user_id', 'token'):
            tokens_by_user.setdefault(user_id, []).append(token)
        messaging = None
        pending = []
        for item in items:
            for token in tokens_by_user.get(item.user_id, []):
                pending.append((token, item))
        for start in range(0, len(pending), NOTIFICATION_BATCH):
            batch = pending[start:start + NOTIFICATION_BATCH]
            messaging = messaging or firebase_messaging()
            messages = [
                messaging.Message(token=token, notification=messaging.Notification(title=item.title, body=item.description), data=notification_push_data(item), **delivery_options(messaging, item))
                for token, item in batch
            ]
            response = messaging.send_each(messages)
            for (token, _), result in zip(batch, response.responses):
                if not result.success and type(result.exception).__name__ in DEAD_TOKEN_ERRORS:
                    PushDevice.objects.filter(token=token).delete()
    except Exception:
        logger.warning('Notification push delivery failed for %s notifications', len(notification_ids))
