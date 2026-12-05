import base64
import binascii
import json
import logging

from django.conf import settings
from django.core.exceptions import ImproperlyConfigured

from django.db import transaction
from django.db.models import F, Q
from rest_framework import serializers
from rest_framework.exceptions import APIException
from rest_framework.response import Response
from rest_framework.views import APIView

from AuthManagement.models import Notification, PushDevice
from MessManagement.models import MessMemberShip, MessSeason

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


def season_topic(season_id):
    return f'topic_seasonId_{season_id}'


def mess_topic(mess_id):
    return f'topic_messId_{mess_id}'


def eligible_topic_sets(user_ids):
    memberships = MessMemberShip.objects.filter(
        user_id__in=user_ids, user__is_active=True, status='active', left_at__isnull=True,
        season__is_disabled=False, season_id=F('user__current_season_id'),
    ).values_list('user_id', 'season_id', 'mess_id')
    return {user_id: {season_topic(season_id), mess_topic(mess_id)} for user_id, season_id, mess_id in memberships}


def eligible_topics(user_id):
    return eligible_topic_sets([user_id]).get(user_id, set())


class PushSubscriptionUnavailable(APIException):
    status_code = 503
    default_detail = 'Push subscription is temporarily unavailable.'
    default_code = 'push_subscription_unavailable'


def check_topic_result(device, result, operation):
    if not result.failure_count:
        return True
    reasons = {error.reason for error in result.errors}
    if reasons and reasons.issubset({'UNREGISTERED', 'registration-token-not-registered', 'invalid-registration-token'}):
        device.delete()
        return False
    # Never expose arbitrary provider messages: they may contain device IDs.
    known = {'PERMISSION_DENIED', 'UNAUTHENTICATED', 'INVALID_ARGUMENT', 'NOT_FOUND', 'RESOURCE_EXHAUSTED', 'INTERNAL', 'UNAVAILABLE', 'DEADLINE_EXCEEDED'}
    reason = next(iter(sorted(reasons & known)), 'UNKNOWN_ERROR')
    logger.warning('Push topic %s failed: %s', operation, reason)
    raise PushSubscriptionUnavailable(f'Push subscription unavailable ({reason}).')


def update_topics(device, topics):
    old = set(device.topics)
    if old == topics:
        return True
    messaging = firebase_messaging()
    for topic in old - topics:
        result = messaging.unsubscribe_from_topic([device.token], topic)
        if not check_topic_result(device, result, 'unsubscribe'):
            return False
    for topic in topics - old:
        result = messaging.subscribe_to_topic([device.token], topic)
        if not check_topic_result(device, result, 'subscribe'):
            return False
    device.topics = sorted(topics)
    device.save(update_fields=['topics', 'updated_at'])
    return True


class PushDeviceSerializer(serializers.Serializer):
    token = serializers.CharField(max_length=512, trim_whitespace=True)


class PushDeviceView(APIView):
    def post(self, request):
        serializer = PushDeviceSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        with transaction.atomic():
            device, _ = PushDevice.objects.select_for_update().get_or_create(
                token=serializer.validated_data['token'], defaults={'user': request.user},
            )
            # A shared device must lose the previous account's subscriptions first.
            if device.user_id != request.user.id:
                if not update_topics(device, set()):
                    return Response({'detail': 'Device registration expired.'}, status=400)
                device.user = request.user
                device.save(update_fields=['user'])
            if not update_topics(device, eligible_topics(request.user.id)):
                return Response({'detail': 'Device registration expired.'}, status=400)
        return Response({'topics': device.topics})

    def delete(self, request):
        serializer = PushDeviceSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        with transaction.atomic():
            device = PushDevice.objects.select_for_update().filter(
                user=request.user, token=serializer.validated_data['token'],
            ).first()
            if device and update_topics(device, set()):
                device.delete()
        return Response(status=204)


def notice_notification_content(notice_title):
    body = (notice_title.encode('utf-8')[:3000].decode('utf-8', errors='ignore') + '…') if len(notice_title.encode('utf-8')) > 3000 else notice_title
    return {'title': 'New Notice', 'body': body}


NOTIFICATION_BATCH = 500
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


def notification_push_data(item):
    """What the app gets with a push: enough to open the notification, nothing private."""
    data = {'notification_id': str(item.id), 'notification_type': item.type, 'season_id': str(item.season_id or '')}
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
                messaging.Message(token=token, notification=messaging.Notification(title=item.title, body=item.description), data=notification_push_data(item))
                for token, item in batch
            ]
            response = messaging.send_each(messages)
            for (token, _), result in zip(batch, response.responses):
                if not result.success and type(result.exception).__name__ in DEAD_TOKEN_ERRORS:
                    PushDevice.objects.filter(token=token).delete()
    except Exception:
        logger.warning('Notification push delivery failed for %s notifications', len(notification_ids))
