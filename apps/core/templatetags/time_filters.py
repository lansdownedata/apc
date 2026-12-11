"""Wall-clock display for a reservation's pickup, with a zone label when needed.

Split by audience: `pickup_clock`, `trip_clock`, `zone_clock` and `trip_clock_tz` are read
only on staff screens and in staff mail, so they show the 24-hour staff clock
(`apps.core.clock`). `pickup_clock_tz` and `customer_datetime_tz` are what customers and
affiliates read and keep `7:30 AM EDT`.
"""

from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from django import template
from django.conf import settings
from django.utils import dateformat

from apps.core.clock import staff_clock, staff_datetime

register = template.Library()

# `{{ t|staff_clock }}` and `{{ sent|staff_datetime:"M j, Y" }}` stand in for `|time` and
# `|date` on staff screens, so like them a datetime is first converted to the current zone.
register.filter("staff_clock", staff_clock, expects_localtime=True)
register.filter("staff_datetime", staff_datetime, expects_localtime=True)


@register.filter
def pickup_clock(reservation, when=None) -> str:
    """Staff: `07:30`, or `07:30 PDT` when the trip's zone differs from TIME_ZONE.

    Optional `when` is a `datetime.time` (a stop's `scheduled_time`); default is
    `reservation.pickup_time`.
    """
    clock = reservation.pickup_time if when is None else when
    if not clock:
        return ""
    label = staff_clock(clock)
    abbrev = reservation.pickup_tz_abbrev
    return f"{label} {abbrev}" if abbrev else label


@register.filter
def trip_clock(dt, reservation) -> str:
    """Staff: an aware UTC datetime (e.g. a confirmation timestamp) rendered in the trip's
    own pickup timezone — `Sep 4, 07:30` or `Sep 4, 07:30 PDT` when that zone differs from
    TIME_ZONE. Never show `dt` with a bare `date` filter; that renders in TIME_ZONE, not
    the trip's zone, per the timezone-handling rule.
    """
    if not dt or reservation is None:
        return ""
    zone = reservation.pickup_timezone or settings.TIME_ZONE
    local = dt.astimezone(ZoneInfo(zone))
    label = staff_datetime(local)
    abbrev = reservation.pickup_tz_abbrev
    return f"{label} {abbrev}" if abbrev else label


@register.filter
def zone_clock(dt, tz_name) -> str:
    """Staff: an aware datetime as `Sun Nov 8 · 10:27 PST` in the IANA zone `tz_name`.

    The abbreviation is shown only when that zone differs from TIME_ZONE; a blank zone
    means TIME_ZONE, and so does an unknown one, so one bad row never breaks a list. For
    rows that carry their own zone rather than a reservation's.
    """
    if not dt:
        return ""
    zone = tz_name or settings.TIME_ZONE
    try:
        local = dt.astimezone(ZoneInfo(zone))
    except (ZoneInfoNotFoundError, ValueError):
        zone = settings.TIME_ZONE
        local = dt.astimezone(ZoneInfo(zone))
    label = staff_datetime(local, "D M j ·")
    if zone == settings.TIME_ZONE:
        return label
    return f"{label} {local.tzname()}"


@register.filter
def pickup_clock_tz(reservation, when=None) -> str:
    """Like `pickup_clock` but the zone abbreviation is never omitted (`7:30 AM EDT`).

    For customer- and affiliate-facing text, where the reader may not be in the trip's zone,
    so it keeps the 12-hour clock. A staff screen builds from `staff_clock` instead.
    """
    clock = reservation.pickup_time if when is None else when
    if not clock:
        return ""
    return f"{dateformat.format(clock, 'g:i A')} {reservation.pickup_tz_label}".strip()


@register.filter
def trip_clock_tz(dt, reservation) -> str:
    """Like `trip_clock` but the zone abbreviation is never omitted (`Sep 4, 07:30 EDT`).
    Staff-only, like `trip_clock`."""
    if not dt or reservation is None:
        return ""
    try:
        local = dt.astimezone(ZoneInfo(reservation.pickup_timezone or settings.TIME_ZONE))
    except (ZoneInfoNotFoundError, ValueError):
        local = dt.astimezone(ZoneInfo(settings.TIME_ZONE))
    return f"{staff_datetime(local)} {local.tzname()}"


@register.filter
def customer_datetime_tz(dt, reservation) -> str:
    """Customer-facing: an aware datetime in the trip's pickup zone with the zone always
    named, on the 12-hour clock — `Jan 22, 2027 7:00 PM EST`. A blank or unknown zone uses
    TIME_ZONE, so one bad row never breaks the page."""
    if not dt:
        return ""
    zone = (reservation.pickup_timezone if reservation is not None else "") or settings.TIME_ZONE
    try:
        local = dt.astimezone(ZoneInfo(zone))
    except (ZoneInfoNotFoundError, ValueError):
        local = dt.astimezone(ZoneInfo(settings.TIME_ZONE))
    return f"{dateformat.format(local, 'M j, Y g:i A')} {local.tzname()}"
