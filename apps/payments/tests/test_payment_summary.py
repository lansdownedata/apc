"""The order's Payment button label (spec 2026-12-04 §5.5): derived from real state, in a
fixed order, never from a card that only sits on the customer's profile."""

from datetime import timedelta
from decimal import Decimal

import pytest
from django.utils import timezone

from apps.billing import services as billing
from apps.leads.factories import LeadFactory
from apps.leads.models import Lead
from apps.payments import reports
from apps.payments.factories import PaymentPlanFactory
from apps.payments.models import PaymentPlan, SavedCard

pytestmark = pytest.mark.django_db

PAID = PaymentPlan.DepositStatus.PAID


def _lead(**kw):
    return LeadFactory(status=Lead.Status.BOOKED, **kw)


def _bill_to(lead, account="Acme", group="HQ"):
    lead.billing_group = billing.create_account(
        lead.contact, name=account, group_name=group
    ).groups.get()
    lead.save(update_fields=["billing_group", "updated_at"])
    return lead


def on_account():
    return _bill_to(_lead())


def fully_paid():
    lead = _lead()
    PaymentPlanFactory(
        lead=lead,
        deposit_status=PAID,
        balance_status=PaymentPlan.BalanceStatus.PAID,
        card_last4="4242",
        pay_link_sent_at=timezone.now(),
    )
    return lead


def deposit_paid():
    lead = _lead()
    PaymentPlanFactory(
        lead=lead,
        deposit_status=PAID,
        balance_status=PaymentPlan.BalanceStatus.SCHEDULED,
        card_last4="4242",
    )
    return lead


def card_on_plan():
    lead = _lead(awaiting_billing_account=True)
    PaymentPlanFactory(lead=lead, card_last4="4242", pay_link_sent_at=timezone.now())
    return lead


def link_sent_unpaid():
    lead = _lead(awaiting_billing_account=True)
    PaymentPlanFactory(lead=lead, pay_link_sent_at=timezone.now() - timedelta(hours=1))
    return lead


def awaiting():
    lead = _lead(awaiting_billing_account=True)
    PaymentPlanFactory(lead=lead)
    return lead


def nothing():
    lead = _lead()
    PaymentPlanFactory(lead=lead, quote_total=Decimal("400.00"))
    return lead


@pytest.mark.parametrize(
    "setup, label, state",
    [
        (on_account, "On account · Acme — HQ", "set"),
        (fully_paid, "Card · paid", "set"),
        (deposit_paid, "Card · deposit paid", "set"),
        (card_on_plan, "Card on file", "set"),
        (link_sent_unpaid, "Card · link sent", "set"),
        (awaiting, "Waiting on billing account", "waiting"),
        (nothing, "Payment not set", "unset"),
    ],
)
def test_payment_summary(setup, label, state):
    assert reports.payment_summary(setup()) == {"payment_label": label, "payment_state": state}


def test_an_order_with_no_plan_is_not_set():
    assert reports.payment_summary(LeadFactory(status=Lead.Status.NEW)) == {
        "payment_label": "Payment not set",
        "payment_state": "unset",
    }


def test_profile_card_alone_does_not_count_as_card_on_file():
    lead = _lead()
    PaymentPlanFactory(lead=lead)
    SavedCard.objects.create(
        contact=lead.contact,
        stripe_payment_method_id="pm_profile",
        brand="visa",
        last4="4242",
        exp_month=12,
        exp_year=2030,
        is_default=True,
    )
    assert reports.payment_summary(lead)["payment_label"] == "Payment not set"


def test_on_account_wins_over_awaiting_flag():
    lead = _bill_to(_lead(awaiting_billing_account=True))
    assert reports.payment_summary(lead) == {
        "payment_label": "On account · Acme — HQ",
        "payment_state": "set",
    }


def test_a_link_with_money_already_collected_is_not_link_sent():
    """Spec: "a pay link went out and nothing is paid yet". Money in, deposit not yet
    flagged paid: fall through rather than say "link sent"."""
    from apps.payments import ledger
    from apps.payments.models import JournalEntry

    lead = _lead()
    PaymentPlanFactory(lead=lead, quote_total=Decimal("400.00"), pay_link_sent_at=timezone.now())
    ledger.post_capture(
        lead=lead,
        amount=Decimal("50.00"),
        kind=JournalEntry.Kind.DEPOSIT_CAPTURED,
        idempotency_key="part",
    )
    assert reports.payment_summary(lead)["payment_label"] == "Payment not set"
