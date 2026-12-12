"""Restore a cancelled trip and charge back what its cancellation refunded.

Stripe is mocked throughout and the key is blanked so an unmocked call can't reach it.
"""

from datetime import date, timedelta
from decimal import Decimal
from unittest.mock import MagicMock, patch

import pytest
import stripe
from django.urls import reverse
from django.utils import timezone

from apps.accounts.factories import UserFactory
from apps.accounts.models import User
from apps.leads.models import Lead
from apps.messaging import events
from apps.messaging.factories import MessageRowFactory
from apps.messaging.models import TouchPoint
from apps.notifications.models import Notification
from apps.payments import ledger, services, trip_money, webhooks
from apps.payments.factories import PaymentPlanFactory
from apps.payments.models import Charge, JournalEntry, PaymentPlan
from apps.payments.tasks import charge_due_balances
from apps.reservations.factories import TransferReservationFactory
from apps.reservations.models import Reservation, TripStatusEvent

pytestmark = pytest.mark.django_db

REFUND = "apps.payments.services.stripe.Refund.create"
TS = Reservation.TripStatus


@pytest.fixture(autouse=True)
def _no_real_stripe(settings):
    settings.STRIPE_SECRET_KEY = ""
    with patch("apps.integrations.la_sync.push_lead_bookings"):
        yield


def _order(paid="500.00", *, kind=Charge.Kind.DEPOSIT, rates=("500.00", "500.00"), days=60):
    """A booked card order of two trips ($1,000) with `paid` collected on the order and a
    Visa on file: the 50% deposit by default, both halves when `paid` is the whole total."""
    plan = PaymentPlanFactory(quote_total=Decimal("1000.00"), deposit_pct=50)
    lead = plan.lead
    lead.reservations.all().delete()  # the factory's own trip; each test names its own
    lead.status = Lead.Status.BOOKED
    lead.save(update_fields=["status", "updated_at"])
    trips = []
    for i, rate in enumerate(rates):
        when = timezone.now() + timedelta(days=days + i)
        trip = TransferReservationFactory(
            lead=lead,
            rate=Decimal(rate),
            pickup_date=when.date(),
            pickup_time=when.time(),
            trip_status=TS.UNASSIGNED,
        )
        trip.booked_total = trip.line_total
        trip.save(update_fields=["booked_total"])
        trips.append(trip)
    paid = Decimal(paid)
    if paid:
        charge = plan.charges.create(
            kind=kind,
            amount=paid,
            status=Charge.Status.SUCCEEDED,
            stripe_payment_intent_id=f"pi_seed_{plan.pk}",
            idempotency_key=f"seed-{plan.pk}",
        )
        ledger.post_capture(
            lead=lead,
            amount=paid,
            kind=JournalEntry.Kind.DEPOSIT_CAPTURED,
            idempotency_key=f"cap-seed-{plan.pk}",
            charge=charge,
        )
    plan.deposit_status = (
        PaymentPlan.DepositStatus.PAID if paid >= 500 else PaymentPlan.DepositStatus.REQUESTED
    )
    plan.balance_status = (
        PaymentPlan.BalanceStatus.PAID
        if paid >= 1000
        else PaymentPlan.BalanceStatus.SCHEDULED
        if paid >= 500
        else PaymentPlan.BalanceStatus.NA
    )
    plan.stripe_customer_id, plan.stripe_payment_method_id = "cus_1", "pm_1"
    plan.card_brand, plan.card_last4 = "visa", "4242"
    plan.save()
    return plan, trips


def _admin():
    return UserFactory(role=User.Role.OWNER_ADMIN)


def _agent(payments=True):
    return UserFactory(role=User.Role.AGENT, can_manage_payments=payments)


def _refunds():
    return patch(REFUND, side_effect=lambda **kw: MagicMock(id=f"re_{kw['amount']}"))


def _charges(pi="pi_restore"):
    """Stripe accepting the off-session charge-back."""
    return patch.object(
        stripe.PaymentIntent,
        "create",
        side_effect=lambda **kw: MagicMock(id=pi, status="succeeded", amount=kw["amount"]),
    )


def _cancel(plan, trips, **kwargs):
    with _refunds():
        return services.cancel_trips(
            plan.lead, trips, user=_admin(), reason="Customer cancelled", **kwargs
        )


def _fresh(lead):
    return Lead.objects.get(pk=lead.pk)


def _state(plan) -> dict:
    """Everything the money model says about the order, to compare across a round trip."""
    lead = _fresh(plan.lead)
    plan = PaymentPlan.objects.get(pk=plan.pk)
    trips = list(lead.reservations.order_by("pk"))
    return {
        "lead": lead.status,
        "trips": [(t.trip_status, t.revenue_status) for t in trips],
        "plan": (plan.deposit_status, plan.balance_status),
        "due": plan.balance_due_date,
        "owed": services.remaining_balance(lead),
        "owed_kind": services.owed(lead),
        "collected": ledger.order_balances(lead)["collected"],
        "deferred": ledger.order_balances(lead)["deferred"],
        "allocation": trip_money.allocation(lead),
        "differences": [trip_money.money_for(t).difference for t in trips],
    }


# --- what the cancellation records ---------------------------------------------------------


def test_a_partial_cancel_stamps_what_it_refunded_against_the_trip():
    plan, (a, b) = _order()
    _cancel(plan, [a])
    a.refresh_from_db(), b.refresh_from_db()
    assert (a.cancel_refund, a.cancel_refund_whole) == (Decimal("250.00"), False)
    assert (b.cancel_refund, b.cancel_refund_whole) == (Decimal("0.00"), False)


def test_a_whole_cancel_stamps_each_trips_share_of_the_one_refund():
    plan, (a, b) = _order(rates=("300.00", "100.00"))
    result = _cancel(plan, [a, b])
    a.refresh_from_db(), b.refresh_from_db()
    assert result.order_cancelled and result.refunded == Decimal("500.00")
    assert (a.cancel_refund, a.cancel_refund_whole) == (Decimal("375.00"), True)
    assert (b.cancel_refund, b.cancel_refund_whole) == (Decimal("125.00"), True)


# --- restore with the charge ---------------------------------------------------------------


@pytest.mark.parametrize("paid", ["500.00", "1000.00"])
def test_cancel_then_restore_with_charge_puts_the_money_back_as_it_was(paid):
    plan, (a, b) = _order(paid)
    before = _state(plan)
    _cancel(plan, [a])
    assert _state(plan) != before
    who = _agent()

    with _charges() as create:
        result = services.restore_trip(_fresh(plan.lead), a, user=who, charge=True)

    refunded = Decimal(paid) / 2
    assert result.charged == refunded and result.owed == Decimal("0.00")
    assert _state(plan) == before
    # The refund sat on the trip, so the charge-back does too: one trip charge.
    charge = plan.charges.get(kind=Charge.Kind.TRIP)
    assert (charge.status, charge.amount, charge.reservation) == ("succeeded", refunded, a)
    assert (charge.card_brand, charge.card_last4) == ("visa", "4242")
    sent = create.call_args.kwargs
    assert sent["amount"] == int(refunded * 100) and sent["off_session"] is True
    assert sent["customer"] == "cus_1" and sent["payment_method"] == "pm_1"
    assert sent["metadata"]["kind"] == "trip" and sent["metadata"]["charge_id"] == str(charge.pk)
    assert sent["idempotency_key"] == charge.idempotency_key
    a.refresh_from_db()
    assert (a.cancel_reason, a.cancel_covid, a.cancelled_at, a.cancelled_by) == (
        "",
        False,
        None,
        None,
    )
    assert a.restored_by == who and a.restored_at is not None
    assert (a.cancel_refund, a.cancel_refund_whole) == (Decimal("0.00"), False)
    last = TripStatusEvent.objects.filter(reservation=a).order_by("-pk").first()
    assert (last.status, last.changed_by) == (TS.UNASSIGNED, who)


def test_restoring_one_trip_of_a_wholly_cancelled_order_books_it_again():
    plan, (a, b) = _order("1000.00")
    _cancel(plan, [a, b])
    lead = _fresh(plan.lead)
    plan.refresh_from_db()
    assert lead.status == Lead.Status.LOST
    assert (plan.deposit_status, plan.balance_status) == ("requested", "na")

    with _charges() as create:
        result = services.restore_trip(lead, a, user=_admin(), charge=True)

    lead = _fresh(lead)
    a.refresh_from_db(), b.refresh_from_db(), plan.refresh_from_db()
    assert result.order_rebooked is True and result.charged == Decimal("500.00")
    assert (lead.status, lead.lost_reason) == (Lead.Status.BOOKED, "")
    assert (a.trip_status, a.revenue_status) == (TS.UNASSIGNED, "deferred")
    assert (b.trip_status, b.revenue_status) == (TS.CANCELLED, "reversed")
    # The refund was the order's, so the charge-back is order money again.
    charge = plan.charges.get(kind=Charge.Kind.BALANCE)
    assert (charge.status, charge.amount, charge.reservation) == ("succeeded", 500, None)
    assert create.call_args.kwargs["metadata"]["kind"] == "balance"
    assert ledger.order_balances(lead)["collected"] == Decimal("500.00")
    assert services.remaining_balance(lead) == Decimal("0.00")
    assert trip_money.allocation(lead) == {a.pk: Decimal("500.00"), b.pk: Decimal("0.00")}
    assert trip_money.money_for(a).difference == Decimal("0.00")
    # The plan reopens on the order as it stands now, one $500 trip, paid in full.
    assert plan.quote_total == Decimal("500.00")
    assert (plan.deposit_status, plan.balance_status) == ("paid", "paid")


def test_restoring_both_trips_of_a_wholly_cancelled_order_is_the_order_as_it_was():
    plan, (a, b) = _order()
    before = _state(plan)
    _cancel(plan, [a, b])

    with _charges("pi_a"):
        services.restore_trip(_fresh(plan.lead), a, user=_admin(), charge=True)
    with _charges("pi_b"):
        services.restore_trip(_fresh(plan.lead), b, user=_admin(), charge=True)

    assert _state(plan) == before


def test_the_charge_back_is_capped_at_what_the_restored_trip_owes_now():
    plan, (a, b) = _order("1000.00")
    _cancel(plan, [a])
    # Repriced while it was cancelled: it now costs less than its cancellation refunded.
    a.refresh_from_db()
    a.rate = Decimal("300.00")
    a.save(update_fields=["rate", "updated_at"])

    quote = services.restore_quote(_fresh(plan.lead), a)
    assert (quote.refunded, quote.amount) == (Decimal("500.00"), Decimal("300.00"))
    with _charges():
        result = services.restore_trip(_fresh(plan.lead), a, user=_admin(), charge=True)
    assert result.charged == Decimal("300.00")
    assert services.remaining_balance(_fresh(plan.lead)) == Decimal("0.00")


# --- restore without the charge ------------------------------------------------------------


def test_restore_without_charge_leaves_the_refund_owed_and_charges_nothing():
    plan, (a, b) = _order("1000.00")
    _cancel(plan, [a])

    with patch.object(stripe.PaymentIntent, "create") as create:
        result = services.restore_trip(_fresh(plan.lead), a, user=_admin(), charge=False)

    create.assert_not_called()
    lead = _fresh(plan.lead)
    a.refresh_from_db(), plan.refresh_from_db()
    assert (result.charged, result.owed) == (Decimal("0.00"), Decimal("500.00"))
    assert (a.trip_status, a.revenue_status) == (TS.UNASSIGNED, "deferred")
    assert services.remaining_balance(lead) == Decimal("500.00")
    assert services.owed(lead) == (Charge.Kind.BALANCE, Decimal("500.00"))
    assert trip_money.money_for(a).difference == Decimal("500.00")
    assert trip_money.money_for(b).difference == Decimal("0.00")
    # The paid balance went back at the cancel and is owed again: scheduled, not paid.
    assert (plan.deposit_status, plan.balance_status) == ("paid", "scheduled")


def test_the_balance_cron_takes_an_uncharged_restore_on_the_balance_date_not_before():
    plan, (a, b) = _order("1000.00", days=60)
    _cancel(plan, [a])
    services.restore_trip(_fresh(plan.lead), a, user=_admin(), charge=False)

    # Sixty days out the balance isn't due for a month: the 6am run leaves the card alone.
    with patch.object(stripe.PaymentIntent, "create") as create:
        assert charge_due_balances() == 0
    create.assert_not_called()

    for trip in (a, b):
        trip.pickup_date = date.today() + timedelta(days=10)
        trip.save(update_fields=["pickup_date", "updated_at"])
    with _charges("pi_cron") as create:
        assert charge_due_balances() == 1
    assert create.call_args.kwargs["amount"] == 50000
    plan.refresh_from_db()
    assert plan.balance_status == PaymentPlan.BalanceStatus.PAID
    assert services.remaining_balance(_fresh(plan.lead)) == Decimal("0.00")


def test_an_uncharged_restore_of_a_wholly_cancelled_order_schedules_nothing():
    """Nothing is held on the order again, so nothing is scheduled for the cron to take:
    the deposit is asked for by link, as on any order whose deposit isn't in."""
    plan, (a, b) = _order("1000.00", days=10)
    _cancel(plan, [a, b])

    services.restore_trip(_fresh(plan.lead), a, user=_admin(), charge=False)

    lead = _fresh(plan.lead)
    plan.refresh_from_db()
    assert lead.status == Lead.Status.BOOKED
    assert (plan.deposit_status, plan.balance_status) == ("requested", "na")
    assert services.remaining_balance(lead) == Decimal("500.00")
    assert services.owed(lead) == (Charge.Kind.DEPOSIT, Decimal("250.00"))
    with patch.object(stripe.PaymentIntent, "create") as create:
        assert charge_due_balances() == 0
    create.assert_not_called()


def test_nothing_collected_means_nothing_to_charge_back():
    plan, (a, b) = _order("0.00")
    _cancel(plan, [a])
    lead = _fresh(plan.lead)

    a.refresh_from_db()
    quote = services.restore_quote(lead, a)
    assert (quote.refunded, quote.amount, quote.can_charge) == (0, 0, False)
    with pytest.raises(services.PaymentError, match="nothing to charge"):
        services.restore_trip(lead, a, user=_admin(), charge=True)
    result = services.restore_trip(lead, a, user=_admin(), charge=False)

    a.refresh_from_db()
    assert a.trip_status == TS.UNASSIGNED and result.owed == Decimal("0.00")
    assert not plan.charges.exclude(kind=Charge.Kind.REFUND).exists()


# --- the charge fails ------------------------------------------------------------------------


def test_a_declined_charge_restores_nothing():
    plan, (a, b) = _order("1000.00")
    _cancel(plan, [a])
    cancelled = _state(plan)
    err = stripe.error.CardError("Your card was declined.", "card", "card_declined")

    with patch.object(stripe.PaymentIntent, "create", side_effect=err):
        with pytest.raises(services.PaymentError, match="declined"):
            services.restore_trip(_fresh(plan.lead), a, user=_admin(), charge=True)

    assert _state(plan) == cancelled
    a.refresh_from_db()
    assert a.trip_status == TS.CANCELLED and a.cancel_reason == "Customer cancelled"
    assert a.cancel_refund == Decimal("500.00") and a.restored_at is None
    failed = plan.charges.get(kind=Charge.Kind.TRIP)
    assert failed.status == Charge.Status.FAILED and "declined" in failed.failure_reason


def test_a_declined_charge_leaves_a_wholly_cancelled_order_lost_and_its_plan_closed():
    plan, (a, b) = _order("1000.00")
    _cancel(plan, [a, b])
    err = stripe.error.CardError("Your card was declined.", "card", "card_declined")

    with patch.object(stripe.PaymentIntent, "create", side_effect=err):
        with pytest.raises(services.PaymentError, match="declined"):
            services.restore_trip(_fresh(plan.lead), a, user=_admin(), charge=True)

    plan.refresh_from_db()
    assert _fresh(plan.lead).status == Lead.Status.LOST
    assert (plan.deposit_status, plan.balance_status) == ("requested", "na")
    # The decline's own webhook must not fail the balance of an order that has none.
    failed = plan.charges.get(kind=Charge.Kind.BALANCE)
    failed.stripe_payment_intent_id = "pi_declined"
    failed.save(update_fields=["stripe_payment_intent_id"])
    webhooks.process_stripe_event(
        {
            "type": "payment_intent.payment_failed",
            "data": {
                "object": {
                    "id": "pi_declined",
                    "metadata": {
                        "lead_id": str(plan.lead_id),
                        "kind": "balance",
                        "charge_id": str(failed.pk),
                        "restore_trip": str(a.pk),
                    },
                    "last_payment_error": {"message": "Your card was declined."},
                }
            },
        }
    )
    plan.refresh_from_db()
    assert plan.balance_status == PaymentPlan.BalanceStatus.NA
    assert not Notification.objects.filter(lead=plan.lead).exists()


def test_a_stripe_outage_restores_nothing_and_the_retry_charges_once():
    plan, (a, b) = _order("1000.00")
    _cancel(plan, [a])

    with patch.object(
        stripe.PaymentIntent, "create", side_effect=stripe.error.APIConnectionError("down")
    ):
        with pytest.raises(services.PaymentError, match="Stripe"):
            services.restore_trip(_fresh(plan.lead), a, user=_admin(), charge=True)
    a.refresh_from_db()
    assert a.trip_status == TS.CANCELLED
    pending = plan.charges.get(kind=Charge.Kind.TRIP)
    assert pending.status == Charge.Status.PENDING

    # The retry re-sends the same attempt under its own key: Stripe replays, never doubles.
    with _charges() as create:
        services.restore_trip(_fresh(plan.lead), a, user=_admin(), charge=True)
    assert create.call_args.kwargs["idempotency_key"] == pending.idempotency_key
    assert plan.charges.filter(kind=Charge.Kind.TRIP).count() == 1
    assert ledger.order_balances(plan.lead)["collected"] == Decimal("1000.00")


# --- double submit ---------------------------------------------------------------------------


def test_two_restores_at_once_charge_once_and_restore_once():
    plan, (a, b) = _order("1000.00")
    _cancel(plan, [a])
    keys, inner = [], {}

    def create(**kw):
        keys.append(kw["idempotency_key"])
        if len(keys) == 1:
            # A second press lands while the first is still at Stripe. It finds the first
            # one's attempt in flight and re-sends it; Stripe answers both with one charge.
            inner["result"] = services.restore_trip(
                _fresh(plan.lead), a, user=_admin(), charge=True
            )
        return MagicMock(id="pi_once", status="succeeded", amount=kw["amount"])

    with patch.object(stripe.PaymentIntent, "create", side_effect=create):
        with pytest.raises(services.TripNotCancelled):
            services.restore_trip(_fresh(plan.lead), a, user=_admin(), charge=True)

    assert len(keys) == 2 and keys[0] == keys[1]
    assert inner["result"].charged == Decimal("500.00")
    charge = plan.charges.get(kind=Charge.Kind.TRIP)
    assert charge.status == Charge.Status.SUCCEEDED
    assert ledger.order_balances(plan.lead)["collected"] == Decimal("1000.00")
    assert TripStatusEvent.objects.filter(reservation=a, status=TS.UNASSIGNED).count() == 1


def test_a_second_restore_after_the_first_is_refused_and_charges_nothing():
    plan, (a, b) = _order("1000.00")
    _cancel(plan, [a])
    with _charges():
        services.restore_trip(_fresh(plan.lead), a, user=_admin(), charge=True)

    with patch.object(stripe.PaymentIntent, "create") as create:
        with pytest.raises(services.TripNotCancelled):
            services.restore_trip(_fresh(plan.lead), a, user=_admin(), charge=True)
    create.assert_not_called()


def test_a_charge_that_landed_without_the_restore_is_not_taken_twice():
    """The card was charged but the restore never finished (a crash between the two): the
    money is on the order, so restoring again finds nothing left to charge back."""
    plan, (a, b) = _order("1000.00")
    _cancel(plan, [a])
    with _charges(), patch.object(services, "_restore", side_effect=RuntimeError("boom")):
        with pytest.raises(services.PaymentError, match="charged"):
            services.restore_trip(_fresh(plan.lead), a, user=_admin(), charge=True)
    a.refresh_from_db()
    assert a.trip_status == TS.CANCELLED
    assert ledger.order_balances(plan.lead)["collected"] == Decimal("1000.00")

    assert a.cancel_refund == Decimal("500.00")
    assert services.restore_quote(_fresh(plan.lead), a).amount == Decimal("0.00")
    with patch.object(stripe.PaymentIntent, "create") as create:
        services.restore_trip(_fresh(plan.lead), a, user=_admin(), charge=False)
    create.assert_not_called()
    assert services.remaining_balance(_fresh(plan.lead)) == Decimal("0.00")


# --- who and when ----------------------------------------------------------------------------


def test_restoring_takes_payments_access():
    plan, (a, b) = _order()
    _cancel(plan, [a])
    with pytest.raises(services.PaymentError, match="payments access"):
        services.restore_trip(_fresh(plan.lead), a, user=_agent(payments=False), charge=False)
    a.refresh_from_db()
    assert a.trip_status == TS.CANCELLED


def test_a_trip_whose_pickup_has_passed_takes_an_admin():
    plan, (a, b) = _order()
    _cancel(plan, [a])
    yesterday = timezone.now() - timedelta(days=1)
    a.pickup_date, a.pickup_time = yesterday.date(), yesterday.time()
    a.save(update_fields=["pickup_date", "pickup_time", "updated_at"])

    with pytest.raises(services.PaymentError, match="Admin"):
        services.restore_trip(_fresh(plan.lead), a, user=_agent(), charge=False)
    services.restore_trip(_fresh(plan.lead), a, user=_admin(), charge=False)
    a.refresh_from_db()
    assert a.trip_status == TS.UNASSIGNED


def test_a_history_order_stays_closed():
    plan, (a, b) = _order()
    _cancel(plan, [a])
    Lead.objects.filter(pk=plan.lead_id).update(imported_history=True)
    with pytest.raises(services.PaymentError, match="history"):
        services.restore_trip(_fresh(plan.lead), a, user=_admin(), charge=False)


@pytest.mark.parametrize("earned", [TS.NO_SHOW, TS.LATE_CANCEL])
def test_a_no_show_or_late_cancel_is_not_restored(earned):
    plan, (a, b) = _order()
    Reservation.objects.filter(pk=a.pk).update(trip_status=earned)
    with pytest.raises(services.PaymentError, match="chargeable"):
        services.restore_trip(_fresh(plan.lead), a, user=_admin(), charge=False)
    a.refresh_from_db()
    assert a.trip_status == earned


def test_a_live_trip_or_one_off_the_order_is_not_cancelled():
    plan, (a, b) = _order()
    other, (c, _d) = _order()
    _cancel(other, [c])
    with pytest.raises(services.TripNotCancelled):
        services.restore_trip(_fresh(plan.lead), a, user=_admin(), charge=False)
    with pytest.raises(services.TripNotCancelled):
        services.restore_trip(_fresh(plan.lead), c, user=_admin(), charge=False)


@pytest.mark.parametrize(
    ("status", "why"), [("canceled", "requester cancelled"), ("accepted", "GNet was told")]
)
def test_a_gnet_farm_in_trip_is_not_restored(status, why):
    from apps.contacts.factories import CompanyFactory
    from apps.dispatch.models import FarmInRequest

    plan, (a, b) = _order("0.00")
    _cancel(plan, [a])
    FarmInRequest.objects.create(
        transaction_id="tx-1",
        requester_grid_id="grid-1",
        company=CompanyFactory(),
        lead=plan.lead,
        reservation=a,
        status=status,
    )
    with pytest.raises(services.PaymentError, match=why):
        services.restore_trip(
            _fresh(plan.lead), Reservation.objects.get(pk=a.pk), user=_admin(), charge=False
        )
    a.refresh_from_db()
    assert a.trip_status == TS.CANCELLED


def test_a_trip_that_had_run_and_was_recognised_is_not_restored():
    plan, (a, b) = _order("1000.00")
    _cancel(plan, [a])
    Reservation.objects.filter(pk=a.pk).update(recognized_at=timezone.now())
    with pytest.raises(services.PaymentError, match="revenue"):
        services.restore_trip(_fresh(plan.lead), a, user=_admin(), charge=False)


def test_an_order_lost_for_another_reason_is_reopened_first():
    plan, (a, b) = _order()
    _cancel(plan, [a, b])
    Lead.objects.filter(pk=plan.lead_id).update(lost_reason="Went elsewhere")
    with pytest.raises(services.PaymentError, match="Reopen"):
        services.restore_trip(_fresh(plan.lead), a, user=_admin(), charge=False)


def test_a_reopened_orders_trip_comes_back_to_the_quote_with_no_charge():
    plan, (a, b) = _order()
    _cancel(plan, [a, b])
    Lead.objects.filter(pk=plan.lead_id).update(status=Lead.Status.NEW, lost_reason="")
    lead = _fresh(plan.lead)
    a.refresh_from_db()

    assert services.restore_quote(lead, a).can_charge is False
    with pytest.raises(services.PaymentError, match="booked"):
        services.restore_trip(lead, a, user=_admin(), charge=True)
    services.restore_trip(lead, a, user=_admin(), charge=False)

    a.refresh_from_db()
    assert (a.trip_status, a.revenue_status) == (TS.PENDING, "deferred")
    assert _fresh(lead).status == Lead.Status.NEW


# --- invoiced and paid-outside orders ------------------------------------------------------


def test_an_invoiced_order_restores_but_never_charges_a_card():
    from apps.billing.factories import AccountGroupFactory

    plan, (a, b) = _order("1000.00")
    _cancel(plan, [a])
    lead = _fresh(plan.lead)
    lead.billing_group = AccountGroupFactory()
    lead.save(update_fields=["billing_group", "updated_at"])

    a.refresh_from_db()
    quote = services.restore_quote(lead, a)
    assert (quote.amount, quote.can_charge) == (Decimal("500.00"), False)
    with patch.object(stripe.PaymentIntent, "create") as create:
        with pytest.raises(services.PaymentError, match="billed to an account"):
            services.restore_trip(lead, a, user=_admin(), charge=True)
        result = services.restore_trip(lead, a, user=_admin(), charge=False)
    create.assert_not_called()
    plan.refresh_from_db()
    assert result.owed == Decimal("500.00")
    assert services.remaining_balance(_fresh(lead)) == Decimal("500.00")
    # Invoiced, never charged: the balance is not put back on the cron's list.
    assert plan.balance_status == PaymentPlan.BalanceStatus.PAID


def test_an_order_paid_outside_with_no_plan_just_restores():
    plan, (a, b) = _order("0.00")
    lead = plan.lead
    plan.delete()
    Lead.objects.filter(pk=lead.pk).update(paid_outside_amount=Decimal("1000.00"))
    lead = _fresh(lead)
    services.cancel_trips(lead, [a], user=_admin(), reason="Customer cancelled")

    a.refresh_from_db()
    quote = services.restore_quote(_fresh(lead), a)
    assert (quote.amount, quote.can_charge) == (Decimal("0.00"), False)
    services.restore_trip(_fresh(lead), a, user=_admin(), charge=False)

    a.refresh_from_db()
    assert (a.trip_status, a.revenue_status) == (TS.UNASSIGNED, "deferred")
    assert services.remaining_balance(_fresh(lead)) == Decimal("0.00")


# --- messages, tasks, coverage -------------------------------------------------------------


def test_restoring_re_times_the_trips_messages_and_withdraws_its_cancel_notice():
    plan, (a, b) = _order()
    pickup = MessageRowFactory(
        trigger="pickup",
        recipients=["booking_contact"],
        send_email=False,
        timing_amount=72,
        timing_unit="hours",
        timing_direction="before",
    )
    gone = MessageRowFactory(
        trigger="trip_cancelled",
        recipients=["booking_contact"],
        send_email=False,
        timing_amount=1,
        timing_unit="hours",
        timing_direction="after",
    )
    events.schedule_dates(plan.lead)
    first = TouchPoint.objects.get(message=pickup, reservation=a)
    with patch.object(events, "_send_on_commit"):
        _cancel(plan, [a])
    first.refresh_from_db()
    notice = TouchPoint.objects.get(message=gone, reservation=a)
    assert first.status == TouchPoint.Status.CANCELLED
    assert notice.status == TouchPoint.Status.SCHEDULED

    with patch.object(events, "_send_on_commit") as send:
        services.restore_trip(_fresh(plan.lead), a, user=_admin(), charge=False)

    notice.refresh_from_db()
    assert notice.status == TouchPoint.Status.CANCELLED  # "your trip is cancelled" is untrue now
    again = TouchPoint.objects.get(
        message=pickup, reservation=a, status=TouchPoint.Status.SCHEDULED
    )
    a.refresh_from_db()
    assert again.scheduled_for == a.pickup_at - timedelta(hours=72)
    # Nothing is due yet, so nothing goes out because of the restore.
    now = timezone.now()
    passed = [tp for call in send.call_args_list for tp in call.args[0]]
    assert [tp for tp in passed if tp.scheduled_for <= now] == []
    theirs = TouchPoint.objects.filter(message=pickup, reservation=b)
    assert [tp.status for tp in theirs] == [TouchPoint.Status.SCHEDULED]


def test_restoring_a_wholly_cancelled_order_withdraws_its_queued_cancel_notice():
    plan, (a, b) = _order()
    gone = MessageRowFactory(
        trigger="order_cancelled",
        recipients=["booking_contact"],
        send_email=False,
        timing_amount=1,
        timing_unit="hours",
        timing_direction="after",
    )
    with patch.object(events, "_send_on_commit"):
        _cancel(plan, [a, b])
    notice = TouchPoint.objects.get(message=gone)
    assert notice.status == TouchPoint.Status.SCHEDULED

    services.restore_trip(_fresh(plan.lead), a, user=_admin(), charge=False)

    notice.refresh_from_db()
    assert notice.status == TouchPoint.Status.CANCELLED


def test_restoring_reopens_the_trips_tasks_and_leaves_it_unassigned():
    from apps.dispatch import services as dispatch_services
    from apps.dispatch.models import Assignment
    from apps.tasks import services as tasks
    from apps.tasks.models import Task
    from apps.vendors.factories import VendorFactory

    plan, (a, b) = _order()
    tasks.ensure_tasks(plan.lead)
    mine = Task.objects.filter(reservation=a)
    dispatch_services.assign_direct(a, VendorFactory(), payout=Decimal("300.00"))
    _cancel(plan, [a])
    closed = set(mine.filter(status=Task.Status.NOT_APPLICABLE).values_list("kind", flat=True))
    assert closed

    services.restore_trip(_fresh(plan.lead), a, user=_admin(), charge=False)

    assert not mine.filter(status=Task.Status.NOT_APPLICABLE, kind__in=closed).exists()
    assert set(mine.filter(status__in=Task.UNRESOLVED).values_list("kind", flat=True)) >= closed
    a.refresh_from_db()
    assert a.trip_status == TS.UNASSIGNED
    assert not Assignment.objects.active().filter(reservation=a).exists()


def test_a_cleaning_hold_the_cancel_released_is_flagged_not_silently_missing():
    from apps.leads.factories import VehicleTypeFactory
    from apps.tasks.models import Task

    plan, (a, b) = _order()
    a.vehicle = VehicleTypeFactory(name="Party Bus", cleaning_fee=Decimal("250.00"))
    a.save(update_fields=["vehicle", "updated_at"])
    hold = plan.charges.create(
        kind=Charge.Kind.HOLD,
        amount=Decimal("250.00"),
        status=Charge.Status.AUTHORIZED,
        stripe_payment_intent_id="pi_hold",
        idempotency_key="hold-1",
    )
    with patch.object(stripe.PaymentIntent, "cancel"):
        _cancel(plan, [a])
    hold.refresh_from_db()
    assert hold.status == Charge.Status.RELEASED

    services.restore_trip(_fresh(plan.lead), a, user=_admin(), charge=False)

    task = Task.objects.get(lead=plan.lead, kind="cleaning_hold_failed")
    assert "released" in task.note


# --- the endpoint ----------------------------------------------------------------------------


def _post(client, lead, trip, **data):
    return client.post(
        reverse("order_restore_trip", args=[lead.pk, trip.pk]),
        data,
        HTTP_ACCEPT="application/json",
    )


def test_the_endpoint_restores_and_charges_and_answers_json(client):
    plan, (a, b) = _order("1000.00")
    _cancel(plan, [a])
    client.force_login(_admin())

    with _charges():
        resp = _post(client, plan.lead, a, charge="1")

    assert resp.status_code == 200
    assert resp.json() == {
        "ok": True,
        "charged": "500.00",
        "owed": "0.00",
        "order_rebooked": False,
        "message": "Trip restored and $500.00 charged to Visa ending 4242.",
    }
    a.refresh_from_db()
    assert a.trip_status == TS.UNASSIGNED


def test_the_endpoint_says_what_an_uncharged_restore_leaves_owed(client):
    from django.contrib.messages import get_messages

    plan, (a, b) = _order("1000.00")
    _cancel(plan, [a])
    client.force_login(_admin())

    resp = _post(client, plan.lead, a, charge="0")

    assert resp.json()["message"] == "Trip restored. $500.00 was added to what the order owes."
    assert [str(m) for m in get_messages(resp.wsgi_request)][-1] == resp.json()["message"]


def test_the_endpoint_refuses_a_user_without_payments_access(client):
    plan, (a, b) = _order()
    _cancel(plan, [a])
    client.force_login(_agent(payments=False))
    assert _post(client, plan.lead, a, charge="0").status_code == 403
    a.refresh_from_db()
    assert a.trip_status == TS.CANCELLED


def test_the_endpoint_answers_409_for_a_trip_that_is_no_longer_cancelled(client):
    plan, (a, b) = _order()
    client.force_login(_admin())
    resp = _post(client, plan.lead, a, charge="0")
    assert resp.status_code == 409 and resp.json()["ok"] is False


def test_the_endpoint_answers_400_with_the_decline_and_restores_nothing(client):
    plan, (a, b) = _order("1000.00")
    _cancel(plan, [a])
    client.force_login(_admin())
    err = stripe.error.CardError("Your card was declined.", "card", "card_declined")

    with patch.object(stripe.PaymentIntent, "create", side_effect=err):
        resp = _post(client, plan.lead, a, charge="1")

    assert resp.status_code == 400 and "declined" in resp.json()["error"]
    a.refresh_from_db()
    assert a.trip_status == TS.CANCELLED


def test_the_endpoint_404s_a_trip_of_another_order(client):
    plan, (a, b) = _order()
    other, (c, _d) = _order()
    _cancel(other, [c])
    client.force_login(_admin())
    assert _post(client, plan.lead, c, charge="0").status_code == 404


# --- the button ------------------------------------------------------------------------------


def _page(client, user, lead, name="order_detail"):
    client.force_login(user)
    return client.get(reverse(name, args=[lead.pk]), follow=True).content.decode()


def test_the_order_page_offers_restore_on_a_cancelled_trip_with_the_facts(client):
    plan, (a, b) = _order("1000.00")
    _cancel(plan, [a])
    html = _page(client, _admin(), plan.lead)
    assert html.count("data-restore-trip") == 1
    assert reverse("order_restore_trip", args=[plan.lead_id, a.pk]) in html
    options = services.restore_options(_fresh(plan.lead), _admin())
    assert options == {
        a.pk: {
            "reference": a.reference,
            "amount": "500.00",
            "can_charge": True,
            "card": "Visa ending 4242",
            "note": "",
            "rebooks": False,
            "trip_amount": "500.00",
            "trip_owes": "500.00",
            "greeters": [],
        }
    }


def test_a_wholly_cancelled_order_offers_restore_on_the_workspace(client):
    plan, (a, b) = _order("1000.00")
    _cancel(plan, [a, b])
    html = _page(client, _admin(), plan.lead, "lead_detail")
    assert html.count("data-restore-trip") == 2


def test_no_restore_button_without_payments_access_or_for_a_passed_pickup(client):
    plan, (a, b) = _order("1000.00")
    _cancel(plan, [a])
    assert "data-restore-trip" not in _page(client, _agent(payments=False), plan.lead)

    yesterday = timezone.now() - timedelta(days=1)
    a.pickup_date, a.pickup_time = yesterday.date(), yesterday.time()
    a.save(update_fields=["pickup_date", "pickup_time", "updated_at"])
    assert "data-restore-trip" not in _page(client, _agent(), plan.lead)
    assert "data-restore-trip" in _page(client, _admin(), plan.lead)


def test_no_restore_button_on_live_trips_or_a_no_show(client):
    plan, (a, b) = _order("1000.00")
    assert "data-restore-trip" not in _page(client, _admin(), plan.lead)
    Reservation.objects.filter(pk=a.pk).update(
        trip_status=TS.NO_SHOW, cancelled_at=timezone.now(), cancel_reason="No answer"
    )
    assert "data-restore-trip" not in _page(client, _admin(), plan.lead)
    assert services.restore_options(_fresh(plan.lead), _admin()) == {}


def test_the_dispatch_drawer_offers_restore_on_a_cancelled_trip(client):
    plan, (a, b) = _order("1000.00")
    _cancel(plan, [a])
    client.force_login(_admin())
    assert (
        "data-restore-trip"
        in client.get(reverse("dispatch_assign_panel", args=[a.pk])).content.decode()
    )
    assert (
        "data-restore-trip"
        not in client.get(reverse("dispatch_assign_panel", args=[b.pk])).content.decode()
    )


# --- the dialog (static/js/app.js::restoreTrip), run under node ---------------------------------

_DIALOG_HARNESS = """
const vm = require("vm");
const fs = require("fs");
const input = JSON.parse(fs.readFileSync(0, "utf8"));
const calls = { shown: [], posts: [], reloads: 0 };
const errorLine = { textContent: "", hidden: true,
                    classList: { remove: () => { errorLine.hidden = false; } } };
const ctx = {
  calls,
  window: { location: { reload: () => { calls.reloads += 1; } } },
  document: {
    querySelector: () => (input.pick === null ? null : { value: input.pick }),
    getElementById: () => errorLine,
  },
  Alpine: { store: () => ({ show: (o) => calls.shown.push(o) }) },
  escapeHtml: (s) => String(s),
  postForm: async (url, body) => {
    calls.posts.push([url, body]);
    if (input.fail) throw new Error(input.fail);
    return { ok: true };
  },
};
vm.createContext(ctx);
vm.runInContext(input.source + "; restoreTrip(" + JSON.stringify(input.opts) + ");", ctx);
(async () => {
  const shown = calls.shown[0];
  const before = calls.posts.length;
  let rejected = false;
  try { await shown.onConfirm(); } catch (e) { rejected = true; }
  process.stdout.write(JSON.stringify({
    before, rejected, title: shown.title, message: shown.message, html: shown.html,
    confirmText: shown.confirmText, posts: calls.posts, reloads: calls.reloads,
    error: errorLine.textContent, errorHidden: errorLine.hidden,
  }));
})();
"""


def _dialog(opts, *, pick="1", fail=None):
    import json
    import shutil
    import subprocess
    from pathlib import Path

    if shutil.which("node") is None:
        pytest.skip("node is not installed")
    js = (Path(__file__).resolve().parents[3] / "static" / "js" / "app.js").read_text()
    start = js.index("function restoreTrip(")
    source = js[start : js.index("window.restoreTrip", start)]
    result = subprocess.run(
        ["node", "-e", _DIALOG_HARNESS],
        input=json.dumps({"source": source, "opts": opts, "pick": pick, "fail": fail}),
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout)


_OPTS = {
    "url": "/restore/",
    "reference": "APC-1-1",
    "amount": "500.00",
    "can_charge": True,
    "card": "Visa ending 4242",
    "note": "",
    "rebooks": False,
}


def test_the_dialog_states_the_refund_and_offers_both_choices_then_posts_the_pick():
    out = _dialog(_OPTS)
    assert out["before"] == 0  # nothing is sent until the confirm
    assert "$500.00 was refunded when this trip was cancelled" in out["message"]
    assert "Charge the Visa ending 4242 now" in out["html"]
    assert "Don't charge now: add it to what the order owes" in out["html"]
    assert out["posts"] == [["/restore/", {"charge": "1"}]]
    assert (out["reloads"], out["rejected"]) == (1, False)


def test_the_dialog_without_a_saved_card_only_adds_it_to_what_is_owed():
    note = "No card is saved on this order: send the payment link to collect it."
    out = _dialog({**_OPTS, "can_charge": False, "card": "", "note": note}, pick=None)
    assert "Charge the" not in out["html"]
    assert "added to what the order owes" in out["html"] and note in out["html"]
    assert out["posts"] == [["/restore/", {"charge": "0"}]]


def test_the_dialog_with_nothing_refunded_offers_no_charge():
    out = _dialog({**_OPTS, "amount": "0.00", "can_charge": False, "card": ""}, pick=None)
    assert "nothing is charged" in out["message"] and "Charge the" not in out["html"]
    assert out["posts"] == [["/restore/", {"charge": "0"}]]


def test_a_decline_keeps_the_dialog_open_with_the_reason():
    out = _dialog(_OPTS, fail="Your card was declined. The trip was not restored.")
    assert out["rejected"] is True  # a rejected onConfirm leaves $store.modal open
    assert out["reloads"] == 0
    assert out["error"] == "Your card was declined. The trip was not restored."
    assert out["errorHidden"] is False


# --- an order that grew after booking ------------------------------------------------------


def test_restore_charges_back_the_refund_when_a_later_trip_was_added_after_booking():
    from apps.payments.tests.three_trip_order import cancel_with_refund, paid_three_trip_order

    lead, a, b, c = paid_three_trip_order()
    lead = cancel_with_refund(lead, a, Decimal("300.00"))
    a.refresh_from_db()
    assert (a.revenue_status, a.cancel_refund_whole) == ("reversed", False)

    quote = services.restore_quote(lead, a)

    assert quote.refunded == Decimal("300.00")
    assert quote.order_owes == Decimal("300.00")
    assert quote.amount == Decimal("300.00")
    assert quote.can_charge is True


def test_restore_never_charges_more_than_the_order_owes():
    from apps.payments.tests.three_trip_order import cancel_with_refund, paid_three_trip_order

    lead, a, b, c = paid_three_trip_order()
    lead = cancel_with_refund(lead, a, Decimal("300.00"))
    a.refresh_from_db()
    a.rate = Decimal("200.00")  # repriced while cancelled
    a.save(update_fields=["rate"])

    assert services.restore_quote(_fresh(lead), a).amount == Decimal("200.00")


def test_two_restores_at_once_charge_once_on_the_three_trip_order():
    from apps.payments.tests.three_trip_order import cancel_with_refund, paid_three_trip_order

    lead, a, b, c = paid_three_trip_order()
    lead = cancel_with_refund(lead, a, Decimal("300.00"))
    keys, inner = [], {}

    def create(**kw):
        keys.append(kw["idempotency_key"])
        if len(keys) == 1:
            inner["result"] = services.restore_trip(_fresh(lead), a, user=_admin(), charge=True)
        return MagicMock(id="pi_once", status="succeeded", amount=kw["amount"])

    with patch.object(stripe.PaymentIntent, "create", side_effect=create):
        with pytest.raises(services.TripNotCancelled):
            services.restore_trip(_fresh(lead), a, user=_admin(), charge=True)

    assert len(keys) == 2 and keys[0] == keys[1]
    assert inner["result"].charged == Decimal("300.00")
    assert lead.payment.charges.filter(kind=Charge.Kind.TRIP).count() == 1
    assert ledger.order_balances(lead)["collected"] == Decimal("1561.00")


def test_restoring_without_the_charge_leaves_the_three_trip_order_owing_the_refund():
    from apps.payments.tests.three_trip_order import cancel_with_refund, paid_three_trip_order
    from apps.tasks import services as tasks
    from apps.tasks.models import Task

    lead, a, b, c = paid_three_trip_order()
    lead = cancel_with_refund(lead, a, Decimal("300.00"))
    tasks.ensure_tasks(lead)
    final = Task.objects.get(lead=lead, kind="final_balance_paid")

    with patch.object(stripe.PaymentIntent, "create") as create:
        services.restore_trip(_fresh(lead), a, user=_admin(), charge=False)

    create.assert_not_called()
    plan = PaymentPlan.objects.get(pk=lead.payment.pk)
    assert plan.balance_status != PaymentPlan.BalanceStatus.PAID
    assert services.remaining_balance(_fresh(lead)) == Decimal("300.00")
    final.refresh_from_db()
    assert final.status in Task.UNRESOLVED


def test_restore_never_charges_back_more_than_the_trips_own_price():
    """Overtime on a sibling leaves the order owing more than the refund; the charge-back
    is still never more than the restored trip is now worth."""
    from apps.payments.tests.three_trip_order import (
        add_overtime,
        cancel_with_refund,
        paid_three_trip_order,
    )

    lead, a, b, c = paid_three_trip_order()
    lead = cancel_with_refund(lead, a, Decimal("300.00"))
    a.refresh_from_db()
    a.rate = Decimal("200.00")  # repriced while cancelled
    a.save(update_fields=["rate"])
    add_overtime(b, hours=1)

    assert services.restore_quote(_fresh(lead), a).amount == Decimal("200.00")
