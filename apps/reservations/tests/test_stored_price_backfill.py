"""Filling `Reservation.price` on existing trips, and the command that finds one out of step."""

import importlib
from datetime import UTC, datetime
from decimal import Decimal
from io import StringIO

import pytest
from django.core.management import call_command
from django.core.management.base import CommandError

from apps.reservations.factories import ReservationFactory
from apps.reservations.models import Reservation

pytestmark = pytest.mark.django_db

LONG_AGO = datetime(2026, 1, 1, tzinfo=UTC)


def _backfill() -> int:
    module = importlib.import_module("apps.reservations.migrations.0046_backfill_reservation_price")
    return module.backfill(Reservation)


def _unpriced(**fields) -> Reservation:
    """A trip as it stands before the backfill: no price, and last edited long ago."""
    trip = ReservationFactory(**fields)
    Reservation.objects.filter(pk=trip.pk).update(price=0, updated_at=LONG_AGO)
    trip.refresh_from_db()
    return trip


@pytest.mark.parametrize(
    ("fields", "price"),
    [
        ({"rate": "185", "hours": 0, "min_hours": 2}, "370.00"),
        ({"rate": "100", "hours": 3, "travel_hours": "0.5", "garage_hours": "0.33"}, "383.00"),
        (
            {
                "rate": "99.99",
                "hours": 3,
                "travel_hours": "0.5",
                "discount_pct": "12.5",
                "gratuity_pct": 20,
                "overtime_hours": 2,
            },
            None,
        ),
        ({"rate": "100", "hours": 3, "discount_flat": "1000", "overtime_hours": 1}, "0.00"),
        (
            {
                "rate": "100",
                "hours": 1,
                "gratuity_flat": "15",
                "gratuity_pct": 20,
                "overtime_hours": 1,
            },
            "215.00",
        ),
        ({"rate": "0", "hours": 0, "min_hours": 0, "extras_total": "357"}, "357.00"),
        ({"rate": "10", "hours": 1, "extras_total": "-500"}, "0.00"),
    ],
)
def test_the_backfill_matches_the_model(fields, price):
    trip = _unpriced(**{k: Decimal(str(v)) for k, v in fields.items()})
    _backfill()
    trip.refresh_from_db()
    assert trip.price == trip.line_total
    if price is not None:
        assert trip.price == Decimal(price)


def test_the_backfill_leaves_updated_at_alone_and_skips_rows_already_right():
    trip = _unpriced(rate=Decimal("100"))
    ReservationFactory(rate=Decimal("50"))
    assert _backfill() == 1
    trip.refresh_from_db()
    assert (trip.price, trip.updated_at) == (Decimal("100.00"), LONG_AGO)


def _check(*args) -> str:
    out = StringIO()
    call_command("check_trip_prices", *args, stdout=out)
    return out.getvalue()


def test_the_command_passes_when_every_price_matches():
    ReservationFactory.create_batch(2)
    assert "All 2 trip prices match." in _check()


def test_the_command_fails_and_names_the_trip():
    trip = _unpriced(rate=Decimal("100"))
    out = StringIO()
    with pytest.raises(CommandError, match="1 of 1"):
        call_command("check_trip_prices", stdout=out)
    assert f"Trip {trip.pk}: stored 0.00, comes to 100.00" in out.getvalue()
    trip.refresh_from_db()
    assert trip.price == 0


def test_the_command_fixes_only_the_price():
    trip = _unpriced(rate=Decimal("100"))
    assert "Fixed 1 of 1" in _check("--fix")
    trip.refresh_from_db()
    assert (trip.price, trip.updated_at) == (Decimal("100.00"), LONG_AGO)
    assert "All 1 trip prices match." in _check()
