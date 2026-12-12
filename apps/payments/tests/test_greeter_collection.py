"""Collecting an order-level greeter added or raised after booking (spec 2026-12-11,
"Collection"; final review I1 and I2).

While the balance is still scheduled, the balance run collects the greeter with everything
else: the scheduled balance is the plan's frozen balance plus each live order greeter's
growth since booking. Once the balance is paid, nothing charges a card on its own: the
order reads as owing and the Unpaid balances report lists it until a pay link collects it.

Stripe is mocked throughout and the key is blanked so an unmocked call can't reach it.
"""

from datetime import time, timedelta
from decimal import Decimal
from unittest.mock import MagicMock, patch

import pytest
import stripe
from django.utils import timezone

from apps.leads.factories import LeadFactory
from apps.leads.models import Lead
from apps.payments import ledger, services, trip_money
from apps.payments import tasks as payment_tasks
from apps.payments.factories import ChargeFactory, PaymentPlanFactory
from apps.payments.models import Charge, JournalEntry, PaymentPlan
from apps.reservations import greeters
from apps.reservations.factories import ReservationFactory
from apps.reservations.models import Greeter, Reservation

pytestmark = pytest.mark.django_db

NY = "America/New_York"


@pytest.fixture(autouse=True)
def _no_real_stripe(settings):
    settings.STRIPE_SECRET_KEY = ""
    with patch("apps.integrations.la_sync.push_lead_bookings"):
        yield


def _row(amount) -> dict:
    return {"pricing": "fixed", "amount": str(amount), "firstName": "Ana", "lastName": "Diaz"}


def _collect(lead, amount, key, kind=Charge.Kind.DEPOSIT) -> Charge:
    """Money the order took the way the real flows record it: a succeeded order-level charge
    and its ledger entry."""
    charge = ChargeFactory(
        plan=lead.payment,
        kind=kind,
        amount=Decimal(amount),
        status=Charge.Status.SUCCEEDED,
        stripe_payment_intent_id=f"pi_{key}",
    )
    ledger.post_capture(
        lead=lead,
        amount=Decimal(amount),
        kind=JournalEntry.Kind.DEPOSIT_CAPTURED
        if kind == Charge.Kind.DEPOSIT
        else JournalEntry.Kind.BALANCE_CAPTURED,
        idempotency_key=key,
    )
    return charge


def _booked(*, greeter_amount=None) -> tuple[Lead, PaymentPlan, Reservation]:
    """A booked card order: one $1,000 trip 20 days out (and an order greeter at
    ``greeter_amount`` when given, frozen at booking), the 50% deposit paid, the balance
    scheduled and a card on file."""
    lead = LeadFactory(status=Lead.Status.BOOKED)
    trip = ReservationFactory(
        lead=lead,
        trip_type="hourly",
        rate=Decimal("1000"),
        hours=Decimal("1"),
        min_hours=0,
        gratuity_pct=Decimal("0"),
        pickup_date=timezone.localdate() + timedelta(days=20),
        pickup_time=time(9, 0),
        pickup_timezone=NY,
    )
    trip.booked_total = trip.line_total
    trip.save(update_fields=["booked_total"])
    if greeter_amount is not None:
        Greeter.objects.create(
            lead=lead,
            pricing=Greeter.Pricing.FIXED,
            amount=Decimal(greeter_amount),
            booked_total=Decimal(greeter_amount),
            service_date=trip.pickup_date,
            start_time=time(8, 30),
            timezone=NY,
        )
    lead.refresh_from_db()
    plan = PaymentPlanFactory(
        lead=lead,
        quote_total=lead.quote_total,
        deposit_pct=50,
        deposit_status=PaymentPlan.DepositStatus.PAID,
        balance_status=PaymentPlan.BalanceStatus.SCHEDULED,
        stripe_customer_id="cus_1",
        stripe_payment_method_id="pm_1",
        card_brand="visa",
        card_last4="4242",
    )
    _collect(lead, plan.deposit_amount, "deposit")
    return lead, plan, trip


def _run_balance(amount) -> MagicMock:
    """Run the balance cron with Stripe answering success for ``amount``."""
    intent = MagicMock(id="pi_balance", status="succeeded", amount=int(Decimal(amount) * 100))
    with (
        patch.object(PaymentPlan, "balance_due_now", new=True),
        patch.object(stripe.PaymentIntent, "create", return_value=intent) as create,
    ):
        payment_tasks.charge_due_balances()
    return create


def _balance_charge(plan) -> Charge:
    return plan.charges.get(kind=Charge.Kind.BALANCE)


# --- I1: the scheduled balance collects a greeter added or raised after booking ----------


def test_the_balance_run_collects_a_greeter_added_after_booking():
    lead, plan, _trip = _booked()
    g = greeters.add_order_greeter(lead, _row(50), user=None)

    assert services.scheduled_balance(plan) == Decimal("550.00")
    create = _run_balance("550.00")

    assert create.call_args.kwargs["amount"] == 55000
    assert _balance_charge(plan).amount == Decimal("550.00")
    lead = Lead.objects.get(pk=lead.pk)
    assert services.remaining_balance(lead) == Decimal("0.00")
    assert trip_money.greeter_allocation(lead) == {g.pk: Decimal("50.00")}
    plan.refresh_from_db()
    assert plan.deposit_amount == Decimal("500.00")
    assert plan.quote_total == Decimal("1000.00")
    assert plan.deposit_status == PaymentPlan.DepositStatus.PAID
    assert plan.balance_status == PaymentPlan.BalanceStatus.PAID


def test_a_greeter_raised_after_booking_adds_only_the_raise():
    lead, plan, _trip = _booked(greeter_amount="100")
    g = lead.greeters.get()
    greeters.update_greeter(g, _row(150), user=None)

    assert plan.balance_amount == Decimal("550.00")
    assert services.scheduled_balance(plan) == Decimal("600.00")
    _run_balance("600.00")

    assert _balance_charge(plan).amount == Decimal("600.00")
    assert services.remaining_balance(Lead.objects.get(pk=lead.pk)) == Decimal("0.00")
    plan.refresh_from_db()
    assert plan.deposit_amount == Decimal("550.00")


def test_a_greeter_lowered_after_booking_takes_nothing_off():
    """Growth only: the frozen balance already holds a booked greeter's price, and a cut
    is clamped by what the order still owes."""
    lead, plan, _trip = _booked(greeter_amount="100")
    greeters.update_greeter(lead.greeters.get(), _row(60), user=None)

    assert services.scheduled_balance(plan) == Decimal("550.00")
    _run_balance("510.00")

    assert _balance_charge(plan).amount == Decimal("510.00")


def test_a_reversed_greeter_adds_nothing():
    lead, plan, _trip = _booked()
    g = greeters.add_order_greeter(lead, _row(50), user=None)
    greeters.cancel_greeter(g, user=None, refund=Decimal("0"), whole=False)

    assert services.scheduled_balance(plan) == Decimal("500.00")
    _run_balance("500.00")

    assert _balance_charge(plan).amount == Decimal("500.00")


def test_a_kept_late_cancelled_greeter_is_still_collected():
    """A kept greeter stays in the order total, so the scheduled balance still carries it."""
    lead, plan, _trip = _booked()
    g = greeters.add_order_greeter(lead, _row(50), user=None)
    greeters.cancel_greeter(g, user=None, refund=Decimal("0"), whole=False, keep=True)

    assert services.scheduled_balance(plan) == Decimal("550.00")


def test_a_trip_repriced_after_booking_adds_nothing():
    """Processing collects a trip's raise when the trip is settled, never the balance run."""
    lead, plan, trip = _booked()
    trip.rate = Decimal("1200")
    trip.save(update_fields=["rate"])

    assert services.scheduled_balance(plan) == Decimal("500.00")
    _run_balance("500.00")

    assert _balance_charge(plan).amount == Decimal("500.00")


def test_the_scheduled_balance_is_cent_rounded():
    lead, plan, _trip = _booked()
    greeters.add_order_greeter(
        lead, {**_row(0), "pricing": "hourly", "rate": "47.33", "hours": "2.75"}, user=None
    )

    assert services.scheduled_balance(plan) == Decimal("630.16")


def test_the_money_card_and_the_balance_message_show_the_scheduled_balance():
    from django.template.loader import render_to_string

    from apps.accounts.factories import UserFactory
    from apps.messaging.touchpoint_templates import build_context
    from apps.payments.reports import money_context

    lead, plan, _trip = _booked()
    greeters.add_order_greeter(lead, _row(50), user=None)
    lead = Lead.objects.get(pk=lead.pk)
    user = UserFactory(can_manage_payments=True)

    context = money_context(lead, user)
    assert context["scheduled_balance"] == Decimal("550.00")
    body = render_to_string(
        "payments/_money_card.html", {"user": user, "lead": lead, "payment": plan, **context}
    )
    assert "$550.00" in body
    assert build_context(lead)["balance_amount"] == "$550.00"


def test_the_pay_link_prompt_waits_while_the_balance_is_scheduled():
    from apps.accounts.factories import UserFactory
    from apps.reservations.greeter_views import _owing

    lead, plan, _trip = _booked()
    greeters.add_order_greeter(lead, _row(50), user=None)
    user = UserFactory(can_manage_payments=True)

    assert _owing(Lead.objects.get(pk=lead.pk), user) is None
    plan.balance_status = PaymentPlan.BalanceStatus.PAID
    plan.save(update_fields=["balance_status"])
    assert _owing(Lead.objects.get(pk=lead.pk), user) == "550.00"
