from contextlib import contextmanager
from decimal import Decimal
from unittest.mock import MagicMock, patch

import pytest
import stripe

from apps.payments import services
from apps.payments.factories import PaymentPlanFactory
from apps.payments.models import Charge, PaymentPlan

pytestmark = pytest.mark.django_db


# --- customer --------------------------------------------------------------
def test_get_or_create_customer_creates_and_stores():
    plan = PaymentPlanFactory()
    with patch.object(
        services.stripe.Customer, "create", return_value=MagicMock(id="cus_1")
    ) as create:
        cid = services.get_or_create_customer(plan)
    assert cid == "cus_1"
    plan.refresh_from_db()
    assert plan.stripe_customer_id == "cus_1"
    create.assert_called_once()


def test_get_or_create_customer_reuses_existing():
    plan = PaymentPlanFactory(stripe_customer_id="cus_existing")
    with patch.object(services.stripe.Customer, "create") as create:
        assert services.get_or_create_customer(plan) == "cus_existing"
    create.assert_not_called()


# --- deposit intent (hosted Checkout removed 2026-08-30 — see test_deposit_intent.py) -----


# --- balance charge --------------------------------------------------------
def test_charge_balance_success():
    plan = PaymentPlanFactory(
        quote_total=Decimal("2670.00"), stripe_customer_id="cus_1", stripe_payment_method_id="pm_1"
    )
    with patch.object(
        services.stripe.PaymentIntent,
        "create",
        return_value=MagicMock(id="pi_1", status="succeeded"),
    ) as create:
        charge = services.charge_balance(plan)
    assert charge.status == Charge.Status.SUCCEEDED
    assert charge.stripe_payment_intent_id == "pi_1"
    plan.refresh_from_db()
    assert plan.balance_status == PaymentPlan.BalanceStatus.PAID
    kwargs = create.call_args.kwargs
    assert kwargs["amount"] == 133500
    assert kwargs["off_session"] is True
    assert kwargs["idempotency_key"] == charge.idempotency_key


def test_charge_balance_when_the_webhook_lands_mid_call_records_one_payment(settings):
    """APC-126: Stripe can deliver `payment_intent.succeeded` before `PaymentIntent.create`
    has even returned to us. Whichever side gets there first finishes the one row; the other
    finds it done. One charge, one ledger entry, one balance-paid message."""
    from apps.messaging.factories import MessageRowFactory
    from apps.messaging.models import TouchPoint
    from apps.payments import webhooks
    from apps.payments.models import JournalEntry

    settings.TOUCHPOINTS_ENABLED = True
    plan = PaymentPlanFactory(
        quote_total=Decimal("2670.00"), stripe_customer_id="cus_1", stripe_payment_method_id="pm_1"
    )
    row = MessageRowFactory(trigger="balance_paid", recipients=["booking_contact"])

    def confirm_and_deliver_webhook(**kwargs):
        metadata = {k: str(v) for k, v in kwargs["metadata"].items()}
        intent = MagicMock(
            id="pi_race",
            status="succeeded",
            amount=133500,
            metadata=metadata,
            payment_method=MagicMock(id="pm_1", card=MagicMock(brand="visa", last4="4242")),
        )
        event = {
            "type": "payment_intent.succeeded",
            "data": {"object": {"id": "pi_race", "metadata": metadata}},
        }
        with patch.object(services.stripe.PaymentIntent, "retrieve", return_value=intent):
            webhooks.process_stripe_event(event)
        return intent

    with (
        patch.object(
            services.stripe.PaymentIntent, "create", side_effect=confirm_and_deliver_webhook
        ),
        patch("apps.integrations.la_sync.push_lead_bookings"),
    ):
        charge = services.charge_balance(plan)

    charge.refresh_from_db()
    assert charge.status == Charge.Status.SUCCEEDED
    assert charge.stripe_payment_intent_id == "pi_race"
    assert plan.charges.filter(kind=Charge.Kind.BALANCE).count() == 1
    assert (
        JournalEntry.objects.filter(lead=plan.lead, kind=JournalEntry.Kind.BALANCE_CAPTURED).count()
        == 1
    )
    assert TouchPoint.objects.filter(message=row, lead=plan.lead).count() == 1
    plan.refresh_from_db()
    assert plan.balance_status == PaymentPlan.BalanceStatus.PAID


def test_charge_balance_card_error_fails_and_alerts():
    plan = PaymentPlanFactory(
        quote_total=Decimal("2670.00"), stripe_customer_id="cus_1", stripe_payment_method_id="pm_1"
    )
    err = stripe.error.CardError("Your card was declined.", None, "card_declined")
    with patch.object(services.stripe.PaymentIntent, "create", side_effect=err):
        charge = services.charge_balance(plan)
    assert charge.status == Charge.Status.FAILED
    assert "declined" in charge.failure_reason.lower()
    plan.refresh_from_db()
    assert plan.balance_status == PaymentPlan.BalanceStatus.FAILED
    assert plan.fail_reason
    assert plan.lead.has_alert is True
    from apps.notifications.models import Notification

    assert Notification.objects.filter(
        lead=plan.lead, kind=Notification.Kind.BALANCE_FAILED
    ).exists()


GENERIC_FAILURE = "The saved card could not be charged. Replace the card or send a payment link."


def test_a_non_card_balance_failure_reads_in_plain_words():
    from apps.notifications.models import Notification

    plan = PaymentPlanFactory(
        quote_total=Decimal("2670.00"), stripe_customer_id="cus_1", stripe_payment_method_id="pm_1"
    )
    raw = (
        "No such PaymentMethod: 'pm_x'; It's possible this PaymentMethod exists on one of "
        "your connected accounts. Learn more at https://stripe.com/docs/connect/authentic"
    )
    err = stripe.error.InvalidRequestError(raw, "payment_method")
    with patch.object(services.stripe.PaymentIntent, "create", side_effect=err):
        charge = services.charge_balance(plan)
    assert charge.failure_reason == raw[:255]
    plan.refresh_from_db()
    assert plan.fail_reason == GENERIC_FAILURE
    note = Notification.objects.get(lead=plan.lead, kind=Notification.Kind.BALANCE_FAILED)
    assert note.detail == GENERIC_FAILURE


def test_a_card_decline_keeps_the_card_message_for_staff():
    from apps.notifications.models import Notification

    plan = PaymentPlanFactory(
        quote_total=Decimal("2670.00"), stripe_customer_id="cus_1", stripe_payment_method_id="pm_1"
    )
    err = stripe.error.CardError("Your card was declined.", None, "card_declined")
    with patch.object(services.stripe.PaymentIntent, "create", side_effect=err):
        services.charge_balance(plan)
    plan.refresh_from_db()
    assert plan.fail_reason == "Your card was declined."
    note = Notification.objects.get(lead=plan.lead, kind=Notification.Kind.BALANCE_FAILED)
    assert note.detail == "Your card was declined."


def test_staff_reason_falls_back_for_a_card_error_without_a_message():
    err = stripe.error.CardError("", None, "card_declined")
    assert services.staff_reason(err) == GENERIC_FAILURE


def test_a_blank_secret_key_refuses_before_the_request_leaves(settings):
    """APC-121: stripe-python sends a request with `api_key=""` and only Stripe's 401 stops
    it. A blank key becomes None, which the library refuses locally."""
    settings.STRIPE_SECRET_KEY = ""
    client = services._stripe()

    with patch.object(stripe._http_client.HTTPClient, "request_with_retries") as sent:
        with pytest.raises(stripe.AuthenticationError, match="No API key provided"):
            client.Customer.create(name="x", idempotency_key="k")

    sent.assert_not_called()


def _declined(pi_id: str) -> stripe.error.CardError:
    """An off-session decline as Stripe raises it: the error names the failed intent."""
    return stripe.error.CardError(
        "Your card was declined.",
        None,
        "card_declined",
        json_body={
            "error": {
                "type": "card_error",
                "code": "card_declined",
                "message": "Your card was declined.",
                "payment_intent": {"id": pi_id, "object": "payment_intent"},
            }
        },
    )


def test_an_inline_balance_decline_and_its_webhook_raise_one_alert():
    """PAY-14: the failed row keeps the declined intent's id, so the webhook for the same
    decline (payment_intent.payment_failed) recognises it and raises no second alert."""
    from apps.notifications.models import Notification
    from apps.payments import webhooks

    plan = PaymentPlanFactory(
        quote_total=Decimal("2670.00"), stripe_customer_id="cus_1", stripe_payment_method_id="pm_1"
    )
    with patch.object(
        services.stripe.PaymentIntent, "create", side_effect=_declined("pi_declined")
    ):
        charge = services.charge_balance(plan)
    assert charge.stripe_payment_intent_id == "pi_declined"

    webhooks.process_stripe_event(
        {
            "type": "payment_intent.payment_failed",
            "data": {
                "object": {
                    "id": "pi_declined",
                    "metadata": {"lead_id": str(plan.lead_id), "kind": "balance"},
                    "last_payment_error": {"message": "Your card was declined."},
                }
            },
        }
    )

    assert (
        Notification.objects.filter(lead=plan.lead, kind=Notification.Kind.BALANCE_FAILED).count()
        == 1
    )


def test_a_saved_card_decline_keeps_the_intent_id():
    plan = PaymentPlanFactory(
        quote_total=Decimal("2670.00"), stripe_customer_id="cus_1", stripe_payment_method_id="pm_1"
    )
    with patch.object(services.stripe.PaymentIntent, "create", side_effect=_declined("pi_d2")):
        charge = services.charge_saved_card(plan, "50.00")
    assert charge.status == Charge.Status.FAILED
    assert charge.stripe_payment_intent_id == "pi_d2"


# --- an off-session balance attempt still in flight (a double-click, a timeout) ------------


def _carded(total="2670.00"):
    return PaymentPlanFactory(
        quote_total=Decimal(total), stripe_customer_id="cus_1", stripe_payment_method_id="pm_1"
    )


@contextmanager
def _succeeds(pi="pi_1"):
    """Stripe confirms the off-session intent; yields the `create` mock."""
    intent = MagicMock(id=pi, status="succeeded", payment_method=None)
    with (
        patch.object(services.stripe.PaymentIntent, "create", return_value=intent) as create,
        patch.object(services.stripe.PaymentIntent, "retrieve", return_value=intent),
        patch("apps.integrations.la_sync.push_lead_bookings"),
    ):
        yield create


def test_retry_balance_resends_an_attempt_still_in_flight_under_its_own_key():
    """The first press is still between its save and Stripe's answer: the second re-sends
    the same attempt, so Stripe replays it instead of charging the card again."""
    plan = _carded()
    pending = plan.record_charge(kind=Charge.Kind.BALANCE, amount=Decimal("1335.00"))

    with _succeeds() as create:
        charge = services.charge_balance(plan)

    assert charge.pk == pending.pk
    assert create.call_args.kwargs["idempotency_key"] == pending.idempotency_key
    assert create.call_args.kwargs["amount"] == 133500
    assert plan.charges.filter(kind=Charge.Kind.BALANCE).count() == 1


def test_charge_card_resends_an_attempt_still_in_flight_for_the_same_amount():
    plan = _carded()
    pending = plan.record_charge(kind=Charge.Kind.BALANCE, amount=Decimal("500.00"))

    with _succeeds() as create:
        charge = services.charge_saved_card(plan, "500.00")

    assert charge.pk == pending.pk
    assert create.call_args.kwargs["idempotency_key"] == pending.idempotency_key
    assert plan.charges.filter(kind=Charge.Kind.BALANCE).count() == 1


def test_charge_card_counts_an_attempt_in_flight_as_collected():
    plan = _carded()
    plan.record_charge(kind=Charge.Kind.BALANCE, amount=Decimal("2000.00"))

    with _succeeds() as create, pytest.raises(services.PaymentError, match="still going through"):
        services.charge_saved_card(plan, "1000.00")

    create.assert_not_called()
    assert plan.charges.filter(kind=Charge.Kind.BALANCE).count() == 1


def test_a_pay_page_intent_is_not_an_off_session_attempt_in_flight():
    plan = _carded()
    # The pay page's intent carries its client secret.
    page = plan.record_charge(kind=Charge.Kind.BALANCE, amount=Decimal("2670.00"))
    page.stripe_payment_intent_id, page.stripe_client_secret = "pi_page", "pi_page_secret"
    page.save(update_fields=["stripe_payment_intent_id", "stripe_client_secret"])

    with _succeeds("pi_2") as create:
        charge = services.charge_saved_card(plan, "500.00")

    assert charge.pk != page.pk
    assert create.call_args.kwargs["idempotency_key"] == charge.idempotency_key
