import uuid
from datetime import timedelta

from django.db import transaction
from django.db.models import Q
from django.utils import timezone
from rest_framework import permissions
from rest_framework.exceptions import NotFound, ValidationError
from rest_framework.response import Response
from rest_framework.views import APIView

from mm_backend.api_format import api_day
from AuthManagement.models import Notification, User
from AuthManagement.push import PUSH_CATEGORIES, notice_notification_content, send_notifications_push
from MessManagement.models import MessMemberShip, Notices
from MessManagement.utils import _season_access, get_current_access

NOTICE_CREATED = 'notice.created'
# How long notifications are kept: read ones for less than unread ones.
KEEP_READ = timedelta(days=90)
KEEP_ANY = timedelta(days=180)

# ---------------------------------------------------------------------------
# Creating notifications
# ---------------------------------------------------------------------------


def season_recipients(season):
    """Ids of everyone who can be notified about [season]: active, not-left members of it.

    The user's *current* season doesn't matter: a member looking at another
    season is still notified, and the app switches season when they tap it.
    """
    return set(MessMemberShip.objects.filter(
        season=season, status='active', left_at__isnull=True, user__is_active=True,
    ).values_list('user_id', flat=True))


def notify(*, type, entity_type, entity_id, season, title, body, recipients=None, actor=None, params=None, dedupe_key=None, push=True, outsiders_of=None):
    """Saves one notification per recipient and sends the push after the surrounding transaction commits.

    `recipients` is a set of user ids, or None for the whole season. It is
    always limited to the season's active members, and the `actor` (who did the
    thing) is never notified about their own action. A repeated `dedupe_key`
    is skipped for that user; without one, every call notifies again. Returns
    the notifications created.

    News for someone who isn't (or is no longer) a member, such as a rejected
    join request, passes the mess as `outsiders_of`, `season=None` and explicit
    `recipients`; only their account has to be active.
    """
    if outsiders_of is None:
        allowed = season_recipients(season)
    else:
        allowed = set(User.objects.filter(pk__in=recipients, is_active=True).values_list('pk', flat=True))
    targets = allowed if recipients is None else allowed & {int(user_id) for user_id in recipients}
    if actor is not None:
        targets.discard(actor.id)
    if not targets:
        return []
    key = dedupe_key or uuid.uuid4().hex
    already = set(Notification.objects.filter(user_id__in=targets, dedupe_key=key).values_list('user_id', flat=True))
    targets -= already
    if not targets:
        return []
    Notification.objects.bulk_create([
        Notification(user_id=user_id, season=season, mess_id=outsiders_of.id if outsiders_of else season.mess_id, actor=actor, type=type, entity_type=entity_type,
                     entity_id=entity_id, params=params or {}, dedupe_key=key, title=title, description=body)
        for user_id in targets
    ], ignore_conflicts=True, batch_size=500)
    created = list(Notification.objects.filter(user_id__in=targets, dedupe_key=key))
    if push and created:
        ids = [item.id for item in created]
        transaction.on_commit(lambda: send_notifications_push(ids))
    return created


def notify_notice_created(notice, season, actor=None):
    content = notice_notification_content(notice.title)
    return notify(type=NOTICE_CREATED, entity_type='notice', entity_id=notice.id, season=season,
                  title=content['title'], body=content['body'], actor=actor, dedupe_key=f'notice:{notice.id}')


def delete_old_notifications(now=None):
    """Removes notifications past their keeping time; returns how many."""
    now = now or timezone.now()
    old = Notification.objects.filter(Q(created_at__lt=now - KEEP_ANY) | Q(read_at__isnull=False, created_at__lt=now - KEEP_READ))
    deleted, _ = old.delete()
    return deleted


# ---------------------------------------------------------------------------
# Events. Call these inside the transaction that makes the change.
# `change` is 'added', 'updated' or 'deleted'.
# ---------------------------------------------------------------------------


def _date_label(value):
    return f'{value.day} {value.strftime("%b %Y")}'


def _money(amount):
    return f'{amount:,.2f}'


def _meal_text(change, date, counts):
    params = {'date': api_day(date)}
    if change == 'deleted':
        body = f'Your meals for {_date_label(date)} were deleted.'
    else:
        params.update({slot: f'{float(value):g}' for slot, value in counts.items()})
        body = f'{_date_label(date)}: ' + ', '.join(f'{slot} {params[slot]}' for slot in counts)
    return params, body


def notify_meals(season, changes, actor):
    """Tells each member that a manager changed their meals.

    `changes` are (change, member, meal_id, date, counts). However many there
    are, they are saved together and pushed in one batch.
    """
    allowed = season_recipients(season) - {actor.id}
    rows = []
    for change, member, meal_id, date, counts in changes:
        if member.user_id not in allowed:
            continue
        params, body = _meal_text(change, date, counts)
        rows.append(Notification(user_id=member.user_id, season=season, mess_id=season.mess_id, actor=actor, type=f'meal.{change}',
                                 entity_type='meal', entity_id=meal_id, params=params, dedupe_key=uuid.uuid4().hex,
                                 title=f'Meal {change}', description=body))
    if not rows:
        return []
    Notification.objects.bulk_create(rows, batch_size=500)
    created = list(Notification.objects.filter(dedupe_key__in=[row.dedupe_key for row in rows]))
    ids = [item.id for item in created]
    transaction.on_commit(lambda: send_notifications_push(ids))
    return created


def notify_deposit(change, *, season, member, deposit_id, amount, date, actor):
    """Tells one member about a deposit on their account. Their amounts reach nobody else."""
    params = {'date': api_day(date), 'amount': _money(amount)}
    return notify(type=f'deposit.{change}', entity_type='deposit', entity_id=deposit_id, season=season, recipients={member.user_id},
                  actor=actor, params=params, title=f'Deposit {change}', body=f'{params["amount"]} · {_date_label(date)}')


def notify_fund_added(fund, season, actor):
    params = {'date': api_day(fund.date), 'amount': _money(fund.amount)}
    return notify(type='fund.added', entity_type='fund', entity_id=fund.id, season=season, actor=actor, params=params,
                  title='Mess fund updated', body=f'{params["amount"]} · {_date_label(fund.date)}')


_COST_TEXT = {
    'added': 'New shopping costs for {date}.',
    'updated': 'Shopping costs for {date} were changed.',
    'deleted': 'Shopping costs for {date} were deleted.',
}


def notify_cost(change, cost, actor):
    """Every change to an entry notifies; the push is silent (see `push.SILENT_TYPES`)."""
    return notify(type=f'cost.{change}', entity_type='cost', entity_id=cost.id, season=cost.season, actor=actor,
                  params={'date': api_day(cost.date)}, title=f'Shopping cost {change}', body=_COST_TEXT[change].format(date=_date_label(cost.date)))


def notify_poll(change, poll, actor):
    """`change` is 'created', 'closed' or 'cancelled'."""
    return notify(type=f'poll.{change}', entity_type='poll', entity_id=poll.id, season=poll.season, actor=actor,
                  params={'title': poll.title}, title={'created': 'New poll', 'closed': 'Poll closed', 'cancelled': 'Poll cancelled'}[change], body=poll.title)


def notify_meal_request(change, campaign, actor):
    """`change` is 'opened' or 'closed'."""
    label = _date_label(campaign.date)
    body = f'Confirm your meals for {label}.' if change == 'opened' else f'Meal requests for {label} are closed.'
    return notify(type=f'meal_request.{change}', entity_type='meal_request', entity_id=campaign.id, season=campaign.mess_season,
                  actor=actor, params={'date': api_day(campaign.date)}, title=f'Meal request {change}', body=body)


_MEMBERSHIP_NEWS = {
    'join.approved': ('Request approved', 'You joined {mess} · {season}.'),
    'role.acting_assigned': ('Acting manager', 'You are now the acting manager of {mess}.'),
    'role.acting_removed': ('Role removed', 'You are no longer the acting manager of {mess}.'),
    'role.manager': ('Mess manager', 'You are now the manager of {mess}.'),
    'member.enabled': ('Membership enabled', 'Your membership in {mess} is active again.'),
}


def notify_membership(type, *, season, user_id, actor):
    """Tells one member of [season] about their own membership or role."""
    title, text = _MEMBERSHIP_NEWS[type]
    params = {'mess': season.mess.name, 'season': season.name}
    return notify(type=type, entity_type='membership', entity_id=season.id, season=season, recipients={user_id},
                  actor=actor, params=params, title=title, body=text.format(**params))


def notify_join_rejected(join_request, actor):
    mess = join_request.mess
    return notify(type='join.rejected', entity_type='join_request', entity_id=join_request.id, season=None, outsiders_of=mess,
                  recipients={join_request.user_id}, actor=actor, params={'mess': mess.name},
                  title='Request rejected', body=f'{mess.name} did not accept your join request.')


def notify_member_disabled(member, actor):
    mess = member.mess
    return notify(type='member.disabled', entity_type='disabled_membership', entity_id=member.id, season=None, outsiders_of=mess,
                  recipients={member.user_id}, actor=actor, params={'mess': mess.name},
                  title='Membership disabled', body=f'Your membership in {mess.name} was disabled.')


def notify_season(change, season, actor=None):
    """`change` is 'created' or 'ended'."""
    params = {'mess': season.mess.name, 'season': season.name}
    body = f'{season.name} started in {season.mess.name}.' if change == 'created' else f'{season.name} has ended.'
    return notify(type=f'season.{change}', entity_type=f'season_{change}', entity_id=season.id, season=season, actor=actor,
                  params=params, title='New season' if change == 'created' else 'Season ended', body=body)


# ---------------------------------------------------------------------------
# Where a notification leads
# ---------------------------------------------------------------------------

# entity_type -> (label for messages, resolver). A resolver returns the app
# route of the entity inside the target access context, or None when it is gone.
DESTINATIONS = {}


def destination(entity_type, label):
    def register(resolver):
        DESTINATIONS[entity_type] = (label, resolver)
        return resolver
    return register


@destination('notice', 'notice')
def _notice_route(item, access):
    if Notices.objects.filter(pk=item.entity_id, mess_id=access.mess_id).exists():
        return f'/notices/{item.entity_id}'
    return None


def _list_destination(entity_type, label, route):
    # These lead to a list, which stays worth opening when the entry itself is gone.
    destination(entity_type, label)(lambda item, access: route)


_list_destination('meal', 'meal', '/meals/mine')
_list_destination('deposit', 'deposit', '/deposits')
_list_destination('fund', 'fund entry', '/funds')
_list_destination('cost', 'cost', '/costs')
_list_destination('meal_request', 'meal request', '/meals/request')
_list_destination('membership', 'membership', '/mess')
_list_destination('season_created', 'season', '/')
_list_destination('season_ended', 'season', '/season-summary')


@destination('poll', 'poll')
def _poll_route(item, access):
    # Imported here: polls send notifications through this module.
    from PollManagement.models import Poll
    if Poll.objects.filter(pk=item.entity_id, season_id=access.season_id).exists():
        return f'/polls/{item.entity_id}'
    return None


# entity_type -> result for news that needs no access to a season.
OUTSIDER_RESULTS = {
    'join_request': {'status': 'ready', 'route': '/mess/join/requests'},
    'disabled_membership': {'status': 'unavailable', 'reason': "You can't open this mess until a manager enables you again."},
}


def notification_json(item):
    return {'id': item.id, 'type': item.type, 'entity_type': item.entity_type, 'entity_id': item.entity_id, 'params': item.params,
            'title': item.title, 'description': item.description,
            'season_id': item.season_id, 'season_name': item.season.name if item.season else None, 'mess_id': item.mess_id, 'mess_name': item.mess.name if item.mess else None,
            'created_at': item.created_at, 'read': item.read_at is not None}


def resolve_open(user, item):
    """The open result for [item]: where to go, and whether the season must change first.

    status: `ready` (go to `route`), `change_season` (switch to the target
    season, then go to `route`) or `unavailable` (see `reason`).
    """
    result = notification_json(item)
    if item.entity_type in OUTSIDER_RESULTS:
        return {**result, **OUTSIDER_RESULTS[item.entity_type]}
    target = _season_access(user, item.season_id)
    if not target:
        return {**result, 'status': 'unavailable', 'reason': 'You no longer have access to this season.'}
    result.update(mess_id=target.mess_id, mess_name=target.mess.name, membership_id=target.membership_id)
    entry = DESTINATIONS.get(item.entity_type)
    if not entry:
        return {**result, 'status': 'unavailable', 'reason': 'This notification is not supported by your app version.'}
    label, resolver = entry
    route = resolver(item, target)
    if not route:
        return {**result, 'status': 'unavailable', 'reason': f'This {label} is no longer available.'}
    current = get_current_access(user)
    switch = not current or current.season_id != target.season_id
    return {**result, 'status': 'change_season' if switch else 'ready', 'route': route}


# ---------------------------------------------------------------------------
# User endpoints  (/api/v1/user/notifications...)
# ---------------------------------------------------------------------------

class NotificationListView(APIView):
    permission_classes = [permissions.IsAuthenticated]

    def get(self, request):
        if request.query_params.get('unread_only') == 'true':
            return Response({'has_unread': Notification.objects.filter(user=request.user, read_at__isnull=True).exists()})
        items = Notification.objects.filter(user=request.user).select_related('season', 'mess')
        notice_id = request.query_params.get('notice_id')
        if notice_id:
            if not notice_id.isdigit():
                raise NotFound()
            items = items.filter(entity_type='notice', entity_id=notice_id)
        before = request.query_params.get('before')
        if before:
            if not before.isdigit():
                raise NotFound()
            items = items.filter(id__lt=before)
        page = list(items[:31])
        return Response({'data': [notification_json(item) for item in page[:30]],
                         'next': page[29].id if len(page) > 30 else None})


class NotificationOpenView(APIView):
    permission_classes = [permissions.IsAuthenticated]

    def post(self, request, pk):
        item = Notification.objects.filter(pk=pk, user=request.user).select_related('season', 'mess').first()
        if not item:
            raise NotFound()
        if item.read_at is None:
            item.read_at = timezone.now()
            item.save(update_fields=['read_at'])
        return Response(resolve_open(request.user, item))


class NotificationReadAllView(APIView):
    """POST /api/v1/user/notifications/read-all — marks everything read."""
    permission_classes = [permissions.IsAuthenticated]

    def post(self, request):
        updated = Notification.objects.filter(user=request.user, read_at__isnull=True).update(read_at=timezone.now())
        return Response({'updated': updated})


def _settings_json(user):
    return {'categories': [{'key': key, 'enabled': key not in user.muted_notifications} for key in PUSH_CATEGORIES]}


class NotificationSettingsView(APIView):
    """
    GET   /api/v1/user/notifications/settings
    PATCH /api/v1/user/notifications/settings  {category, enabled}

    Which kinds of notification are pushed to the user's devices.
    """
    permission_classes = [permissions.IsAuthenticated]

    def get(self, request):
        return Response(_settings_json(request.user))

    def patch(self, request):
        category, enabled = request.data.get('category'), request.data.get('enabled')
        if category not in PUSH_CATEGORIES:
            raise ValidationError({'category': f"Choose one of: {', '.join(PUSH_CATEGORIES)}."})
        if not isinstance(enabled, bool):
            raise ValidationError({'enabled': 'Send true or false.'})
        with transaction.atomic():
            # Locked, so switching two kinds at once loses neither.
            user = User.objects.select_for_update().get(pk=request.user.pk)
            muted = set(user.muted_notifications) - {category}
            if not enabled:
                muted.add(category)
            user.muted_notifications = sorted(muted)
            user.save(update_fields=['muted_notifications'])
        return Response(_settings_json(user))
