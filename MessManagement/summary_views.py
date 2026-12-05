"""
Season summary APIs: totals only. Records (meals, costs, deposits) are loaded
on demand from their own list endpoints, filtered by ``member_id``.

A member sees their own summary; the manager / acting manager sees the season
overall, any member's summary, and (being a member too) their own. The season
is the caller's current one (``/api/v1/user/membership/switch`` changes it).
User endpoints live under ``/api/v1/user/``, manager endpoints under
``/api/v1/admin/``.
"""
from decimal import Decimal

from django.db.models import Count, Sum
from rest_framework import permissions
from rest_framework.exceptions import NotFound, ValidationError
from rest_framework.response import Response
from rest_framework.views import APIView

from mm_backend.api_format import api_day
from CostManagement.models import Cost
from DepositManagement.models import Deposit
from FundManagement.models import Fund
from MealManagement.models import Meals
from MealManagement.utils import season_meal_rate
from MessManagement.membership_views import get_managed_membership
from MessManagement.models import MessMemberShip
from MessManagement.utils import get_current_access, signed_amount_summary

ZERO = Decimal('0')
CENT = Decimal('0.01')


def _mess_json(mess):
    return {"id": mess.id, "name": mess.name, "address": mess.address, "email": mess.email, "phone": mess.phone, "image": mess.image.url if mess.image else None}


def _season_json(season):
    return {"id": season.id, "name": season.name, "start_date": api_day(season.start_date), "end_date": api_day(season.end_date), "status": season.status}


def _member_json(membership):
    user = membership.user
    return {
        "member_id": membership.id,
        "name": user.full_name,
        "photo": user.photo.url if user.photo else None,
        "role": membership.role,
        "joined_at": membership.joined_at,
        "active": membership.status == 'active' and membership.left_at is None,
    }


def _zero_totals(meal_rate):
    return {
        "meals": {"total": 0.0, "days": 0, "rate": float(meal_rate), "cost": 0.0},
        "deposits": {"credit": 0.0, "debit": 0.0, "net": 0.0, "entries": 0},
        "shopping": {"total": 0.0, "entries": 0},
        "remaining": 0.0,
    }


def _member_totals(season, membership, meal_rate):
    """One member's meals, deposits, shopping and what they have left (deposits − meal cost)."""
    if membership is None:
        return _zero_totals(meal_rate)
    meals = Meals.objects.filter(mess_season=season, mess_member=membership).aggregate(total=Sum('total_meals'), days=Count('id'))
    shopping = Cost.objects.filter(season=season, performed_by=membership).aggregate(total=Sum('amount'), entries=Count('id'))
    deposits = signed_amount_summary(Deposit.objects.filter(season=season, performed_by=membership))
    meal_total = meals['total'] or ZERO
    meal_cost = (meal_total * meal_rate).quantize(CENT)
    return {
        "meals": {"total": float(meal_total), "days": meals['days'], "rate": float(meal_rate), "cost": float(meal_cost)},
        "deposits": deposits,
        "shopping": {"total": float(shopping['total'] or ZERO), "entries": shopping['entries']},
        "remaining": float(Decimal(str(deposits['net'])) - meal_cost),
    }


def _member_summary(season, membership, mess):
    meal_rate, _, _ = season_meal_rate(season)
    return {
        "season": _season_json(season),
        "mess": _mess_json(mess),
        "member": _member_json(membership) if membership else None,
        "totals": _member_totals(season, membership, meal_rate),
    }


class MySeasonSummaryView(APIView):
    """
    GET /api/v1/user/season-summary

    The caller's own summary of their current season: member and mess details
    and totals (meals, deposits, shopping, remaining). Leadership without a
    personal membership gets zero totals and ``member: null``.
    """
    permission_classes = [permissions.IsAuthenticated]

    def get(self, request):
        context = get_current_access(request.user)
        if not context:
            raise ValidationError({"detail": "You are not connected to an active mess."})
        return Response(_member_summary(context.season, context.membership, context.mess))


class AdminSeasonSummaryView(APIView):
    """
    GET /api/v1/admin/season-summary

    Season-wide totals, every member's balance (including members who left but
    still have records) and the manager's own totals.
    """
    permission_classes = [permissions.IsAuthenticated]

    def get(self, request):
        manager = get_managed_membership(request.user)
        season, mess = manager.season, manager.mess
        meal_rate, total_meals, total_cost = season_meal_rate(season)
        deposits = signed_amount_summary(Deposit.objects.filter(season=season))

        deposit_by_member = {row['performed_by_id']: row['total'] for row in Deposit.objects.filter(season=season).values('performed_by_id').annotate(total=Sum('amount'))}
        meals_by_member = {row['mess_member_id']: row['total'] for row in Meals.objects.filter(mess_season=season).values('mess_member_id').annotate(total=Sum('total_meals'))}
        members = []
        for membership in MessMemberShip.objects.select_related('user', 'mess').filter(season=season).order_by('user__full_name', 'id'):
            meal_total = meals_by_member.get(membership.id, ZERO)
            deposit = deposit_by_member.get(membership.id, ZERO)
            if not (membership.status == 'active' and membership.left_at is None) and not meal_total and not deposit:
                continue
            meal_cost = (meal_total * meal_rate).quantize(CENT)
            members.append({**_member_json(membership), "meals": float(meal_total), "meal_cost": float(meal_cost), "deposit": float(deposit), "remaining": float(deposit - meal_cost)})

        return Response({
            "season": _season_json(season),
            "mess": _mess_json(mess),
            "totals": {
                "members": sum(1 for m in members if m['active']),
                "total_meals": float(total_meals),
                "meal_rate": float(meal_rate),
                "total_cost": float(total_cost),
                "deposits": deposits,
                "mess_balance": float(Decimal(str(deposits['net'])) - total_cost),
                # The fund belongs to the mess and carries over between seasons.
                "fund_balance": signed_amount_summary(Fund.objects.filter(mess=mess))['net'],
                "due_members": sum(1 for m in members if m['remaining'] < 0),
            },
            "members": members,
            "mine": _member_summary(season, manager.membership, mess),
        })


class AdminMemberSeasonSummaryView(APIView):
    """GET /api/v1/admin/season-summary/members/<membership_id>: one member's summary of the current season."""
    permission_classes = [permissions.IsAuthenticated]

    def get(self, request, pk):
        manager = get_managed_membership(request.user)
        membership = MessMemberShip.objects.select_related('user', 'mess').filter(pk=pk, season=manager.season).first()
        if not membership:
            raise NotFound("Member not found in the current season.")
        return Response(_member_summary(manager.season, membership, manager.mess))
