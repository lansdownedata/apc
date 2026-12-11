"""APC-24 — the dispatch board view: week / range / program filters, day sub-headers."""

from datetime import time, timedelta

import pytest
from django.urls import reverse
from django.utils import timezone

from apps.contacts.factories import ContactFactory
from apps.dispatch import services
from apps.leads.factories import LeadFactory, VehicleTypeFactory
from apps.leads.models import Lead
from apps.reservations import groups
from apps.reservations.factories import ReservationFactory
from apps.vendors.factories import VendorFactory

pytestmark = pytest.mark.django_db

# The Wednesday ~30 days out. Anchored mid-week on purpose: the week-view tests add
# trips at DAY±1..3 and expect them inside the same Mon–Sun window, which only holds
# when DAY isn't near a week boundary (it broke the day the +30 landed on a Sunday).
_BASE = timezone.localdate() + timedelta(days=30)
DAY = _BASE - timedelta(days=_BASE.weekday()) + timedelta(days=2)


def _trip(day=DAY, **kw):
    lead = kw.pop("lead", None) or LeadFactory(status=Lead.Status.BOOKED)
    kw.setdefault("pickup_time", time(9, 0))
    return ReservationFactory(lead=lead, pickup_date=day, **kw)


def test_week_view_shows_seven_days_of_trips(logged_in_client):
    monday = DAY - timedelta(days=DAY.weekday())
    _trip(monday)
    _trip(monday + timedelta(days=6))
    _trip(monday + timedelta(days=9))  # next week — excluded

    resp = logged_in_client.get(reverse("dispatch_board"), {"view": "week", "day": DAY.isoformat()})

    assert resp.context["filters"].view == "week"
    assert len(resp.context["trips"]) == 2


def test_range_view_spans_the_requested_dates(logged_in_client):
    _trip(DAY)
    _trip(DAY + timedelta(days=4))
    _trip(DAY + timedelta(days=40))

    resp = logged_in_client.get(
        reverse("dispatch_board"),
        {"view": "range", "start": DAY.isoformat(), "end": (DAY + timedelta(days=5)).isoformat()},
    )

    assert len(resp.context["trips"]) == 2


def test_multi_day_view_groups_trips_under_a_day_header(logged_in_client):
    _trip(DAY)
    _trip(DAY + timedelta(days=1))

    resp = logged_in_client.get(reverse("dispatch_board"), {"view": "week", "day": DAY.isoformat()})

    groups_ctx = resp.context["day_groups"]
    assert [d for d, _, _ in groups_ctx] == sorted(d for d, _, _ in groups_ctx)
    assert len(groups_ctx) == 2
    body = resp.content.decode()
    assert DAY.strftime("%A") in body or DAY.strftime("%a") in body  # weekday sub-header


def test_day_view_has_no_day_groups(logged_in_client):
    _trip(DAY)

    resp = logged_in_client.get(reverse("dispatch_board"), {"day": DAY.isoformat()})

    assert resp.context["day_groups"] is None


def test_vehicle_filter_narrows_the_board_and_shows_a_chip(logged_in_client):
    sedan = VehicleTypeFactory(name="Sedan")
    coach = VehicleTypeFactory(name="56-Passenger Coach")
    _trip(vehicle=sedan)
    _trip(vehicle=coach)

    resp = logged_in_client.get(
        reverse("dispatch_board"), {"day": DAY.isoformat(), "vehicle": sedan.pk}
    )

    assert len(resp.context["trips"]) == 1
    assert b"Sedan" in resp.content


def test_customer_filter_narrows_the_board(logged_in_client):
    alice = ContactFactory(name="Alice Argent")
    _trip(lead=LeadFactory(status=Lead.Status.BOOKED, contact=alice))
    _trip()

    resp = logged_in_client.get(
        reverse("dispatch_board"), {"day": DAY.isoformat(), "customer": alice.pk}
    )

    assert len(resp.context["trips"]) == 1


def test_program_filter_shows_one_linked_set_across_its_dates(logged_in_client):
    anchor = _trip(DAY)
    groups.set_group_size(anchor, 3)
    groups.copy_to_dates(anchor, [DAY + timedelta(days=1)])  # a next-day copy (ungrouped)
    _trip(DAY)  # unrelated

    resp = logged_in_client.get(
        reverse("dispatch_board"),
        {"view": "week", "day": DAY.isoformat(), "group": str(anchor.group_key)},
    )

    assert len(resp.context["trips"]) == 3  # copy_to_dates leaves copies ungrouped


def test_attention_strip_counts_span_the_whole_window_not_the_coverage_filter(logged_in_client):
    covered = _trip(DAY)
    services.assign_direct(covered, VendorFactory(), payout=1)
    _trip(DAY + timedelta(days=1))  # uncovered

    resp = logged_in_client.get(
        reverse("dispatch_board"),
        {"view": "week", "day": DAY.isoformat(), "f": "uncovered"},
    )

    assert resp.context["counts"]["confirmed"] == 1
    assert resp.context["counts"]["uncovered"] == 1
    assert len(resp.context["trips"]) == 1  # grid narrowed to uncovered


def test_view_switch_and_nav_links_carry_the_active_filters(logged_in_client):
    sedan = VehicleTypeFactory(name="Sedan")
    _trip(vehicle=sedan)

    resp = logged_in_client.get(
        reverse("dispatch_board"), {"day": DAY.isoformat(), "vehicle": sedan.pk}
    )
    body = resp.content.decode()

    assert f"vehicle={sedan.pk}" in resp.context["filters"].next_url
    assert "view=week" in body  # a switch link exists
    assert f"vehicle={sedan.pk}" in body


def test_day_view_still_paged_by_day_with_the_legacy_param(logged_in_client):
    resp = logged_in_client.get(reverse("dispatch_board"), {"day": DAY.isoformat()})

    assert resp.context["filters"].start == DAY
    assert resp.context["filters"].next_url == f"?day={(DAY + timedelta(days=1)).isoformat()}"


def test_week_query_count_stays_flat(logged_in_client, django_assert_max_num_queries):
    monday = DAY - timedelta(days=DAY.weekday())
    for offset in range(7):
        for hour in (8, 14):
            t = _trip(monday + timedelta(days=offset), pickup_time=time(hour, 0))
            services.assign_direct(t, VendorFactory(), payout=1)

    # +2 for the green-lit task prefetches (APC-56), +1 for the nav task badge (APC-53) —
    # constant, not per trip.
    # +1 (APC-100): the editor's cleaning-fee default reads TaskConfig once. Constant.
    # +1 (APC-136): the header's GNet requests badge, one COUNT on every page. Constant.
    # +1 (APC-106): the nav's Billing badge, one COUNT on every page. Constant.
    with django_assert_max_num_queries(23):
        logged_in_client.get(reverse("dispatch_board"), {"view": "week", "day": DAY.isoformat()})


def test_board_flags_and_tallies_open_exceptions(logged_in_client):
    from apps.dispatch.models import DispatchException

    trip = _trip(DAY)
    DispatchException.objects.create(
        reservation=trip,
        kind=DispatchException.Kind.UNASSIGNED,
        tier=DispatchException.Tier.CRITICAL,
    )
    _trip(DAY)  # clean

    resp = logged_in_client.get(reverse("dispatch_board"), {"day": DAY.isoformat()})

    assert resp.context["exceptions"]["critical"] == 1
    body = resp.content.decode()
    assert "dispatch exception" in body  # the banner
    assert "row-danger" in body  # the row tint


def test_board_requires_login(client):
    resp = client.get(reverse("dispatch_board"))

    assert resp.status_code == 302
    assert "/portal/login/" in resp["Location"]


# --- e2e run 2026-11-10: board polish (DSP-01, DSP-02) ---------------------------------


def test_week_view_headers_are_not_sort_buttons(logged_in_client):
    """DSP-01: Week/Range is grouped by day, so a column header can't reorder it. It
    used to keep the arrow and the click, which changed the remembered sort and nothing
    on screen."""
    _trip(DAY)

    resp = logged_in_client.get(reverse("dispatch_board"), {"view": "week", "day": DAY.isoformat()})

    body = resp.content.decode()
    assert "sortBy(" not in body
    assert "ti-caret-up-down" not in body


def test_day_view_headers_still_sort(logged_in_client):
    _trip(DAY)

    resp = logged_in_client.get(reverse("dispatch_board"), {"day": DAY.isoformat()})

    assert "sortBy('pu')" in resp.content.decode()


def test_exceptions_first_toggle_reports_its_state(logged_in_client):
    resp = logged_in_client.get(reverse("dispatch_board"), {"day": DAY.isoformat()})

    assert ':aria-pressed="exceptionsFirst' in resp.content.decode()


def test_day_view_with_a_filter_that_hides_every_trip_says_so(logged_in_client):
    """DSP-01: "No trips on Thu Nov 12." read as an empty day when it was the filter."""
    _trip(DAY)  # uncovered

    resp = logged_in_client.get(
        reverse("dispatch_board"), {"day": DAY.isoformat(), "f": "confirmed"}
    )

    body = resp.content.decode()
    assert "No trips match these filters." in body
    assert "No trips on " not in body


def test_day_view_with_no_trips_and_no_filter_names_the_day(logged_in_client):
    resp = logged_in_client.get(reverse("dispatch_board"), {"day": DAY.isoformat()})

    assert f"No trips on {DAY.strftime('%a %b')}" in resp.content.decode()


def test_day_sub_header_counts_ignore_the_coverage_chip(logged_in_client):
    """DSP-02: the top chips count the whole window; the day sub-headers recounted under
    the chip filter, so the two disagreed on screen."""
    covered = _trip(DAY)
    services.assign_direct(covered, VendorFactory(), payout=1)
    _trip(DAY)  # uncovered, same day

    resp = logged_in_client.get(
        reverse("dispatch_board"), {"view": "week", "day": DAY.isoformat(), "f": "uncovered"}
    )

    ((_, day_trips, day_counts),) = resp.context["day_groups"]
    assert len(day_trips) == 1  # the rows are still narrowed
    assert day_counts == {"uncovered": 1, "offered": 0, "confirmed": 1}


def test_board_tab_title_names_the_app(logged_in_client):
    resp = logged_in_client.get(reverse("dispatch_board"), {"day": DAY.isoformat()})

    assert "<title>Dispatch · All Pro Charter</title>" in resp.content.decode()


def test_board_footer_pluralises_the_trip_count(logged_in_client):
    _trip(DAY)

    resp = logged_in_client.get(reverse("dispatch_board"), {"day": DAY.isoformat()})

    body = resp.content.decode()
    assert "1 trips" not in body.replace('<span x-text="shown">1</span>', "1")
    assert "shown === 1" in body or "total === 1" in body


def test_the_client_sort_key_is_the_real_pickup_instant(logged_in_client):
    """The flat day view re-sorts rows by `data-pu` in the browser. A local clock would put
    9:00 Los Angeles before 10:00 New York; the instant puts it three hours after."""
    import re
    from datetime import datetime
    from zoneinfo import ZoneInfo

    la = _trip(pickup_time=time(9, 0), pickup_timezone="America/Los_Angeles")
    ny = _trip(pickup_time=time(10, 0), pickup_timezone="America/New_York")
    untimed = _trip(pickup_time=None)
    html = logged_in_client.get(reverse("dispatch_board"), {"day": DAY.isoformat()}).content
    html = html.decode()

    def key(trip):
        return re.search(rf'data-trip="{trip.pk}"[^>]*?data-pu="([^"]*)"', html, re.S).group(1)

    nine_la = datetime.combine(DAY, time(9, 0), tzinfo=ZoneInfo("America/Los_Angeles"))
    assert key(la) == str(int(nine_la.timestamp()))
    assert int(key(ny)) < int(key(la))
    assert key(untimed) == "0"
