"""`{quote_breakdown}` follows the same display rule as the quote page (spec 2026-09-05 §4).

The message and the page describe the same money. If one itemises and the other doesn't, the
customer is reconciling two documents.
"""

from decimal import Decimal

import pytest

from apps.leads.factories import LeadFactory
from apps.messaging.touchpoint_templates import build_context
from apps.reservations.factories import ReservationFactory

pytestmark = pytest.mark.django_db


def _breakdown(**res_kwargs):
    lead = LeadFactory()
    ReservationFactory(lead=lead, rate=Decimal("1538.50"), hours=Decimal("1"), **res_kwargs)
    return build_context(lead)["quote_breakdown"]


def test_a_flat_price_is_one_number():
    text = _breakdown()

    assert "$1,538.50" in text
    assert "Gratuity" not in text
    assert "Base fare" not in text


def test_gratuity_is_broken_out():
    text = _breakdown(gratuity_pct=Decimal("20"))

    assert "Base fare" in text
    assert "Gratuity (20%)" in text
    assert "$1,846.20" in text


def test_a_discount_is_broken_out_and_signed():
    text = _breakdown(discount_flat=Decimal("50"))

    assert "Discount" in text
    assert "-$50.00" in text


def test_the_message_never_carries_our_cost():
    text = _breakdown(affiliate_cost=Decimal("1000"), cost_ratio_pct=Decimal("65"))

    assert "1,000.00" not in text
    assert "65%" not in text


def test_the_breakdown_has_no_em_dash():
    assert "\u2014" not in _breakdown(gratuity_pct=Decimal("20"))


def test_a_breakdown_with_no_pickup_has_no_em_dash():
    assert "\u2014" not in _breakdown(pickup_date=None, pickup_time=None)


def test_each_line_carries_its_trips_zone():
    """A customer in another zone must never be left guessing which clock a time is on."""
    from datetime import date, time

    lead = LeadFactory()
    ReservationFactory(
        lead=lead,
        pickup_date=date(2027, 1, 15),
        pickup_time=time(9, 0),
        pickup_timezone="America/New_York",
    )
    ReservationFactory(
        lead=lead,
        pickup_date=date(2027, 1, 18),
        pickup_time=time(17, 30),
        pickup_timezone="America/Los_Angeles",
    )

    lines = build_context(lead)["quote_breakdown"].splitlines()

    assert lines[0].startswith("Jan 15 · 9:00 AM EST · ")
    assert lines[1].startswith("Jan 18 · 5:30 PM PST · ")
