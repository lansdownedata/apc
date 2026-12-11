from datetime import date, time
from decimal import Decimal

import pytest

from apps.leads.factories import LeadFactory, ServiceTypeFactory, VehicleTypeFactory
from apps.reservations import drafts
from apps.reservations.drafts import DraftError, save_reservation_from_draft
from apps.reservations.editor import reservation_draft
from apps.reservations.factories import ReservationFactory
from apps.reservations.models import Reservation

pytestmark = pytest.mark.django_db


def _payload(**over):
    base = {
        "tripType": "transfer",
        "date": "2026-07-04",
        "time": "15:00",
        "vehicle": "",
        "pax": 3,
        "rate": 185,
        "hours": 1,
        "minHours": 0,
        "stops": [{"address": "Dulles", "note": ""}, {"address": "The Ritz", "note": ""}],
    }
    base.update(over)
    return base


def test_parse_rejects_bad_trip_type():
    with pytest.raises(drafts.DraftError):
        drafts.parse_draft(_payload(tripType="boat"))


def test_parse_rejects_too_few_stops():
    with pytest.raises(drafts.DraftError):
        drafts.parse_draft(_payload(stops=[{"address": "only one"}]))


@pytest.mark.parametrize(
    "stops",
    [
        [{"address": "", "note": ""}, {"address": "", "note": ""}],
        [{"address": "   ", "note": ""}, {"address": "The Ritz", "note": ""}],
        [{"address": "Dulles", "note": ""}, {"address": "", "note": "back door"}],
        [{"address": "Dulles"}, {"address": "Union Station"}, {"name": "The Ritz"}],
    ],
    ids=["both-blank", "blank-pickup", "blank-dropoff", "blank-last-of-three"],
)
def test_parse_rejects_a_pickup_or_drop_off_without_an_address(stops):
    """LEAD-04: two blank stop rows passed the `len(stops) < 2` check, so the editor saved a
    Transfer whose pickup and drop-off both rendered as '—'."""
    with pytest.raises(DraftError, match="needs at least a pickup and a drop-off"):
        drafts.parse_draft(_payload(stops=stops))


def test_editor_save_of_a_trip_with_blank_stops_is_refused(client):
    from django.urls import reverse

    from apps.accounts.factories import UserFactory

    lead = LeadFactory()
    client.force_login(UserFactory())
    payload = _payload(lead_id=lead.pk, stops=[{"address": ""}, {"address": ""}])
    resp = client.post(reverse("reservation_save"), payload, content_type="application/json")
    assert resp.status_code == 400
    assert "needs at least a pickup and a drop-off" in resp.content.decode()
    assert not Reservation.objects.filter(lead=lead).exists()


def test_parse_rejects_negative_money():
    with pytest.raises(drafts.DraftError):
        drafts.parse_draft(_payload(rate=-5))


def test_parse_rejects_bad_date():
    with pytest.raises(drafts.DraftError):
        drafts.parse_draft(_payload(date="Jul 4"))


def test_save_transfer_creates_reservation_with_stops():
    lead = LeadFactory()
    res = drafts.save_reservation_from_draft(lead, _payload())
    assert res.lead == lead
    assert res.line_total == Decimal("185.00")
    assert [s.address for s in res.ordered_stops] == ["Dulles", "The Ritz"]


def test_save_hourly_applies_minimum():
    lead = LeadFactory()
    res = drafts.save_reservation_from_draft(
        lead, _payload(tripType="hourly", hours=0, rate=295, minHours=5)
    )
    assert res.trip_type == Reservation.TripType.HOURLY
    assert res.line_total == Decimal("1475.00")  # no override, so minimum 5 applies


def test_save_multi_stop_orders_stops():
    lead = LeadFactory()
    res = drafts.save_reservation_from_draft(
        lead,
        _payload(stops=[{"address": "A"}, {"address": "B", "note": "photos"}, {"address": "C"}]),
    )
    assert [s.sequence for s in res.ordered_stops] == [0, 1, 2]
    assert res.ordered_stops[1].note == "photos"


def test_save_assigns_vehicle_and_updates_in_place():
    lead = LeadFactory()
    veh = VehicleTypeFactory(name="Sprinter Van")
    service = ServiceTypeFactory(name="Renamed Service")
    res = drafts.save_reservation_from_draft(lead, _payload(vehicle=veh.pk))
    assert res.vehicle == veh
    again = drafts.save_reservation_from_draft(
        lead, _payload(serviceType=service.pk, vehicle=veh.pk), instance=res
    )
    assert again.pk == res.pk
    assert again.service_type == service
    assert again.stops.count() == 2  # replaced, not duplicated


def test_stop_name_and_time_are_parsed_and_saved():
    lead = LeadFactory()
    payload = {
        "tripType": "transfer",
        "pax": 4,
        "rate": "250.00",
        "stops": [
            {
                "address": "111 Byte Drive, Frederick, MD 21702",
                "name": "SpringHill Suites by Marriott Frederick",
                "time": "11:00",
                "note": "",
            },
            {
                "address": "8529 Liberty Road, Frederick, MD 21701",
                "name": "Ceresville Mansion",
                "time": "11:30",
                "note": "",
            },
        ],
    }
    res = save_reservation_from_draft(lead, payload)
    stops = list(res.stops.all())
    assert stops[0].name == "SpringHill Suites by Marriott Frederick"
    assert stops[0].scheduled_time == time(11, 0)
    assert stops[1].name == "Ceresville Mansion"
    assert stops[1].scheduled_time == time(11, 30)


def test_stop_without_name_or_time_is_fine():
    lead = LeadFactory()
    payload = {
        "tripType": "transfer",
        "pax": 2,
        "rate": "100.00",
        "stops": [{"address": "A St"}, {"address": "B St"}],
    }
    res = save_reservation_from_draft(lead, payload)
    stops = list(res.stops.all())
    assert stops[0].name == ""
    assert stops[0].scheduled_time is None


def test_a_bad_stop_time_is_rejected():
    lead = LeadFactory()
    payload = {
        "tripType": "transfer",
        "pax": 2,
        "rate": "100.00",
        "stops": [{"address": "A St", "time": "25:99"}, {"address": "B St"}],
    }
    with pytest.raises(DraftError):
        save_reservation_from_draft(lead, payload)


def test_reservation_draft_serializes_stop_name_and_time():
    lead = LeadFactory()
    res = save_reservation_from_draft(
        lead,
        {
            "tripType": "transfer",
            "pax": 2,
            "rate": "100.00",
            "stops": [
                {"address": "A St", "name": "Ceresville Mansion", "time": "11:30"},
                {"address": "B St"},
            ],
        },
    )
    draft = reservation_draft(res)
    assert draft["stops"][0]["name"] == "Ceresville Mansion"
    assert draft["stops"][0]["time"] == "11:30"
    assert draft["stops"][1]["time"] == "", "a missing time must serialize as '', not None"

    # the actual round trip: feed the serialized draft straight back in
    again = save_reservation_from_draft(lead, {**draft, "tripType": "transfer"}, instance=res)
    assert again.stops.first().name == "Ceresville Mansion"
    assert again.stops.first().scheduled_time == time(11, 30)


def test_hourly_draft_derives_dropoff_from_hours(lead=None):
    from apps.leads.factories import LeadFactory

    lead = LeadFactory()
    res = save_reservation_from_draft(
        lead,
        {
            "tripType": "hourly",
            "pax": 2,
            "rate": "100.00",
            "hours": "5",
            "minHours": "4",
            "date": "2026-08-29",
            "time": "10:00",
            "stops": [{"address": "A"}, {"address": "B"}],
        },
    )
    assert res.dropoff_date.isoformat() == "2026-08-29"
    assert res.dropoff_time.strftime("%H:%M") == "15:00"  # 10:00 + 5h
    assert res.line_total == 500 * 1  # 100 × override 5


def test_transfer_draft_keeps_hours_as_the_posted_override():
    """A transfer's hours are never derived from drop-off − pickup any more: no
    override posted → 0 stored → the rate-card minimum prices it."""
    lead = LeadFactory()
    res = save_reservation_from_draft(
        lead,
        {
            "tripType": "transfer",
            "pax": 2,
            "rate": "200.00",
            "minHours": "1",
            "date": "2026-08-29",
            "time": "09:00",
            "dropoffDate": "2026-08-29",
            "dropoffTime": "11:30",
            "stops": [{"address": "A"}, {"address": "B"}],
        },
    )
    assert res.hours == Decimal("0")
    assert res.line_total == Decimal("200.00")  # 200 × min 1, not 200 × 2.5


def test_transfer_draft_still_rejects_a_dropoff_before_pickup():
    lead = LeadFactory()
    with pytest.raises(DraftError, match="drop-off must be after pickup"):
        save_reservation_from_draft(
            lead,
            {
                "tripType": "transfer",
                "pax": 1,
                "rate": "200.00",
                "date": "2026-08-29",
                "time": "11:00",
                "dropoffDate": "2026-08-29",
                "dropoffTime": "09:00",
                "stops": [{"address": "A"}, {"address": "B"}],
            },
        )


def test_hourly_draft_without_an_override_ends_after_the_minimum():
    lead = LeadFactory()
    res = save_reservation_from_draft(
        lead,
        {
            "tripType": "hourly",
            "pax": 2,
            "rate": "100.00",
            "hours": "0",
            "minHours": "4",
            "date": "2026-08-29",
            "time": "10:00",
            "stops": [{"address": "A"}, {"address": "B"}],
        },
    )
    assert res.dropoff_time.strftime("%H:%M") == "14:00"  # 10:00 + the 4-hr minimum
    assert res.line_total == Decimal("400.00")


def test_discount_survives_the_draft_round_trip():
    lead = LeadFactory()
    res = save_reservation_from_draft(
        lead,
        {
            "tripType": "hourly",
            "pax": 2,
            "rate": "100.00",
            "hours": "3",
            "minHours": "0",
            "discountPct": "10",
            "discountFlat": "25.00",
            "date": "2026-08-29",
            "time": "10:00",
            "stops": [{"address": "A"}, {"address": "B"}],
        },
    )
    assert res.discount_pct == Decimal("10")
    assert res.discount_flat == Decimal("25.00")

    # round trip: serialize back to a draft, feed it straight back in
    draft = reservation_draft(res)
    again = save_reservation_from_draft(lead, {**draft, "tripType": "hourly"}, instance=res)
    assert again.discount_pct == Decimal("10"), "discount_pct silently blanked on round trip"
    assert again.discount_flat == Decimal("25.00"), "discount_flat silently blanked on round trip"


def test_cost_pricing_survives_the_draft_round_trip():
    """The audit trail is the point of storing the inputs — a round trip that blanks them
    leaves a price nobody can explain (spec 2026-09-05 §3.1)."""
    from apps.leads.factories import LeadFactory

    lead = LeadFactory()
    res = save_reservation_from_draft(
        lead,
        {
            "tripType": "transfer",
            "pax": 2,
            "rate": "1538.50",
            "hours": "1",
            "minHours": "0",
            "affiliateCost": "1000.00",
            "costRatioPct": "65",
            "date": "2026-08-29",
            "time": "10:00",
            "stops": [{"address": "A"}, {"address": "B"}],
        },
    )
    assert res.affiliate_cost == Decimal("1000.00")
    assert res.cost_ratio_pct == Decimal("65")

    draft = reservation_draft(res)
    again = save_reservation_from_draft(lead, {**draft, "tripType": "transfer"}, instance=res)
    assert again.affiliate_cost == Decimal("1000.00"), "affiliate_cost blanked on round trip"
    assert again.cost_ratio_pct == Decimal("65"), "cost_ratio_pct blanked on round trip"


def _cost_draft(**overrides):
    return {
        "tripType": "transfer",
        "pax": 2,
        "rate": "185.00",
        "hours": "1",
        "minHours": "0",
        "date": "2026-08-29",
        "time": "10:00",
        "stops": [{"address": "A"}, {"address": "B"}],
        **overrides,
    }


@pytest.mark.parametrize("blank", ["", None])
def test_an_omitted_cost_pays_by_the_standard_factor(blank):
    from apps.leads.factories import LeadFactory

    res = save_reservation_from_draft(
        LeadFactory(), _cost_draft(affiliateCost=blank, costRatioPct=blank)
    )

    assert res.affiliate_cost == Decimal("0")
    assert res.cost_ratio_pct == Decimal("65")  # the Settings standard, filled on save
    assert res.target_price == Decimal("0.00")  # no flat rate, so nothing to price from


@pytest.mark.parametrize("junk", ["abc", "-", []])
def test_a_garbled_cost_is_rejected_not_silently_zeroed(junk):
    """`_money`'s contract for every other money field: reject rather than coerce. Zeroing
    a garbled cost would silently un-price the trip and read as "not cost-priced"."""
    from apps.leads.factories import LeadFactory

    with pytest.raises(DraftError):
        save_reservation_from_draft(LeadFactory(), _cost_draft(affiliateCost=junk))
    with pytest.raises(DraftError):
        save_reservation_from_draft(LeadFactory(), _cost_draft(costRatioPct=junk))


def test_the_editor_draft_carries_the_cost_fields():
    from apps.leads.factories import LeadFactory

    res = save_reservation_from_draft(
        LeadFactory(),
        {
            "tripType": "transfer",
            "pax": 2,
            "rate": "1538.50",
            "hours": "1",
            "minHours": "0",
            "affiliateCost": "1000.00",
            "costRatioPct": "65",
            "date": "2026-08-29",
            "time": "10:00",
            "stops": [{"address": "A"}, {"address": "B"}],
        },
    )

    draft = reservation_draft(res)

    assert draft["affiliateCost"] == 1000.0
    assert draft["costRatioPct"] == 65.0


def test_transfer_dropoff_before_pickup_is_rejected():
    from apps.leads.factories import LeadFactory

    lead = LeadFactory()
    with pytest.raises(DraftError):
        save_reservation_from_draft(
            lead,
            {
                "tripType": "transfer",
                "pax": 2,
                "rate": "200.00",
                "date": "2026-08-29",
                "time": "11:00",
                "dropoffDate": "2026-08-29",
                "dropoffTime": "10:00",
                "stops": [{"address": "A"}, {"address": "B"}],
            },
        )


def test_endpoint_stop_times_mirror_the_trip_times():
    """The editor stopped asking for a pickup/drop-off stop time — it's the trip's."""
    lead = LeadFactory()
    res = save_reservation_from_draft(
        lead,
        _payload(
            date="2026-07-04",
            time="15:00",
            dropoffDate="2026-07-04",
            dropoffTime="16:30",
            stops=[{"address": "Dulles"}, {"address": "Photo stop"}, {"address": "The Ritz"}],
        ),
    )
    stops = list(res.ordered_stops)
    assert stops[0].scheduled_time == time(15, 0)
    assert stops[-1].scheduled_time == time(16, 30)
    assert stops[1].scheduled_time is None, "in-between stops keep their own (blank) time"


def test_an_explicit_endpoint_stop_time_is_kept():
    lead = LeadFactory()
    res = save_reservation_from_draft(
        lead,
        _payload(
            date="2026-07-04",
            time="15:00",
            dropoffDate="2026-07-04",
            dropoffTime="16:30",
            stops=[{"address": "Dulles", "time": "14:45"}, {"address": "The Ritz"}],
        ),
    )
    stops = list(res.ordered_stops)
    assert stops[0].scheduled_time == time(14, 45)
    assert stops[-1].scheduled_time == time(16, 30)


def test_hourly_endpoint_stop_times_use_the_derived_dropoff():
    lead = LeadFactory()
    res = save_reservation_from_draft(
        lead,
        {
            "tripType": "hourly",
            "pax": 2,
            "rate": "150.00",
            "hours": "4",
            "minHours": "0",
            "date": "2026-08-29",
            "time": "15:00",
            "stops": [{"address": "A"}, {"address": "B"}],
        },
    )
    stops = list(res.ordered_stops)
    assert stops[0].scheduled_time == time(15, 0)
    assert stops[-1].scheduled_time == time(19, 0)


# --- flight info round-trips through the draft --------------------------------


@pytest.fixture
def iad():
    # Dulles is real seed data (addresses.0003, apps/addresses/data/airports.csv) —
    # AirportFactory(ident="KIAD", ...) collides with it (ident is unique), so fetch the
    # seeded row instead, same pattern as `united` below.
    from apps.addresses.models import Airport

    return Airport.objects.get(iata="IAD")


@pytest.fixture
def united():
    from apps.addresses.models import Airline

    return Airline.objects.get(iata="UA")  # seeded by addresses.0004


def _flight_payload(iad, united, **stop_over):
    stop = {"address": "Dulles", "airport": iad.pk, "airline": united.pk, "flight": "123"}
    stop.update(stop_over)
    return _payload(stops=[stop, {"address": "The Ritz"}])


def test_flight_info_round_trips_through_the_draft(iad, united):
    res = save_reservation_from_draft(LeadFactory(), _flight_payload(iad, united))
    stop = res.ordered_stops.first()
    assert (stop.airport, stop.airline, stop.flight_number) == (iad, united, "123")
    draft_stop = reservation_draft(res)["stops"][0]
    assert draft_stop["airport"] == iad.pk
    assert draft_stop["airportCode"] == "IAD"
    assert draft_stop["airline"] == united.pk
    assert draft_stop["flight"] == "123"


def test_a_stop_without_flight_info_drafts_empty_strings():
    res = save_reservation_from_draft(LeadFactory(), _payload())
    draft_stop = reservation_draft(res)["stops"][0]
    assert (draft_stop["airport"], draft_stop["airportCode"]) == ("", "")
    assert (draft_stop["airline"], draft_stop["flight"]) == ("", "")
    assert draft_stop["hasScheduledService"] is False


def test_draft_carries_has_scheduled_service_for_an_airport_stop(iad, united):
    """IAD has real scheduled service — the editor's draft needs this flag to gate the
    Verify button (spec 2026-08-29 finding 2)."""
    res = save_reservation_from_draft(LeadFactory(), _flight_payload(iad, united))
    draft_stop = reservation_draft(res)["stops"][0]
    assert draft_stop["hasScheduledService"] is True


def test_draft_reports_no_scheduled_service_for_a_military_field(united):
    """Andrews (ADW) is still selectable as a pickup (drafts.py never restricts on this
    flag) but the draft must say it has no scheduled service, so the client-side gate
    never offers Verify for it."""
    from apps.addresses.models import Airport

    adw = Airport.objects.get(iata="ADW")
    res = save_reservation_from_draft(LeadFactory(), _flight_payload(adw, united))
    stop = res.ordered_stops.first()
    assert stop.airport_id == adw.pk  # still selectable as a pickup
    draft_stop = reservation_draft(res)["stops"][0]
    assert draft_stop["hasScheduledService"] is False


def test_airline_and_flight_are_dropped_without_an_airport(united):
    payload = _payload(
        stops=[{"address": "Home", "airline": united.pk, "flight": "123"}, {"address": "B"}]
    )
    res = save_reservation_from_draft(LeadFactory(), payload)
    stop = res.ordered_stops.first()
    assert stop.airport_id is None and stop.airline_id is None and stop.flight_number == ""


def test_a_garbled_flight_without_an_airport_is_dropped_not_rejected(united):
    """A stale client payload can carry a non-digit flight string after the airport was
    cleared; the flight is meaningless there, so it is dropped rather than 400-ing."""
    payload = _payload(
        stops=[{"address": "Home", "airline": united.pk, "flight": "ABC"}, {"address": "B"}]
    )
    res = save_reservation_from_draft(LeadFactory(), payload)
    stop = res.ordered_stops.first()
    assert stop.airline_id is None and stop.flight_number == ""


def test_parse_rejects_a_non_digit_flight_number(iad, united):
    with pytest.raises(DraftError, match="digits"):
        drafts.parse_draft(_flight_payload(iad, united, flight="UA123"))


def test_parse_rejects_a_flight_number_longer_than_six_digits(iad, united):
    with pytest.raises(DraftError, match="digits"):
        drafts.parse_draft(_flight_payload(iad, united, flight="1234567"))


def test_parse_rejects_an_inactive_airline(iad, united):
    united.is_active = False
    united.save(update_fields=["is_active"])
    with pytest.raises(DraftError, match="airline"):
        drafts.parse_draft(_flight_payload(iad, united))


def test_parse_rejects_an_unknown_airport(united):
    payload = _payload(
        stops=[{"address": "X", "airport": 999999, "airline": united.pk}, {"address": "B"}]
    )
    with pytest.raises(DraftError, match="unknown airport"):
        drafts.parse_draft(payload)


def test_flight_validation_costs_two_queries_however_many_stops(
    iad, united, django_assert_max_num_queries
):
    stops = [{"address": f"S{i}", "airport": iad.pk, "airline": united.pk} for i in range(6)]
    with django_assert_max_num_queries(2):
        drafts.parse_draft(_payload(stops=stops))


# --- Private / tail-number flights (2026-08-29) --------------------------------------


@pytest.fixture
def private_airline():
    from apps.addresses.models import Airline

    return Airline.objects.get(iata="N")  # seeded by addresses.0007


def test_parse_accepts_a_tail_number_for_the_private_airline(iad, private_airline):
    """A lowercase tail number is accepted and stored upper-case (case-insensitive
    on input, per spec 2026-08-29 §2)."""
    data = drafts.parse_draft(_flight_payload(iad, private_airline, flight="n561fx"))
    assert data["stops"][0]["flight_number"] == "N561FX"


def test_parse_rejects_a_tail_number_for_a_real_carrier(iad, united):
    """The shape is only meaningful for the Private carrier — a real airline still gets
    the digits-only rule."""
    with pytest.raises(DraftError, match="digits"):
        drafts.parse_draft(_flight_payload(iad, united, flight="N561FX"))


def test_parse_still_accepts_digits_for_a_real_carrier(iad, united):
    data = drafts.parse_draft(_flight_payload(iad, united, flight="123"))
    assert data["stops"][0]["flight_number"] == "123"


def test_parse_rejects_digits_only_for_the_private_airline(iad, private_airline):
    """A tail number always starts with N — bare digits aren't a valid tail number either."""
    with pytest.raises(DraftError, match="tail number"):
        drafts.parse_draft(_flight_payload(iad, private_airline, flight="12345"))


def test_parse_rejects_a_tail_number_longer_than_six_characters(iad, private_airline):
    with pytest.raises(DraftError, match="tail number"):
        drafts.parse_draft(_flight_payload(iad, private_airline, flight="N1234567"))


def test_flight_validation_with_a_private_stop_still_costs_two_queries(
    iad, private_airline, django_assert_max_num_queries
):
    stops = [
        {"address": f"S{i}", "airport": iad.pk, "airline": private_airline.pk, "flight": "N561FX"}
        for i in range(6)
    ]
    with django_assert_max_num_queries(2):
        drafts.parse_draft(_payload(stops=stops))


def test_a_retired_airline_survives_an_unrelated_edit(iad, united):
    """The editor saves by delete-and-recreate; a carrier retired after booking must not
    turn every later edit into a 400 (spec §3.1)."""
    lead = LeadFactory()
    res = save_reservation_from_draft(lead, _flight_payload(iad, united))
    united.is_active = False
    united.save(update_fields=["is_active"])
    payload = _flight_payload(iad, united)
    payload["pax"] = 5
    res = save_reservation_from_draft(lead, payload, instance=res)
    assert res.passengers == 5
    assert res.ordered_stops.first().airline_id == united.pk


def test_a_retired_airline_is_still_refused_on_a_new_reservation(iad, united):
    united.is_active = False
    united.save(update_fields=["is_active"])
    with pytest.raises(DraftError, match="airline"):
        save_reservation_from_draft(LeadFactory(), _flight_payload(iad, united))


# --- flight direction + the derived stop→flight link (spec 2026-08-29 §4.2 / §6.2) ---


def _three_stop_payload(iad, united, middle_direction=None, **over):
    middle = {"address": "DCA", "airport": iad.pk, "airline": united.pk, "flight": "2071"}
    if middle_direction is not None:
        middle["direction"] = middle_direction
    stops = [
        {
            "address": "Dulles",
            "airport": iad.pk,
            "airline": united.pk,
            "flight": "123",
            "direction": "departure",
        },  # ignored: first stop is always an arrival
        middle,
        {"address": "BWI", "airport": iad.pk, "airline": united.pk, "flight": "449"},
    ]
    return _payload(stops=stops, **over)


def test_direction_is_forced_by_position_on_the_ends(iad, united):
    data = drafts.parse_draft(_three_stop_payload(iad, united))
    assert [s["flight_direction"] for s in data["stops"]] == ["arrival", "", "departure"]


def test_a_middle_stop_keeps_the_chosen_direction(iad, united):
    data = drafts.parse_draft(_three_stop_payload(iad, united, middle_direction="departure"))
    assert data["stops"][1]["flight_direction"] == "departure"


def test_an_invalid_direction_is_rejected(iad, united):
    with pytest.raises(DraftError, match="arriving or departing"):
        drafts.parse_draft(_three_stop_payload(iad, united, middle_direction="sideways"))


def test_direction_is_dropped_without_an_airport():
    payload = _payload(stops=[{"address": "Home", "direction": "arrival"}, {"address": "B"}])
    data = drafts.parse_draft(payload)
    assert data["stops"][0]["flight_direction"] == ""


def test_direction_round_trips_through_the_draft(iad, united):
    res = save_reservation_from_draft(LeadFactory(), _three_stop_payload(iad, united, "arrival"))
    assert [s.flight_direction for s in res.ordered_stops] == ["arrival", "arrival", "departure"]
    assert [s["direction"] for s in reservation_draft(res)["stops"]] == [
        "arrival",
        "arrival",
        "departure",
    ]


def _cached(iad, united, **over):
    from apps.reservations.factories import FlightFactory

    kwargs = dict(
        airline=united,
        airport=iad,
        flight_number="123",
        flight_date=date(2026, 7, 4),
        direction="arrival",
    )
    kwargs.update(over)
    return FlightFactory(**kwargs)


def test_saving_links_a_stop_to_the_cached_flight(iad, united):
    cached = _cached(iad, united)
    res = save_reservation_from_draft(LeadFactory(), _flight_payload(iad, united))
    assert res.ordered_stops.first().flight_id == cached.pk
    draft_stop = reservation_draft(res)["stops"][0]
    assert draft_stop["pill"]["state"] == "verified"


def test_a_reopened_trip_shows_each_stops_flight_warning_for_its_position(iad, united):
    """The editor's saved pill carries the same warning the Verify click returned: the
    stop's place on the route decides the wording (feedback A7)."""
    from datetime import UTC, datetime

    from apps.reservations.models import Flight

    when = datetime(2026, 7, 4, 21, 35, tzinfo=UTC)  # 17:35 EDT
    for number, direction in (("123", "arrival"), ("2071", "arrival"), ("449", "departure")):
        mine = _cached(
            iad,
            united,
            flight_number=number,
            direction=direction,
            status=Flight.Status.NOT_FOUND,
            scheduled_at=None,
        )
        other = "departure" if direction == "arrival" else "arrival"
        mine.record_opposite(
            _cached(iad, united, flight_number=number, direction=other, scheduled_at=when)
        )
    res = save_reservation_from_draft(
        LeadFactory(), _three_stop_payload(iad, united, middle_direction="arrival")
    )
    warnings = [s["pill"]["warning"] for s in reservation_draft(res)["stops"]]
    assert warnings == [
        "UA 123 departs from IAD at 17:35 EDT. "
        "This stop is a pickup, which expects an arriving flight.",
        "UA 2071 departs from IAD at 17:35 EDT. This stop is set to Arriving.",
        "UA 449 lands at IAD at 17:35 EDT. "
        "This stop is a drop-off, which expects a departing flight.",
    ]


def test_the_link_survives_an_unrelated_edit_and_drops_on_a_changed_flight(iad, united):
    cached = _cached(iad, united)
    lead = LeadFactory()
    res = save_reservation_from_draft(lead, _flight_payload(iad, united))
    payload = _flight_payload(iad, united)
    payload["pax"] = 6
    res = save_reservation_from_draft(lead, payload, instance=res)
    assert res.ordered_stops.first().flight_id == cached.pk
    res = save_reservation_from_draft(
        lead, _flight_payload(iad, united, flight="124"), instance=res
    )
    assert res.ordered_stops.first().flight_id is None
    assert reservation_draft(res)["stops"][0]["pill"] is None


def test_the_link_needs_the_same_date_and_direction(iad, united):
    # Fixed from the brief: asserting `flight_id is None` with only a wrong-date decoy in
    # play is vacuously true before `link_flights` exists too (the field already defaults
    # to None), so it wouldn't have failed for the right reason at step 2. Add a correct
    # row plus a wrong-direction decoy so the assertion actually exercises the match key.
    right = _cached(iad, united)  # date 2026-07-04, direction arrival — matches the payload
    _cached(iad, united, flight_date=date(2026, 7, 5))  # wrong date
    _cached(iad, united, direction="departure")  # wrong direction
    res = save_reservation_from_draft(LeadFactory(), _flight_payload(iad, united))
    assert res.ordered_stops.first().flight_id == right.pk


def test_two_stops_on_one_flight_share_the_cached_row(iad, united):
    """A group split across two cars books the same flight twice; both stops point at the one
    row, so refreshing from either drawer updates both (spec §9)."""
    cached = _cached(iad, united)
    lead = LeadFactory()
    a = save_reservation_from_draft(lead, _flight_payload(iad, united))
    b = save_reservation_from_draft(lead, _flight_payload(iad, united))
    assert a.ordered_stops.first().flight_id == b.ordered_stops.first().flight_id == cached.pk


def test_linking_costs_one_query_however_many_stops(iad, united, django_assert_max_num_queries):
    from apps.reservations.flights import link_flights

    stops = [
        {
            "airport_id": iad.pk,
            "airline_id": united.pk,
            "flight_number": str(n),
            "flight_direction": "arrival",
        }
        for n in range(6)
    ]
    with django_assert_max_num_queries(1):
        link_flights(stops, date(2026, 7, 4))
    assert all(s["flight_id"] is None for s in stops)


def test_save_resolves_timezone_from_pickup_coordinates():
    lead = LeadFactory()
    res = save_reservation_from_draft(
        lead,
        _payload(
            stops=[
                {"address": "Santa Monica", "lat": 34.0194, "lng": -118.4912},
                {"address": "LAX"},
            ]
        ),
    )
    assert res.pickup_timezone == "America/Los_Angeles"


def test_save_re_resolves_when_the_pickup_moves():
    lead = LeadFactory()
    res = save_reservation_from_draft(
        lead,
        _payload(
            stops=[
                {"address": "Santa Monica", "lat": 34.0194, "lng": -118.4912},
                {"address": "LAX"},
            ]
        ),
    )
    save_reservation_from_draft(
        lead,
        _payload(
            id=res.pk,
            stops=[
                {"address": "Reston", "lat": 38.9586, "lng": -77.3570},
                {"address": "IAD"},
            ],
        ),
        instance=res,
    )
    res.refresh_from_db()
    assert res.pickup_timezone == "America/New_York"


# --- a transfer's derived drop-off ------------------------------------------------------
# A transfer used to reach dispatch and the affiliate sheet with no end time at all.


def test_a_transfer_derives_its_dropoff_from_the_billed_minimum(monkeypatch):
    monkeypatch.setattr("apps.integrations.geocoding.drive_seconds", lambda *a: None)
    data = drafts.parse_draft(_payload(hours=0, minHours=2))
    assert data["dropoff_date"].isoformat() == "2026-07-04"
    assert data["dropoff_time"].strftime("%H:%M") == "17:00"


def test_a_long_drive_beats_the_minimum(monkeypatch):
    monkeypatch.setattr("apps.integrations.geocoding.drive_seconds", lambda *a: 3 * 60 * 60)
    data = drafts.parse_draft(_payload(hours=0, minHours=2))
    assert data["dropoff_time"].strftime("%H:%M") == "18:00"


def test_an_agents_own_dropoff_is_never_overwritten(monkeypatch):
    """The derivation only ever fills a blank."""
    monkeypatch.setattr("apps.integrations.geocoding.drive_seconds", lambda *a: 3 * 60 * 60)
    data = drafts.parse_draft(
        _payload(hours=0, minHours=2, dropoffDate="2026-07-04", dropoffTime="16:30")
    )
    assert data["dropoff_time"].strftime("%H:%M") == "16:30"


def test_the_last_stop_shows_the_derived_end(monkeypatch):
    """`_derive_endpoint_stop_times` runs after this, so the customer's itinerary carries
    the end time against the drop-off address rather than leaving it blank."""
    monkeypatch.setattr("apps.integrations.geocoding.drive_seconds", lambda *a: None)
    data = drafts.parse_draft(_payload(hours=0, minHours=2))
    assert data["stops"][-1]["scheduled_time"].strftime("%H:%M") == "17:00"


def test_a_transfer_with_no_minimum_and_no_drive_time_keeps_a_blank_end(monkeypatch):
    monkeypatch.setattr("apps.integrations.geocoding.drive_seconds", lambda *a: None)
    data = drafts.parse_draft(_payload(hours=0, minHours=0))
    assert data["dropoff_date"] is None
    assert data["dropoff_time"] is None


def test_a_derived_dropoff_is_flagged_as_an_estimate(monkeypatch):
    """The flag is what keeps an estimate out of a GNet farm-out payload."""
    monkeypatch.setattr("apps.integrations.geocoding.drive_seconds", lambda *a: None)
    assert drafts.parse_draft(_payload(hours=0, minHours=2))["dropoff_estimated"] is True


def test_an_agent_typed_dropoff_is_not_an_estimate():
    data = drafts.parse_draft(
        _payload(hours=0, minHours=2, dropoffDate="2026-07-04", dropoffTime="16:30")
    )
    assert data["dropoff_estimated"] is False


def test_an_hourly_end_is_an_estimate_too():
    """Derived from billed hours, not typed — same standing as a transfer's."""
    data = drafts.parse_draft(_payload(tripType="hourly", hours=5, minHours=4))
    assert data["dropoff_estimated"] is True


# --- overtime hours and extras on the draft (spec 2026-10-25 §3, APC-100) --------------


def test_a_draft_round_trips_overtime_and_extras():
    from apps.reservations.factories import ReservationFactory, TripExtraFactory

    r = ReservationFactory(overtime_hours=Decimal("1"))
    TripExtraFactory(reservation=r, kind="tolls", label="Tolls", amount=Decimal("12.50"))

    d = reservation_draft(r)
    assert d["overtimeHours"] == 1.0
    assert d["extras"] == [
        {"id": r.extras.get().pk, "kind": "tolls", "label": "Tolls", "amount": 12.5}
    ]

    d["extras"].append({"kind": "credit", "label": "", "amount": 5})
    saved = save_reservation_from_draft(r.lead, d, r)

    assert [(e.kind, e.label, e.amount) for e in saved.extras.all()] == [
        ("tolls", "Tolls", Decimal("12.50")),
        ("credit", "Credit", Decimal("5.00")),
    ]
    assert saved.extras_total == Decimal("7.50")


def test_an_unknown_extra_kind_is_refused():
    with pytest.raises(DraftError, match="unknown extra kind"):
        drafts.parse_draft(_payload(extras=[{"kind": "fuel", "label": "Fuel", "amount": 10}]))


def test_a_zero_extra_is_refused():
    with pytest.raises(DraftError, match="above zero"):
        drafts.parse_draft(_payload(extras=[{"kind": "tolls", "label": "Tolls", "amount": 0}]))


def test_fractional_overtime_is_refused():
    with pytest.raises(DraftError, match="whole hours"):
        drafts.parse_draft(_payload(overtimeHours=1.5))


def test_saving_overtime_from_the_editor_is_a_decision_on_the_review():
    from apps.accounts.factories import UserFactory
    from apps.reservations import reviews
    from apps.reservations.factories import ReservationFactory

    r = ReservationFactory()
    staff = UserFactory()
    review = reviews.review_for(r)
    reviews.save_review(review, user=staff, overtime_waived=True, waive_reason="courtesy")

    save_reservation_from_draft(r.lead, {**reservation_draft(r), "overtimeHours": 1}, r, user=staff)

    review.refresh_from_db()
    assert review.billable_overtime_minutes == 60
    assert review.overtime_waived is False
    assert review.decided_by == staff


def test_saving_overtime_on_a_trip_without_a_review_creates_none():
    from apps.reservations.factories import ReservationFactory
    from apps.reservations.models import TripReview

    r = ReservationFactory()

    save_reservation_from_draft(r.lead, {**reservation_draft(r), "overtimeHours": 1}, r)

    assert not TripReview.objects.filter(reservation=r).exists()


def test_a_trip_added_to_a_booked_order_freezes_at_zero():
    from apps.leads.models import Lead

    lead = LeadFactory(status=Lead.Status.BOOKED)

    saved = save_reservation_from_draft(lead, _payload())

    assert saved.booked_total == Decimal("0.00")


def test_a_trip_added_to_a_quote_has_no_booked_total():
    saved = save_reservation_from_draft(LeadFactory(), _payload())

    assert saved.booked_total is None


def test_editing_a_booked_trip_keeps_its_booked_total():
    from apps.reservations.factories import ReservationFactory

    r = ReservationFactory(booked_total=Decimal("999.00"))
    r.lead.status = "booked"
    r.lead.save(update_fields=["status"])

    saved = save_reservation_from_draft(r.lead, {**reservation_draft(r), "rate": 500}, r)

    assert saved.booked_total == Decimal("999.00")


def test_a_numeric_label_is_stored_as_text():
    data = drafts.parse_draft(_payload(extras=[{"kind": "other", "label": 123, "amount": 5}]))

    assert data["extras"][0]["label"] == "123"


def test_saving_an_existing_trip_locks_its_row():
    """The editor's save serializes with a GNet requester update on the same trip."""
    from django.db import connection
    from django.test.utils import CaptureQueriesContext

    lead = LeadFactory()
    res = drafts.save_reservation_from_draft(lead, _payload())
    with CaptureQueriesContext(connection) as ctx:
        drafts.save_reservation_from_draft(lead, _payload(pax=5), instance=res)
    table = Reservation._meta.db_table
    assert any("FOR UPDATE" in q["sql"] and table in q["sql"] for q in ctx.captured_queries)


def test_draft_carries_the_international_flag():
    r = ReservationFactory(international=True)
    assert reservation_draft(r)["international"] is True


def test_saving_a_draft_sets_the_international_flag():
    r = save_reservation_from_draft(LeadFactory(), _payload(international=True))
    r.refresh_from_db()
    assert r.international is True


def test_a_draft_without_the_international_key_leaves_it_alone():
    """The wedding builder posts drafts without the box; its save must not untick it."""
    r = ReservationFactory(international=True)
    save_reservation_from_draft(r.lead, _payload(), instance=r)
    r.refresh_from_db()
    assert r.international is True


# --- preset extras keep their names; "Custom" is the one the agent names (2026-12-05) ------


def test_a_new_preset_extra_takes_its_preset_name_whatever_was_posted():
    data = drafts.parse_draft(
        _payload(extras=[{"kind": "tolls", "label": "Bridge tolls", "amount": 9}])
    )
    assert data["extras"][0]["label"] == "Tolls"


def test_a_custom_extra_needs_a_name():
    with pytest.raises(DraftError, match="name the custom extra"):
        drafts.parse_draft(_payload(extras=[{"kind": "other", "label": "  ", "amount": 9}]))


def test_the_other_kind_reads_custom():
    from apps.reservations.models import TripExtra

    assert TripExtra.Kind.OTHER.label == "Custom"


def test_a_saved_preset_extra_keeps_its_stored_name_when_the_trip_is_saved_again():
    """A refund credit is a CREDIT row named "Refund: <reason>" (payments.trip_money). The
    editor shows it read-only now, and saving the trip must not rename it to "Credit"."""
    from apps.reservations.factories import ReservationFactory, TripExtraFactory

    r = ReservationFactory()
    TripExtraFactory(
        reservation=r, kind="credit", label="Refund: late pickup", amount=Decimal("20")
    )

    d = reservation_draft(r)
    d["extras"][0]["label"] = "Credit"
    saved = save_reservation_from_draft(r.lead, d, r)

    assert [(e.kind, e.label) for e in saved.extras.all()] == [("credit", "Refund: late pickup")]


# --- the editor's save uses the trip's own clock (bug hunt 2026-12-11) ------------------

DC = {"lat": "38.8977", "lng": "-77.0365"}


def test_an_hourly_trip_across_the_fall_back_night_ends_when_its_hours_have_run():
    """23:00 EDT + 4 h is 02:00 EST: the wall clock would say 03:00."""
    res = save_reservation_from_draft(
        LeadFactory(),
        _payload(
            tripType="hourly",
            date="2027-11-06",
            time="23:00",
            hours="4",
            minHours="0",
            stops=[{"address": "Willard", **DC}, {"address": "The Ritz", **DC}],
        ),
    )
    assert (res.dropoff_date, res.dropoff_time) == (date(2027, 11, 7), time(2, 0))


def test_a_departure_at_an_overnight_drop_off_links_the_drop_off_days_flight(iad, united):
    from apps.reservations.factories import FlightFactory
    from apps.reservations.models import FlightDirection

    flight = FlightFactory(
        airline=united,
        flight_number="918",
        flight_date=date(2027, 1, 11),
        airport=iad,
        direction=FlightDirection.DEPARTURE,
    )
    res = save_reservation_from_draft(
        LeadFactory(),
        _payload(
            date="2027-01-10",
            time="23:30",
            dropoffDate="2027-01-11",
            dropoffTime="00:30",
            stops=[
                {"address": "Willard", **DC},
                {
                    "address": "Dulles",
                    "airport": iad.pk,
                    "airline": united.pk,
                    "flight": "918",
                    "direction": "departure",
                },
            ],
        ),
    )
    assert res.stops.order_by("sequence").last().flight_id == flight.pk
