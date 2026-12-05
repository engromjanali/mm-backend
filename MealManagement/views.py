from datetime import timedelta
from decimal import Decimal

from django.db import IntegrityError, transaction
from django.db.models import Prefetch, Q, Sum
from django.utils import timezone
from rest_framework import permissions, status
from rest_framework.exceptions import NotFound, PermissionDenied, ValidationError
from rest_framework.response import Response
from rest_framework.views import APIView

from AuthManagement.notifications import notify_meal_request, notify_meals
from MessManagement.membership_views import MANAGER_ROLES, get_managed_membership
from MessManagement.models import MessMemberShip
from MessManagement.utils import get_current_access
from .models import MealRequestCampaign, MealRequestSelection, Meals
from .serializers import (
    AdminMealBulkSerializer,
    AdminMealItemSerializer,
    AdminMealKeySerializer,
    AdminMealUpdateSerializer,
    AdminMealRequestsApplySerializer,
    MealRequestCampaignWriteSerializer,
    MealRequestSelectionWriteSerializer,
)
from .utils import (
    DATE_OUTPUT_FORMAT,
    MEAL_SLOTS,
    MealConflict,
    apply_date_filters,
    season_meal_rate,
    validate_has_meal,
    validate_meal_date,
)


# ---------------------------------------------------------------------------
# User endpoints  (/api/v1/user/...)
# ---------------------------------------------------------------------------

class MyMealListView(APIView):
    """
    GET /api/v1/user/meals

    The caller's own meals in their active season (a manager is a member too),
    with the season's meal rate and the caller's totals.
    """
    permission_classes = [permissions.IsAuthenticated]

    def get(self, request):
        context = get_current_access(request.user)
        if not context:
            raise ValidationError({"detail": "You are not connected to an active mess."})
        season = context.season
        meals = Meals.objects.filter(mess_season=season, mess_member_id=context.membership_id) if context.membership_id else Meals.objects.none()
        meal_rate, _, _ = season_meal_rate(season)
        my_total = meals.aggregate(total=Sum('total_meals'))['total'] or Decimal('0')

        return Response({
            "season": {"id": season.id, "name": season.name},
            "is_member": context.is_member,
            "user_name": request.user.full_name,
            "meal_rate": float(meal_rate),
            "summary": {
                "total_meals": float(my_total),
                "meal_cost": float((my_total * meal_rate).quantize(Decimal('0.01'))),
                "days": meals.count(),
            },
            "days": [
                {
                    "date": meal.date.isoformat(),
                    "breakfast": float(meal.breakfast),
                    "lunch": float(meal.lunch),
                    "dinner": float(meal.dinner),
                    "total": float(meal.total_meals),
                }
                for meal in meals
            ],
        })


def _is_open_request(campaign):
    return not campaign.is_closed


def _selection_json(selection):
    return {
        'breakfast': float(selection.breakfast),
        'lunch': float(selection.lunch),
        'dinner': float(selection.dinner),
        'total': float(selection.total_meals),
    }


def _meal_request_json(campaign, membership, eligible, can_manage):
    selections = list(campaign.selections.all())
    my_selection = None
    if membership is not None:
        my_selection = next((item for item in selections if item.mess_member_id == membership.id), None)
    is_open = _is_open_request(campaign)
    can_respond = is_open and membership is not None and _is_active(membership)
    payload = {
        'id': campaign.id,
        'date': campaign.date.isoformat(),
        'description': campaign.description,
        'end_at': campaign.end_at.isoformat(),
        'closed_at': campaign.closed_at.isoformat() if campaign.closed_at else None,
        'status': campaign.status,
        'is_open': is_open,
        'can_respond': can_respond,
        'can_manage': can_manage,
        'response_count': len(selections),
        'eligible_member_count': eligible,
        'totals': {
            'breakfast': float(sum((item.breakfast for item in selections), Decimal('0'))),
            'lunch': float(sum((item.lunch for item in selections), Decimal('0'))),
            'dinner': float(sum((item.dinner for item in selections), Decimal('0'))),
        },
        'my_selection': _selection_json(my_selection) if my_selection else None,
    }
    if can_manage:
        payload['selections'] = [
            {
                'member_id': item.mess_member_id,
                'member_name': item.mess_member.user.full_name,
                'member_photo': item.mess_member.user.photo.url if item.mess_member.user.photo else None,
                'breakfast': float(item.breakfast),
                'lunch': float(item.lunch),
                'dinner': float(item.dinner),
            }
            for item in selections
        ]
    return payload


def _meal_request_list_payload(context, can_manage):
    membership = context.membership if context.membership is not None and _is_active(context.membership) else None
    eligible = MessMemberShip.objects.filter(season=context.season, status='active', left_at__isnull=True).count()
    campaigns = list(
        MealRequestCampaign.objects
        .filter(mess_season=context.season)
        .prefetch_related(Prefetch('selections', queryset=MealRequestSelection.objects.select_related('mess_member__user')))
    )
    open_campaigns = [item for item in campaigns if not item.is_closed]
    closed_campaigns = [item for item in campaigns if item.is_closed]
    open_campaigns.sort(key=lambda item: (item.date, item.end_at, item.id))
    closed_campaigns.sort(key=lambda item: (item.date, item.end_at, item.id), reverse=True)
    return {
        'can_manage': can_manage,
        'data': [_meal_request_json(item, membership, eligible, can_manage) for item in open_campaigns + closed_campaigns],
    }


class MealRequestListView(APIView):
    """GET /api/v1/user/meal-requests — requests for the caller's season."""
    permission_classes = [permissions.IsAuthenticated]

    def get(self, request):
        context = get_current_access(request.user)
        if not context:
            raise PermissionDenied("You are not connected to an active mess.")
        return Response(_meal_request_list_payload(context, context.role in MANAGER_ROLES))


class MealRequestSelectionView(APIView):
    """PUT /api/v1/user/meal-requests/<id> — save or withdraw your meal choice."""
    permission_classes = [permissions.IsAuthenticated]

    def put(self, request, pk):
        context = get_current_access(request.user)
        if not context:
            raise PermissionDenied("You are not connected to an active mess.")
        membership = context.membership
        if not membership or not _is_active(membership):
            raise PermissionDenied("Only active members can respond to a meal request.")

        campaign = MealRequestCampaign.objects.filter(pk=pk, mess_season=context.season).first()
        if campaign is None:
            raise NotFound("Meal request not found in your current season.")
        if campaign.is_closed:
            raise MealConflict("This meal request is closed.")

        serializer = MealRequestSelectionWriteSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        counts = {slot: serializer.validated_data.get(slot, Decimal('0')) for slot in MEAL_SLOTS}

        with transaction.atomic():
            selection = MealRequestSelection.objects.select_for_update().filter(request=campaign, mess_member=membership).first()
            if not any(counts.values()):
                if selection is not None:
                    selection.delete()
                return Response({'id': campaign.id, 'selection': None})
            selection, _ = MealRequestSelection.objects.update_or_create(
                request=campaign,
                mess_member=membership,
                defaults=counts,
            )
        return Response({'id': campaign.id, 'selection': _selection_json(selection)})


# ---------------------------------------------------------------------------
# Admin endpoints  (/api/v1/admin/...)  — manager / acting manager only
# ---------------------------------------------------------------------------

def _day(date_value):
    return date_value.strftime(DATE_OUTPUT_FORMAT)


def _is_active(member):
    return member.status == 'active' and member.left_at is None


def _season_member(season, member_id):
    return MessMemberShip.objects.select_related('user', 'mess').filter(id=member_id, season=season).first()


def _admin_member(season, member_id, field='member_id', require_active=False):
    """The season member ``member_id`` points at; active only when adding meals."""
    member = _season_member(season, member_id)
    if not member:
        raise ValidationError({field: "No member with this ID in the current season."})
    if require_active and not _is_active(member):
        raise ValidationError({field: f"{member.user.full_name} is no longer an active member of this season."})
    return member


def _admin_meal(season, member, date_value):
    meal = Meals.objects.filter(mess_season=season, mess_member=member, date=date_value).first()
    if not meal:
        raise NotFound(f"{member.user.full_name} has no meal on {_day(date_value)}.")
    return meal


def _first_error(errors):
    """First readable message of a serializer's errors, naming bare required fields."""
    field, messages = next(iter(errors.items()))
    message = str(messages[0] if isinstance(messages, list) else messages)
    return f"{field} is required." if message == "This field is required." else message


def _admin_meal_json(meal):
    return {
        "id": meal.id,
        "member_id": meal.mess_member_id,
        "member_name": meal.mess_member.user.full_name,
        "date": meal.date.isoformat(),
        "breakfast": float(meal.breakfast),
        "lunch": float(meal.lunch),
        "dinner": float(meal.dinner),
        "total": float(meal.total_meals),
    }


def _filter_admin_meals(meals, request):
    """
    Narrows the manage-meals records by the optional ``member_id`` and the
    ``date`` / ``start_date`` / ``end_date`` query params (same rules as the
    member endpoints), so the screen never filters a full season locally.
    """
    member_id = request.query_params.get('member_id')
    if member_id:
        if not str(member_id).strip().isdigit():
            raise ValidationError({"member_id": "member_id must be a number."})
        meals = meals.filter(mess_member_id=int(member_id))
    meals, _ = apply_date_filters(meals, request)
    return meals


def _admin_meal_payload(season, request, mutation=None, message=None):
    """
    Everything the manage-meals view needs: the season's members (the manager
    included, plus anyone who left but still has meals), the meal rate
    (season cost ÷ season meals) and the meal records of the season matching
    the request's filters (see ``_filter_admin_meals``; all of them without).
    """
    meals = _filter_admin_meals(Meals.objects.select_related('mess_member__user').filter(mess_season=season), request)
    members = (
        MessMemberShip.objects.select_related('user', 'mess')
        .filter(season=season)
        .filter(Q(status='active', left_at__isnull=True) | Q(meals__mess_season=season))
        .distinct()
        .order_by('user__full_name')
    )
    meal_rate, total_meals, total_cost = season_meal_rate(season)

    payload = {
        "season": {"id": season.id, "name": season.name},
        "members": [
            {"id": m.id, "name": m.user.full_name, "photo": m.user.photo.url if m.user.photo else None, "role": m.role, "active": _is_active(m)}
            for m in members
        ],
        "meal_rate": float(meal_rate),
        "summary": {"total_meals": float(total_meals), "total_cost": float(total_cost), "entries": meals.count()},
        "entries": [_admin_meal_json(meal) for meal in meals],
    }
    if mutation:
        payload["mutation"] = mutation
    if message:
        payload["message"] = message
    return payload


def _admin_meal_request(manager, pk):
    """A meal request by pk, scoped to the manager's season (404 otherwise)."""
    campaign = (
        MealRequestCampaign.objects
        .filter(pk=pk, mess_season=manager.season)
        .prefetch_related(Prefetch('selections', queryset=MealRequestSelection.objects.select_related('mess_member__user')))
        .first()
    )
    if campaign is None:
        raise NotFound("Meal request not found in your current season.")
    return campaign


def _meal_change(change, meal):
    """What `notify_meals` needs, read now: a deleted meal loses its id."""
    return (change, meal.mess_member, meal.id, Meals._meta.get_field('date').to_python(meal.date),
            {slot: getattr(meal, slot) for slot in MEAL_SLOTS})


class AdminMealRequestsView(APIView):
    """
    GET    /api/v1/admin/meal-requests — every request with its responses.
    POST   /api/v1/admin/meal-requests — open a new request for the season.
    PUT    /api/v1/admin/meal-requests/<id> — edit a request.
    DELETE /api/v1/admin/meal-requests/<id> — remove a request and its selections.
    """
    permission_classes = [permissions.IsAuthenticated]

    def get(self, request):
        manager = get_managed_membership(request.user)
        return Response(_meal_request_list_payload(manager, True))

    def post(self, request):
        manager = get_managed_membership(request.user)
        serializer = MealRequestCampaignWriteSerializer(data=request.data, context={'season': manager.season})
        serializer.is_valid(raise_exception=True)
        with transaction.atomic():
            campaign = MealRequestCampaign.objects.create(
                mess_season=manager.season,
                created_by=request.user,
                **serializer.validated_data,
            )
            notify_meal_request('opened', campaign, request.user)
        eligible = MessMemberShip.objects.filter(season=manager.season, status='active', left_at__isnull=True).count()
        return Response(_meal_request_json(campaign, None, eligible, True), status=status.HTTP_201_CREATED)

    def put(self, request, pk):
        manager = get_managed_membership(request.user)
        campaign = _admin_meal_request(manager, pk)
        serializer = MealRequestCampaignWriteSerializer(data=request.data, context={'season': manager.season})
        serializer.is_valid(raise_exception=True)
        for field, value in serializer.validated_data.items():
            setattr(campaign, field, value)
        campaign.save()
        eligible = MessMemberShip.objects.filter(season=manager.season, status='active', left_at__isnull=True).count()
        return Response(_meal_request_json(campaign, None, eligible, True))

    def delete(self, request, pk):
        manager = get_managed_membership(request.user)
        campaign = _admin_meal_request(manager, pk)
        campaign.delete()
        return Response(status=status.HTTP_204_NO_CONTENT)


class AdminMealRequestCloseView(APIView):
    """POST /api/v1/admin/meal-requests/<id>/close — close a request early."""
    permission_classes = [permissions.IsAuthenticated]

    def post(self, request, pk):
        manager = get_managed_membership(request.user)
        campaign = _admin_meal_request(manager, pk)
        newly_closed = campaign.closed_at is None
        campaign.closed_at = timezone.now()
        with transaction.atomic():
            campaign.save(update_fields=['closed_at'])
            if newly_closed:
                notify_meal_request('closed', campaign, request.user)
        eligible = MessMemberShip.objects.filter(season=manager.season, status='active', left_at__isnull=True).count()
        return Response(_meal_request_json(campaign, None, eligible, True))


class AdminMealRequestReopenView(APIView):
    """POST /api/v1/admin/meal-requests/<id>/reopen — reopen a closed request."""
    permission_classes = [permissions.IsAuthenticated]

    def post(self, request, pk):
        manager = get_managed_membership(request.user)
        campaign = _admin_meal_request(manager, pk)
        campaign.closed_at = None
        if campaign.end_at <= timezone.now():
            campaign.end_at = timezone.now() + timedelta(days=1)
        campaign.save()
        eligible = MessMemberShip.objects.filter(season=manager.season, status='active', left_at__isnull=True).count()
        return Response(_meal_request_json(campaign, None, eligible, True))


class AdminMealRequestsApplyView(APIView):
    """
    POST /api/v1/admin/meal-requests/apply
         {date, request_ids: [..], meals: [{member_id, breakfast, lunch, dinner}, ...]}

    Closes the listed requests and writes their resolved member counts as that
    day's meal entries (creating or updating each member's record). Returns the
    full admin meal payload so the review screen can refresh from the response.
    """
    permission_classes = [permissions.IsAuthenticated]

    def post(self, request):
        manager = get_managed_membership(request.user)
        season = manager.season
        serializer = AdminMealRequestsApplySerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data
        date_value = validate_meal_date(data['date'], season)

        request_ids = list(data['request_ids'])
        found = MealRequestCampaign.objects.filter(pk__in=request_ids, mess_season=season).count()
        if found != len(set(request_ids)):
            raise ValidationError({"request_ids": "One or more meal requests were not found in your current season."})

        rows = []
        seen = set()
        for index, raw in enumerate(data['meals'], start=1):
            if not isinstance(raw, dict):
                raise ValidationError({"meals": f"Row {index} must be an object with member_id, breakfast, lunch and dinner."})
            item = AdminMealItemSerializer(data=raw)
            if not item.is_valid():
                raise ValidationError({"meals": f"Row {index}: {_first_error(item.errors)}"})
            row = item.validated_data

            member = _season_member(season, row['member_id'])
            if not member:
                raise ValidationError({"meals": f"Row {index}: no member with ID {row['member_id']} in the current season."})
            name = member.user.full_name
            if not _is_active(member):
                raise ValidationError({"meals": f"{name} is no longer an active member of this season."})
            if member.id in seen:
                raise ValidationError({"meals": f"{name} is listed more than once."})
            seen.add(member.id)

            counts = {slot: row.get(slot, Decimal('0')) for slot in MEAL_SLOTS}
            validate_has_meal(counts, f"Add at least one meal for {name}.")
            rows.append((member, counts))

        with transaction.atomic():
            MealRequestCampaign.objects.filter(pk__in=request_ids, mess_season=season).update(closed_at=timezone.now())
            changes = []
            for member, counts in rows:
                before = Meals.objects.filter(mess_season=season, mess_member=member, date=date_value).values(*MEAL_SLOTS).first()
                meal, created = Meals.objects.update_or_create(
                    mess_season=season,
                    mess_member=member,
                    date=date_value,
                    defaults=counts,
                )
                if created or any(before[slot] != counts[slot] for slot in MEAL_SLOTS):
                    changes.append(_meal_change('added' if created else 'updated', meal))
            notify_meals(season, changes, request.user)

        count = len(rows)
        return Response(_admin_meal_payload(
            season,
            request,
            mutation={"action": "apply", "created_count": 0, "updated_count": count},
            message=f"Meal requests applied for {count} member{'s' if count != 1 else ''} on {_day(date_value)}.",
        ))


class AdminMealView(APIView):
    """
    GET    /api/v1/admin/meals?member_id=&date=&start_date=&end_date=
           Members, meal rate and the meal records of the active season;
           the optional filters narrow the records (all of them without).
    PATCH  /api/v1/admin/meals  {member_id, date, breakfast?, lunch?, dinner?}
           Change a member's meal on a date (the date itself can't change).
    DELETE /api/v1/admin/meals  {member_id, date}  (body or query params)

    Writes return the same payload as GET (filtered by the same query params)
    plus ``mutation`` and ``message``.
    New meals are added a day at a time with ``POST /api/v1/admin/meals/bulk``.
    """
    permission_classes = [permissions.IsAuthenticated]

    def get(self, request):
        manager = get_managed_membership(request.user)
        return Response(_admin_meal_payload(manager.season, request))

    def patch(self, request):
        manager = get_managed_membership(request.user)
        serializer = AdminMealUpdateSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data
        if not any(slot in data for slot in MEAL_SLOTS):
            raise ValidationError({"detail": "Send breakfast, lunch or dinner to update."})

        member = _admin_member(manager.season, data['member_id'])
        meal = _admin_meal(manager.season, member, data['date'])
        counts = {slot: data.get(slot, getattr(meal, slot)) for slot in MEAL_SLOTS}
        validate_has_meal(counts, "A meal can't be all zero. Delete it instead.")

        changed = any(getattr(meal, slot) != value for slot, value in counts.items())
        for slot, value in counts.items():
            setattr(meal, slot, value)
        with transaction.atomic():
            meal.save()
            if changed:
                notify_meals(manager.season, [_meal_change('updated', meal)], request.user)
        return Response(_admin_meal_payload(
            manager.season,
            request,
            mutation={"action": "update", "created_count": 0, "updated_count": 1},
            message=f"Meal updated for {member.user.full_name} on {_day(meal.date)}.",
        ))

    def delete(self, request):
        manager = get_managed_membership(request.user)
        serializer = AdminMealKeySerializer(data=request.data or request.query_params)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data

        member = _admin_member(manager.season, data['member_id'])
        meal = _admin_meal(manager.season, member, data['date'])
        with transaction.atomic():
            notify_meals(manager.season, [_meal_change('deleted', meal)], request.user)
            meal.delete()
        return Response(_admin_meal_payload(
            manager.season,
            request,
            mutation={"action": "delete", "created_count": 0, "updated_count": 0},
            message=f"Meal deleted for {member.user.full_name} on {_day(data['date'])}.",
        ))


class AdminMealBulkView(APIView):
    """
    POST /api/v1/admin/meals/bulk
         {date, meals: [{member_id, breakfast, lunch, dinner}, ...]}

    Adds a day's meals for the listed members in one transaction — all rows
    or none. Add-only: a day that already has meals is rejected with 409 and
    edited per record instead.
    """
    permission_classes = [permissions.IsAuthenticated]

    def post(self, request):
        manager = get_managed_membership(request.user)
        season = manager.season
        serializer = AdminMealBulkSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        date_value = validate_meal_date(serializer.validated_data['date'], season)

        rows = []
        seen = set()
        for index, raw in enumerate(serializer.validated_data['meals'], start=1):
            if not isinstance(raw, dict):
                raise ValidationError({"meals": f"Row {index} must be an object with member_id, breakfast, lunch and dinner."})
            item = AdminMealItemSerializer(data=raw)
            if not item.is_valid():
                raise ValidationError({"meals": f"Row {index}: {_first_error(item.errors)}"})
            data = item.validated_data

            member = _season_member(season, data['member_id'])
            if not member:
                raise ValidationError({"meals": f"Row {index}: no member with ID {data['member_id']} in the current season."})
            name = member.user.full_name
            if not _is_active(member):
                raise ValidationError({"meals": f"{name} is no longer an active member of this season."})
            if member.id in seen:
                raise ValidationError({"meals": f"{name} is listed more than once."})
            seen.add(member.id)

            counts = {slot: data.get(slot, Decimal('0')) for slot in MEAL_SLOTS}
            validate_has_meal(counts, f"Add at least one meal for {name}.")
            rows.append((member, counts))

        already_added = MealConflict(f"Meals for {_day(date_value)} are already added. Edit them from Manage meals.")
        if Meals.objects.filter(mess_season=season, date=date_value).exists():
            raise already_added
        try:
            with transaction.atomic():
                changes = []
                for member, counts in rows:
                    # save() (not bulk_create) so total_meals is derived per row.
                    meal = Meals(mess_season=season, mess_member=member, date=date_value, **counts)
                    meal.save()
                    changes.append(_meal_change('added', meal))
                notify_meals(season, changes, request.user)
        except IntegrityError:
            # Another request added this day between the check and the insert.
            raise already_added

        count = len(rows)
        return Response(
            _admin_meal_payload(
                season,
                request,
                mutation={"action": "add", "created_count": count, "updated_count": 0},
                message=f"Meal added for {count} member{'s' if count != 1 else ''} on {_day(date_value)}.",
            ),
            status=status.HTTP_201_CREATED,
        )
