"""Waiting on billing account (spec 2026-12-04 §5.5): a flag for a customer whose account is
being set up. It moves no money, shows on the Payment button and on the unpaid-deposit
report, and clears itself once the order is billed to an account or a card payment lands."""

from datetime import date, timedelta
from decimal import Decimal
from unittest.mock import MagicMock, patch

import pytest
from django.urls import reverse

from apps.accounts.factories import UserFactory
from apps.accounts.models import User
from apps.billing import services as billing
from apps.leads.factories import LeadFactory
from apps.leads.models import Lead
from apps.messaging.models import MessageTemplate
from apps.payments import reports, services
from apps.payments.factories import PaymentPlanFactory
from apps.payments.models import Charge, PaymentPlan
from apps.payments.tasks import send_unpaid_deposit_report
from apps.reservations.factories import TransferReservationFactory

pytestmark = pytest.mark.django_db

TODAY = date(2026, 9, 1)


@pytest.fixture(autouse=True)
def _quiet():
    with patch("apps.integrations.la_sync.push_lead_bookings"):
        yield


@pytest.fixture
def cashier(client):
    client.force_login(UserFactory(can_manage_payments=True))
    return client


@pytest.fixture
def staff_client_no_payments(client):
    client.force_login(UserFactory(role=User.Role.AGENT, can_manage_payments=False))
    return client


def _order(*, status=Lead.Status.BOOKED, awaiting=True, days_out=5):
    lead = LeadFactory(status=status, awaiting_billing_account=awaiting)
    TransferReservationFactory(
        lead=lead, rate=Decimal("400.00"), pickup_date=TODAY + timedelta(days=days_out)
    )
    return lead


def _group(lead):
    return billing.create_account(lead.contact, name="Acme", group_name="HQ").groups.get()


def _intent(status, pi="pi_1", amount=20000):
    return MagicMock(
        id=pi,
        status=status,
        amount=amount,
        payment_method=MagicMock(id="pm_1", card=MagicMock(brand="visa", last4="4242")),
    )


def _flag(lead) -> bool:
    return Lead.objects.get(pk=lead.pk).awaiting_billing_account


def test_set_awaiting_account_on_and_off():
    lead = _order(awaiting=False)
    services.set_awaiting_account(lead, True)
    assert _flag(lead) is True
    services.set_awaiting_account(lead, False)
    assert _flag(lead) is False


def test_awaiting_refused_when_already_on_account():
    lead = _order(awaiting=False)
    lead.billing_group = _group(lead)
    lead.save(update_fields=["billing_group", "updated_at"])
    with pytest.raises(services.PaymentError, match="This order is already billed to an account."):
        services.set_awaiting_account(lead, True)
    assert _flag(lead) is False


def test_bill_to_account_clears_the_flag():
    lead = _order()
    PaymentPlanFactory(lead=lead)
    billing.bill_to_account(lead, _group(lead), po_number="", user=None)
    assert _flag(lead) is False


def test_card_payment_clears_the_flag():
    lead = _order()
    plan = PaymentPlanFactory(lead=lead, quote_total=Decimal("400.00"))
    with patch.object(services.stripe.PaymentIntent, "retrieve", return_value=_intent("succeeded")):
        services.record_payment(plan, "pi_1", kind=Charge.Kind.BALANCE)
    assert _flag(lead) is False


def test_card_authorization_clears_the_flag():
    lead = _order(status=Lead.Status.QUOTED)
    plan = PaymentPlanFactory(lead=lead, quote_total=Decimal("400.00"))
    charge = plan.record_charge(kind=Charge.Kind.DEPOSIT, amount=plan.deposit_amount)
    charge.stripe_payment_intent_id = "pi_1"
    charge.save(update_fields=["stripe_payment_intent_id", "updated_at"])
    with patch.object(
        services.stripe.PaymentIntent, "retrieve", return_value=_intent("requires_capture")
    ):
        services.record_authorization(plan, "pi_1")
    assert _flag(lead) is False


# --- the endpoint ------------------------------------------------------------------------


def _post(client, lead, on):
    return client.post(reverse("order_awaiting_account", args=[lead.pk]), {"on": on})


def test_awaiting_endpoint_turns_the_flag_on_and_answers_the_label(cashier):
    lead = _order(awaiting=False)
    resp = _post(cashier, lead, "1")
    assert resp.json() == {
        "ok": True,
        "label": "Waiting on billing account",
        "state": "waiting",
    }
    assert _flag(lead) is True


def test_awaiting_endpoint_turns_the_flag_off(cashier):
    lead = _order()
    resp = _post(cashier, lead, "0")
    assert resp.json() == {"ok": True, "label": "Payment not set", "state": "unset"}
    assert _flag(lead) is False


def test_awaiting_endpoint_reports_a_refusal(cashier):
    lead = _order(awaiting=False)
    lead.billing_group = _group(lead)
    lead.save(update_fields=["billing_group", "updated_at"])
    resp = _post(cashier, lead, "1")
    assert resp.status_code == 400
    assert resp.json() == {"ok": False, "error": "This order is already billed to an account."}


def test_awaiting_endpoint_requires_payments_access(staff_client_no_payments):
    lead = _order(awaiting=False)
    assert _post(staff_client_no_payments, lead, "1").status_code == 403
    assert _flag(lead) is False


def test_awaiting_endpoint_is_post_only(cashier):
    lead = _order(awaiting=False)
    assert cashier.get(reverse("order_awaiting_account", args=[lead.pk])).status_code == 405


# --- the unpaid-deposit report -----------------------------------------------------------


def test_deposit_report_row_carries_awaiting_account():
    waiting = _order()
    plain = _order(awaiting=False, days_out=6)
    PaymentPlanFactory(lead=plain, deposit_status=PaymentPlan.DepositStatus.UNSENT)
    rows = {r["lead"].pk: r for r in reports.unpaid_deposit_rows(today=TODAY)}
    assert rows[waiting.pk]["awaiting_account"] is True
    assert rows[plain.pk]["awaiting_account"] is False


def test_deposit_report_email_says_waiting_on_billing_account(mailoutbox):
    MessageTemplate.objects.filter(key="deposit_report").update(staff_emails=["ops@example.com"])
    _order()
    assert send_unpaid_deposit_report(today=TODAY) == 1
    message = mailoutbox[0]
    assert "Waiting on billing account" in message.body
    html = message.alternatives[0][0]
    assert "Waiting on billing account" in html


def test_deposit_report_email_leaves_a_plain_order_alone(mailoutbox):
    MessageTemplate.objects.filter(key="deposit_report").update(staff_emails=["ops@example.com"])
    _order(awaiting=False)
    assert send_unpaid_deposit_report(today=TODAY) == 1
    assert "Waiting on billing account" not in mailoutbox[0].body
