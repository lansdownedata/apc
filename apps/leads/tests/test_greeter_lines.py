"""Greeters on the public quote page (spec 2026-12-11, "Other flows"): each order-level
greeter is its own line after the trips, with its date in its own zone, so the lines add up
to the total shown. The person (name and mobile) shows on a booked order only."""

import html
from datetime import date, time
from decimal import Decimal

import pytest
from django.urls import reverse
from django.utils import timezone

from apps.leads import services as lead_services
from apps.leads.factories import LeadFactory
from apps.leads.models import Lead
from apps.reservations.factories import GreeterFactory, ReservationFactory
from apps.reservations.models import Reservation

pytestmark = pytest.mark.django_db

LA = "America/Los_Angeles"


def _order(status=Lead.Status.QUOTED):
    lead = LeadFactory(status=status)
    trip = ReservationFactory(
        lead=lead,
        rate=Decimal("200"),
        hours=Decimal("2"),
        min_hours=0,
        pickup_date=date(2027, 6, 5),
        pickup_time=time(9, 0),
        pickup_timezone="America/New_York",
    )
    return lead, trip


def _order_greeter(lead, **kw):
    kw.setdefault("amount", Decimal("150"))
    kw.setdefault("service_date", date(2027, 6, 5))
    kw.setdefault("start_time", time(14, 0))
    kw.setdefault("timezone", LA)
    kw.setdefault("mobile", "+12025550142")
    return GreeterFactory(order_level=True, lead=lead, **kw)


def _page(lead):
    from django.test import Client

    token = lead_services.make_deposit_token(lead)
    response = Client().get(reverse("quote_page", args=[token]))
    assert response.status_code == 200
    return response, html.unescape(response.content.decode())


def test_an_order_greeter_is_its_own_line_and_the_lines_add_up_to_the_total():
    lead, trip = _order()
    _order_greeter(lead)

    response, body = _page(lead)

    [greeter] = response.context["order_greeters"]
    assert greeter.total == Decimal("150.00")
    assert response.context["quote_total"] == trip.line_total + Decimal("150.00")
    assert trip.line_total + greeter.total == response.context["quote_total"]
    assert "Greeter — Jun 5, 2027" in body
    assert "2:00 PM PDT" in body, "its own zone, named"
    assert "$150.00" in body
    assert f"${response.context['quote_total']:,.2f}" in body


def test_an_unbooked_quote_never_shows_the_greeters_person():
    lead, trip = _order()
    _order_greeter(lead)
    GreeterFactory(reservation=trip, lead=lead, first_name="Tomas", last_name="Reyes")

    _, body = _page(lead)

    assert "Ana Diaz" not in body and "Tomas Reyes" not in body
    assert "(202) 555-0142" not in body
    assert "Greeter" in body


def test_a_booked_order_shows_each_greeters_name_and_mobile_beside_its_line():
    lead, trip = _order(Lead.Status.BOOKED)
    _order_greeter(lead)
    GreeterFactory(
        reservation=trip, lead=lead, first_name="Tomas", last_name="Reyes", mobile="+13105550199"
    )
    trip.refresh_extras_total()

    _, body = _page(lead)

    assert "Ana Diaz" in body and "(202) 555-0142" in body, "the order's greeter"
    assert "Tomas Reyes" in body and "(310) 555-0199" in body, "the trip's greeter"


def test_a_refunded_greeter_is_gone_a_kept_one_says_cancelled_and_a_free_one_is_left_off():
    lead, trip = _order()
    _order_greeter(
        lead,
        amount=Decimal("80"),
        cancelled_at=timezone.now(),
        revenue_status=Reservation.RevenueStatus.REVERSED,
    )
    _order_greeter(lead, amount=Decimal("60"), cancelled_at=timezone.now())
    _order_greeter(lead, amount=Decimal("0"))

    response, body = _page(lead)

    shown = response.context["order_greeters"]
    assert [g.total for g in shown] == [Decimal("60.00")]
    assert response.context["quote_total"] == trip.line_total + Decimal("60.00")
    assert "$80.00" not in body
    assert "Cancelled" in body
    assert "$0.00" not in body


# --- fix round 1 --------------------------------------------------------------------------


def test_a_cancelled_greeters_person_is_never_shown_even_on_a_booked_order():
    """A cancelled greeter is not coming: naming them as the customer's contact would send
    the customer to someone who isn't there."""
    lead, _ = _order(Lead.Status.BOOKED)
    _order_greeter(lead, cancelled_at=timezone.now())

    _, body = _page(lead)

    assert "Cancelled" in body
    assert "Ana Diaz" not in body and "(202) 555-0142" not in body
    assert "Your greeter" not in body


def test_the_mobile_link_is_normalised_whatever_was_typed():
    lead, _ = _order(Lead.Status.BOOKED)
    _order_greeter(lead, mobile="(202) 555-0142")

    _, body = _page(lead)

    assert 'href="tel:+12025550142"' in body and "(202) 555-0142" in body


def test_a_kept_cancelled_greeters_amount_reads_muted():
    lead, _ = _order()
    _order_greeter(lead, amount=Decimal("60"), cancelled_at=timezone.now())

    response, _ = _page(lead)
    raw = response.content.decode()

    card = raw[raw.index('class="trip-card greeter-card') :]
    card = card[: card.index("</div>\n      </div>")]
    assert "is-cancelled" in card and "$60.00" in card
