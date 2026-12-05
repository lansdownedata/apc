"""The staff clock (owner feedback, 2026-12-04): every staff screen reads 24-hour time,
`17:35`, while customer and affiliate output keeps `5:35 PM`. One constant and one helper
pair define it; the template filters and the shared time filters read from them."""

from datetime import UTC, date, datetime, time
from zoneinfo import ZoneInfo

import pytest
from django.template import Context, Template

from apps.core import clock

NY = ZoneInfo("America/New_York")


@pytest.mark.parametrize(
    ("moment", "expected"),
    [
        (time(0, 0), "00:00"),
        (time(0, 15), "00:15"),
        (time(7, 30), "07:30"),
        (time(12, 0), "12:00"),
        (time(17, 35), "17:35"),
        (time(23, 59), "23:59"),
        (datetime(2026, 9, 4, 17, 35, tzinfo=NY), "17:35"),
    ],
)
def test_staff_clock_is_zero_padded_24_hour(moment, expected):
    assert clock.staff_clock(moment) == expected


def test_staff_clock_is_blank_for_nothing():
    assert clock.staff_clock(None) == ""
    assert clock.staff_datetime(None) == ""


def test_the_staff_clock_format_is_one_constant():
    assert clock.STAFF_CLOCK == "H:i"


def test_staff_datetime_keeps_the_date_part_and_swaps_the_clock():
    moment = datetime(2026, 9, 4, 0, 15, tzinfo=NY)
    assert clock.staff_datetime(moment) == "Sep 4, 00:15"
    assert clock.staff_datetime(moment, "M j, Y") == "Sep 4, 2026 00:15"
    assert clock.staff_datetime(moment, "D M j ·") == "Fri Sep 4 · 00:15"
    noon = datetime(2026, 9, 4, 12, 0, tzinfo=NY)
    assert clock.staff_datetime(noon, "M j, Y ·") == "Sep 4, 2026 · 12:00"


def test_staff_datetime_reads_the_moment_in_its_own_zone():
    """No conversion: the caller hands over the zone it should read in."""
    la = datetime(2026, 9, 4, 21, 5, tzinfo=ZoneInfo("America/Los_Angeles"))
    assert clock.staff_datetime(la) == "Sep 4, 21:05"


def test_template_filters_read_like_the_django_ones(settings):
    """`|staff_clock` / `|staff_datetime` stand in for `|time` / `|date`: a UTC datetime
    renders in the current zone (TIME_ZONE), as `|date` would."""
    settings.TIME_ZONE = "America/New_York"
    sent = datetime(2026, 9, 4, 4, 15, tzinfo=UTC)  # 00:15 EDT
    tpl = Template(
        "{% load time_filters %}{{ t|staff_clock }}|{{ sent|staff_clock }}|"
        '{{ sent|staff_datetime }}|{{ sent|staff_datetime:"M j, Y" }}|{{ blank|staff_clock }}'
    )
    out = tpl.render(Context({"t": time(17, 35), "sent": sent, "blank": None}))
    assert out == "17:35|00:15|Sep 4, 00:15|Sep 4, 2026 00:15|"


# --- the shared filters, split by audience -------------------------------------------------


def _trip(zone: str = "America/New_York", at: time = time(17, 35)):
    from apps.reservations.factories import TransferReservationFactory

    return TransferReservationFactory(
        pickup_date=date(2026, 7, 14), pickup_time=at, pickup_timezone=zone
    )


@pytest.mark.django_db
def test_staff_filters_read_the_staff_clock():
    """`pickup_clock`, `trip_clock`, `zone_clock` and `trip_clock_tz` are staff-only."""
    trip = _trip("America/Los_Angeles", time(0, 15))
    sent = datetime(2026, 7, 15, 0, 35, tzinfo=UTC)  # Jul 14, 17:35 PDT
    tpl = Template(
        "{% load time_filters %}{{ trip|pickup_clock }}|{{ sent|trip_clock:trip }}|"
        "{{ sent|trip_clock_tz:trip }}|{{ sent|zone_clock:'America/Los_Angeles' }}"
    )
    out = tpl.render(Context({"trip": trip, "sent": sent}))
    assert out == "00:15 PDT|Jul 14, 17:35 PDT|Jul 14, 17:35 PDT|Tue Jul 14 · 17:35 PDT"


@pytest.mark.django_db
def test_customer_filter_keeps_am_pm():
    """`pickup_clock_tz` is what customers and affiliates read: unchanged."""
    tpl = Template("{% load time_filters %}{{ trip|pickup_clock_tz }}")
    assert tpl.render(Context({"trip": _trip()})) == "5:35 PM EDT"
    assert tpl.render(Context({"trip": _trip(at=time(0, 0))})) == "12:00 AM EDT"
