from rest_framework import serializers

from .models import MealRequestCampaign
from .utils import DATE_INPUT_FORMATS, DATE_OUTPUT_FORMAT, validate_date_in_season, validate_meal_count


# ---------------------------------------------------------------------------
# Admin endpoints  (/api/v1/admin/meals...)
# ---------------------------------------------------------------------------

class AdminMealCountsSerializer(serializers.Serializer):
    """
    Breakfast / lunch / dinner counts. Wider digit limits than the model so
    out-of-range values get the friendlier range / half-meal message.
    """
    breakfast = serializers.DecimalField(max_digits=6, decimal_places=2, required=False)
    lunch = serializers.DecimalField(max_digits=6, decimal_places=2, required=False)
    dinner = serializers.DecimalField(max_digits=6, decimal_places=2, required=False)

    def validate_breakfast(self, value):
        return validate_meal_count(value, 'breakfast')

    def validate_lunch(self, value):
        return validate_meal_count(value, 'lunch')

    def validate_dinner(self, value):
        return validate_meal_count(value, 'dinner')


class AdminMealKeySerializer(serializers.Serializer):
    """Identifies one record: a member's meal on a date (unique per season)."""
    member_id = serializers.IntegerField()
    date = serializers.DateField(input_formats=DATE_INPUT_FORMATS)


class AdminMealUpdateSerializer(AdminMealKeySerializer, AdminMealCountsSerializer):
    """PATCH body: the record key plus whichever counts change."""


class AdminMealItemSerializer(AdminMealCountsSerializer):
    """One member's row in a bulk day entry."""
    member_id = serializers.IntegerField()


class AdminMealBulkSerializer(serializers.Serializer):
    """
    POST body for a day: ``meals`` rows are validated one by one in the view
    so each error names its row and member.
    """
    date = serializers.DateField(input_formats=DATE_INPUT_FORMATS)
    meals = serializers.ListField(allow_empty=False)


class MealRequestCampaignWriteSerializer(serializers.ModelSerializer):
    """Manager create payload: the meal date, deadline and notes."""

    date = serializers.DateField(input_formats=DATE_INPUT_FORMATS, format=DATE_OUTPUT_FORMAT)
    end_at = serializers.DateTimeField()

    class Meta:
        model = MealRequestCampaign
        fields = ['date', 'description', 'end_at']

    def validate_date(self, value):
        return validate_date_in_season(value, self.context['season'])

    def validate(self, attrs):
        from zoneinfo import ZoneInfo

        from django.conf import settings
        from django.utils import timezone

        end_at = attrs['end_at']
        if timezone.is_naive(end_at):
            end_at = timezone.make_aware(end_at, ZoneInfo(settings.MESS_TIME_ZONE))
            attrs['end_at'] = end_at
        if end_at <= timezone.now():
            raise serializers.ValidationError({'end_at': 'The end time must be in the future.'})
        if end_at.date() < attrs['date']:
            raise serializers.ValidationError({'end_at': 'The end time cannot be before the meal date.'})
        return attrs


class MealRequestSelectionWriteSerializer(AdminMealCountsSerializer):
    """A member's meal counts for one request (all optional, default 0)."""


class AdminMealRequestsApplySerializer(serializers.Serializer):
    """
    POST body for applying meal requests as meal entries: the meal date, the
    requests being applied and the resolved per-member counts.
    """
    date = serializers.DateField(input_formats=DATE_INPUT_FORMATS)
    request_ids = serializers.ListField(child=serializers.IntegerField(), allow_empty=False)
    meals = serializers.ListField(allow_empty=False)
