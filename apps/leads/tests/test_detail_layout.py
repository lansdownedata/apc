"""Quote workspace layout — the header carries the agent, reservations own a
full-width row, and the payment plan lives inside the ledger card."""

import re
from datetime import UTC

import pytest
from django.urls import reverse

from apps.accounts.factories import UserFactory
from apps.leads.factories import LeadFactory
from apps.leads.models import Lead
from apps.payments import services as payment_services
from apps.reservations.factories import ReservationFactory

pytestmark = pytest.mark.django_db


@pytest.fixture
def page(client):
    client.force_login(UserFactory())

    def _get(lead) -> str:
        return client.get(reverse("lead_detail", args=[lead.pk])).content.decode()

    return _get


@pytest.fixture
def money_page(client):
    """The workspace as someone with payments access reads it: the money card is filled in."""
    client.force_login(UserFactory(can_manage_payments=True))

    def _get(lead) -> str:
        return client.get(reverse("lead_detail", args=[lead.pk])).content.decode()

    return _get


def test_agent_select_sits_in_the_header_beside_source(page):
    html = page(LeadFactory())
    source, agent = html.index('id="hdr-channel"'), html.index('id="hdr-agent"')
    assert source < agent < html.index("Add reservation")


def test_created_date_sits_in_the_header_not_a_side_card(page):
    html = page(LeadFactory())
    assert html.index("Created") < html.index("Add reservation")
    assert "Assignment</div>" not in html


def test_reservations_own_a_full_width_row(page):
    html = page(LeadFactory())
    assert "lg:grid-cols-3" not in html
    assert "lg:col-span-2" not in html


def test_payment_plan_lives_inside_the_ledger_card(money_page):
    lead = LeadFactory(status=Lead.Status.QUOTED)
    ReservationFactory(lead=lead)
    payment_services.ensure_plan(lead)
    html = money_page(lead)
    assert html.index("Payments &amp; Ledger") < html.index("Payment plan")
    assert "Deposit (50%)" in html


def test_an_unsent_quote_explains_the_deposit_inside_the_ledger_card(money_page):
    html = money_page(LeadFactory())
    assert html.index("Payments &amp; Ledger") < html.index("No deposit requested yet")


def test_reservation_editor_does_not_mention_limoanywhere(page):
    lead = LeadFactory(status=Lead.Status.BOOKED)
    ReservationFactory(lead=lead)
    assert "LimoAnywhere" not in page(lead)


# --- pricing block: minimum is locked, hours is the override ---


def _editor_input(html: str, model: str) -> str:
    match = re.search(rf"<input[^>]*{re.escape(model)}[^>]*>", html)
    assert match, f"no input bound to {model}"
    return match.group(0)


def test_editor_locks_min_hours_and_frees_override_hours(page):
    html = page(LeadFactory())
    assert "readonly" in _editor_input(html, 'x-model.number="draft.minHours"')
    assert "Override hours" in html
    assert 'x-model.number="draft.hours"' in html
    assert ':readonly="draft.tripType' not in html


def test_editor_rate_and_gratuity_inputs_paint_no_background_of_their_own(page):
    """Dark mode: the wrapper is bg-surface; an inner input with the browser default
    background renders as a light box inside a dark frame."""
    html = page(LeadFactory())
    for model in ('x-model.number="draft.rate"', 'x-model.number="draft.gratuityPct"'):
        assert "bg-transparent" in _editor_input(html, model)


# --- the editor's airline picker is fed from context, active carriers only ---


def test_airline_options_offer_active_carriers_only(client):
    """The editor's airline picker (Task 4) reads this context; retired carriers must not
    be offered for new stops."""
    from apps.addresses.factories import AirlineFactory
    from apps.addresses.models import Airline

    AirlineFactory(iata="ZZ", name="Retired Air", is_active=False)
    client.force_login(UserFactory())
    resp = client.get(reverse("lead_detail", args=[LeadFactory().pk]))
    options = list(resp.context["airline_options"])
    united = Airline.objects.get(iata="UA")
    assert (united.pk, "UA - United Airlines") in options
    assert all(label != "ZZ - Retired Air" for _, label in options)


def test_private_airline_id_context_feeds_the_editors_verify_gate(page):
    """`quoteWorkspace()` needs the seeded Private carrier's pk client-side to gate its
    Verify button the same way `Stop.verify_available` gates it server-side (2026-08-29
    §3) — the airline picker alone only gives a label, not which row is Private."""
    from apps.addresses.models import Airline

    private = Airline.objects.get(iata="N")
    html = page(LeadFactory())
    assert f"privateAirlineId: {private.pk}" in html


def test_editor_renders_the_flight_row_for_airport_stops(page, settings):
    settings.AVIATIONSTACK_API_KEY = "k"
    html = page(LeadFactory())
    assert 'x-show="s.airport"' in html
    assert 'x-model="s.flight"' in html
    assert "initTomSelects($el)" in html
    assert 'x-text="s.airportCode"' in html
    assert "flightVerifyComingSoon" not in html
    assert "UA - United Airlines</option>" in html
    # the middle-stop direction toggle and the Verify → pill pair
    assert "s.direction = 'arrival'" in html and "s.direction = 'departing'" not in html
    assert "s.direction = 'departure'" in html
    assert '@click="verifyStop(i)"' in html
    assert ':disabled="!canVerify(i)"' in html
    # x-text is evaluated even while x-show hides the element, so verifyPill(i) must be
    # guarded here — an unguarded ".label" throws on first render (no flight verified yet)
    # and kills the whole Alpine component.
    assert "x-text=\"verifyPill(i) ? verifyPill(i).label : ''\"" in html


def test_editor_hides_verify_when_not_configured(page, settings):
    settings.AVIATIONSTACK_API_KEY = ""
    html = page(LeadFactory())
    assert "verifyStop(i)" not in html
    assert "s.direction = 'arrival'" in html  # the toggle stays: direction is data, not a lookup


def test_editor_verify_button_is_gated_on_scheduled_service(page, settings):
    """A stop's airport can lack scheduled service (Andrews, Manassas, ...) even though it
    has a real 3-char IATA code — the button's x-show must check the draft's
    hasScheduledService flag, not just the code length (spec 2026-08-29 finding 2)."""
    settings.AVIATIONSTACK_API_KEY = "k"
    html = page(LeadFactory())
    assert "s.hasScheduledService" in html


# --- the route loop shows the flight on an airport stop ---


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


def _verified(stop, **over):
    """Link `stop` to a cached, verified aviationstack row."""
    from datetime import datetime

    from apps.reservations.factories import FlightFactory

    kwargs = dict(
        airline=stop.airline,
        airport=stop.airport,
        flight_number=stop.flight_number,
        flight_date=stop.reservation.pickup_date,
        direction=stop.flight_direction or "arrival",
        scheduled_at=datetime(2026, 10, 15, 21, 35, tzinfo=UTC),
        terminal="C",
    )
    kwargs.update(over)
    stop.flight = FlightFactory(**kwargs)
    stop.save()
    return stop.flight


def test_workspace_card_shows_the_flight_on_an_airport_stop(page):
    lead = LeadFactory()
    _with_flight(ReservationFactory(lead=lead))
    html = page(lead)
    assert "✈ UA 123" not in html  # the plain text is gone; the pill replaces it
    assert "ti-plane-arrival" in html and "UA 123" in html
    assert "chip-gold" in html  # unverified → gold pill


def test_workspace_card_shows_the_verified_pill_with_the_airport_local_time(page):
    from datetime import date

    lead = LeadFactory()
    res = ReservationFactory(lead=lead, pickup_date=date(2026, 10, 15))
    _verified(_with_flight(res))
    html = page(lead)
    assert "UA 123 · Lands 17:35 EDT" in html
    assert "chip-ok" in html
    assert 'title="Arrives 17:35 EDT · Terminal C' in html


def _wrong_way(stop):
    """Link `stop` to a not-found arrival whose departure from the same airport exists."""
    from datetime import datetime

    from apps.reservations.factories import FlightFactory
    from apps.reservations.models import Flight

    mine = _verified(stop, status=Flight.Status.NOT_FOUND, scheduled_at=None, terminal="")
    mine.record_opposite(
        FlightFactory(
            airline=stop.airline,
            airport=stop.airport,
            flight_number=stop.flight_number,
            flight_date=stop.reservation.pickup_date,
            direction="departure",
            scheduled_at=datetime(2026, 10, 15, 21, 35, tzinfo=UTC),
        )
    )
    return mine


def test_workspace_card_shows_a_wrong_direction_flight_as_an_amber_pill(page):
    """Feedback A7: the card draws the new state as an amber chip with its label; the
    warning sentence stays in the tooltip, with no warning line of its own."""
    from datetime import date

    lead = LeadFactory()
    res = ReservationFactory(lead=lead, pickup_date=date(2026, 10, 15))
    _wrong_way(_with_flight(res))
    html = page(lead)
    at = html.index("UA 123 · Departs IAD 17:35 EDT")
    chip = html[html.rindex("<span", 0, at) : at]
    assert "chip-warn" in chip and "ti-alert-triangle" in chip
    warning = "UA 123 departs from IAD at 17:35 EDT."
    assert f'title="{warning}' in chip
    assert f">{warning}" not in html, "no warning line on the card"


def test_board_pill_shows_a_wrong_direction_flight_compact():
    from datetime import date

    from django.template.loader import render_to_string

    res = ReservationFactory(pickup_date=date(2026, 10, 15))
    stop = _with_flight(res)
    _wrong_way(stop)
    html = render_to_string(
        "components/flight_pill.html", {"stop": stop, "compact": 1, "dispatch": 1}
    )
    assert "UA 123 · Departs IAD 17:35<" in html
    assert "chip-warn" in html


def test_workspace_card_rollup_chip(page):
    from datetime import date

    lead = LeadFactory()
    res = ReservationFactory(lead=lead, pickup_date=date(2026, 10, 15))
    stop = _with_flight(res)
    html = page(lead)
    assert "Verify flight" in html
    assert f"reservation-edit', {{ id: {res.pk} }}" in html.split("Verify flight")[0][-500:]
    _verified(stop)
    html = page(lead)
    assert "Flight verified" in html and "ti-circle-check" in html


def test_staff_pages_carry_the_verify_url_and_flag(page, settings):
    settings.AVIATIONSTACK_API_KEY = "k"
    html = page(LeadFactory())
    assert '<meta name="flight-verify-url" content="/portal/reservations/flights/verify/">' in html


def test_card_pill_costs_no_extra_query(page, django_assert_max_num_queries):
    from datetime import date

    lead = LeadFactory()
    for i in range(3):
        # Distinct flight_number per stop — three reservations that all default to the
        # same airport/airline/date/direction would otherwise collide on Flight's
        # uniq_flight_lookup constraint (airline, flight_number, flight_date, airport,
        # direction) trying to create three separate cache rows for "the same" flight.
        res = ReservationFactory(lead=lead, pickup_date=date(2026, 10, 15))
        _verified(_with_flight(res, number=str(100 + i)))
    baseline_lead = LeadFactory()
    for _ in range(3):
        ReservationFactory(lead=baseline_lead, pickup_date=date(2026, 10, 15))
    from django.db import connection
    from django.test.utils import CaptureQueriesContext

    with CaptureQueriesContext(connection) as plain:
        page(baseline_lead)
    with CaptureQueriesContext(connection) as with_flights:
        page(lead)
    assert len(with_flights) <= len(plain)
