"""Stop types on every customer and affiliate surface (APC-143): a trip that goes Dulles,
drops one passenger at the Hay-Adams, waits at Le Diplomate, then drops the rest at home
reads that way everywhere, never by loop position."""

from datetime import date, time
from decimal import Decimal

import pytest
from django.urls import reverse
from django.utils import timezone

from apps.contacts.factories import ContactFactory
from apps.leads import services as lead_services
from apps.leads.factories import LeadFactory
from apps.leads.models import Lead
from apps.reservations.factories import ReservationFactory
from apps.reservations.models import Stop

pytestmark = pytest.mark.django_db

ROUTE = ["Dulles", "Hay-Adams", "Le Diplomate", "Home"]


def _trip(**kwargs):
    kwargs.setdefault("pickup_date", date(2026, 8, 26))
    kwargs.setdefault("pickup_time", time(16, 0))
    kwargs.setdefault("pickup_timezone", "America/New_York")
    trip = ReservationFactory(stops=ROUTE, **kwargs)
    Stop.objects.filter(reservation=trip, sequence=1).update(stop_type="dropoff")
    return trip


def _sheet(name):
    from apps.messaging import rendering

    trip = _trip()
    return rendering.block(name, {"trip": trip, "stops": list(trip.ordered_stops)})


def test_the_trip_sheet_names_each_stops_type():
    block = _sheet("trip_sheet")
    assert "1. Pickup: Dulles" in block.text
    assert "2. Drop-off: Hay-Adams" in block.text
    assert "3. Stop: Le Diplomate" in block.text
    assert "4. Drop-off: Home" in block.text
    assert "Drop-off: Hay-Adams" in block.html and "Stop: Le Diplomate" in block.html


def test_the_cancelled_trip_sheet_names_each_stops_type():
    block = _sheet("cancelled_trip_sheet")
    assert "2. Drop-off: Hay-Adams" in block.text
    assert "3. Stop: Le Diplomate" in block.text
    assert "2. Drop-off: Hay-Adams" in block.html


def test_route_text_labels_the_stops_between_the_ends():
    from apps.reservations.services import trip_sheet_context, trip_sheet_text

    trip = _trip()
    assert trip_sheet_context(trip)["routing"] == [
        "Dulles",
        "Drop-off: Hay-Adams",
        "Stop: Le Diplomate",
        "Home",
    ]
    assert "Route: Dulles → Drop-off: Hay-Adams → Stop: Le Diplomate → Home" in (
        trip_sheet_text(trip)
    )


def test_the_touchpoint_route_labels_the_stops_between_the_ends():
    from apps.messaging.touchpoint_templates import _trip_context

    assert _trip_context(_trip())["trip_routing"] == (
        "Dulles → Drop-off: Hay-Adams → Stop: Le Diplomate → Home"
    )


def test_the_quote_page_names_each_stops_type(client):
    lead = LeadFactory(
        status=Lead.Status.QUOTED,
        contact=ContactFactory(email="rider@example.com"),
        quote_expires_at=timezone.now() + timezone.timedelta(days=10),
    )
    # A trip still ahead: the link of one long past has expired (`Lead.link_expired`).
    ahead = timezone.localdate() + timezone.timedelta(days=30)
    _trip(lead=lead, rate=Decimal("185.00"), pickup_date=ahead)
    from apps.payments.factories import PaymentPlanFactory

    PaymentPlanFactory(lead=lead, quote_total=Decimal("185.00"), deposit_pct=50)
    body = client.get(
        reverse("quote_page", args=[lead_services.make_deposit_token(lead)])
    ).content.decode()
    import re

    assert re.findall(r'<div class="kind">([\w-]+)</div>', body) == [
        "Pickup",
        "Drop-off",
        "Stop",
        "Drop-off",
    ]


def test_the_customer_trip_page_names_each_stops_type():
    from apps.customers import trip_detail

    trip = _trip()
    rows = trip_detail._itinerary(trip, list(trip.ordered_stops), "EDT")
    assert [row["detail"].split(" ")[0].rstrip(".") for row in rows] == [
        "Pickup",
        "Drop-off",
        "Stop",
        "Drop-off",
    ]


def test_the_driver_page_names_each_stops_type():
    from apps.dispatch.driver_link_views import _stop_dicts

    trip = _trip()
    rows = _stop_dicts(trip, list(trip.ordered_stops), "")
    assert [row["kind"] for row in rows] == ["Pickup", "Drop-off", "Stop", "Drop-off"]
