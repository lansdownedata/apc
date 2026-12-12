"""`Reservation.price`: what a trip costs now, kept on the row so SQL can add prices up.

Every path that changes a pricing input goes through `save()`, which works the price out
again. Each test re-reads the row and compares the column with the `line_total` property.
"""

from datetime import date
from decimal import Decimal

import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext

from apps.accounts.factories import UserFactory
from apps.audit import registry
from apps.dispatch import farm_in
from apps.dispatch.models import FarmInRequest
from apps.dispatch.tests.farm_in_payload import sample_payload
from apps.imports.tests.la_helpers import apply_all, preview, trip_pair
from apps.leads import services as lead_services
from apps.leads.factories import LeadFactory, VehicleTypeFactory
from apps.leads.models import Lead, VehicleType
from apps.reservations import drafts, groups, pricing
from apps.reservations.factories import ReservationFactory, TripExtraFactory
from apps.reservations.models import Reservation, TripExtra, TripReview
from apps.reservations.services import record_cancellation, record_restoration

pytestmark = pytest.mark.django_db
LA_TOTAL = Decimal("1681.63")  # what `trip_pair` is worth


def stored(trip) -> tuple[Decimal, Decimal]:
    row = Reservation.objects.get(pk=trip.pk)
    return row.price, row.line_total


def assert_stored(trip, price: str) -> None:
    assert stored(trip) == (Decimal(price), Decimal(price))


def _payload(**over) -> dict:
    return {
        "tripType": "transfer",
        "date": "2027-07-04",
        "time": "15:00",
        "vehicle": "",
        "pax": 3,
        "rate": 185,
        "hours": 1,
        "minHours": 0,
        "stops": [{"address": "Dulles", "note": ""}, {"address": "The Ritz", "note": ""}],
    } | over


# --- save() --------------------------------------------------------------------------


def test_a_full_save_stores_the_line_total():
    assert_stored(ReservationFactory(rate=Decimal("185"), hours=2, gratuity_pct=20), "444.00")


def test_an_overtime_only_save_stores_the_new_price():
    trip = ReservationFactory(rate=Decimal("100"), hours=3)
    trip.overtime_hours = 1
    trip.save(update_fields=["overtime_hours", "updated_at"])
    assert_stored(trip, "400.00")


def test_an_extra_added_and_removed_moves_the_price():
    trip = ReservationFactory(rate=Decimal("100"), hours=1)
    extra = TripExtraFactory(reservation=trip, kind=TripExtra.Kind.OTHER, amount=Decimal("57"))
    assert_stored(trip, "157.00")
    extra.delete()
    assert_stored(trip, "100.00")


def test_a_stale_copy_saving_overtime_uses_the_rate_in_the_database():
    trip = ReservationFactory(rate=Decimal("100"), hours=1)
    stale = Reservation.objects.get(pk=trip.pk)
    trip.rate = Decimal("200")
    trip.save()

    stale.overtime_hours = 1
    stale.save(update_fields=["overtime_hours"])

    assert_stored(trip, "400.00")
    assert stale.price == Decimal("400.00")


def test_a_save_that_touches_no_price_input_writes_no_price():
    trip = ReservationFactory(rate=Decimal("100"), hours=1)
    trip.customer_reference = "PO 7"
    with CaptureQueriesContext(connection) as queries:
        trip.save(update_fields=["customer_reference"])
    updates = [q["sql"] for q in queries if q["sql"].startswith("UPDATE")]
    assert updates and not any("price" in sql for sql in updates)


def test_the_deposit_signal_watches_every_price_input():
    assert lead_services.PRICE_FIELDS == Reservation.PRICE_INPUTS | {"trip_type", "revenue_status"}


def test_price_is_not_in_the_audit_history():
    assert "price" in registry.effective_exclude(Reservation)


# --- every real save path --------------------------------------------------------------


def test_money_rounds_to_cents():
    assert drafts._money("185.333") == Decimal("185.33")


def test_an_absurd_amount_is_refused_not_a_crash():
    with pytest.raises(drafts.DraftError):
        drafts._money("1e40")


def test_the_editor_stores_the_price_it_shows():
    lead = LeadFactory()
    trip = drafts.save_reservation_from_draft(
        lead,
        _payload(
            rate="185.333", hours=3, extras=[{"kind": "tolls", "label": "Tolls", "amount": "10"}]
        ),
    )
    assert_stored(trip, "565.99")
    drafts.save_reservation_from_draft(lead, _payload(rate=100, hours=2), instance=trip)
    assert_stored(trip, "200.00")


def test_a_copy_prices_itself_without_the_sources_overtime_and_extras():
    source = ReservationFactory(rate=Decimal("100"), hours=2, overtime_hours=1)
    TripExtraFactory(reservation=source, amount=Decimal("25"))
    assert_stored(groups.clone_reservation(source, 1), "200.00")
    [other_day] = groups.copy_to_dates(Reservation.objects.get(pk=source.pk), [date(2027, 8, 1)])
    assert_stored(other_day, "200.00")


def test_apply_to_group_reprices_each_sibling_with_its_own_overtime():
    trip = ReservationFactory(rate=Decimal("100"), hours=2)
    groups.set_group_size(trip, 2)
    trip.refresh_from_db()
    sibling = Reservation.objects.filter(group_key=trip.group_key).exclude(pk=trip.pk).get()
    sibling.overtime_hours = 1
    sibling.save()
    trip.rate = Decimal("150")
    trip.save()
    groups.apply_to_group(trip)
    assert_stored(trip, "300.00")
    assert_stored(sibling, "450.00")


def test_review_overtime_moves_the_price():
    trip = ReservationFactory(rate=Decimal("100"), hours=2)
    review = TripReview.objects.create(reservation=trip, billable_overtime_minutes=60)
    pricing.apply_review_overtime(review)
    assert_stored(trip, "300.00")


def test_a_gnet_order_arrives_priced():
    vehicle = VehicleTypeFactory(name="Luxury Sedan")
    VehicleType.objects.filter(pk=vehicle.pk).update(
        rate=Decimal("165"), transfer_min_hours=1, hourly_min_hours=3
    )
    farm_in.handle_new(sample_payload(), transaction_id="t-1", delivery_id="d-1")
    trip = FarmInRequest.objects.get(transaction_id="t-1").reservation
    price, total = stored(trip)
    assert price == total > 0


def test_a_limoanywhere_import_stores_its_total():
    VehicleTypeFactory(name="Luxury Sedans")
    user = UserFactory()
    apply_all(preview([trip_pair("50001", -30)], user=user), user)
    trip = Reservation.objects.get(la_confirmation="50001")
    assert stored(trip) == (LA_TOTAL, LA_TOTAL)
    assert trip.booked_total == LA_TOTAL


def test_cancel_and_restore_keep_the_price():
    trip = ReservationFactory(
        lead=LeadFactory(status=Lead.Status.BOOKED), rate=Decimal("100"), hours=2
    )
    record_cancellation(trip, Reservation.TripStatus.CANCELLED, reason="Called off")
    assert_stored(trip, "200.00")
    record_restoration(trip)
    assert_stored(trip, "200.00")
