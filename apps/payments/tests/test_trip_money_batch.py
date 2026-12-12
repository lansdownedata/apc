"""`trip_money.allocations`: every order's prepaid shares in a fixed number of queries, by
the same rule as one order's `allocation` (a customer with years of history exports them
all at once)."""

from datetime import date, time, timedelta
from decimal import Decimal

import pytest
from django.utils import timezone

from apps.leads.factories import LeadFactory
from apps.leads.models import Lead
from apps.payments import trip_money
from apps.payments.factories import ChargeFactory, PaymentPlanFactory
from apps.payments.models import Charge
from apps.payments.tests.three_trip_order import (
    add_overtime,
    cancel_with_refund,
    paid_three_trip_order,
    restore_without_charge,
)
from apps.reservations.factories import ReservationFactory
from apps.reservations.models import Reservation, TripReview

pytestmark = pytest.mark.django_db

S = Reservation.TripStatus


def _order(*statuses: str, prepaid: str = "300.00", plan: bool = True) -> Lead:
    lead = LeadFactory(status=Lead.Status.BOOKED)
    for i, status in enumerate(statuses):
        ReservationFactory(
            lead=lead,
            trip_status=status,
            booked_total=Decimal("185.00"),
            pickup_date=date(2026, 12, 1) + timedelta(days=i),
            pickup_time=time(9, 0),
        )
    if plan:
        made = PaymentPlanFactory(lead=lead, quote_total=Decimal("600.00"))
        ChargeFactory(
            plan=made,
            kind=Charge.Kind.DEPOSIT,
            amount=Decimal(prepaid),
            status=Charge.Status.SUCCEEDED,
        )
    return lead


def _orders() -> list[Lead]:
    """Orders covering each branch of the rule: no plan, a plain cancellation that takes
    nothing, an order-level refund, a pending charge that does not count, a trip-level
    refund that leaves the pool alone, a settled trip's frozen share, and no trips."""
    no_plan = _order(S.DONE, S.DONE, plan=False)
    cancelled_first = _order(S.CANCELLED, S.DONE, S.DONE)
    refunded = _order(S.DONE, S.DONE)
    ChargeFactory(
        plan=refunded.payment,
        kind=Charge.Kind.REFUND,
        amount=Decimal("50.00"),
        status=Charge.Status.SUCCEEDED,
    )
    ChargeFactory(
        plan=refunded.payment,
        kind=Charge.Kind.BALANCE,
        amount=Decimal("300.00"),
        status=Charge.Status.PENDING,
    )
    trip_refund = _order(S.DONE, S.DONE)
    ChargeFactory(
        plan=trip_refund.payment,
        kind=Charge.Kind.REFUND,
        reservation=trip_refund.reservations.first(),
        amount=Decimal("40.00"),
        status=Charge.Status.SUCCEEDED,
    )
    settled = _order(S.DONE, S.DONE, S.LATE_CANCEL)
    last = settled.reservations.order_by("-pickup_date").first()
    TripReview.objects.create(
        reservation=last, processed_at=timezone.now(), prepaid_share=Decimal("120.00")
    )
    empty = _order()
    return [no_plan, cancelled_first, refunded, trip_refund, settled, empty]


def test_allocations_match_each_orders_allocation():
    leads = _orders()
    batched = trip_money.allocations(leads)
    assert set(batched) == {lead.pk for lead in leads}
    for lead in leads:
        assert batched[lead.pk] == trip_money.allocation(lead)
    # Not vacuous: the cancelled trip took nothing and the settled one kept its share.
    cancelled_first, settled = leads[1], leads[4]
    assert sorted(batched[cancelled_first.pk].values()) == [
        Decimal("0.00"),
        Decimal("115.00"),
        Decimal("185.00"),
    ]
    assert Decimal("120.00") in batched[settled.pk].values()


def test_allocations_cost_the_same_for_any_number_of_orders(django_assert_num_queries):
    leads = _orders()
    # Succeeded order-level charges, settled trips' frozen shares, the orders' trips.
    with django_assert_num_queries(3):
        trip_money.allocations(leads[:2])
    with django_assert_num_queries(3):
        trip_money.allocations(leads)


def test_no_orders_cost_nothing(django_assert_num_queries):
    with django_assert_num_queries(0):
        assert trip_money.allocations([]) == {}


# --- a short pool: base prices first, then refund holes, then overtime ---------------------
# The fixture's trips are $300 transfers at one billed hour, so an hour of overtime (wait
# time) is $300.00 with no gratuity on it: trip A's live total becomes $600.00.


def _succeeded(lead, kind: str, amount: str, *, trip=None) -> None:
    lead.payment.charges.create(
        kind=kind,
        amount=Decimal(amount),
        reservation=trip,
        status=Charge.Status.SUCCEEDED,
        stripe_payment_intent_id=f"pi_{kind}_{amount}_{getattr(trip, 'pk', 0)}",
        idempotency_key=f"seed-{kind}-{amount}-{getattr(trip, 'pk', 0)}",
    )


def _apc_100086():
    """APC-100086 as the run left it: $2,103.34 collected on the order (deposit, balance
    and a later $542.34 balance), $300.00 refunded against A and $242.34 against C, both
    trips live, A carrying an hour of overtime."""
    lead, a, b, c = paid_three_trip_order()
    _succeeded(lead, Charge.Kind.BALANCE, "542.34")
    _succeeded(lead, Charge.Kind.REFUND, "300.00", trip=a)
    _succeeded(lead, Charge.Kind.REFUND, "242.34", trip=c)
    add_overtime(a, hours=1)
    assert trip_money.order_prepaid(lead) == Decimal("2103.34")
    return lead, a, b, c


def test_overtime_is_owed_by_its_own_trip_when_the_pool_is_short():
    lead, a, b, c = paid_three_trip_order()  # collected 1561 = 300 + 961 + 300
    add_overtime(a, hours=1)
    assert a.line_total == Decimal("600.00")
    assert trip_money.money_for(a).difference == Decimal("300.00")
    assert trip_money.money_for(c).difference == Decimal("0.00")
    assert trip_money.money_for(b).difference == Decimal("0.00")


def test_a_restored_unpaid_trip_is_the_one_that_owes():
    lead, a, b, c = paid_three_trip_order()
    lead = cancel_with_refund(lead, a, Decimal("300.00"))
    restore_without_charge(lead, a)
    assert trip_money.money_for(a).difference == Decimal("300.00")
    assert trip_money.money_for(c).difference == Decimal("0.00")
    assert trip_money.money_for(b).difference == Decimal("0.00")


def test_a_later_balance_fills_refund_holes_before_overtime():
    lead, a, b, c = _apc_100086()
    assert trip_money.money_for(a).difference == Decimal("300.00")
    assert trip_money.money_for(c).difference == Decimal("0.00")
    assert trip_money.money_for(b).difference == Decimal("0.00")


def test_fully_covered_order_allocates_as_before():
    lead, a, b, c = _apc_100086()
    _succeeded(lead, Charge.Kind.BALANCE, "300.00")  # pool 2403.34 = 1861 live + 542.34 holes
    assert trip_money.allocation(lead) == {
        a.pk: Decimal("900.00"),
        b.pk: Decimal("961.00"),
        c.pk: Decimal("542.34"),
    }
    for trip in (a, b, c):
        assert trip_money.money_for(trip).difference == Decimal("0.00")


# --- money refunded against a cancelled trip has left the order -----------------------------


def test_a_cancelled_trips_refund_does_not_pay_a_siblings_overtime():
    lead, a, b, c = paid_three_trip_order()
    lead = cancel_with_refund(lead, c, Decimal("300.00"))
    add_overtime(a, hours=1)
    assert trip_money.money_for(a).difference == Decimal("300.00")
    assert trip_money.money_for(b).difference == Decimal("0.00")


def test_overtime_then_a_pro_rata_cancel_leaves_the_overtime_owed():
    from apps.payments import services

    lead, a, b, c = paid_three_trip_order()
    add_overtime(a, hours=1)
    lead = Lead.objects.get(pk=lead.pk)
    share = services.cancel_shares(lead)[c.pk]
    assert Decimal("0.00") < share < Decimal("300.00")  # pro rata against $1,861.00 of trips
    lead = cancel_with_refund(lead, c, share)
    a.refresh_from_db()
    assert trip_money.money_for(a).difference == services.remaining_balance(lead)
    assert trip_money.money_for(a).difference > Decimal("0.00")


def test_a_settled_cancelled_trips_refund_is_not_taken_twice():
    """A processed trip keeps its frozen share; a refund against it after it is cancelled
    comes out of that share, never out of its siblings' money as well."""
    lead, a, b, c = paid_three_trip_order()
    TripReview.objects.create(
        reservation=c, processed_at=timezone.now(), prepaid_share=Decimal("300.00")
    )
    _succeeded(lead, Charge.Kind.REFUND, "300.00", trip=c)
    c.trip_status = S.CANCELLED
    c.save(update_fields=["trip_status", "updated_at"])
    assert trip_money.money_for(a).difference == Decimal("0.00")
    assert trip_money.money_for(b).difference == Decimal("0.00")
