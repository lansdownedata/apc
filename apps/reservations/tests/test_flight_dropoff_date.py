"""A departing flight at the drop-off is looked up on the drop-off's day, not the pickup's.

An 11 PM pickup to Dulles for a 6 AM flight drops off the next morning; looking that
flight up on the pickup date finds yesterday's departure (or nothing).
"""

from datetime import date, time
from decimal import Decimal

import pytest

from apps.addresses.factories import AirlineFactory, AirportFactory
from apps.leads.tests.test_reservation_editor_ui import _NAMED, _run, _trip
from apps.reservations.factories import FlightFactory, ReservationFactory
from apps.reservations.flights import link_flights, link_stop
from apps.reservations.models import FlightDirection

pytestmark = pytest.mark.django_db

PICKUP_DAY = date(2027, 1, 10)
NEXT_DAY = date(2027, 1, 11)


@pytest.fixture
def iad():
    return AirportFactory(iata="IAD", timezone="America/New_York")


@pytest.fixture
def united():
    return AirlineFactory(iata="UA", name="United Airlines")


# --- the drop-off's day ------------------------------------------------------------------


@pytest.mark.parametrize(
    "fields,expected",
    [
        ({"pickup_time": time(9, 0)}, PICKUP_DAY),
        ({"pickup_time": time(23, 0), "dropoff_date": NEXT_DAY}, NEXT_DAY),
        ({"pickup_time": time(23, 30), "dropoff_time": time(0, 30)}, NEXT_DAY),
        ({"pickup_time": time(9, 0), "dropoff_time": time(10, 0)}, PICKUP_DAY),
        ({"pickup_time": time(22, 0), "hours": Decimal("4")}, NEXT_DAY),
        ({"pickup_time": None}, PICKUP_DAY),
    ],
)
def test_dropoff_day(fields, expected):
    trip = ReservationFactory(pickup_date=PICKUP_DAY, **fields)
    assert trip.dropoff_day == expected


def test_no_pickup_date_has_no_dropoff_day():
    assert ReservationFactory(pickup_date=None).dropoff_day is None


# --- the drawer's Refresh payload --------------------------------------------------------


def _overnight_to_the_airport(iad, united):
    trip = ReservationFactory(
        pickup_date=PICKUP_DAY,
        pickup_time=time(23, 30),
        dropoff_date=NEXT_DAY,
        dropoff_time=time(0, 30),
        stops=["Hotel", "IAD"],
    )
    pickup, dropoff = trip.stops.order_by("sequence")
    dropoff.airport, dropoff.airline, dropoff.flight_number = iad, united, "918"
    dropoff.flight_direction = FlightDirection.DEPARTURE
    dropoff.save()
    return trip, pickup, dropoff


def test_a_departure_at_the_drop_off_is_verified_on_the_drop_off_day(iad, united):
    _, _, dropoff = _overnight_to_the_airport(iad, united)
    assert dropoff.flight_verify_payload["date"] == NEXT_DAY.isoformat()


def test_an_arrival_at_the_pickup_stays_on_the_pickup_day(iad, united):
    _, pickup, _ = _overnight_to_the_airport(iad, united)
    pickup.airport, pickup.airline, pickup.flight_number = iad, united, "919"
    pickup.flight_direction = FlightDirection.ARRIVAL
    pickup.save()
    assert pickup.flight_verify_payload["date"] == PICKUP_DAY.isoformat()


def test_the_drawer_links_a_drop_off_departure_verified_on_its_own_day(iad, united):
    _, _, dropoff = _overnight_to_the_airport(iad, united)
    row = FlightFactory(
        airline=united,
        flight_number="918",
        airport=iad,
        direction=FlightDirection.DEPARTURE,
        flight_date=NEXT_DAY,
    )
    link_stop(dropoff.pk, row)
    dropoff.refresh_from_db()
    assert dropoff.flight_id == row.pk


# --- the save path ----------------------------------------------------------------------


def test_link_flights_keys_the_last_departure_on_the_drop_off_day(iad, united):
    right = FlightFactory(
        airline=united,
        flight_number="918",
        airport=iad,
        direction=FlightDirection.DEPARTURE,
        flight_date=NEXT_DAY,
    )
    FlightFactory(
        airline=united,
        flight_number="918",
        airport=iad,
        direction=FlightDirection.DEPARTURE,
        flight_date=PICKUP_DAY,
    )
    stops = [
        {"address": "Hotel"},
        {
            "airport_id": iad.pk,
            "airline_id": united.pk,
            "flight_number": "918",
            "flight_direction": "departure",
        },
    ]
    link_flights(stops, PICKUP_DAY, dropoff_date=NEXT_DAY)
    assert stops[1]["flight_id"] == right.pk


def test_link_flights_without_a_drop_off_day_uses_the_pickup_day(iad, united):
    row = FlightFactory(
        airline=united,
        flight_number="918",
        airport=iad,
        direction=FlightDirection.DEPARTURE,
        flight_date=PICKUP_DAY,
    )
    stops = [
        {"address": "Hotel"},
        {
            "airport_id": iad.pk,
            "airline_id": united.pk,
            "flight_number": "918",
            "flight_direction": "departure",
        },
    ]
    link_flights(stops, PICKUP_DAY)
    assert stops[1]["flight_id"] == row.pk


# --- the editor --------------------------------------------------------------------------


def test_the_editor_verifies_a_drop_off_departure_on_the_drop_off_day():
    out = _run(
        """
      ctx.verifyFlight = async (payload) => { calls.posted = payload; return null; };
      const ed = make({ vehicles: [], reservations: ["""
        + _trip(
            passengerList=_NAMED,
            date="2099-01-10",
            time="23:30",
            dropoffDate="2099-01-11",
            dropoffTime="00:30",
            stops=[{"address": "Hotel"}, {"address": "IAD"}],
        )
        + """] });
      ed.editReservation(7);
      const s = ed.draft.stops[1];
      s.airport = "1"; s.airline = "5"; s.flight = "918"; s.hasScheduledService = true;
      out.keyDate = ed.flightKey(1).split("|")[4];
      out.pickupKeyDate = ed.flightKey(0).split("|")[4];
      await ed.verifyStop(1);
      out.posted = calls.posted && calls.posted.date;
    """
    )
    assert out["keyDate"] == "2099-01-11"
    assert out["pickupKeyDate"] == "2099-01-10"
    assert out["posted"] == "2099-01-11"
