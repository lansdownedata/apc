"""`{quote_breakdown}` lists an order's own greeters after its trips (spec 2026-12-11, the
quote-summary row of "Other flows"), so the trips and greeters add up to the quote total.
Generated layout, not client copy: no message wording changes. The person never shows in
it; that is `{greeter_info}`'s job."""

from datetime import date, time
from decimal import Decimal

import pytest
from django.utils import timezone

from apps.leads.factories import LeadFactory
from apps.messaging.touchpoint_templates import build_context
from apps.reservations.factories import GreeterFactory, ReservationFactory
from apps.reservations.models import Reservation

pytestmark = pytest.mark.django_db


def _lead():
    lead = LeadFactory()
    ReservationFactory(
        lead=lead,
        rate=Decimal("500"),
        hours=Decimal("1"),
        min_hours=0,
        pickup_date=date(2027, 6, 5),
        pickup_time=time(9, 0),
        pickup_timezone="America/New_York",
    )
    return lead


def _greeter(lead, **kw):
    kw.setdefault("service_date", date(2027, 6, 5))
    kw.setdefault("start_time", time(14, 0))
    kw.setdefault("timezone", "America/Los_Angeles")
    kw.setdefault("amount", Decimal("150"))
    return GreeterFactory(order_level=True, lead=lead, mobile="+12025550142", **kw)


def test_an_order_greeter_follows_the_trips_with_its_own_date_zone_and_price():
    lead = _lead()
    _greeter(lead)

    lines = build_context(lead)["quote_breakdown"].splitlines()

    assert lines[0].startswith("Jun 5 · 9:00 AM EDT · ")
    assert lines[-1] == "Jun 5 · 2:00 PM PDT · Greeter · $150.00"


def test_the_person_is_never_in_the_breakdown():
    lead = _lead()
    _greeter(lead)

    text = build_context(lead)["quote_breakdown"]

    assert "Ana" not in text and "Diaz" not in text and "555" not in text


def test_refunded_and_free_greeters_are_left_off_and_a_kept_one_says_cancelled():
    lead = _lead()
    _greeter(
        lead,
        amount=Decimal("80"),
        cancelled_at=timezone.now(),
        revenue_status=Reservation.RevenueStatus.REVERSED,
    )
    _greeter(lead, amount=Decimal("0"))
    _greeter(lead, amount=Decimal("60"), cancelled_at=timezone.now())

    lines = build_context(lead)["quote_breakdown"].splitlines()

    assert lines[1:] == ["Jun 5 · 2:00 PM PDT · Greeter (cancelled) · $60.00"]


def test_a_greeter_with_no_start_time_shows_its_date_alone():
    lead = _lead()
    _greeter(lead, start_time=None)

    assert build_context(lead)["quote_breakdown"].splitlines()[-1] == "Jun 5 · Greeter · $150.00"
