"""Fixtures for the trip import tests (APC-144). LocationIQ is never called."""

from decimal import Decimal

import pytest

from apps.imports import trips
from apps.integrations import geocoding
from apps.leads.factories import LeadFactory, VehicleTypeFactory

from .trip_helpers import PLACES


@pytest.fixture(autouse=True)
def _no_pause(monkeypatch):
    monkeypatch.setattr(trips, "LOOKUP_SPACING", 0)


@pytest.fixture
def lookups(monkeypatch):
    """The fake LocationIQ: PLACES answer, anything else is not found. Records each query;
    every drive takes 30 minutes."""
    calls = []

    def fake(query, *, timeout=None):
        calls.append(query)
        try:
            return PLACES[query.lower()]
        except KeyError:
            raise geocoding.GeocodeError("no match") from None

    monkeypatch.setattr(trips.geocoding, "geocode_us", fake)
    monkeypatch.setattr(trips.geocoding, "drive_seconds", lambda *a, **k: 1800)
    return calls


@pytest.fixture
def sedan():
    return VehicleTypeFactory(
        name="Sedan",
        capacity=3,
        rate=Decimal("100"),
        transfer_min_hours=Decimal("1"),
        hourly_min_hours=Decimal("3"),
        travel_hours=Decimal("0.5"),
        garage_hours=Decimal("0.25"),
    )


@pytest.fixture
def lead():
    return LeadFactory()
