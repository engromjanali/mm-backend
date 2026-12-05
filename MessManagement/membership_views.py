"""
Membership flow APIs.

A user is connected to a mess through a ``MessMemberShip`` in one of its
seasons — at most one per season, in any number of messes. The membership the
user chose as current (``User.current_membership``) decides which mess and
season every screen shows; they can switch it at any time. There are three
ways into a mess:

* the mess (manager / acting manager) invites a user  -> user accepts the invite
* the user sends a join request to a mess              -> manager approves it
* the user creates a new mess                          -> becomes its manager

An invite or join request nobody answers within 7 days expires. A nightly job
saves ``expired``; until it runs, each endpoint checks only the row it touches
(``current_status``), never the whole table. The user can then be invited again
or send a new request.

Leadership lives on ``Mess`` so it spans every season. Each season owns its own
memberships; a new season copies every member of its source season who has not
left (see ``season_views``).

User endpoints live under ``/api/v1/user/`` and manager endpoints under
``/api/v1/admin/``.
"""
from django.db import transaction
from django.db.models import Q
from django.utils import timezone
from rest_framework import permissions, serializers, status
from rest_framework.exceptions import NotFound, PermissionDenied, ValidationError
from rest_framework.response import Response
from rest_framework.views import APIView

from AuthManagement.notifications import notify_join_rejected, notify_member_disabled, notify_membership
from AuthManagement.models import User
from CostManagement.models import Cost
from DepositManagement.models import Deposit
from MealManagement.models import MealRequestSelection, Meals
from MealManagement.utils import DATE_OUTPUT_FORMAT
from .models import (
    INVITE_AND_REQUEST_LIFETIME,
    Mess,
    MessMemberShip,
    MessMemberShipInvitation,
    MessMemberShipRequest,
    MessSeason,
)
from .utils import expire_now, get_active_membership, get_current_access, get_real_membership, set_current_context, set_current_membership, usable_memberships

MANAGER_ROLES = ('manager', 'acting_manager')


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def get_managed_membership(user):
    """The selected season context of a manager or acting manager."""
    context = get_current_access(user)
    if not context:
        raise PermissionDenied("You are not connected to an active mess.")
    if context.role not in MANAGER_ROLES:
        raise PermissionDenied("Only the manager or acting manager can do this.")
    return context


def is_member_of(user, season):
    """Whether [user] already has a usable membership in [season]."""
    return season is not None and usable_memberships(user).filter(season=season).exists()


def join_season(user, season):
    membership, _ = MessMemberShip.objects.update_or_create(
        user=user, mess_id=season.mess_id, season=season,
        defaults={'status': 'active', 'left_at': None},
    )
    return membership


def running_seasons(mess):
    """[mess]'s seasons new members can be added to: not ended, not disabled."""
    return mess.seasons.filter(end_date__isnull=True, is_disabled=False)


def season_closed_reason(season):
    """Why nobody can be added to [season], or ``None`` while it runs."""
    if season.is_disabled:
        return f"{season.name} is disabled."
    if season.end_date is not None:
        return f"{season.name} has ended."
    return None


def target_season(manager, season_id):
    """
    The running season of the manager's mess that a new member joins:
    [season_id], or the season the manager is working in when it's empty.
    """
    if season_id in (None, ''):
        season = manager.season
    else:
        try:
            season = manager.mess.seasons.filter(pk=int(season_id)).first()
        except (TypeError, ValueError):
            raise ValidationError({"season_id": "season_id must be a number."})
        if not season:
            raise ValidationError({"season_id": "Season not found in this mess."})
    reason = season_closed_reason(season)
    if reason:
        raise ValidationError({"season_id": f"{reason} Choose a running season."})
    return season


def membership_state(membership):
    """`active`, `disabled` (turned off by a manager) or `left`."""
    if membership.status == 'left' or membership.left_at is not None:
        return 'left'
    return 'active' if membership.status == 'active' else 'disabled'


def membership_summary(membership, current_id=None, user=None):
    state = membership_state(membership)
    mess = membership.mess
    user_id = user.id if user else membership.user_id
    return {
        "membership_id": membership.id,
        "mess_id": membership.mess_id,
        "mess_name": membership.mess.name,
        "mess_image": mess.image.url if mess.image else None,
        "season_id": membership.season_id,
        "season_name": membership.season.name,
        "season_start_date": membership.season.start_date,
        "season_end_date": membership.season.end_date,
        "role": mess.role_of(user_id),
        "status": state,
        "joined_at": membership.joined_at,
        "left_at": membership.left_at,
        "is_current": current_id is not None and membership.id == current_id,
        "can_switch": state != 'disabled' and not membership.season.is_disabled,
        "is_manager": mess.manager_id == user_id,
        "is_member": True,
        "is_acting_manager": mess.acting_manager_id == user_id,
    }


def access_summary(user, season, membership, current_season_id):
    if membership:
        data = membership_summary(membership, user=user)
        data['is_current'] = season.id == current_season_id
        data['can_switch'] = (data['status'] != 'disabled' or season.mess.manager_id == user.id or season.mess.acting_manager_id == user.id) and not season.is_disabled
        return data
    is_manager = season.mess.manager_id == user.id
    is_acting_manager = season.mess.acting_manager_id == user.id
    return {
        "membership_id": None,
        "mess_id": season.mess_id,
        "mess_name": season.mess.name,
        "mess_image": season.mess.image.url if season.mess.image else None,
        "season_id": season.id,
        "season_name": season.name,
        "season_start_date": season.start_date,
        "season_end_date": season.end_date,
        "role": 'manager' if is_manager else 'acting_manager' if is_acting_manager else 'member',
        "status": None,
        "joined_at": None,
        "left_at": None,
        "is_current": season.id == current_season_id,
        "can_switch": (is_manager or is_acting_manager) and not season.is_disabled,
        "is_manager": is_manager,
        "is_member": False,
        "is_acting_manager": is_acting_manager,
    }


def admin_member_json(membership):
    """
    A season member as the manager sees them; ``disabled`` = turned off by a
    manager, ``state`` = ``active`` / ``disabled`` / ``left``; ``temporary``
    = a stub account the manager added with just a name.
    """
    return {
        **user_summary(membership.user),
        "membership_id": membership.id,
        "role": membership.role,
        "status": membership.status,
        "state": membership_state(membership),
        "temporary": membership.user.is_temporary,
        "disabled": membership.status != 'active' and membership.left_at is None,
        "joined_at": membership.joined_at,
        "left_at": membership.left_at,
    }


def _primary_manager(user):
    """The caller's membership; only the primary manager (not the acting one) passes."""
    membership = get_managed_membership(user)
    if membership.role != 'manager':
        raise PermissionDenied("Only the primary manager can change the mess leadership.")
    return membership


def _season_member(manager, membership_id):
    """A membership of the manager's current season, or a readable 404."""
    member = MessMemberShip.objects.select_related('user', 'mess').filter(pk=membership_id, season=manager.season).first()
    if not member:
        raise NotFound("Member not found in the current season.")
    return member


def _active_season_member(manager, membership_id):
    """Like `_season_member`, but the member must be active (not disabled or left)."""
    member = _season_member(manager, membership_id)
    if member.status != 'active' or member.left_at is not None:
        raise ValidationError({"detail": f"{member.user.full_name} isn't an active member. Enable them first."})
    return member


def request_summary(join_request):
    """A join request as its sender sees it; the season is set once it's approved."""
    return {
        "id": join_request.id, "mess_id": join_request.mess_id, "mess_name": join_request.mess.name,
        "mess_image": join_request.mess.image.url if join_request.mess.image else None, "status": join_request.current_status,
        **season_ref(join_request.season),
        "created_at": join_request.requested_at, "responded_at": join_request.responded_at, "expires_at": join_request.expires_at,
    }


def _expiry_cutoff():
    """Pending invites / requests sent before this have expired."""
    return timezone.now() - INVITE_AND_REQUEST_LIFETIME


def local_date(value):
    """A datetime as the mess's local date, e.g. `08-07-2026`."""
    return timezone.localtime(value).strftime(DATE_OUTPUT_FORMAT)


def season_ref(season):
    return {"season_id": season.id if season else None, "season_name": season.name if season else None}


def user_summary(user):
    return {"id": str(user.id), "name": user.full_name, "photo": user.photo.url if user.photo else None, "email": user.email, "phone": user.phone}


def find_user(query):
    query = (query or '').strip()
    if not query:
        return None
    return User.objects.filter(Q(email__iexact=query) | Q(phone=query)).first()


def int_param(request, name, default):
    try:
        value = int(request.query_params.get(name, default))
    except (TypeError, ValueError):
        return default
    return value if value > 0 else default


def bool_param(request, name):
    return request.query_params.get(name, '').lower() in ('1', 'true', 'yes')


# ---------------------------------------------------------------------------
# User endpoints  (/api/v1/user/...)
# ---------------------------------------------------------------------------

class PublicMessListView(APIView):
    """
    GET /api/v1/user/messes?search=&page=1&per_page=10

    Public directory of messes. No authentication required.
    """
    permission_classes = [permissions.AllowAny]
    authentication_classes = []

    def get(self, request):
        queryset = Mess.objects.order_by('name', 'id')
        search = request.query_params.get('search', '').strip()
        if search:
            filters = Q(name__icontains=search)
            if search.isdigit():
                filters |= Q(id=int(search))
            queryset = queryset.filter(filters)

        per_page = min(int_param(request, 'per_page', 10), 50)
        page = int_param(request, 'page', 1)
        total = queryset.count()
        last_page = max(1, (total + per_page - 1) // per_page)
        start = (page - 1) * per_page
        messes = queryset[start:start + per_page]

        return Response({
            "data": [{"id": mess.id, "name": mess.name, "address": mess.address, "image": mess.image.url if mess.image else None} for mess in messes],
            "meta": {"total": total, "current_page": page, "last_page": last_page, "per_page": per_page},
        })


class MembershipStatusView(APIView):
    """
    GET /api/v1/user/membership/status

    The current membership (if any), every membership of the user across all
    messes and seasons (``memberships``, with ``is_current`` / ``can_switch``;
    ``history`` is the same list without the current one), every join request
    the user sent (``join_requests``; ``pending_requests`` = the pending ones)
    and every invitation addressed to the user — any status, newest first.
    """
    permission_classes = [permissions.IsAuthenticated]

    def get(self, request):
        user = request.user
        current = get_current_access(user)
        current_season_id = current.season_id if current else None
        real_memberships = list(
            MessMemberShip.objects.select_related('mess', 'season')
            .filter(user=user)
            .order_by('-season__start_date', '-season_id', '-joined_at')
        )
        by_season = {membership.season_id: membership for membership in real_memberships}
        leader_seasons = MessSeason.objects.select_related('mess').filter(Q(mess__manager=user) | Q(mess__acting_manager=user))
        seasons = {membership.season_id: membership.season for membership in real_memberships}
        seasons.update({season.id: season for season in leader_seasons})
        summaries = [access_summary(user, season, by_season.get(season.id), current_season_id) for season in seasons.values()]
        summaries.sort(key=lambda item: (item['season_start_date'], item['season_id']), reverse=True)
        current_summary = next((item for item in summaries if item['is_current']), None)
        join_requests = MessMemberShipRequest.objects.select_related('mess', 'season').filter(user=user).order_by('-requested_at')
        invites = MessMemberShipInvitation.objects.select_related('mess', 'season', 'invited_by').filter(user=user).order_by('-invited_at')
        return Response({
            "current": current_summary,
            "memberships": summaries,
            "history": [item for item in summaries if not item['is_current']],
            "pending_requests": [request_summary(r) for r in join_requests if r.current_status == 'pending'],
            "join_requests": [request_summary(r) for r in join_requests],
            "invites": [
                {
                    "id": i.id, "mess_id": i.mess_id, "mess_name": i.mess.name,
                    "mess_image": i.mess.image.url if i.mess.image else None, "invite_code": i.invite_code, "status": i.current_status,
                    **season_ref(i.season),
                    "invited_by": i.invited_by.full_name if i.invited_by else None,
                    "created_at": i.invited_at, "responded_at": i.responded_at, "expires_at": i.expires_at,
                }
                for i in invites
            ],
        })


class CreateMessSerializer(serializers.Serializer):
    name = serializers.CharField(max_length=100)
    season_name = serializers.CharField(max_length=100)
    address = serializers.CharField(max_length=255, required=False, allow_blank=True, default='')
    email = serializers.EmailField(required=False, allow_blank=True, default='')
    phone = serializers.CharField(max_length=20, required=False, allow_blank=True, default='')
    image = serializers.ImageField(required=False, allow_null=True)


class CreateMessView(APIView):
    """
    POST /api/v1/user/messes/create  {name, season_name, address?, email?, phone?, image?}

    Creates the mess, its first season and the creator's membership. The
    creator becomes the mess manager and the new membership becomes current;
    their other messes are unaffected.
    """
    permission_classes = [permissions.IsAuthenticated]

    def post(self, request):
        serializer = CreateMessSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data
        user = request.user

        with transaction.atomic():
            mess = Mess.objects.create(
                name=data['name'].strip(), address=data['address'].strip(),
                email=data['email'], phone=data['phone'].strip(),
                image=data.get('image'), manager=user,
            )
            season = MessSeason.objects.create(
                mess=mess, name=data['season_name'].strip(), start_date=timezone.now().date(),
            )
            membership = MessMemberShip.objects.create(user=user, mess=mess, season=season, status='active')
            set_current_membership(user, membership)

        return Response(
            {"message": "Mess created successfully.", "current": membership_summary(membership, membership.id)},
            status=status.HTTP_201_CREATED,
        )


class JoinRequestView(APIView):
    """
    POST   /api/v1/user/join-requests        {mess_id}   send a join request
    DELETE /api/v1/user/join-requests/<id>               cancel a pending request
    """
    permission_classes = [permissions.IsAuthenticated]

    def post(self, request):
        user = request.user
        try:
            mess = Mess.objects.get(id=int(request.data.get('mess_id')))
        except (Mess.DoesNotExist, TypeError, ValueError):
            raise ValidationError({"mess_id": "Mess not found."})
        if not mess.active_season:
            raise ValidationError({"detail": "This mess has no running season."})
        if is_member_of(user, mess.active_season):
            raise ValidationError({"detail": f"You're already a member of {mess.name}."})
        if MessMemberShipRequest.objects.filter(user=user, mess=mess, status='pending', requested_at__gt=_expiry_cutoff()).exists():
            raise ValidationError({"detail": "You already have a pending request to this mess."})

        join_request = MessMemberShipRequest.objects.create(user=user, mess=mess)
        return Response(
            {"message": "Join request sent.", "id": join_request.id, "mess_id": mess.id, "mess_name": mess.name},
            status=status.HTTP_201_CREATED,
        )

    def delete(self, request, pk):
        join_request = MessMemberShipRequest.objects.filter(id=pk, user=request.user).first()
        if join_request and join_request.current_status == 'expired':
            expire_now(join_request)
            raise ValidationError({"detail": f"This join request already expired on {local_date(join_request.expires_at)}."})
        updated = MessMemberShipRequest.objects.filter(id=pk, user=request.user, status='pending').update(
            status='cancelled', responded_at=timezone.now(), response_message='Cancelled by user.',
        )
        if not updated:
            raise NotFound("Pending request not found.")
        return Response({"message": "Join request cancelled."})


class InviteResponseView(APIView):
    """
    POST /api/v1/user/invites/accept   {invite_code}
    POST /api/v1/user/invites/decline  {invite_code}

    Accepting joins the season the manager chose when inviting.
    """
    permission_classes = [permissions.IsAuthenticated]
    accept = True

    def post(self, request):
        code = str(request.data.get('invite_code', '')).strip().upper()
        invite = MessMemberShipInvitation.objects.select_related('mess', 'season').filter(invite_code=code, user=request.user).first()
        if invite and invite.current_status == 'expired':
            expire_now(invite)
            raise ValidationError({"detail": f"This invitation expired on {local_date(invite.expires_at)}. Ask the manager to invite you again."})
        if not invite or invite.status != 'pending':
            raise ValidationError({"invite_code": "Invite is invalid, already answered, or not addressed to you."})

        if not self.accept:
            invite.status = 'declined'
            invite.responded_at = timezone.now()
            invite.save(update_fields=['status', 'responded_at', 'updated_at'])
            return Response({"message": "Invite declined."})

        season = invite.season
        if season is None:
            raise ValidationError({"detail": "The season of this invite was deleted. Ask the manager for a new invite."})
        reason = season_closed_reason(season)
        if reason:
            raise ValidationError({"detail": f"{reason} Ask the manager for a new invite."})
        if is_member_of(request.user, season):
            raise ValidationError({"detail": f"You're already a member of {invite.mess.name} ({season.name})."})
        with transaction.atomic():
            membership = join_season(request.user, season)
            invite.status = 'accepted'
            invite.responded_at = timezone.now()
            invite.save(update_fields=['status', 'responded_at', 'updated_at'])
            # A pending request to the same mess is now moot; other messes are unaffected.
            MessMemberShipRequest.objects.filter(user=request.user, mess=invite.mess, status='pending').update(
                status='cancelled', responded_at=timezone.now(), response_message='Cancelled: user joined via invite.',
            )
            set_current_membership(request.user, membership)
        return Response({"message": f"Joined {invite.mess.name} ({season.name}).", "current": membership_summary(membership, membership.id)})


class LeaveMessView(APIView):
    """
    POST /api/v1/user/membership/leave

    Marks the current membership as left so the member will not be carried
    into the next season. They keep access to this season's previous data.
    The manager must hand over leadership before leaving.
    """
    permission_classes = [permissions.IsAuthenticated]

    def post(self, request):
        membership = get_active_membership(request.user)
        if not membership:
            raise ValidationError({"detail": "You are not connected to an active mess."})
        if membership.role == 'manager':
            raise ValidationError({"detail": "Transfer the manager role before leaving the mess."})
        if membership.status == 'left':
            raise ValidationError({"detail": "You already left this season."})

        with transaction.atomic():
            membership.status = 'left'
            membership.left_at = timezone.now()
            membership.save(update_fields=['status', 'left_at', 'updated_at'])
            mess = membership.mess
            if mess.acting_manager_id == request.user.id:
                mess.acting_manager = None
                mess.save(update_fields=['acting_manager', 'updated_at'])
        return Response({"message": "You left the mess."})


class SwitchMembershipView(APIView):
    """
    POST /api/v1/user/membership/switch  {membership_id}

    Makes one of the user's memberships current (saved on their profile);
    every screen then shows that mess and season. Any membership that isn't
    disabled can be chosen, including left memberships and older seasons.
    """
    permission_classes = [permissions.IsAuthenticated]

    def post(self, request):
        membership_id = request.data.get('membership_id')
        if membership_id not in (None, ''):
            try:
                membership_id = int(membership_id)
            except (TypeError, ValueError):
                raise ValidationError({"membership_id": "membership_id must be a number."})
            membership = MessMemberShip.objects.select_related('mess', 'season').filter(pk=membership_id, user=request.user).first()
            if not membership:
                raise NotFound("Membership not found.")
            season = membership.season
        else:
            try:
                season_id = int(request.data.get('season_id'))
                mess_id = int(request.data.get('mess_id'))
            except (TypeError, ValueError):
                raise ValidationError({"season_id": "season_id and mess_id must be numbers."})
            season = MessSeason.objects.select_related('mess').filter(pk=season_id, mess_id=mess_id).first()
            if not season:
                raise NotFound("Season not found in this mess.")
            membership = get_real_membership(request.user, season)
            if not membership and season.mess.manager_id != request.user.id and season.mess.acting_manager_id != request.user.id:
                raise PermissionDenied("You don't have access to this season.")

        label = f"{season.mess.name} ({season.name})"
        state = membership_state(membership) if membership else None
        is_leader = season.mess.manager_id == request.user.id or season.mess.acting_manager_id == request.user.id
        if state == 'disabled' and not is_leader:
            raise ValidationError({"detail": f"Your membership in {label} was disabled by its manager."})
        if season.is_disabled:
            raise ValidationError({"detail": f"{label} is disabled by its manager, so it can't be your current season."})

        set_current_context(request.user, season, membership)
        return Response({"message": f"Switched to {label}.", "current": access_summary(request.user, season, membership, season.id)})


# ---------------------------------------------------------------------------
# Admin endpoints  (/api/v1/admin/...)  — manager / acting manager only
# ---------------------------------------------------------------------------

class MemberLookupView(APIView):
    """
    GET /api/v1/admin/member-lookup?query=<email or phone>

    ``joined_season_ids`` = the running seasons of this mess the user already
    belongs to; ``available`` = there's a running season they can be invited to.
    """
    permission_classes = [permissions.IsAuthenticated]

    def get(self, request):
        manager = get_managed_membership(request.user)
        user = find_user(request.query_params.get('query'))
        if not user:
            raise NotFound("No account matches that email or phone.")
        running = running_seasons(manager.mess)
        joined = list(usable_memberships(user).filter(season__in=running).values_list('season_id', flat=True))
        return Response({
            **user_summary(user),
            "available": running.exclude(pk__in=joined).exists(),
            "joined_season_ids": joined,
        })


class AdminInviteView(APIView):
    """
    GET    /api/v1/admin/invites                           every invite sent by this mess (any status)
    POST   /api/v1/admin/invites   {user_id, season_id?}    invite a user to a running season
                                                           (default: the season the manager works in)
    DELETE /api/v1/admin/invites   {invite_id}              revoke a pending invite
    """
    permission_classes = [permissions.IsAuthenticated]

    @staticmethod
    def _serialize(invite):
        return {
            "id": invite.id,
            "invite_code": invite.invite_code,
            "status": invite.current_status,
            "user_id": str(invite.user_id),
            "user_name": invite.user.full_name,
            "user_photo": invite.user.photo.url if invite.user.photo else None,
            "user_email": invite.user.email,
            **season_ref(invite.season),
            "created_at": invite.invited_at,
            "responded_at": invite.responded_at,
            "expires_at": invite.expires_at,
        }

    def get(self, request):
        membership = get_managed_membership(request.user)
        invites = MessMemberShipInvitation.objects.select_related('user', 'season').filter(mess=membership.mess).order_by('-invited_at')
        return Response([self._serialize(i) for i in invites])

    def post(self, request):
        membership = get_managed_membership(request.user)
        try:
            user = User.objects.get(id=int(request.data.get('user_id')))
        except (User.DoesNotExist, TypeError, ValueError):
            raise ValidationError({"user_id": "User not found."})
        season = target_season(membership, request.data.get('season_id'))
        if is_member_of(user, season):
            raise ValidationError({"detail": f"{user.full_name} is already a member of {season.name}."})

        # An expired invite doesn't count: a new one is sent.
        invite = MessMemberShipInvitation.objects.filter(mess=membership.mess, user=user, season=season, status='pending', invited_at__gt=_expiry_cutoff()).first()
        if not invite:
            invite = MessMemberShipInvitation.objects.create(mess=membership.mess, user=user, season=season, invited_by=request.user)
        return Response(self._serialize(invite), status=status.HTTP_201_CREATED)

    def delete(self, request):
        membership = get_managed_membership(request.user)
        invite = MessMemberShipInvitation.objects.filter(id=request.data.get('invite_id'), mess=membership.mess).first()
        if invite and invite.current_status == 'expired':
            expire_now(invite)
            raise ValidationError({"detail": f"This invitation already expired on {local_date(invite.expires_at)}."})
        updated = MessMemberShipInvitation.objects.filter(
            id=request.data.get('invite_id'), mess=membership.mess, status='pending',
        ).update(status='revoked', responded_at=timezone.now())
        if not updated:
            raise NotFound("Pending invite not found.")
        return Response({"message": "Invite revoked."})


class AdminJoinRequestListView(APIView):
    """GET /api/v1/admin/join-requests — every request to this mess (any status), newest first."""
    permission_classes = [permissions.IsAuthenticated]

    def get(self, request):
        membership = get_managed_membership(request.user)
        requests_qs = (
            MessMemberShipRequest.objects.select_related('user', 'season')
            .filter(mess=membership.mess)
            .order_by('-requested_at')
        )
        return Response([
            {
                "id": r.id,
                "status": r.current_status,
                "user_id": str(r.user_id),
                "user_name": r.user.full_name,
                "user_email": r.user.email,
                "phone": r.user.phone,
                # The season the user was added to; null until approved.
                **season_ref(r.season),
                "created_at": r.requested_at,
                "responded_at": r.responded_at,
                "expires_at": r.expires_at,
            }
            for r in requests_qs
        ])


class AdminJoinRequestDecisionView(APIView):
    """
    POST /api/v1/admin/join-requests/decision  {request_id, decision: accepted|rejected, season_id?}

    Accepting adds the user to the running season ``season_id`` (default: the
    season the manager works in) and records it on the request.
    """
    permission_classes = [permissions.IsAuthenticated]

    def post(self, request):
        membership = get_managed_membership(request.user)
        decision = request.data.get('decision')
        if decision not in ('accepted', 'rejected'):
            raise ValidationError({"decision": "Must be 'accepted' or 'rejected'."})
        join_request = MessMemberShipRequest.objects.select_related('user').filter(id=request.data.get('request_id'), mess=membership.mess).first()
        if join_request and join_request.current_status == 'expired':
            expire_now(join_request)
            raise ValidationError({"detail": f"{join_request.user.full_name}'s join request expired on {local_date(join_request.expires_at)}. They can send a new one."})
        if not join_request or join_request.status != 'pending':
            raise NotFound("Pending request not found.")
        name = join_request.user.full_name

        if decision == 'rejected':
            join_request.status = 'rejected'
            join_request.responded_at = timezone.now()
            with transaction.atomic():
                join_request.save(update_fields=['status', 'responded_at', 'updated_at'])
                notify_join_rejected(join_request, request.user)
            return Response({"message": f"{name}'s request was rejected."})

        season = target_season(membership, request.data.get('season_id'))
        if is_member_of(join_request.user, season):
            raise ValidationError({"detail": f"{name} is already a member of {season.name}."})
        with transaction.atomic():
            join_season(join_request.user, season)
            join_request.status = 'approved'
            join_request.season = season
            join_request.responded_at = timezone.now()
            join_request.save(update_fields=['status', 'season', 'responded_at', 'updated_at'])
            notify_membership('join.approved', season=season, user_id=join_request.user_id, actor=request.user)
        return Response({"message": f"{name} joined {season.name}."})


class AdminMemberListView(APIView):
    """
    GET /api/v1/admin/members?include_disabled=true&include_left=true

    Active members of the current season; with ``include_disabled`` also the
    members a manager disabled, with ``include_left`` also the members who left.
    """
    permission_classes = [permissions.IsAuthenticated]

    def get(self, request):
        membership = get_managed_membership(request.user)
        members = MessMemberShip.objects.select_related('user', 'mess').filter(season=membership.season)
        if not bool_param(request, 'include_left'):
            members = members.filter(left_at__isnull=True)
        if not bool_param(request, 'include_disabled'):
            members = members.filter(Q(status='active') | Q(left_at__isnull=False))
        return Response([admin_member_json(m) for m in members.order_by('user__full_name')])


class AdminMemberStatusView(APIView):
    """
    POST /api/v1/admin/members/<membership_id>/disable
    POST /api/v1/admin/members/<membership_id>/enable

    Manager / acting manager. A disabled member can't open the mess (their
    records stay) until enabled again. The primary manager can't be disabled,
    and disabling the acting manager also removes that role.
    """
    permission_classes = [permissions.IsAuthenticated]
    disable = True

    def post(self, request, pk):
        manager = get_managed_membership(request.user)
        member = _season_member(manager, pk)
        name = member.user.full_name
        if member.left_at is not None:
            raise ValidationError({"detail": f"{name} left the mess. Invite them again instead."})

        if self.disable:
            if member.user_id == request.user.id:
                raise ValidationError({"detail": "You can't disable yourself."})
            if member.role == 'manager':
                raise ValidationError({"detail": "The primary manager can't be disabled."})
            if member.status != 'active':
                raise ValidationError({"detail": f"{name} is already disabled."})
            with transaction.atomic():
                member.status = 'inactive'
                member.save(update_fields=['status', 'updated_at'])
                mess = Mess.objects.select_for_update().get(pk=member.mess_id)
                if mess.acting_manager_id == member.user_id:
                    mess.acting_manager = None
                    mess.save(update_fields=['acting_manager', 'updated_at'])
                notify_member_disabled(member, request.user)
            return Response({"message": f"{name} is disabled and can't open this mess until enabled again."})

        if member.status == 'active':
            raise ValidationError({"detail": f"{name} is already active."})
        member.status = 'active'
        with transaction.atomic():
            member.save(update_fields=['status', 'updated_at'])
            notify_membership('member.enabled', season=manager.season, user_id=member.user_id, actor=request.user)
        return Response({"message": f"{name} is active again."})


class AdminActingManagerView(APIView):
    """
    POST   /api/v1/admin/members/<membership_id>/acting-manager  make acting manager
    DELETE /api/v1/admin/members/<membership_id>/acting-manager  remove the role

    Primary manager only. A mess has one acting manager, so assigning a new
    one makes the previous one a regular member.
    """
    permission_classes = [permissions.IsAuthenticated]

    def post(self, request, pk):
        manager = _primary_manager(request.user)
        member = _active_season_member(manager, pk)
        name = member.user.full_name
        if member.user_id == request.user.id:
            raise ValidationError({"detail": "You're the primary manager already."})
        if member.user.is_temporary:
            raise ValidationError({"detail": f"{name} is a temporary member and can't hold a mess role. Transfer their records to a real member first."})
        with transaction.atomic():
            mess = Mess.objects.select_for_update().get(pk=manager.mess_id)
            if mess.acting_manager_id == member.user_id:
                raise ValidationError({"detail": f"{name} is already the acting manager."})
            previous = mess.acting_manager
            mess.acting_manager = member.user
            mess.save(update_fields=['acting_manager', 'updated_at'])
            notify_membership('role.acting_assigned', season=manager.season, user_id=member.user_id, actor=request.user)
            if previous is not None:
                notify_membership('role.acting_removed', season=manager.season, user_id=previous.id, actor=request.user)
        if previous is not None:
            get_current_access(previous)
        message = f"{name} is now the acting manager."
        if previous is not None:
            message += f" {previous.full_name} is a regular member again."
        return Response({"message": message})

    def delete(self, request, pk):
        manager = _primary_manager(request.user)
        member = _season_member(manager, pk)
        name = member.user.full_name
        with transaction.atomic():
            mess = Mess.objects.select_for_update().get(pk=manager.mess_id)
            if mess.acting_manager_id != member.user_id:
                raise ValidationError({"detail": f"{name} isn't the acting manager."})
            mess.acting_manager = None
            mess.save(update_fields=['acting_manager', 'updated_at'])
            notify_membership('role.acting_removed', season=manager.season, user_id=member.user_id, actor=request.user)
        get_current_access(member.user)
        return Response({"message": f"{name} is no longer the acting manager."})


class AdminTransferOwnershipView(APIView):
    """
    POST /api/v1/admin/members/<membership_id>/transfer-ownership

    Primary manager only: makes an active member the primary manager. The
    previous manager becomes a regular member (and the new manager stops
    being acting manager if they were).
    """
    permission_classes = [permissions.IsAuthenticated]

    def post(self, request, pk):
        manager = _primary_manager(request.user)
        member = _active_season_member(manager, pk)
        name = member.user.full_name
        if member.user_id == request.user.id:
            raise ValidationError({"detail": "You're already the primary manager."})
        if member.user.is_temporary:
            raise ValidationError({"detail": f"{name} is a temporary member and can't become the primary manager. Transfer their records to a real member first."})
        with transaction.atomic():
            mess = Mess.objects.select_for_update().get(pk=manager.mess_id)
            if mess.manager_id != request.user.id:
                raise PermissionDenied("You're no longer the primary manager of this mess.")
            mess.manager = member.user
            if mess.acting_manager_id == member.user_id:
                mess.acting_manager = None
            mess.save(update_fields=['manager', 'acting_manager', 'updated_at'])
            notify_membership('role.manager', season=manager.season, user_id=member.user_id, actor=request.user)
        get_current_access(request.user)
        return Response({"message": f"{name} is now the primary manager. You're a regular member now."})


class AdminTemporaryMemberView(APIView):
    """
    POST /api/v1/admin/members/temporary  {name, season_id?}

    Creates a temporary member with just a name: a stub account that can't
    sign in (no email / phone, unusable password) holding an active membership
    of a running season (default: the season the manager works in). Its meals,
    deposits and costs can be moved to a real member later — transfer-records.
    """
    permission_classes = [permissions.IsAuthenticated]

    def post(self, request):
        manager = get_managed_membership(request.user)
        name = str(request.data.get('name', '')).strip()
        if not name:
            raise ValidationError({"name": "Enter the temporary member's name."})
        if len(name) > 150:
            raise ValidationError({"name": "Name is too long (maximum 150 characters)."})
        season = target_season(manager, request.data.get('season_id'))

        with transaction.atomic():
            user = User(full_name=name, is_temporary=True)
            user.set_unusable_password()
            user.save()
            membership = join_season(user, season)

        return Response(
            {
                "message": f"{name} was added to {season.name} as a temporary member.",
                "member": admin_member_json(membership),
            },
            status=status.HTTP_201_CREATED,
        )


class AdminTransferTargetsView(APIView):
    """
    GET /api/v1/admin/members/transfer-targets

    The real (non-temporary) members of this mess, across all seasons, who
    records of a temporary member can be transferred to. Each target lists
    the seasons they belong to with their membership state.
    """
    permission_classes = [permissions.IsAuthenticated]

    def get(self, request):
        manager = get_managed_membership(request.user)
        targets: dict[int, dict] = {}
        memberships = (
            MessMemberShip.objects.select_related('user', 'season')
            .filter(mess=manager.mess, user__is_temporary=False)
            .order_by('season__start_date', 'id')
        )
        for membership in memberships:
            target = targets.setdefault(membership.user_id, {
                **user_summary(membership.user),
                "memberships": [],
            })
            target['memberships'].append({
                "membership_id": membership.id,
                "season_id": membership.season_id,
                "season_name": membership.season.name,
                "state": membership_state(membership),
            })
        return Response(list(targets.values()))


class AdminTransferRecordsView(APIView):
    """
    POST /api/v1/admin/members/<membership_id>/transfer-records  {target_user_id}

    A temporary member's records move to a real member of the same mess,
    across all seasons — then the temporary member is removed:

    * every meal, deposit and cost of the temporary member is reassigned to
      the real member's membership of the same season;
    * a season the real member never joined is joined for them, keeping the
      temporary member's join date;
    * a meal the real member already has on the same date is added to the
      temporary one (3 + 3 on 12-12-2025 becomes 6);
    * the temporary account is deleted with its memberships.

    It runs in one transaction: if anything fails, nothing moves.
    """
    permission_classes = [permissions.IsAuthenticated]

    def post(self, request, pk):
        manager = get_managed_membership(request.user)
        temp_member = MessMemberShip.objects.select_related('user').filter(pk=pk, mess=manager.mess).first()
        if not temp_member:
            raise NotFound("Member not found in this mess.")
        temp_user = temp_member.user
        temp_name = temp_user.full_name
        if not temp_user.is_temporary:
            raise ValidationError({"detail": f"{temp_name} isn't a temporary member."})

        try:
            target_user = User.objects.get(id=int(request.data.get('target_user_id')))
        except (User.DoesNotExist, TypeError, ValueError):
            raise ValidationError({"target_user_id": "Select the real member to transfer the records to."})
        target_name = target_user.full_name
        if target_user.id == temp_user.id:
            raise ValidationError({"target_user_id": "Pick a real member, not the temporary member itself."})
        if target_user.is_temporary:
            raise ValidationError({"target_user_id": f"{target_name} is also a temporary member."})
        if not MessMemberShip.objects.filter(user=target_user, mess=manager.mess).exists():
            raise ValidationError({"target_user_id": f"{target_name} must join this mess first."})

        temp_memberships = list(MessMemberShip.objects.select_related('season').filter(user=temp_user, mess=manager.mess))
        with transaction.atomic():
            meals_moved = deposits_moved = costs_moved = seasons_added = 0
            for temp_membership in temp_memberships:
                season = temp_membership.season
                # A season the real member never joined is joined for them,
                # keeping the temporary member's join date.
                target_membership = MessMemberShip.objects.filter(user=target_user, season=season).first()
                if not target_membership:
                    target_membership = join_season(target_user, season)
                    MessMemberShip.objects.filter(pk=target_membership.pk).update(joined_at=temp_membership.joined_at)
                    target_membership.joined_at = temp_membership.joined_at
                    seasons_added += 1

                # Meals: a same-day row of the real member absorbs the counts,
                # the other rows just switch member.
                for meal in Meals.objects.filter(mess_member=temp_membership).order_by('date'):
                    existing = Meals.objects.filter(mess_season=season, mess_member=target_membership, date=meal.date).first()
                    if existing:
                        existing.breakfast = (existing.breakfast or 0) + (meal.breakfast or 0)
                        existing.lunch = (existing.lunch or 0) + (meal.lunch or 0)
                        existing.dinner = (existing.dinner or 0) + (meal.dinner or 0)
                        existing.save(update_fields=['breakfast', 'lunch', 'dinner'])
                        meal.delete()
                    else:
                        Meals.objects.filter(pk=meal.pk).update(mess_member=target_membership)
                    meals_moved += 1

                # Meal-request drafts of the real member win a shared request.
                for selection in MealRequestSelection.objects.filter(mess_member=temp_membership):
                    if MealRequestSelection.objects.filter(request=selection.request, mess_member=target_membership).exists():
                        selection.delete()
                    else:
                        MealRequestSelection.objects.filter(pk=selection.pk).update(mess_member=target_membership)

                deposits_moved += Deposit.objects.filter(performed_by=temp_membership).update(performed_by=target_membership)
                costs_moved += Cost.objects.filter(performed_by=temp_membership).update(performed_by=target_membership)

            # The stub account goes: its memberships cascade with it.
            MessMemberShip.objects.filter(user=temp_user, mess=manager.mess).delete()
            temp_user.delete()

        summary = f"{meals_moved} meal{'s' if meals_moved != 1 else ''}, {deposits_moved} deposit{'s' if deposits_moved != 1 else ''} and {costs_moved} cost{'s' if costs_moved != 1 else ''}"
        if seasons_added:
            summary += f"; {target_name} was added to {seasons_added} season{'s' if seasons_added != 1 else ''} they had never joined"
        return Response({
            "message": f"All records of {temp_name} were transferred to {target_name}: {summary}. The temporary member was removed.",
            "meals": meals_moved, "deposits": deposits_moved, "costs": costs_moved, "seasons_added": seasons_added,
        })
