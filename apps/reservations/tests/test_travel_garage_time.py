"""Travel time and garage time (APC-142): hours a vehicle spends getting to and from a job,
charged at the trip's hourly rate as their own price lines, never moving a trip time."""

from decimal import Decimal

import pytest

from apps.leads.factories import VehicleTypeFactory
from apps.reservations.factories import ReservationFactory

pytestmark = pytest.mark.django_db


def test_new_fields_default_to_zero():
    vehicle = VehicleTypeFactory()
    trip = ReservationFactory()
    assert vehicle.travel_hours == 0 and vehicle.garage_hours == 0
    assert trip.travel_hours == 0 and trip.garage_hours == 0


def test_existing_trip_prices_as_before():
    trip = ReservationFactory(rate=185, hours=1)
    trip.refresh_from_db()
    assert trip.line_total == Decimal("185.00")
    assert trip.price_lines() == []
