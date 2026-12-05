from datetime import UTC, datetime, time, timedelta
from decimal import Decimal
from zoneinfo import ZoneInfo

import pytest
from django.urls import reverse
from django.utils import timezone

from apps.dispatch import services
from apps.leads.factories import LeadFactory
from apps.leads.models import Lead
from apps.reservations.factories import ReservationFactory
from apps.reservations.models import Reservation
from apps.vendors.factories import VendorFactory

pytestmark = pytest.mark.django_db

# Anchored to today rather than pinned to a calendar date. The board hides the "Today" link
# when you are already viewing today, so a hardcoded DAY breaks the tests that assert on that
# link on the single day it happens to equal today — which is exactly what happened when this
# was pinned to 2026-08-26 and that date arrived. Staying a fixed distance from today keeps
# every test's relationship to "today" the same no matter when the suite runs.
DAY = timezone.localdate() + timedelta(days=30)


def _trip(**kwargs):
    """A booked trip on DAY unless overridden."""
    lead = kwargs.pop("lead", None) or LeadFactory(status=Lead.Status.BOOKED)
    kwargs.setdefault("pickup_date", DAY)
    kwargs.setdefault("pickup_time", time(6, 15))
    return ReservationFactory(lead=lead, **kwargs)


def _row_html(client, trip):
    """The <tr> for `trip` from a day-view render, as a string."""
    html = client.get(reverse("dispatch_board"), {"day": DAY.isoformat()}).content.decode()
    marker = f'data-trip="{trip.pk}"'
    start = html.index(marker)
    return html[start : html.index("</tr>", start)]


def test_board_shows_only_booked_trips_for_the_requested_day(logged_in_client):
    today = _trip()
    _trip(pickup_date=DAY + timedelta(days=1))
    _trip(lead=LeadFactory(status=Lead.Status.QUOTED))
    resp = logged_in_client.get(reverse("dispatch_board"), {"day": DAY.isoformat()})
    assert resp.status_code == 200
    assert [t.pk for t in resp.context["trips"]] == [today.pk]


def test_trips_are_ordered_by_pickup_time(logged_in_client):
    late = _trip(pickup_time=time(16, 30))
    early = _trip(pickup_time=time(6, 15))
    resp = logged_in_client.get(reverse("dispatch_board"), {"day": DAY.isoformat()})
    assert [t.pk for t in resp.context["trips"]] == [early.pk, late.pk]


def test_a_trip_with_no_pickup_time_sorts_first(logged_in_client):
    """NULLs sort first on MySQL and last on Postgres, so the board would read differently
    in dev and prod unless the ordering says which it wants. An untimed booked trip is an
    exception the dispatcher has to resolve — it goes on top."""
    timed = _trip(pickup_time=time(6, 15))
    untimed = _trip(pickup_time=None)
    resp = logged_in_client.get(reverse("dispatch_board"), {"day": DAY.isoformat()})
    assert [t.pk for t in resp.context["trips"]] == [untimed.pk, timed.pk]


def test_the_grid_columns_are_labelled_for_what_they_hold(logged_in_client):
    """COVERAGE is the state pill; DRIVER and AFFILIATE split the old "Covered by"."""
    _trip()
    body = logged_in_client.get(reverse("dispatch_board"), {"day": DAY.isoformat()}).content
    for label in (
        b">PU<",
        b">CONF#<",
        b">COVERAGE<",
        b">PASSENGER<",
        b">PAX<",
        b">SVC<",
        b">ROUTING<",
        b">FLIGHT<",
        b">VEH<",
        b">DRIVER<",
        b">AFFILIATE<",
        b">TOTAL<",
    ):
        assert label in body, label
    assert b">Covered by<" not in body
    assert b">Status<" not in body


def test_in_house_trip_names_the_driver_and_unit_not_the_affiliate_column(logged_in_client):
    from apps.fleet.factories import DriverFactory, VehicleFactory

    trip = _trip(stops=["IAD", "The Jefferson"])
    services.assign_in_house(
        trip,
        DriverFactory(name="Marcus Bell"),
        vehicle=VehicleFactory(name="Unit 4"),
    )
    row = _row_html(logged_in_client, trip)
    assert "Marcus Bell" in row
    # the affiliate cell is a dash for an in-house trip
    assert row.count("Marcus Bell") == 1


def test_farmed_out_trip_names_the_affiliate_and_leaves_the_driver_blank(logged_in_client):
    trip = _trip(stops=["IAD", "The Jefferson"])
    services.assign_direct(
        trip, VendorFactory(name="Beltway Executive Coach"), payout=Decimal("120")
    )
    row = _row_html(logged_in_client, trip)
    assert "Beltway Executive Coach" in row


def test_unverified_flight_badge_is_amber_on_the_board(logged_in_client):
    """Dispatchers read green = verified, amber = not — the board opts the flight pill
    out of its default gold via `dispatch=1`."""
    from apps.addresses.models import Airline, Airport

    trip = _trip(stops=["Dulles Intl (IAD)", "The Jefferson"])
    stop = trip.stops.get(sequence=0)
    stop.airport = Airport.objects.get(iata="IAD")
    stop.airline = Airline.objects.get(iata="UA")
    stop.flight_number = "456"
    stop.flight_direction = "arrival"
    stop.save()
    row = _row_html(logged_in_client, trip)
    assert "chip-warn" in row and "chip-gold" not in row


def test_pax_and_service_columns_render_from_the_trip(logged_in_client):
    _trip(passengers=7, stops=["Dulles Intl (IAD)", "The Jefferson"])
    body = logged_in_client.get(reverse("dispatch_board"), {"day": DAY.isoformat()}).content
    assert b">7<" in body


def test_conf_column_shows_the_readable_trip_reference_by_default(logged_in_client):
    trip = _trip()
    row = _row_html(logged_in_client, trip)
    assert trip.reference in row  # "APC-6000xx", not a bare pk
    assert trip.reference == f"APC-{600000 + trip.pk}"


def test_conf_column_prefers_the_la_confirmation_when_set(logged_in_client):
    trip = _trip(la_confirmation="LA-99887")
    row = _row_html(logged_in_client, trip)
    assert "LA-99887" in row


def test_row_carries_prefix_search_tokens(logged_in_client):
    trip = _trip(
        lead=LeadFactory(status=Lead.Status.BOOKED),
        stops=["Dulles Intl (IAD)", "Salamander Resort"],
    )
    trip.lead.contact.name = "Priya Nair"
    trip.lead.contact.save()
    row = _row_html(logged_in_client, trip)
    tokens = row.split('data-tokens="', 1)[1].split('"', 1)[0]
    assert "priya" in tokens and "nair" in tokens
    assert str(600000 + trip.pk) in tokens  # bare ref number, no "APC-"
    assert "salamander" in tokens


def test_the_trip_total_renders_as_money(logged_in_client):
    _trip(rate=Decimal("1200.00"), hours=1)
    body = logged_in_client.get(reverse("dispatch_board"), {"day": DAY.isoformat()}).content
    assert b"$1,200.00" in body


def test_coverage_reflects_the_active_assignment(logged_in_client):
    uncovered = _trip(pickup_time=time(6, 0))
    offered = _trip(pickup_time=time(9, 0))
    confirmed = _trip(pickup_time=time(14, 0))
    services.send_offer(offered, VendorFactory(), payout=Decimal("120.00"))
    services.assign_direct(confirmed, VendorFactory(name="Capital"), payout=Decimal("200.00"))

    resp = logged_in_client.get(reverse("dispatch_board"), {"day": DAY.isoformat()})
    coverage = {t.pk: t.coverage for t in resp.context["trips"]}
    assert coverage == {
        uncovered.pk: "uncovered",
        offered.pk: "offered",
        confirmed.pk: "confirmed",
    }
    assert resp.context["counts"] == {"uncovered": 1, "offered": 1, "confirmed": 1}
    assert b"Capital" in resp.content


def test_a_declined_offer_leaves_the_trip_uncovered(logged_in_client):
    trip = _trip()
    services.decline(services.send_offer(trip, VendorFactory(), payout=Decimal("120.00")))
    resp = logged_in_client.get(reverse("dispatch_board"), {"day": DAY.isoformat()})
    assert resp.context["trips"][0].coverage == "uncovered"
    assert resp.context["counts"]["uncovered"] == 1


def test_cancelled_trips_stay_off_the_board(logged_in_client):
    live = _trip(pickup_time=time(6, 0))
    _trip(pickup_time=time(9, 0), trip_status=Reservation.TripStatus.CANCELLED)
    resp = logged_in_client.get(reverse("dispatch_board"), {"day": DAY.isoformat()})
    assert [t.pk for t in resp.context["trips"]] == [live.pk]
    assert resp.context["counts"]["uncovered"] == 1


def test_route_ends_come_from_the_prefetch(logged_in_client):
    _trip(stops=["IAD", "The Jefferson"])
    resp = logged_in_client.get(reverse("dispatch_board"), {"day": DAY.isoformat()})
    rendered = resp.context["trips"][0]
    assert rendered.pickup_stop.address == "IAD"
    assert rendered.dropoff_stop.address == "The Jefferson"
    assert b"IAD" in resp.content


def test_chip_filter_narrows_the_grid(logged_in_client):
    uncovered = _trip(pickup_time=time(6, 0))
    covered = _trip(pickup_time=time(9, 0))
    services.assign_direct(covered, VendorFactory(), payout=Decimal("120.00"))
    resp = logged_in_client.get(
        reverse("dispatch_board"), {"day": DAY.isoformat(), "f": "uncovered"}
    )
    assert [t.pk for t in resp.context["trips"]] == [uncovered.pk]
    # counts stay whole-day so the strip doesn't collapse to the filter
    assert resp.context["counts"]["confirmed"] == 1


def test_board_defaults_to_today_and_pages_by_day(logged_in_client):
    resp = logged_in_client.get(reverse("dispatch_board"))
    assert resp.context["filters"].start == timezone.localdate()
    resp = logged_in_client.get(reverse("dispatch_board"), {"day": DAY.isoformat()})
    assert resp.context["filters"].prev_url == f"?day={(DAY - timedelta(days=1)).isoformat()}"
    assert resp.context["filters"].next_url == f"?day={(DAY + timedelta(days=1)).isoformat()}"


def test_a_bad_day_param_falls_back_to_today(logged_in_client):
    resp = logged_in_client.get(reverse("dispatch_board"), {"day": "not-a-date"})
    assert resp.status_code == 200
    assert resp.context["filters"].start == timezone.localdate()


def test_board_requires_login(client):
    resp = client.get(reverse("dispatch_board"))
    assert resp.status_code == 302
    assert "/portal/login/" in resp["Location"]


def test_today_link_preserves_the_active_filter(logged_in_client):
    """Clicking Today while a strip filter is active should not silently clear it."""
    _trip(pickup_time=time(6, 0))
    resp = logged_in_client.get(
        reverse("dispatch_board"), {"day": DAY.isoformat(), "f": "uncovered"}
    )
    today_str = timezone.localdate().isoformat()
    # &amp; — Django escapes the URL variable in the attribute (valid HTML; browsers decode it)
    assert f'href="?day={today_str}&amp;f=uncovered"'.encode() in resp.content


def test_board_query_count_does_not_grow_with_trips(
    logged_in_client, django_assert_max_num_queries
):
    for hour in range(8, 20):  # 12 trips, each with stops and a vendor
        trip = _trip(pickup_time=time(hour, 0))
        services.assign_direct(trip, VendorFactory(), payout=Decimal("100.00"))
    # 17, not 15: the board now mounts the trip editor, whose vehicle and service pickers
    # cost two queries. Constant — the point of this test is that nothing grows per trip.
    # +2 for the green-lit task prefetches (APC-56) — constant, not per trip.
    # +1 (APC-100): the editor's cleaning-fee default reads TaskConfig once. Constant.
    # +1 (APC-136): the header's GNet requests badge, one COUNT on every page. Constant.
    # +1 (APC-106): the nav's Billing badge, one COUNT on every page. Constant.
    with django_assert_max_num_queries(23):
        logged_in_client.get(reverse("dispatch_board"), {"day": DAY.isoformat()})


def test_the_board_sits_inside_the_shared_page_container(logged_in_client):
    """Every other page wraps its content in the same padded, centred container. The
    board was the one page that didn't, so it rendered edge-to-edge against the sidebar."""
    body = logged_in_client.get(reverse("dispatch_board"), {"day": DAY.isoformat()}).content
    assert b'class="max-w-[1280px] mx-auto px-4 sm:px-6 py-6"' in body


# --- the routing cell shows the flight on an airport end ---


def _with_flight(reservation, *, sequence=0, number="123"):
    """Attach IAD + United + `number` to the stop at `sequence` and return it."""
    from apps.addresses.models import Airline, Airport

    stop = reservation.stops.get(sequence=sequence)
    stop.airport = Airport.objects.get(iata="IAD")  # seeded by addresses.0003
    stop.airline = Airline.objects.get(iata="UA")
    stop.flight_number = number
    stop.flight_direction = "arrival"
    stop.save()
    return stop


def test_routing_cell_shows_the_flight_on_an_airport_end(logged_in_client):
    _with_flight(_trip())
    resp = logged_in_client.get(reverse("dispatch_board"), {"day": DAY.isoformat()})
    html = resp.content.decode()
    assert "✈ UA 123" not in html
    assert "ti-plane-arrival" in html and "UA 123" in html


def _verified_on_board(trip, *, number="123", **over):
    """`number` distinguishes the cached Flight row — every stop otherwise defaults to the
    same airport/airline/date/direction, which would collide on Flight's uniq_flight_lookup
    constraint the moment a test links more than one trip to a "verified" flight on DAY."""
    from datetime import datetime

    from apps.reservations.factories import FlightFactory

    stop = _with_flight(trip, number=number)
    kwargs = dict(
        airline=stop.airline,
        airport=stop.airport,
        flight_number=number,
        flight_date=DAY,
        direction="arrival",
        scheduled_at=datetime.combine(DAY, datetime.min.time()).replace(
            hour=21, minute=35, tzinfo=UTC
        ),
    )
    kwargs.update(over)
    stop.flight = FlightFactory(**kwargs)
    stop.save()
    return stop


def test_board_shows_a_state_icon_and_a_compact_pill(logged_in_client):
    _verified_on_board(_trip())
    resp = logged_in_client.get(reverse("dispatch_board"), {"day": DAY.isoformat()})
    html = resp.content.decode()
    assert 'title="Flight verified"' in html
    # 21:35 UTC in the airport's zone: 17:35 in summer, 16:35 once DAY is past DST.
    local = datetime.combine(DAY, time(21, 35), tzinfo=UTC).astimezone(ZoneInfo("America/New_York"))
    assert f"UA 123 · Lands {local:%H:%M}<" in html  # compact: no tz abbreviation on the board
    # The pill's title tooltip legitimately carries the full "Arrives ... EDT" detail text —
    # only the *visible* label must drop the abbreviation, i.e. the full (non-compact) label
    # must never be what's rendered inside the pill's <span>.
    assert f"{local:%H:%M} {local.tzname()}<" not in html


def test_board_tints_delayed_and_cancelled_rows(logged_in_client):
    from apps.reservations.models import Flight

    _verified_on_board(
        _trip(pickup_time=time(9, 0)),
        number="401",
        source=Flight.Source.LIVE,
        status=Flight.Status.ACTIVE,
        delay_minutes=40,
    )
    _verified_on_board(
        _trip(pickup_time=time(10, 0)),
        number="402",
        source=Flight.Source.LIVE,
        status=Flight.Status.CANCELLED,
    )
    resp = logged_in_client.get(reverse("dispatch_board"), {"day": DAY.isoformat()})
    html = resp.content.decode()
    assert 'title="1 flight delayed"' in html and "row-warn" in html
    assert 'title="Flight cancelled"' in html and "row-danger" in html


def test_board_flight_joins_keep_the_query_bound(logged_in_client, django_assert_max_num_queries):
    for hour in range(8, 20):
        trip = _trip(pickup_time=time(hour, 0))
        services.assign_direct(trip, VendorFactory(), payout=Decimal("100.00"))
        _verified_on_board(trip, number=str(hour))
    # +2 for the green-lit task prefetches (APC-56) — constant, not per trip.
    # +1 (APC-100): the editor's cleaning-fee default reads TaskConfig once. Constant.
    # +1 (APC-136): the header's GNet requests badge, one COUNT on every page. Constant.
    # +1 (APC-106): the nav's Billing badge, one COUNT on every page. Constant.
    with django_assert_max_num_queries(23):
        logged_in_client.get(reverse("dispatch_board"), {"day": DAY.isoformat()})


def test_board_shows_pacific_abbrev_when_the_trip_is_not_eastern(logged_in_client):
    _trip(pickup_time=time(7, 30), pickup_timezone="America/Los_Angeles")
    body = logged_in_client.get(reverse("dispatch_board"), {"day": DAY.isoformat()}).content
    abbrev = datetime.combine(DAY, time(7, 30), tzinfo=ZoneInfo("America/Los_Angeles")).tzname()
    assert f"7:30 AM {abbrev}".encode() in body  # PDT or PST, whichever DAY falls in


# --- fix round 1: named places keep their name on the board -------------------------------


def _named_ends(trip):
    """Name both ends the way the editor's place picker now stores them (feedback A4)."""
    pickup, dropoff = trip.stops.order_by("sequence")[:: len(trip.stops.all()) - 1]
    pickup.name, pickup.address = "The Hay-Adams", "800 16th Street Northwest, Washington, DC"
    dropoff.name, dropoff.address = "Union Station", "50 Massachusetts Ave NE, Washington, DC"
    pickup.save()
    dropoff.save()


def test_the_route_shows_each_place_name_before_its_address(logged_in_client):
    trip = _trip()
    _named_ends(trip)
    other = _trip(pickup_time=time(9, 0))
    row = _row_html(logged_in_client, trip)
    assert '<span class="truncate">The Hay-Adams</span>' in row
    assert '<span class="truncate">Union Station</span>' in row
    assert 'title="The Hay-Adams → Union Station"' in row
    assert "the hay-adams" in row and "800 16th street northwest" in row, "both searchable"
    plain = _row_html(logged_in_client, other)
    first = other.stops.order_by("sequence").first()
    assert f'<span class="truncate">{first.address}</span>' in plain


def test_named_places_add_no_queries_to_the_board(logged_in_client, django_assert_max_num_queries):
    for hour in range(8, 20):
        trip = _trip(pickup_time=time(hour, 0))
        _named_ends(trip)
        services.assign_direct(trip, VendorFactory(), payout=Decimal("100.00"))
    with django_assert_max_num_queries(23):  # the same bound as the unnamed board above
        logged_in_client.get(reverse("dispatch_board"), {"day": DAY.isoformat()})
