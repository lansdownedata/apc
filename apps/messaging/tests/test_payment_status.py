"""The Order cancelled message says what happened to the customer's money (`{payment_status}`).

It used to say "You have NOT been charged" on every cancellation, including a booked order
whose deposit had just been refunded. The sentence now comes from the order's own charges
and refunds at send time.
"""

from datetime import timedelta
from decimal import Decimal
from importlib import import_module
from unittest.mock import MagicMock, patch

import pytest
from django.utils import timezone

from apps.accounts.factories import UserFactory
from apps.accounts.models import User
from apps.billing.factories import AccountGroupFactory
from apps.contacts.factories import ContactFactory
from apps.leads.factories import LeadFactory
from apps.leads.models import Lead
from apps.messaging import defaults, editor, fields, rules, sender
from apps.messaging.models import MessageTemplate
from apps.messaging.touchpoint_templates import TEMPLATES
from apps.payments import ledger, services
from apps.payments.factories import PaymentPlanFactory
from apps.payments.models import Charge, JournalEntry, PaymentPlan
from apps.reservations.factories import TransferReservationFactory

pytestmark = pytest.mark.django_db

SEND = "apps.integrations.podium.send_message"
POSTMARK = "apps.notifications.email.deliver_html_email"
REFUND = "apps.payments.services.stripe.Refund.create"

SMS_HOLD = "You have NOT been charged; the hold on your card is gone."
EMAIL_HOLD = (
    "**You have not been charged.** The hold placed on your card has been released "
    "and nothing was taken; there's nothing for you to cancel or dispute."
)
NOT_CHARGED = "You have NOT been charged."
WAIT = "Please allow 5–10 business days for it to appear on your statement."


@pytest.fixture
def live(settings):
    settings.TOUCHPOINTS_ENABLED = True
    settings.OUTBOUND_ENABLED = True
    settings.PUBLIC_BASE_URL = "https://apc.example.com"


def _lead(**kw) -> Lead:
    contact = ContactFactory(name="Dana Whitfield", email="dana@example.com", phone="5551234567")
    return LeadFactory(contact=contact, status=Lead.Status.BOOKED, **kw)


def _trip(lead, rate="1335.00"):
    when = timezone.now() + timedelta(days=10)
    return TransferReservationFactory(
        lead=lead, rate=Decimal(rate), pickup_date=when.date(), pickup_time=when.time()
    )


def _booked(**kw) -> PaymentPlan:
    """A booked order with one live trip and nothing collected."""
    plan = PaymentPlanFactory(lead=_lead(**kw), quote_total=Decimal("2670.00"), trips=False)
    _trip(plan.lead)
    return plan


def _collect(plan, amount="1335.00", *, pi="pi_dep", kind=Charge.Kind.DEPOSIT) -> Charge:
    charge = plan.charges.create(
        kind=kind,
        amount=Decimal(amount),
        status=Charge.Status.SUCCEEDED,
        stripe_payment_intent_id=pi,
        idempotency_key=f"seed-{pi}-{plan.pk}",
    )
    if pi:
        ledger.post_capture(
            lead=plan.lead,
            amount=Decimal(amount),
            kind=JournalEntry.Kind.DEPOSIT_CAPTURED,
            idempotency_key=f"cap-{pi}-{plan.pk}",
        )
    return charge


def _refund_row(plan, amount, method=Charge.RefundMethod.CARD) -> Charge:
    return plan.charges.create(
        kind=Charge.Kind.REFUND,
        amount=Decimal(amount),
        status=Charge.Status.SUCCEEDED,
        refund_method=method,
        idempotency_key=f"seed-refund-{plan.pk}-{plan.charges.count()}",
    )


def _hold(plan, status, *, kind=Charge.Kind.DEPOSIT) -> Charge:
    return plan.charges.create(
        kind=kind,
        amount=Decimal("1335.00"),
        status=status,
        stripe_payment_intent_id="pi_hold",
        idempotency_key=f"seed-hold-{plan.pk}",
    )


def _cancel_everything(plan) -> None:
    admin = UserFactory(role=User.Role.OWNER_ADMIN)
    with patch(REFUND, side_effect=lambda **kw: MagicMock(id=f"re_{kw['amount']}")):
        services.cancel_trips(
            plan.lead, list(plan.lead.reservations.all()), user=admin, reason="Customer cancelled"
        )


def _sent() -> tuple[str, str]:
    """(text, email body) of the one Order cancelled message due."""
    with (
        patch(SEND, return_value={"uid": "m"}) as text,
        patch(POSTMARK, return_value="pm") as email,
    ):
        sender.run_touchpoints()
    (sms,) = [c.kwargs["body"] for c in text.call_args_list]
    (mail,) = [c.kwargs["context"]["body"] for c in email.call_args_list]
    return sms, mail


def _lost(plan) -> Lead:
    plan.lead.status = Lead.Status.LOST
    plan.lead.save(update_fields=["status", "updated_at"])
    return plan.lead


# --- what the customer is sent --------------------------------------------------------------


def test_a_refunded_order_is_told_the_refund_and_its_amount(live):
    plan = _booked()
    _collect(plan, "1335.00")

    _cancel_everything(plan)
    sms, mail = _sent()

    said = f"We've refunded $1,335.00 to your card. {WAIT}"
    assert said in sms and said in mail
    for body in (sms, mail):
        assert "NOT been charged" not in body and "not been charged" not in body
        assert "hold" not in body


def test_a_released_hold_is_told_what_it_always_was(live):
    plan = PaymentPlanFactory(lead=_lead(), quote_total=Decimal("2670.00"))
    plan.lead.status = Lead.Status.ENGAGED
    plan.lead.save(update_fields=["status", "updated_at"])
    _hold(plan, Charge.Status.AUTHORIZED)

    with patch.object(services.stripe.PaymentIntent, "cancel"):
        services.cancel_order(plan.lead, reason="No vehicle available that day")
    sms, mail = _sent()

    assert SMS_HOLD in sms
    assert EMAIL_HOLD in mail


def test_an_order_never_charged_and_never_held_is_told_only_that(live):
    plan = _booked()

    _cancel_everything(plan)
    sms, mail = _sent()

    assert NOT_CHARGED in sms and NOT_CHARGED in mail
    assert "hold" not in sms and "hold" not in mail
    assert "refund" not in sms and "refund" not in mail


# --- every case of the money ----------------------------------------------------------------


def _both(lead, **kw) -> str:
    """The sentence when text and email say the same thing."""
    said = rules.payment_status(lead, **kw)
    assert said["sms"] == said["email"]
    return said["sms"]


def test_an_order_with_no_payment_plan_was_not_charged():
    assert _both(LeadFactory(status=Lead.Status.LOST)) == NOT_CHARGED


def test_a_released_cleaning_hold_with_nothing_collected_reads_as_a_released_hold():
    plan = _booked()
    _hold(plan, Charge.Status.RELEASED, kind=Charge.Kind.HOLD)

    said = rules.payment_status(_lost(plan))

    assert said == {"sms": SMS_HOLD, "email": EMAIL_HOLD}


def test_a_hold_the_bank_let_lapse_is_not_called_released():
    plan = _booked()
    _hold(plan, Charge.Status.EXPIRED)

    assert _both(_lost(plan)) == NOT_CHARGED


def test_money_paid_back_by_card_and_another_way_names_both():
    plan = _booked()
    _collect(plan, "1335.00")
    _refund_row(plan, "1000.00")
    _refund_row(plan, "335.00", Charge.RefundMethod.CHECK)

    assert _both(_lost(plan)) == (
        f"We've refunded $1,000.00 to your card. {WAIT} "
        "A further $335.00 was paid back to you separately."
    )


def test_money_paid_back_outside_the_card_promises_no_card_refund():
    plan = _booked()
    _collect(plan, "1335.00")
    _refund_row(plan, "1335.00", Charge.RefundMethod.ZELLE)

    assert _both(_lost(plan)) == (
        "We've paid $1,335.00 back to you separately, so no refund will appear on your card."
    )


def test_a_part_refund_says_what_was_not_refunded():
    plan = _booked()
    _collect(plan, "1335.00")
    _refund_row(plan, "1000.00")

    assert _both(_lost(plan)) == (
        f"We've refunded $1,000.00 to your card. {WAIT} "
        "The remaining $335.00 you paid has not been refunded."
    )


def test_money_kept_with_no_refund_claims_neither_a_refund_nor_no_charge():
    plan = _booked()
    _collect(plan, "1335.00")

    assert _both(_lost(plan)) == "The $1,335.00 you paid has not been refunded."


def test_an_order_billed_to_an_account_is_not_told_it_was_never_charged():
    plan = _booked(billing_group=AccountGroupFactory())

    assert _both(_lost(plan)) == "This order is billed to your account; no card was charged."


def test_an_account_order_with_card_money_reads_from_the_money():
    plan = _booked(billing_group=AccountGroupFactory())
    _collect(plan, "500.00")
    _refund_row(plan, "500.00")

    assert _both(_lost(plan)) == f"We've refunded $500.00 to your card. {WAIT}"


# --- the editor ---------------------------------------------------------------------------


def test_the_field_is_offered_on_the_order_cancelled_message_only():
    offered = {f.key: f for f in fields.fields_for("order_cancelled", "customer")}

    assert offered["payment_status"].label == "Charged or refunded sentence"
    assert "payment_status" not in {f.key for f in fields.fields_for("order_confirmed", "customer")}
    assert "payment_status" not in {f.key for f in fields.fields_for("trip_cancelled", "customer")}


def test_the_seeded_wording_carries_the_field_and_nothing_hard_coded():
    template = TEMPLATES["order_cancelled"]

    for body in (template.email_body, template.sms_body):
        assert "{payment_status}" in body
        assert "charged" not in body and "hold" not in body
    row = MessageTemplate.objects.get(key="order_cancelled")
    assert (row.email_body, row.sms_body) == (template.email_body, template.sms_body)
    assert (
        fields.validate(
            {
                "trigger": row.trigger,
                "audience": row.audience,
                "key": row.key,
                "seeded": True,
                "send_sms": True,
                "send_email": True,
                "subject": row.subject,
                "email_body": row.email_body,
                "sms_body": row.sms_body,
                "recipients": row.recipients,
            }
        )
        == {}
    )


def test_the_sample_preview_shows_a_refund():
    row = MessageTemplate.objects.get(key="order_cancelled")

    preview = editor.preview(row, None)

    said = f"We've refunded $225.00 to your card. {WAIT}"
    assert said in preview["sms"] and said in preview["email"]


def test_previewing_against_a_booked_order_shows_what_cancelling_it_now_would_say():
    plan = _booked()
    _collect(plan, "1335.00")
    row = MessageTemplate.objects.get(key="order_cancelled")

    preview = editor.preview(row, plan.lead)

    said = f"We've refunded $1,335.00 to your card. {WAIT}"
    assert said in preview["sms"] and said in preview["email"]


def test_previewing_against_an_order_with_a_hold_shows_each_channels_own_wording():
    plan = _booked()
    _hold(plan, Charge.Status.AUTHORIZED)
    row = MessageTemplate.objects.get(key="order_cancelled")

    preview = editor.preview(row, plan.lead)

    assert SMS_HOLD in preview["sms"] and EMAIL_HOLD not in preview["sms"]
    assert EMAIL_HOLD in preview["email"]


def test_a_message_without_the_field_reads_no_money(django_assert_num_queries):
    plan = _booked()
    _collect(plan, "1335.00")
    row = MessageTemplate.objects.get(key="order_confirmed")
    ctx: dict = {"payment_status": ""}

    with django_assert_num_queries(0):
        rules.fill_payment_status(plan.lead, row, ctx)

    assert ctx == {"payment_status": ""}


# --- databases seeded before the field existed ----------------------------------------------


def _migration():
    return import_module("apps.messaging.migrations.0037_order_cancelled_payment_status")


def _old_row() -> MessageTemplate:
    migration = _migration()
    row = MessageTemplate.objects.get(key="order_cancelled")
    row.sms_body = row.sms_body.replace(migration.FIELD, migration.OLD_SMS)
    row.email_body = row.email_body.replace(migration.FIELD, migration.OLD_EMAIL)
    row.save(update_fields=["sms_body", "email_body"])
    return row


def test_the_migration_freezes_the_sentences_customers_were_sent():
    assert (_migration().OLD_SMS, _migration().OLD_EMAIL) == (SMS_HOLD, EMAIL_HOLD)


def test_0037_swaps_the_untouched_sentences_for_the_field():
    from django.apps import apps as registry

    row = _old_row()
    assert "{payment_status}" not in row.sms_body + row.email_body

    _migration().forwards(registry, None)

    row.refresh_from_db()
    original = defaults.ORIGINALS["order_cancelled"]
    assert (row.sms_body, row.email_body) == (original.sms_body, original.email_body)


def test_0037_keeps_the_rest_of_an_edited_message():
    from django.apps import apps as registry

    row = _old_row()
    row.sms_body = f"Sorry {{first_name}}. {SMS_HOLD} Ring us."
    row.save(update_fields=["sms_body"])

    _migration().forwards(registry, None)

    row.refresh_from_db()
    assert row.sms_body == "Sorry {first_name}. {payment_status} Ring us."


def test_0037_leaves_an_edited_sentence_alone():
    from django.apps import apps as registry

    row = _old_row()
    row.sms_body = "Sorry {first_name}. You have NOT been charged, and the hold is gone."
    row.email_body = "You have not been charged. Nothing to dispute."
    row.save(update_fields=["sms_body", "email_body"])

    _migration().forwards(registry, None)

    row.refresh_from_db()
    assert row.sms_body == "Sorry {first_name}. You have NOT been charged, and the hold is gone."
    assert row.email_body == "You have not been charged. Nothing to dispute."


def test_0037_leaves_a_message_on_another_trigger_alone():
    """The field is filled on the Order cancelled trigger only: anywhere else it would be a
    field the message can't use."""
    from django.apps import apps as registry

    row = MessageTemplate.objects.get(key="order_confirmed")
    row.sms_body = f"Booked. {SMS_HOLD}"
    row.save(update_fields=["sms_body"])

    _migration().forwards(registry, None)

    row.refresh_from_db()
    assert row.sms_body == f"Booked. {SMS_HOLD}"


def test_0037_backwards_restores_the_sentences():
    from django.apps import apps as registry

    row = MessageTemplate.objects.get(key="order_cancelled")

    _migration().backwards(registry, None)

    row.refresh_from_db()
    assert SMS_HOLD in row.sms_body and EMAIL_HOLD in row.email_body
    assert "{payment_status}" not in row.sms_body + row.email_body
