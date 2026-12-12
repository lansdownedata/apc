"""The customer hears about money moved without them (go-live fix round, task 8).

A browser test found them told nothing when the balance run charged their card, when staff
charged the saved card or refunded money, or when one trip of a larger order was cancelled
and refunded. Each emit point below sends its row (switched on here: they ship off), and
nothing is said twice: a charge that carries a processing receipt, a payment the customer
made themselves on the pay page, and a refund made by Cancel & refund send nothing extra.
"""

from datetime import time, timedelta
from decimal import Decimal
from unittest.mock import MagicMock, patch

import pytest
import stripe
from django.urls import reverse
from django.utils import timezone

from apps.accounts.factories import UserFactory
from apps.accounts.models import User
from apps.contacts.factories import ContactFactory
from apps.leads.factories import LeadFactory
from apps.leads.models import Lead
from apps.messaging.factories import MessageRowFactory
from apps.messaging.models import MessageTemplate, TouchPoint
from apps.payments import ledger, services, tasks, trip_money
from apps.payments.factories import PaymentPlanFactory
from apps.payments.models import Charge, JournalEntry, PaymentPlan
from apps.reservations.factories import ReservationFactory, TransferReservationFactory
from apps.reservations.models import Reservation

pytestmark = pytest.mark.django_db

NEW_ROWS = ("card_payment_receipt", "refund_notice", "trip_cancelled_customer")
REFUND = "apps.payments.services.stripe.Refund.create"
WAIT = "5–10 business days"
RECEIPT_SUBJECT = "Your All Pro Charter payment"
REFUND_SUBJECT = "Your All Pro Charter refund"


@pytest.fixture(autouse=True)
def live(settings):
    settings.TOUCHPOINTS_ENABLED = True
    settings.OUTBOUND_ENABLED = True
    settings.PUBLIC_BASE_URL = "https://apc.example.com"
    settings.STRIPE_SECRET_KEY = ""
    settings.COMPANY_NAME = "All Pro Charter"
    MessageTemplate.objects.filter(key__in=NEW_ROWS).update(enabled=True)
    with (
        patch("apps.integrations.podium.send_message", return_value={"uid": "m"}),
        patch("apps.integrations.la_sync.push_lead_bookings"),
    ):
        yield


@pytest.fixture
def commit(django_capture_on_commit_callbacks):
    """Run what the money paths leave for after the commit: the sends."""
    return lambda: django_capture_on_commit_callbacks(execute=True)


def _contact():
    return ContactFactory(name="Dana Whitfield", email="dana@example.com", phone="5551234567")


def _collect(plan, amount: str, kind=Charge.Kind.DEPOSIT, pi: str = "") -> Charge:
    pi = pi or f"pi_{kind}_{plan.pk}_{plan.charges.count()}"
    charge = plan.charges.create(
        kind=kind,
        amount=Decimal(amount),
        status=Charge.Status.SUCCEEDED,
        stripe_payment_intent_id=pi,
        idempotency_key=f"seed-{pi}",
        card_brand="visa",
        card_last4="4242",
    )
    ledger.post_capture(
        lead=plan.lead,
        amount=Decimal(amount),
        kind=JournalEntry.Kind.DEPOSIT_CAPTURED,
        idempotency_key=f"cap-{pi}",
    )
    return charge


def _intent(pi: str, cents: int, *, secret: str = ""):
    return MagicMock(
        id=pi,
        status="succeeded",
        amount=cents,
        client_secret=secret,
        payment_method=MagicMock(id="pm_1", card=MagicMock(brand="visa", last4="4242")),
    )


@pytest.fixture
def due_plan() -> PaymentPlan:
    """A booked card order whose $780.50 balance is due now."""
    lead = LeadFactory(contact=_contact(), status=Lead.Status.BOOKED)
    TransferReservationFactory(
        lead=lead,
        rate=Decimal("1561.00"),
        pickup_date=timezone.localdate() + timedelta(days=10),
        pickup_time=time(9, 0),
        pickup_timezone="America/New_York",
    )
    lead.refresh_from_db()
    plan = PaymentPlanFactory(
        lead=lead,
        quote_total=Decimal("1561.00"),  # a 50% deposit: the balance is $780.50
        balance_status=PaymentPlan.BalanceStatus.SCHEDULED,
        deposit_status=PaymentPlan.DepositStatus.PAID,
        stripe_customer_id="cus_1",
        stripe_payment_method_id="pm_1",
        card_brand="visa",
        card_last4="4242",
    )
    _collect(plan, "780.50")
    return plan


def _subjects(mailoutbox, start: str) -> list:
    return [m for m in mailoutbox if m.subject.startswith(start)]


# --- card charged ------------------------------------------------------------------------


def test_balance_run_sends_a_payment_receipt(due_plan, mailoutbox, commit):
    with (
        patch.object(stripe.PaymentIntent, "create", return_value=_intent("pi_bal", 78050)),
        commit(),
    ):
        tasks.charge_due_balances()

    assert "$780.50" in mailoutbox[-1].body and "ending 4242" in mailoutbox[-1].body
    (receipt,) = _subjects(mailoutbox, RECEIPT_SUBJECT)
    assert receipt.to == ["dana@example.com"]
    assert due_plan.lead.quote_no in receipt.subject


def test_staff_charging_the_saved_card_sends_a_payment_receipt(due_plan, mailoutbox, commit):
    intent = _intent("pi_card", 20000)
    with (
        patch.object(stripe.PaymentIntent, "create", return_value=intent),
        patch.object(stripe.PaymentIntent, "retrieve", return_value=intent),
        commit(),
    ):
        services.charge_saved_card(due_plan, "200.00")

    (receipt,) = _subjects(mailoutbox, RECEIPT_SUBJECT)
    assert "$200.00" in receipt.body and "Visa ending 4242" in receipt.body


def test_the_webhook_after_the_inline_reconcile_sends_one_receipt(due_plan, mailoutbox, commit):
    intent = _intent("pi_bal", 78050)
    with (
        patch.object(stripe.PaymentIntent, "create", return_value=intent),
        patch.object(stripe.PaymentIntent, "retrieve", return_value=intent),
        commit(),
    ):
        services.charge_balance(due_plan)
        services.record_payment(due_plan, "pi_bal", kind=Charge.Kind.BALANCE)

    assert len(_subjects(mailoutbox, RECEIPT_SUBJECT)) == 1


def test_customer_paying_on_the_pay_page_gets_no_extra_receipt(due_plan, mailoutbox, commit):
    opened = due_plan.record_charge(kind=Charge.Kind.BALANCE, amount=Decimal("780.50"))
    opened.stripe_payment_intent_id = "pi_page"
    opened.stripe_client_secret = "pi_page_secret"
    opened.save(update_fields=["stripe_payment_intent_id", "stripe_client_secret", "updated_at"])

    intent = _intent("pi_page", 78050, secret="pi_page_secret")
    with patch.object(stripe.PaymentIntent, "retrieve", return_value=intent), commit():
        services.record_payment(due_plan, "pi_page", kind=Charge.Kind.BALANCE)

    assert _subjects(mailoutbox, RECEIPT_SUBJECT) == []
    assert not TouchPoint.objects.filter(kind="card_payment_receipt").exists()


def test_processing_charge_sends_only_its_own_receipt(mailoutbox, commit):
    lead = LeadFactory(contact=_contact(), status=Lead.Status.BOOKED)
    trip = ReservationFactory(
        lead=lead,
        trip_status=Reservation.TripStatus.DONE,
        trip_type="hourly",
        rate=Decimal("200"),
        hours=Decimal("3"),
        min_hours=0,
        pickup_date=timezone.localdate() - timedelta(days=1),
        pickup_time=time(10, 0),
        pickup_timezone="America/New_York",
    )
    trip.booked_total = trip.line_total
    trip.save(update_fields=["booked_total"])
    plan = PaymentPlanFactory(
        lead=lead,
        quote_total=trip.line_total,
        stripe_customer_id="cus_1",
        stripe_payment_method_id="pm_1",
        card_brand="visa",
        card_last4="4242",
    )
    _collect(plan, str(trip.line_total), kind=Charge.Kind.BALANCE)
    Reservation.objects.filter(pk=trip.pk).update(overtime_hours=Decimal("1"))
    trip.refresh_from_db()

    intent = _intent("pi_trip", 20000)
    with (
        patch.object(stripe.PaymentIntent, "create", return_value=intent),
        patch.object(stripe.PaymentIntent, "retrieve", return_value=intent),
        commit(),
    ):
        charge = trip_money.charge_trip(trip, Decimal("200.00"))

    assert len(mailoutbox) == 1
    assert f"R-{charge.pk}" in mailoutbox[0].subject
    assert not TouchPoint.objects.filter(kind="card_payment_receipt").exists()


# --- refunds -------------------------------------------------------------------------------


def _paid_order(deposit="500.00", balance="500.00") -> PaymentPlan:
    lead = LeadFactory(contact=_contact(), status=Lead.Status.BOOKED)
    when = timezone.now() + timedelta(days=10)
    TransferReservationFactory(
        lead=lead, rate=Decimal("1000.00"), pickup_date=when.date(), pickup_time=when.time()
    )
    plan = PaymentPlanFactory(lead=lead, quote_total=Decimal("1000.00"))
    _collect(plan, deposit, kind=Charge.Kind.DEPOSIT)
    if balance:
        _collect(plan, balance, kind=Charge.Kind.BALANCE)
    return plan


def _refunds():
    return patch(REFUND, side_effect=lambda **kw: MagicMock(id=f"re_{kw['idempotency_key']}"))


def _staff(client):
    client.force_login(UserFactory(role=User.Role.OWNER_ADMIN))


def test_staff_refund_sends_a_refund_notice(client, mailoutbox, commit):
    plan = _paid_order()
    _staff(client)

    with _refunds(), commit():
        client.post(reverse("order_refund", args=[plan.lead_id]), {"amount": "50.00"})

    (notice,) = _subjects(mailoutbox, REFUND_SUBJECT)
    assert "$50.00" in notice.body and WAIT in notice.body
    assert "Visa ending 4242" in notice.body


def test_a_refund_split_over_two_charges_is_one_notice_for_the_total(client, mailoutbox, commit):
    plan = _paid_order()
    _staff(client)

    with _refunds(), commit():
        client.post(reverse("order_refund", args=[plan.lead_id]), {"amount": "800.00"})

    assert plan.charges.filter(kind=Charge.Kind.REFUND).count() == 2
    (notice,) = _subjects(mailoutbox, REFUND_SUBJECT)
    assert "$800.00" in notice.body


def test_a_second_refund_is_a_second_notice(client, mailoutbox, commit):
    plan = _paid_order()
    _staff(client)

    with _refunds(), commit():
        client.post(reverse("order_refund", args=[plan.lead_id]), {"amount": "50.00"})
        client.post(reverse("order_refund", args=[plan.lead_id]), {"amount": "60.00"})

    notices = _subjects(mailoutbox, REFUND_SUBJECT)
    assert ["$50.00" in n.body for n in notices] == [True, False]
    assert "$60.00" in notices[1].body


def test_a_refund_with_no_notice_asked_sends_none(mailoutbox, commit):
    plan = _paid_order()
    with _refunds(), commit():
        services.refund_payment(plan, Decimal("50.00"))

    assert _subjects(mailoutbox, REFUND_SUBJECT) == []


# --- cancelling ------------------------------------------------------------------------------


def _two_trip_order() -> tuple[PaymentPlan, Reservation, Reservation]:
    lead = LeadFactory(contact=_contact(), status=Lead.Status.BOOKED)
    trips = []
    for days in (10, 12):
        when = timezone.now() + timedelta(days=days)
        trips.append(
            TransferReservationFactory(
                lead=lead,
                rate=Decimal("300.00"),
                pickup_date=when.date(),
                pickup_time=time(9, 0),
                pickup_timezone="America/New_York",
            )
        )
    plan = PaymentPlanFactory(lead=lead, quote_total=Decimal("600.00"))
    _collect(plan, "600.00", kind=Charge.Kind.BALANCE)
    return plan, trips[0], trips[1]


def _cancel(lead, trips):
    admin = UserFactory(role=User.Role.OWNER_ADMIN)
    with _refunds():
        services.cancel_trips(lead, trips, user=admin, reason="Customer cancelled")


def test_single_trip_cancel_tells_the_customer_which_trip(mailoutbox, commit):
    plan, first, _second = _two_trip_order()

    with commit():
        _cancel(plan.lead, [first])

    (notice,) = [m for m in mailoutbox if "was cancelled" in m.subject]
    assert f"{first.pickup_date:%b %-d, %Y}" in notice.subject
    assert "$300.00" in notice.body and WAIT in notice.body
    assert _subjects(mailoutbox, REFUND_SUBJECT) == []


def test_whole_order_cancel_sends_only_order_cancelled(mailoutbox, commit):
    plan, first, second = _two_trip_order()
    order_cancelled = MessageTemplate.objects.get(key="order_cancelled")

    with commit():
        _cancel(plan.lead, [first, second])

    assert len(mailoutbox) == 1
    assert mailoutbox[0].subject.startswith("We couldn't confirm your")
    assert plan.lead.quote_no in mailoutbox[0].subject
    assert order_cancelled.subject.startswith("We couldn't confirm your")


def test_the_affiliates_trip_cancelled_message_still_fires_on_every_cancel(commit):
    company_row = MessageRowFactory(
        trigger="trip_cancelled",
        audience=MessageTemplate.Audience.AFFILIATE,
        section=MessageTemplate.Section.AFFILIATES,
        send_sms=False,
        subject="Trip {trip_ref} cancelled",
        email_body="Trip {trip_ref} cancelled",
        recipients=["company"],
        enabled=True,
    )
    plan, first, second = _two_trip_order()

    with commit():
        _cancel(plan.lead, [first])
    with commit():
        _cancel(plan.lead, [second])

    queued = TouchPoint.objects.filter(message=company_row)
    assert sorted(queued.values_list("reservation_id", flat=True)) == sorted([first.pk, second.pk])
    customer = TouchPoint.objects.filter(kind="trip_cancelled_customer")
    assert {tp.reservation_id: tp.status for tp in customer}[first.pk] == TouchPoint.Status.SENT
    assert {tp.reservation_id: tp.status for tp in customer}[second.pk] == (
        TouchPoint.Status.SKIPPED
    )


def test_imported_history_order_sends_nothing(due_plan, mailoutbox, commit):
    lead = due_plan.lead
    lead.imported_history = True
    lead.save(update_fields=["imported_history", "updated_at"])

    with commit():
        assert tasks.charge_due_balances() == 0
        with pytest.raises(services.PaymentError):
            services.refund_payment(due_plan, Decimal("10.00"), notify=True)

    assert mailoutbox == []
    assert not TouchPoint.objects.filter(lead=lead).exists()
