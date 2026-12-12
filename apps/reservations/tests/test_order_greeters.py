"""Order-level greeters: the add / update / remove services and what they do to the order
total (spec 2026-12-11, "Money: order-level")."""

from datetime import date, time
from decimal import Decimal

import pytest
from django.utils import timezone

from apps.dispatch.factories import FarmInRequestFactory
from apps.leads.factories import LeadFactory
from apps.leads.models import Lead
from apps.payments.models import PaymentPlan
from apps.reservations import greeters
from apps.reservations.drafts import DraftError
from apps.reservations.factories import GreeterFactory, ReservationFactory
from apps.reservations.models import Greeter, Reservation

pytestmark = pytest.mark.django_db


def _data(**over) -> dict:
    return {"pricing": "fixed", "amount": "120", "firstName": "Ana", "lastName": "Diaz", **over}


def _trip(lead, **over) -> Reservation:
    over.setdefault("rate", Decimal("100"))
    return ReservationFactory(lead=lead, hours=1, min_hours=0, **over)


def test_no_live_trip_is_refused():
    lead = LeadFactory()
    with pytest.raises(greeters.GreeterRefused) as err:
        greeters.add_order_greeter(lead, _data(), user=None)
    assert str(err.value) == "Add a trip before adding a greeter to the order."
    assert not Greeter.objects.exists()


def test_only_cancelled_trips_is_refused():
    lead = LeadFactory()
    _trip(lead, trip_status=Reservation.TripStatus.CANCELLED)
    with pytest.raises(greeters.GreeterRefused) as err:
        greeters.add_order_greeter(lead, _data(), user=None)
    assert str(err.value) == "Add a trip before adding a greeter to the order."


def test_imported_history_order_is_refused():
    lead = LeadFactory(imported_history=True)
    _trip(lead)
    with pytest.raises(greeters.GreeterRefused) as err:
        greeters.add_order_greeter(lead, _data(), user=None)
    assert str(err.value) == "Greeters can't be added to an imported history order."


def test_gnet_farm_in_order_is_refused():
    req = FarmInRequestFactory()
    with pytest.raises(greeters.GreeterRefused) as err:
        greeters.add_order_greeter(req.lead, _data(), user=None)
    assert str(err.value) == "Greeters can't be added to a GNet farm-in order."


def test_add_defaults_when_and_where_from_the_first_live_trip_by_pickup():
    lead = LeadFactory()
    _trip(
        lead,
        pickup_date=date(2026, 5, 1),
        pickup_time=time(6, 0),
        pickup_timezone="America/Chicago",
        trip_status=Reservation.TripStatus.CANCELLED,
    )
    _trip(
        lead, pickup_date=date(2026, 6, 9), pickup_time=time(15, 0), pickup_timezone="Europe/London"
    )
    _trip(
        lead,
        pickup_date=date(2026, 6, 2),
        pickup_time=time(9, 30),
        pickup_timezone="America/New_York",
    )
    g = greeters.add_order_greeter(lead, _data(), user=None)
    assert g.is_order_level and g.lead == lead
    assert (g.service_date, g.start_time, g.timezone) == (
        date(2026, 6, 2),
        time(9, 30),
        "America/New_York",
    )
    assert g.total == Decimal("120.00")


def test_add_records_the_user_and_the_person():
    from apps.accounts.factories import UserFactory

    user = UserFactory()
    lead = LeadFactory()
    _trip(lead)
    g = greeters.add_order_greeter(
        lead, _data(email="ana@example.com", mobile="2025550123", notes="Door 3"), user=user
    )
    assert g.created_by == user
    assert (g.person_name, g.email, g.mobile, g.notes) == (
        "Ana Diaz",
        "ana@example.com",
        "+12025550123",
        "Door 3",
    )


def test_add_validates_like_the_editor():
    lead = LeadFactory()
    _trip(lead)
    with pytest.raises(DraftError):
        greeters.add_order_greeter(lead, _data(pricing="hourly", rate="40", hours="0"), user=None)
    with pytest.raises(DraftError):
        greeters.add_order_greeter(lead, _data(email="nope"), user=None)
    assert not Greeter.objects.exists()


def test_update_changes_the_row_and_keeps_the_level():
    lead = LeadFactory()
    _trip(lead)
    g = greeters.add_order_greeter(lead, _data(), user=None)
    out = greeters.update_greeter(
        g, _data(pricing="hourly", rate="47.33", hours="2.75", firstName="Bo"), user=None
    )
    out.refresh_from_db()
    assert out.pk == g.pk and out.is_order_level
    assert out.total == Decimal("130.16") and out.first_name == "Bo"


def test_update_refreshes_an_open_deposit_basis():
    lead = LeadFactory(status=Lead.Status.QUOTED)
    _trip(lead)
    plan = PaymentPlan.objects.create(lead=lead, quote_total=lead.quote_total)
    g = greeters.add_order_greeter(lead, _data(amount="50"), user=None)
    plan.refresh_from_db()
    assert plan.quote_total == Decimal("150.00")
    greeters.update_greeter(g, _data(amount="80"), user=None)
    plan.refresh_from_db()
    assert plan.quote_total == Decimal("180.00")
    greeters.remove_greeter(g, user=None)
    plan.refresh_from_db()
    assert plan.quote_total == Decimal("100.00")


def test_remove_deletes_before_booking():
    lead = LeadFactory(status=Lead.Status.QUOTED)
    _trip(lead)
    g = greeters.add_order_greeter(lead, _data(), user=None)
    greeters.remove_greeter(g, user=None)
    assert not Greeter.objects.filter(pk=g.pk).exists()


def test_remove_on_a_booked_order_says_cancel_instead():
    lead = LeadFactory(status=Lead.Status.BOOKED)
    _trip(lead)
    g = greeters.add_order_greeter(lead, _data(), user=None)
    with pytest.raises(greeters.GreeterRefused) as err:
        greeters.remove_greeter(g, user=None)
    assert str(err.value) == "Cancel this greeter instead."
    assert Greeter.objects.filter(pk=g.pk).exists()


def test_remove_on_an_engaged_order_says_cancel_instead():
    lead = LeadFactory(status=Lead.Status.ENGAGED)
    _trip(lead)
    g = greeters.add_order_greeter(lead, _data(), user=None)
    with pytest.raises(greeters.GreeterRefused) as err:
        greeters.remove_greeter(g, user=None)
    assert str(err.value) == "Cancel this greeter instead."


def test_remove_on_a_cancelled_order_that_took_money_says_cancel_instead():
    lead = LeadFactory(status=Lead.Status.QUOTED)
    _trip(lead)
    g = greeters.add_order_greeter(lead, _data(), user=None)
    Lead.objects.filter(pk=lead.pk).update(
        status=Lead.Status.LOST, paid_outside_amount=Decimal("50")
    )
    g.refresh_from_db()
    with pytest.raises(greeters.GreeterRefused) as err:
        greeters.remove_greeter(g, user=None)
    assert str(err.value) == "Cancel this greeter instead."
    assert Greeter.objects.filter(pk=g.pk).exists()


def test_remove_on_a_cancelled_order_with_cash_in_the_ledger_says_cancel_instead():
    from apps.payments import ledger
    from apps.payments.models import JournalEntry

    lead = LeadFactory(status=Lead.Status.QUOTED)
    _trip(lead)
    g = greeters.add_order_greeter(lead, _data(), user=None)
    ledger.post_capture(
        lead=lead,
        amount=Decimal("60.00"),
        kind=JournalEntry.Kind.DEPOSIT_CAPTURED,
        idempotency_key="greeter-cash",
    )
    Lead.objects.filter(pk=lead.pk).update(status=Lead.Status.LOST)
    g = Greeter.objects.get(pk=g.pk)

    with pytest.raises(greeters.GreeterRefused) as err:
        greeters.remove_greeter(g, user=None)

    assert str(err.value) == "Cancel this greeter instead."
    assert Greeter.objects.filter(pk=g.pk).exists()


def test_update_moves_the_date_and_time_and_keeps_the_zone():
    lead = LeadFactory()
    _trip(lead, pickup_timezone="America/Chicago")
    g = greeters.add_order_greeter(lead, _data(), user=None)
    out = greeters.update_greeter(g, _data(serviceDate="2026-08-03", startTime="07:45"), user=None)
    out.refresh_from_db()
    assert out.service_date == date(2026, 8, 3) and out.start_time == time(7, 45)
    assert out.timezone == "America/Chicago"


def test_update_refuses_a_bad_date_or_time():
    lead = LeadFactory()
    _trip(lead)
    g = greeters.add_order_greeter(lead, _data(), user=None)
    with pytest.raises(DraftError):
        greeters.update_greeter(g, _data(serviceDate="soon"), user=None)
    with pytest.raises(DraftError):
        greeters.update_greeter(g, _data(startTime="25:99"), user=None)


def test_update_refuses_a_cancelled_or_reversed_greeter():
    lead = LeadFactory()
    _trip(lead)
    g = greeters.add_order_greeter(lead, _data(), user=None)
    Greeter.objects.filter(pk=g.pk).update(cancelled_at=timezone.now())
    with pytest.raises(greeters.GreeterRefused) as err:
        greeters.update_greeter(Greeter.objects.get(pk=g.pk), _data(), user=None)
    assert str(err.value) == "A cancelled greeter can't be changed."
    Greeter.objects.filter(pk=g.pk).update(
        cancelled_at=None, revenue_status=Reservation.RevenueStatus.REVERSED
    )
    with pytest.raises(greeters.GreeterRefused):
        greeters.update_greeter(Greeter.objects.get(pk=g.pk), _data(), user=None)


def test_update_refuses_history_and_farm_in_orders():
    lead = LeadFactory()
    _trip(lead)
    g = greeters.add_order_greeter(lead, _data(), user=None)
    Lead.objects.filter(pk=lead.pk).update(imported_history=True)
    with pytest.raises(greeters.GreeterRefused) as err:
        greeters.update_greeter(Greeter.objects.get(pk=g.pk), _data(), user=None)
    assert str(err.value) == "Greeters can't be added to an imported history order."
    req = FarmInRequestFactory()
    other = GreeterFactory(order_level=True, lead=req.lead)
    with pytest.raises(greeters.GreeterRefused) as err:
        greeters.update_greeter(other, _data(), user=None)
    assert str(err.value) == "Greeters can't be added to a GNet farm-in order."


def test_update_and_remove_leave_a_trip_greeter_to_the_editor():
    trip = ReservationFactory()
    g = GreeterFactory(reservation=trip, lead=trip.lead)
    with pytest.raises(greeters.GreeterRefused):
        greeters.update_greeter(g, _data(), user=None)
    with pytest.raises(greeters.GreeterRefused):
        greeters.remove_greeter(g, user=None)


# --- the order total ---------------------------------------------------------------------


def test_quote_total_includes_an_order_greeter():
    lead = LeadFactory()
    _trip(lead)
    GreeterFactory(order_level=True, lead=lead, amount=Decimal("40"))
    GreeterFactory(order_level=True, lead=lead, pricing="hourly", rate="47.33", hours="2.75")
    assert lead.order_greeter_total == Decimal("170.16")
    assert lead.quote_total == Decimal("270.16")


def test_a_trip_level_greeter_is_not_counted_twice():
    lead = LeadFactory()
    trip = _trip(lead)
    GreeterFactory(reservation=trip, lead=lead, amount=Decimal("25"))
    assert lead.order_greeter_total == Decimal("0.00")
    assert lead.quote_total == Decimal("125.00")


def test_a_cancelled_greeter_whose_money_is_kept_stays_in_the_total():
    lead = LeadFactory()
    _trip(lead)
    GreeterFactory(
        order_level=True,
        lead=lead,
        amount=Decimal("60"),
        revenue_status=Reservation.RevenueStatus.RECOGNIZED,
    )
    assert lead.quote_total == Decimal("160.00")


def test_a_reversed_greeter_drops_out_of_the_total():
    lead = LeadFactory()
    _trip(lead)
    GreeterFactory(
        order_level=True,
        lead=lead,
        amount=Decimal("60"),
        revenue_status=Reservation.RevenueStatus.REVERSED,
    )
    assert lead.quote_total == Decimal("100.00")


def test_the_total_reads_a_prefetched_list_without_a_query(django_assert_num_queries):
    lead = LeadFactory()
    _trip(lead)
    GreeterFactory(order_level=True, lead=lead, amount=Decimal("40"))
    loaded = Lead.objects.prefetch_related("reservations", greeters.ORDER_GREETERS).get(pk=lead.pk)
    with django_assert_num_queries(0):
        assert loaded.quote_total == Decimal("140.00")


# --- the booked snapshot -----------------------------------------------------------------


def test_booking_freezes_each_order_greeters_total():
    from apps.reservations import pricing

    lead = LeadFactory()
    _trip(lead)
    g = GreeterFactory(order_level=True, lead=lead, amount=Decimal("40"))
    other = GreeterFactory(order_level=True, lead=lead, amount=Decimal("15"))
    assert pricing.freeze_booked_totals(lead) == 3  # the trip and both greeters
    g.refresh_from_db()
    other.refresh_from_db()
    assert (g.booked_total, other.booked_total) == (Decimal("40.00"), Decimal("15.00"))
    g.amount = Decimal("90")
    g.save()
    assert pricing.freeze_booked_totals(lead) == 0  # idempotent: nothing re-frozen
    g.refresh_from_db()
    assert g.booked_total == Decimal("40.00")
