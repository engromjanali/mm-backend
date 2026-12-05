"""
How the API writes dates and times: UTC, ending in ``Z``. Showing them in a
person's own format and time zone is the client's job.

A calendar date (a meal's day, a season's start) is written as that day's
midnight, ``2026-12-05T00:00:00Z``. It names a day, not a moment: clients read
the day as written and don't convert its zone.
"""
from datetime import date, datetime, timezone

from rest_framework.renderers import JSONRenderer
from rest_framework.utils.encoders import JSONEncoder

# For serializer date fields (the `DATE_FORMAT` setting).
DAY_FORMAT = '%Y-%m-%dT00:00:00Z'


def api_day(value):
    """A calendar date as the API writes it, or None."""
    return value.strftime(DAY_FORMAT) if value else None


class ApiJSONEncoder(JSONEncoder):
    def default(self, value):
        # `datetime` first: it is also a `date`.
        if isinstance(value, datetime):
            if value.utcoffset() is not None:
                value = value.astimezone(timezone.utc)
        elif isinstance(value, date):
            return api_day(value)
        return super().default(value)


class ApiJSONRenderer(JSONRenderer):
    encoder_class = ApiJSONEncoder
