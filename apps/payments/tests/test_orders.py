import pytest
from django.urls import reverse

from apps.accounts.factories import UserFactory
from apps.leads.factories import LeadFactory
from apps.leads.models import Lead

pytestmark = pytest.mark.django_db


def test_orders_requires_login(client):
    resp = client.get(reverse("orders_list"))
    assert resp.status_code == 302
    assert "/login" in resp.url


def test_money_actions_partial_renders_the_take_payment_form(client, settings):
    """Regression guard for the shared-config rewire: the workspace still renders the
    card form + adminCardPay block for a payments-access user. The mount is our own
    field layout now, not Stripe's tabbed Payment Element — see test_card_fields."""
    from apps.accounts.models import User

    settings.STRIPE_PUBLISHABLE_KEY = "pk_test_123"
    from decimal import Decimal

    from apps.payments.factories import PaymentPlanFactory

    owner = UserFactory(role=User.Role.OWNER_ADMIN)
    lead = LeadFactory(status=Lead.Status.BOOKED)
    # Take payment only renders when something is still owed.
    PaymentPlanFactory(lead=lead, quote_total=Decimal("1000.00"), deposit_pct=50)
    client.force_login(owner)
    resp = client.get(reverse("lead_detail", args=[lead.pk]))
    assert resp.status_code == 200
    body = resp.content.decode()
    assert "adminCardPay(" in body
    assert 'x-ref="cardFields"' in body
    assert "data-card-number" in body
    assert "js.stripe.com/v3" in body
    assert "sendPayLink(" in body  # the Send payment link action


def test_orders_lists_booked_only(client):
    booked = LeadFactory(status=Lead.Status.BOOKED)
    LeadFactory(status=Lead.Status.NEW)
    client.force_login(UserFactory())
    resp = client.get(reverse("orders_list"))
    assert resp.status_code == 200
    orders = list(resp.context["orders"])
    assert booked in [o["lead"] for o in orders]
    assert all(o["lead"].status == Lead.Status.BOOKED for o in orders)


def test_orders_finance_summary_totals(client):
    from decimal import Decimal

    from apps.payments import ledger
    from apps.payments.models import JournalEntry

    lead = LeadFactory(status=Lead.Status.BOOKED)
    ledger.post_capture(
        lead=lead,
        amount=Decimal("1000.00"),
        kind=JournalEntry.Kind.DEPOSIT_CAPTURED,
        idempotency_key="cap-s",
    )
    client.force_login(UserFactory(can_manage_payments=True))
    summary = client.get(reverse("orders_list")).context["summary"]
    assert summary["deferred"] == Decimal("1000.00")


def test_refunds_strip_counts_every_refund_paid_back(client):
    """PAY-15: a refund before the trip comes out of Customer Deposits, not the Refunds
    contra account, yet it is still money handed back. The strip reads 'total refunded',
    so it shows the cash refunded, whichever account the refund reversed."""
    from decimal import Decimal

    from apps.payments import ledger
    from apps.payments.models import JournalEntry

    lead = LeadFactory(status=Lead.Status.BOOKED)
    ledger.post_capture(
        lead=lead,
        amount=Decimal("115.00"),
        kind=JournalEntry.Kind.DEPOSIT_CAPTURED,
        idempotency_key="cap-r",
    )
    ledger.post_refund(lead=lead, amount=Decimal("25.00"), idempotency_key="ref-r")

    client.force_login(UserFactory(can_manage_payments=True))
    resp = client.get(reverse("orders_list"))
    assert resp.context["summary"]["refunded"] == Decimal("25.00")
    assert "$25.00" in resp.content.decode()
