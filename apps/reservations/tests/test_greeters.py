"""The Greeter add-on's model and what it does to a trip's total."""

from datetime import UTC, date, datetime, time
from decimal import Decimal

import pytest
from django.core.exceptions import ValidationError
from django.db import IntegrityError, transaction

from apps.audit.models import AuditEntry
from apps.leads.factories import LeadFactory
from apps.reservations.factories import GreeterFactory, ReservationFactory, TripExtraFactory
from apps.reservations.models import Greeter, Reservation

pytestmark = pytest.mark.django_db


def test_fixed_total():
    assert GreeterFactory.build(pricing="fixed", amount=Decimal("357.00")).total == Decimal(
        "357.00"
    )


def test_hourly_total_rounds_half_up_to_cents():
    g = GreeterFactory.build(pricing="hourly", rate=Decimal("47.33"), hours=Decimal("2.75"))
    assert g.total == Decimal("130.16")  # 130.1575


def test_hourly_total_rounds_a_half_cent_up():
    g = GreeterFactory.build(pricing="hourly", rate=Decimal("10.01"), hours=Decimal("0.50"))
    assert g.total == Decimal("5.01")  # 5.005


def test_trip_level_greeter_rides_the_trip_total():
    trip = ReservationFactory(rate=Decimal("100"), hours=2, min_hours=2)
    before = trip.line_total
    GreeterFactory(reservation=trip, lead=trip.lead, pricing="fixed", amount=Decimal("50"))
    trip.refresh_from_db()
    assert trip.greeter_total == Decimal("50.00")
    assert trip.line_total == before + Decimal("50.00")


def test_each_greeter_on_a_trip_adds_to_it():
    trip = ReservationFactory()
    for amount in ("50", "25.50"):
        GreeterFactory(reservation=trip, lead=trip.lead, pricing="fixed", amount=Decimal(amount))
    assert trip.greeter_total == Decimal("75.50")


def test_an_order_level_greeter_is_not_on_any_trip():
    trip = ReservationFactory()
    GreeterFactory(order_level=True, lead=trip.lead, amount=Decimal("90"))
    trip.refresh_from_db()
    assert trip.greeter_total == Decimal("0.00")
    assert trip.extras_total == Decimal("0.00")


def test_deleting_it_takes_it_off():
    trip = ReservationFactory()
    TripExtraFactory(reservation=trip, kind="tolls", amount=Decimal("10"))
    g = GreeterFactory(reservation=trip, lead=trip.lead, amount=Decimal("50"))
    trip.refresh_from_db()
    assert trip.extras_total == Decimal("60.00")
    g.delete()
    trip.refresh_from_db()
    assert trip.extras_total == Decimal("10.00")


def test_skip_refresh_leaves_the_stored_total_alone():
    trip = ReservationFactory()
    GreeterFactory(reservation=trip, lead=trip.lead, amount=Decimal("50"), skip_refresh=True)
    trip.refresh_from_db()
    assert trip.extras_total == Decimal("0.00")


def test_extras_total_is_the_signed_sum_of_a_credit_and_a_greeter():
    trip = ReservationFactory()
    TripExtraFactory(reservation=trip, kind="credit", amount=Decimal("30"))
    GreeterFactory(reservation=trip, lead=trip.lead, amount=Decimal("50"))
    trip.refresh_from_db()
    assert trip.extras_total == Decimal("20.00")


@pytest.mark.parametrize(
    "field, value",
    [
        ("service_date", date(2026, 12, 20)),
        ("start_time", time(9, 30)),
        ("timezone", "America/New_York"),
        ("booked_total", Decimal("10.00")),
        ("revenue_status", "recognized"),
        ("recognized_at", datetime(2026, 12, 20, tzinfo=UTC)),
        ("recognized_amount", Decimal("10.00")),
        ("cancelled_at", datetime(2026, 12, 20, tzinfo=UTC)),
        ("cancel_refund", Decimal("10.00")),
        ("paid_outside_amount", Decimal("10.00")),
    ],
)
def test_order_level_only_fields_must_be_blank_on_a_trip_greeter(field, value):
    trip = ReservationFactory()
    with pytest.raises(IntegrityError), transaction.atomic():
        GreeterFactory(reservation=trip, lead=trip.lead, **{field: value})


def test_the_check_allows_the_same_fields_on_an_order_level_greeter():
    g = GreeterFactory(
        order_level=True, service_date="2026-12-20", start_time="09:30", timezone="America/New_York"
    )
    assert g.pk and g.is_order_level


def test_trip_greeter_must_share_the_trip_order():
    trip = ReservationFactory()
    g = GreeterFactory.build(reservation=trip, lead=LeadFactory())
    with pytest.raises(ValidationError):
        g.full_clean()


def test_level_cannot_change():
    trip = ReservationFactory()
    g = GreeterFactory(reservation=trip, lead=trip.lead)
    g.reservation = None
    with pytest.raises(ValidationError):
        g.full_clean()


def test_an_order_level_greeter_cannot_be_given_a_trip():
    trip = ReservationFactory()
    g = GreeterFactory(order_level=True, lead=trip.lead)
    g.reservation = trip
    with pytest.raises(ValidationError):
        g.full_clean()


def test_person_name_and_assigned():
    g = GreeterFactory.build(first_name="Ana", last_name="")
    assert g.person_name == "Ana"
    assert g.is_assigned
    g = GreeterFactory.build(first_name="Ana", last_name="Diaz")
    assert g.person_name == "Ana Diaz"
    g = GreeterFactory.build(first_name="", last_name="", email="", mobile="")
    assert g.person_name == ""
    assert not g.is_assigned
    assert GreeterFactory.build(first_name="", last_name="", email="a@b.test").is_assigned


def test_levels():
    trip = ReservationFactory()
    assert not GreeterFactory.build(reservation=trip, lead=trip.lead).is_order_level
    assert GreeterFactory.build(order_level=True).is_order_level


def test_greeter_total_is_zero_without_greeters():
    assert ReservationFactory().greeter_total == Decimal("0.00")


def test_registered_for_history():
    trip = ReservationFactory()
    g = GreeterFactory(reservation=trip, lead=trip.lead, first_name="Ana", last_name="Diaz")
    entry = AuditEntry.objects.get(
        content_type__model="greeter", object_pk=str(g.pk), action=0, order_id=trip.lead_id
    )
    assert entry.trip_id == trip.pk


def test_an_order_level_greeter_is_filed_on_its_order_only():
    lead = LeadFactory()
    g = GreeterFactory(order_level=True, lead=lead)
    entry = AuditEntry.objects.get(
        content_type__model="greeter", object_pk=str(g.pk), action=0, order_id=lead.pk
    )
    assert entry.trip_id is None


def test_refresh_extras_total_returns_the_signed_sum_with_greeters():
    trip = Reservation.objects.get(pk=ReservationFactory().pk)
    GreeterFactory(reservation=trip, lead=trip.lead, amount=Decimal("12"))
    assert trip.refresh_extras_total() == Decimal("12.00")
    assert Greeter.objects.filter(reservation=trip).count() == 1


# --- the trip's itemiser and the editor payload ------------------------------
def _trip_with_greeter(**greeter_kwargs):
    res = ReservationFactory(rate=Decimal("100.00"), hours=Decimal("1"), min_hours=0)
    greeter = GreeterFactory(
        lead=res.lead, reservation=res, pricing="fixed", amount=Decimal("50.00"), **greeter_kwargs
    )
    res.refresh_extras_total()
    return res, greeter


def test_price_lines_list_a_greeter_and_still_sum_to_the_total():
    res, _ = _trip_with_greeter()
    lines = res.price_lines()
    assert [(line.label, line.amount) for line in lines] == [
        ("Base fare", Decimal("100.00")),
        ("Greeter", Decimal("50.00")),
    ]
    assert sum(line.amount for line in lines) == res.line_total == Decimal("150.00")


def test_zero_greeter_left_off_customer_lines():
    res = ReservationFactory(rate=Decimal("100.00"), hours=Decimal("1"), min_hours=0)
    GreeterFactory(lead=res.lead, reservation=res, pricing="fixed", amount=Decimal("0"))
    res.refresh_extras_total()
    assert res.price_lines() == []


def test_order_level_greeter_never_appears_in_a_trips_lines():
    res, _ = _trip_with_greeter()
    GreeterFactory(lead=res.lead, order_level=True, pricing="fixed", amount=Decimal("80.00"))
    assert [line.label for line in res.price_lines()] == ["Base fare", "Greeter"]


def test_big_credit_clips_the_credit_not_the_greeter():
    res, _ = _trip_with_greeter()
    TripExtraFactory(reservation=res, kind="credit", label="Goodwill", amount=Decimal("300.00"))
    res.refresh_extras_total()
    lines = res.price_lines()
    assert res.line_total == Decimal("0.00")
    assert sum(line.amount for line in lines) == Decimal("0.00")
    assert next(line for line in lines if line.label == "Greeter").amount == Decimal("50.00")


def test_has_extras_true_with_only_a_greeter():
    res, _ = _trip_with_greeter()
    assert res.has_extras is True


def test_has_extras_true_when_a_greeter_is_cancelled_out_by_a_credit():
    res, _ = _trip_with_greeter()
    TripExtraFactory(reservation=res, kind="credit", label="Goodwill", amount=Decimal("50.00"))
    res.refresh_extras_total()
    assert res.extras_total == Decimal("0.00")
    assert res.has_extras is True


def test_editor_payload_carries_greeters_zero_dollar_included():
    from apps.reservations.editor import reservation_draft

    res, greeter = _trip_with_greeter(
        first_name="Ana", last_name="Ruiz", email="a@example.com", mobile="+12025550143"
    )
    zero = GreeterFactory(lead=res.lead, reservation=res, pricing="fixed", amount=Decimal("0"))
    payload = reservation_draft(res)["greeters"]
    assert {g["id"] for g in payload} == {greeter.pk, zero.pk}
    row = next(g for g in payload if g["id"] == greeter.pk)
    assert row["pricing"] == "fixed"
    assert row["amount"] == 50.0
    assert (row["firstName"], row["lastName"], row["email"]) == ("Ana", "Ruiz", "a@example.com")
    assert row["mobile"] == "(202) 555-0143"
    assert {"rate", "hours", "notes"} <= row.keys()
