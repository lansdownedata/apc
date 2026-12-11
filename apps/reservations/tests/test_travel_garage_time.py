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


# --- pricing chain -------------------------------------------------------------------


def _trip(**kw):
    """Rate 100, a 4-hour minimum, half an hour each way unless told otherwise."""
    values = dict(
        rate=Decimal("100"),
        hours=0,
        min_hours=4,
        travel_hours=Decimal("0.5"),
        garage_hours=Decimal("0.5"),
    )
    values.update(kw)
    return ReservationFactory(**values)


def test_subtotal_adds_positioning():
    trip = _trip()
    assert trip.billed_hours == 4
    assert trip.positioning_hours == 1
    assert trip.service_amount == Decimal("400.00")
    assert trip.subtotal == Decimal("500.00")


def test_percent_discount_and_gratuity_include_positioning():
    trip = _trip(discount_pct=10, gratuity_pct=20)
    assert trip.discount == Decimal("50.00")
    assert trip.discounted_base == Decimal("450.00")
    assert trip.gratuity == Decimal("90.00")
    assert trip.line_total == Decimal("540.00")


def test_flat_discount_and_flat_gratuity_unchanged_by_positioning():
    trip = _trip(discount_flat=30, gratuity_flat=25)
    assert trip.discount == Decimal("30.00")
    assert trip.gratuity == Decimal("25.00")
    assert trip.line_total == Decimal("495.00")


def test_overtime_rate_is_the_discounted_service_rate():
    trip = _trip(discount_pct=10, overtime_hours=2)
    assert trip.discounted_rate == Decimal("90.00")
    assert trip.overtime_amount == Decimal("180.00")
    assert _trip().discounted_rate == Decimal("100.00")


def test_factor_vendor_pay_includes_positioning():
    assert _trip(cost_ratio_pct=65).vendor_pay == Decimal("325.00")


def test_solver_spreads_target_over_service_and_positioning():
    from apps.reservations.services import solve_rate_from_cost

    trip = _trip(affiliate_cost=650, cost_ratio_pct=65)
    rate = solve_rate_from_cost(trip)
    assert rate == Decimal("200.00")
    trip.rate = rate
    assert trip.subtotal == Decimal("1000.00")
    assert trip.vendor_pay == Decimal("650.00")


def test_price_lines_show_travel_and_garage():
    trip = _trip(garage_hours=1)
    lines = trip.price_lines()
    assert [line.label for line in lines] == [
        "Base fare",
        "Travel time (0.5 hrs)",
        "Garage time (1 hr)",
    ]
    assert [line.amount for line in lines] == [
        Decimal("400.00"),
        Decimal("50.00"),
        Decimal("100.00"),
    ]
    assert sum(line.amount for line in lines) == trip.line_total


def test_price_lines_sum_with_awkward_cents():
    trip = _trip(
        rate=Decimal("99.99"),
        min_hours=3,
        travel_hours=Decimal("0.25"),
        garage_hours=0,
        gratuity_pct=18,
    )
    assert trip.subtotal == trip.service_amount + trip.travel_amount
    assert sum(line.amount for line in trip.price_lines()) == trip.line_total


def test_zero_positioning_lines_are_omitted():
    labels = [line.label for line in _trip(garage_hours=0).price_lines()]
    assert "Travel time (0.5 hrs)" in labels
    assert not any(label.startswith("Garage time") for label in labels)


# --- the editor's read and write side ------------------------------------------------


def _payload(**over):
    base = {
        "tripType": "transfer",
        "date": "2026-07-04",
        "time": "10:00",
        "vehicle": "",
        "pax": 2,
        "rate": 100,
        "hours": 0,
        "minHours": 1,
        "stops": [{"address": "Dulles", "note": ""}, {"address": "The Ritz", "note": ""}],
    }
    base.update(over)
    return base


def test_draft_saves_travel_and_garage():
    from apps.leads.factories import LeadFactory
    from apps.reservations.drafts import save_reservation_from_draft

    trip = save_reservation_from_draft(LeadFactory(), _payload(travelHours="0.5", garageHours="1"))
    trip.refresh_from_db()
    assert trip.travel_hours == Decimal("0.5")
    assert trip.garage_hours == Decimal("1")


@pytest.mark.parametrize("value", [25, -1, "abc"])
@pytest.mark.parametrize("key", ["travelHours", "garageHours"])
def test_draft_refuses_out_of_range_positioning(key, value):
    from apps.reservations.drafts import DraftError, parse_draft

    with pytest.raises(DraftError):
        parse_draft(_payload(**{key: value}))


def test_hourly_dropoff_ignores_positioning():
    from apps.reservations.drafts import parse_draft

    data = parse_draft(_payload(tripType="hourly", minHours=4, travelHours=1, garageHours=1))
    assert data["dropoff_time"].strftime("%H:%M") == "14:00"


def test_transfer_dropoff_ignores_positioning(monkeypatch):
    from apps.reservations.drafts import parse_draft

    monkeypatch.setattr("apps.integrations.geocoding.drive_seconds", lambda *a: None)
    data = parse_draft(_payload(minHours=1, travelHours=2, garageHours=1))
    assert data["dropoff_time"].strftime("%H:%M") == "11:00"


def test_editor_round_trips_positioning():
    from apps.reservations.editor import reservation_draft

    draft = reservation_draft(_trip(travel_hours=Decimal("0.75"), garage_hours=1))
    assert draft["travelHours"] == 0.75
    assert draft["garageHours"] == 1.0


def test_editor_vehicles_carry_positioning(rf):
    from apps.reservations.editor import editor_context

    vehicle = VehicleTypeFactory(
        name="Positioned Coach", travel_hours=Decimal("0.5"), garage_hours=Decimal("1.25")
    )
    trip = ReservationFactory(vehicle=vehicle)
    row = next(
        v
        for v in editor_context(rf.get("/"), trip.lead, [trip])["vehicles_json"]
        if v["id"] == vehicle.pk
    )
    assert row["travelHours"] == 0.5
    assert row["garageHours"] == 1.25


def test_group_copies_and_return_trip_keep_positioning():
    from apps.reservations import groups, routing
    from apps.reservations.models import Reservation

    trip = _trip(garage_hours=1)
    groups.set_group_size(trip, 3)
    trip.refresh_from_db()
    copies = Reservation.objects.filter(group_key=trip.group_key).exclude(pk=trip.pk)
    assert copies.count() == 2
    assert {(c.travel_hours, c.garage_hours) for c in copies} == {(Decimal("0.5"), Decimal("1"))}
    back = routing.create_return_trip(trip)
    assert (back.travel_hours, back.garage_hours) == (Decimal("0.5"), Decimal("1"))


# --- final review fixes ----------------------------------------------------------------


@pytest.mark.parametrize("value", ["NaN", float("nan"), "sNaN"])
def test_a_nan_amount_is_a_draft_error_not_a_crash(value):
    from apps.reservations.drafts import DraftError, parse_draft

    with pytest.raises(DraftError):
        parse_draft(_payload(travelHours=value))
    with pytest.raises(DraftError):
        parse_draft(_payload(rate=value))


def test_the_overtime_rate_never_rises_above_the_hourly_rate():
    """$10.03 with half an hour each way: subtotal 20.07 over 2 hours is 10.035, which
    rounds to 10.04 - a cent more per overtime hour than the rate itself."""
    trip = _trip(rate=Decimal("10.03"), min_hours=1)
    assert trip.discounted_rate == Decimal("10.03")
    assert _trip(rate=Decimal("10.03"), min_hours=1, discount_pct=10).discounted_rate == Decimal(
        "9.03"
    )
