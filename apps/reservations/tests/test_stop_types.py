"""Stop types (APC-143): every stop is a Pickup, a Drop-off or a Stop. The first stop is
always a Pickup and the last always a Drop-off; the ones between can be any of the three."""

import pytest
from django.db import connection
from django.db.migrations.executor import MigrationExecutor

from apps.reservations.factories import ReservationFactory
from apps.reservations.models import Reservation, Stop, position_type

pytestmark = pytest.mark.django_db


def _types(reservation) -> list[str]:
    return list(reservation.stops.order_by("sequence").values_list("stop_type", flat=True))


@pytest.mark.parametrize(
    ("index", "count", "expected"),
    [(0, 2, "pickup"), (1, 2, "dropoff"), (1, 3, "stop"), (2, 3, "dropoff"), (0, 1, "pickup")],
)
def test_position_type_reads_the_ends_as_pickup_and_dropoff(index, count, expected):
    assert position_type(index, count) == expected


def test_the_three_types_and_their_labels():
    assert [(c.value, c.label) for c in Stop.StopType] == [
        ("pickup", "Pickup"),
        ("dropoff", "Drop-off"),
        ("stop", "Stop"),
    ]


def test_factory_trips_get_types_by_position():
    assert _types(ReservationFactory()) == ["pickup", "dropoff"]
    assert _types(ReservationFactory(stops=["A", "B", "C"])) == ["pickup", "stop", "dropoff"]


BEFORE = [("reservations", "0040_travel_garage_hours")]


@pytest.mark.django_db(transaction=True, serialized_rollback=True)
def test_the_migration_backfills_types_by_position_and_reverses(restore_seeded_rows):
    two = ReservationFactory(stops=["A", "B"])
    four = ReservationFactory(stops=["A", "B", "C", "D"])
    executor = MigrationExecutor(connection)
    executor.migrate(BEFORE)

    executor = MigrationExecutor(connection)
    executor.migrate(executor.loader.graph.leaf_nodes())

    assert _types(two) == ["pickup", "dropoff"]
    assert _types(four) == ["pickup", "stop", "stop", "dropoff"]


# --- the draft rules ------------------------------------------------------------------


def _payload(*stops, trip_type="hourly"):
    return {
        "tripType": trip_type,
        "date": "2026-07-04",
        "time": "15:00",
        "pax": 2,
        "rate": 185,
        "hours": 4,
        "minHours": 0,
        "stops": list(stops),
    }


def _stop(address, kind=None, **extra):
    row = {"address": address, "note": ""}
    if kind is not None:
        row["type"] = kind
    row.update(extra)
    return row


def _parsed_types(payload) -> list[str]:
    from apps.reservations import drafts

    return [s["stop_type"] for s in drafts.parse_draft(payload)["stops"]]


def test_untyped_payload_gets_types_by_position():
    """The public widget, the customer form, farm-in and an editor tab opened before this
    shipped all post stops without a type."""
    assert _parsed_types(_payload(_stop("A"), _stop("B"), _stop("C"))) == [
        "pickup",
        "stop",
        "dropoff",
    ]


def test_typed_middle_rows_are_kept():
    payload = _payload(
        _stop("Dulles", "pickup"),
        _stop("Hay-Adams", "dropoff"),
        _stop("Le Diplomate", "stop"),
        _stop("Office", "dropoff"),
        _stop("Home", "dropoff"),
    )
    assert _parsed_types(payload) == ["pickup", "dropoff", "stop", "dropoff", "dropoff"]


def test_a_middle_pickup_is_allowed():
    payload = _payload(_stop("A", "pickup"), _stop("B", "pickup"), _stop("C", "dropoff"))
    assert _parsed_types(payload) == ["pickup", "pickup", "dropoff"]


@pytest.mark.parametrize(
    "kinds", [("stop", "dropoff"), ("dropoff", "dropoff"), ("pickup", "pickup"), ("pickup", "stop")]
)
def test_ends_must_be_pickup_and_dropoff(kinds):
    from apps.reservations import drafts

    payload = _payload(_stop("A", kinds[0]), _stop("B", kinds[1]))
    with pytest.raises(drafts.DraftError, match="starts with a pickup and ends with a drop-off"):
        drafts.parse_draft(payload)


def test_unknown_type_is_refused():
    from apps.reservations import drafts

    payload = _payload(_stop("A", "pickup"), _stop("B", "lunch"), _stop("C", "dropoff"))
    with pytest.raises(drafts.DraftError, match="unknown stop type"):
        drafts.parse_draft(payload)


def test_middle_direction_defaults_from_type(airport_pk):
    from apps.reservations import drafts

    payload = _payload(
        _stop("A", "pickup"),
        _stop("IAD", "dropoff", airport=airport_pk),
        _stop("DCA", "pickup", airport=airport_pk),
        _stop("BWI", "stop", airport=airport_pk),
        _stop("IAD", "dropoff", airport=airport_pk, direction="arrival"),
        _stop("Z", "dropoff"),
    )
    directions = [s["flight_direction"] for s in drafts.parse_draft(payload)["stops"]]
    assert directions == ["", "departure", "arrival", "", "arrival", ""]


def test_the_ends_keep_their_forced_direction(airport_pk):
    from apps.reservations import drafts

    payload = _payload(
        _stop("IAD", "pickup", airport=airport_pk, direction="departure"),
        _stop("DCA", "dropoff", airport=airport_pk, direction="arrival"),
    )
    directions = [s["flight_direction"] for s in drafts.parse_draft(payload)["stops"]]
    assert directions == ["arrival", "departure"]


def test_saving_a_draft_stores_each_type():
    from apps.leads.factories import LeadFactory
    from apps.reservations import drafts

    payload = _payload(
        _stop("A", "pickup"), _stop("B", "dropoff"), _stop("C", "stop"), _stop("D", "dropoff")
    )
    trip = drafts.save_reservation_from_draft(LeadFactory(), payload)
    assert _types(trip) == ["pickup", "dropoff", "stop", "dropoff"]


@pytest.fixture
def airport_pk():
    from apps.addresses.factories import AirportFactory

    return AirportFactory().pk


# --- every other writer -------------------------------------------------------------


def _typed_trip(*kinds):
    trip = ReservationFactory(stops=[])
    for i, kind in enumerate(kinds):
        Stop.objects.create(reservation=trip, sequence=i, address=f"S{i}", stop_type=kind)
    return trip


def test_reverse_swaps_pickups_and_dropoffs_and_keeps_stops():
    """Coming back, where a passenger was dropped is where they are picked up."""
    from apps.reservations.routing import reverse_route

    trip = _typed_trip("pickup", "dropoff", "stop", "dropoff")
    reverse_route(trip)
    rows = list(trip.stops.order_by("sequence").values_list("address", "stop_type"))
    assert rows == [("S3", "pickup"), ("S2", "stop"), ("S1", "pickup"), ("S0", "dropoff")]


def test_reverse_swaps_a_middle_pickup_and_dropoff():
    from apps.reservations.routing import reverse_route

    trip = _typed_trip("pickup", "pickup", "dropoff", "dropoff")
    reverse_route(trip)
    assert _types(trip) == ["pickup", "pickup", "dropoff", "dropoff"]
    assert list(trip.stops.order_by("sequence").values_list("address", flat=True)) == [
        "S3",
        "S2",
        "S1",
        "S0",
    ]


def test_a_clone_copies_each_stop_type():
    from apps.reservations import groups

    trip = _typed_trip("pickup", "dropoff", "stop", "dropoff")
    clone = groups.clone_reservation(trip, sort_order=1)
    assert _types(clone) == ["pickup", "dropoff", "stop", "dropoff"]


def test_a_public_booking_types_its_stops_by_position():
    from apps.public.services import create_lead_from_booking

    lead = create_lead_from_booking(
        {
            "name": "Jane Rider",
            "email": "jane@example.com",
            "stops": [{"address": "A"}, {"address": "B"}, {"address": "C"}],
        }
    )
    assert _types(lead.reservations.get()) == ["pickup", "stop", "dropoff"]


def test_a_customer_request_types_its_stops_by_position():
    from apps.contacts.factories import ContactFactory
    from apps.customers.factories import CustomerAccountFactory
    from apps.customers.requests import request_trip

    account = CustomerAccountFactory(contact=ContactFactory(phone="+17035550188"))
    lead = request_trip(
        account,
        {
            "trip_type": "transfer",
            "passengers": 1,
            "rider": "me",
            "stops": [{"address": "A"}, {"address": "B"}, {"address": "C"}],
        },
    )
    assert _types(lead.reservations.get()) == ["pickup", "stop", "dropoff"]


# --- the read side --------------------------------------------------------------------


def test_route_position_is_the_type_without_reading_the_route(django_assert_num_queries):
    trip = _typed_trip("pickup", "dropoff", "stop", "dropoff")
    stops = list(Stop.objects.filter(reservation=trip).order_by("sequence"))
    with django_assert_num_queries(0):
        assert [s.route_position for s in stops] == ["pickup", "dropoff", "stop", "dropoff"]


def _wrong_way(direction):
    """A not-found row told the flight moves the other way at this airport."""
    from apps.reservations.factories import FlightFactory
    from apps.reservations.models import Flight

    return FlightFactory(
        direction=direction,
        status=Flight.Status.NOT_FOUND,
        raw={Flight.OPPOSITE_KEY: {"flight_id": None, "at": ""}},
    )


def test_a_pickup_meeting_its_arrival_is_worded_as_a_pickup():
    pill = _wrong_way("arrival").pill(position="pickup")
    assert pill["warning"].endswith("This stop is a pickup, which expects an arriving flight.")


def test_a_middle_pickup_set_to_departing_is_worded_by_its_direction():
    """Staff flipped the side on a middle row: its type no longer says what it expects."""
    pill = _wrong_way("departure").pill(position="pickup")
    assert pill["warning"].endswith("This stop is set to Departing.")


def test_a_dropoff_set_to_arriving_is_worded_by_its_direction():
    pill = _wrong_way("arrival").pill(position="dropoff")
    assert pill["warning"].endswith("This stop is set to Arriving.")


def test_the_editor_draft_carries_each_type():
    from apps.reservations.editor import reservation_draft

    trip = _typed_trip("pickup", "dropoff", "stop", "dropoff")
    assert [s["type"] for s in reservation_draft(trip)["stops"]] == [
        "pickup",
        "dropoff",
        "stop",
        "dropoff",
    ]


def test_a_type_change_is_a_trip_sheet_change():
    """The affiliate and the customer confirm the route; a new drop-off is part of it."""
    from apps.reservations.services import sheet_signature

    trip = _typed_trip("pickup", "stop", "dropoff")
    before = sheet_signature(trip)
    Stop.objects.filter(reservation=trip, sequence=1).update(stop_type="dropoff")
    assert sheet_signature(trip) != before


# --- admin: the ends stay Pickup and Drop-off (follow-up) ------------------------------


def _admin_stops(res, rows):
    from django.forms import inlineformset_factory

    from apps.reservations.admin import StopInlineFormSet

    formset_class = inlineformset_factory(
        Reservation,
        Stop,
        formset=StopInlineFormSet,
        fields=["sequence", "stop_type", "address"],
        extra=0,
    )
    data = {
        "stops-TOTAL_FORMS": str(len(rows)),
        "stops-INITIAL_FORMS": "0",
        "stops-MIN_NUM_FORMS": "0",
        "stops-MAX_NUM_FORMS": "1000",
    }
    for i, (seq, kind, address) in enumerate(rows):
        data |= {f"stops-{i}-sequence": seq, f"stops-{i}-stop_type": kind}
        data[f"stops-{i}-address"] = address
    return formset_class(data, instance=res, prefix="stops")


@pytest.mark.django_db
def test_admin_refuses_stops_whose_ends_are_not_pickup_and_dropoff():
    res = ReservationFactory(stops=[])
    formset = _admin_stops(res, [(0, "pickup", "A"), (1, "stop", "B"), (2, "stop", "C")])
    assert not formset.is_valid()
    assert "A trip starts with a pickup and ends with a drop-off." in formset.non_form_errors()


@pytest.mark.django_db
def test_admin_accepts_typed_ends_in_any_row_order():
    res = ReservationFactory(stops=[])
    formset = _admin_stops(res, [(2, "dropoff", "C"), (0, "pickup", "A"), (1, "dropoff", "B")])
    assert formset.is_valid(), formset.non_form_errors()


def test_reverse_moves_a_middle_airport_stop_off_its_old_types_default_side():
    """Follow-up: a middle drop-off at an airport catching a departure (its type's side)
    becomes a pickup meeting an arrival; a side staff set against the type stays."""
    from apps.addresses.factories import AirportFactory
    from apps.reservations.routing import reverse_route

    iad = AirportFactory(iata="IAD", timezone="America/New_York")
    trip = _typed_trip("pickup", "dropoff", "pickup", "dropoff")
    trip.stops.filter(sequence=1).update(airport=iad, flight_direction="departure")
    trip.stops.filter(sequence=2).update(airport=iad, flight_direction="departure")
    reverse_route(trip)
    rows = list(
        trip.stops.order_by("sequence").values_list("address", "stop_type", "flight_direction")
    )
    assert rows[1:3] == [("S2", "dropoff", "departure"), ("S1", "pickup", "arrival")]
