"""A booked order asks for money with a payment link, not a quote.

Staff can book an order before any payment. Its workspace header then offers Send payment
link (never Send quote), `send_quote` refuses it, and the customer's page reads as a
booking with a Pay deposit / Pay balance button and no "valid until" line.
"""

from datetime import timedelta
from decimal import Decimal
from unittest.mock import patch

import pytest
from django.urls import reverse
from django.utils import timezone

from apps.accounts.factories import UserFactory
from apps.accounts.models import User
from apps.billing.factories import AccountGroupFactory
from apps.contacts.factories import ContactFactory
from apps.leads import services
from apps.leads.factories import LeadFactory
from apps.leads.models import Lead
from apps.payments import ledger
from apps.payments.factories import PaymentPlanFactory
from apps.payments.models import JournalEntry, PaymentPlan
from apps.reservations.factories import TransferReservationFactory

pytestmark = pytest.mark.django_db

BASE_URL = "https://portal.example.com"
BOOKED_REFUSAL = "This order is booked. Send the payment link instead."


@pytest.fixture(autouse=True)
def _stripe_customer():
    with patch("apps.payments.cards.contact_customer", return_value="cus_test"):
        yield


def _order(status=Lead.Status.BOOKED, **kwargs) -> Lead:
    lead = LeadFactory(
        status=status,
        contact=ContactFactory(email="rider@example.com", phone="+12025550101"),
        quote_sent_at=timezone.now() if status != Lead.Status.NEW else None,
        quote_expires_at=timezone.now() + timedelta(days=20),
        **kwargs,
    )
    TransferReservationFactory(
        lead=lead, rate=Decimal("1000.00"), pickup_date=timezone.now().date() + timedelta(days=20)
    )
    PaymentPlanFactory(lead=lead, quote_total=Decimal("1000.00"), deposit_pct=50)
    return lead


def _collect(lead: Lead, amount: str, *, paid_in_full: bool = False) -> None:
    ledger.post_capture(
        lead=lead,
        amount=Decimal(amount),
        kind=JournalEntry.Kind.DEPOSIT_CAPTURED,
        idempotency_key=f"seed-{lead.pk}",
    )
    plan = lead.payment
    plan.deposit_status = PaymentPlan.DepositStatus.PAID
    fields = ["deposit_status", "updated_at"]
    if paid_in_full:
        plan.balance_status = PaymentPlan.BalanceStatus.PAID
        fields.append("balance_status")
    plan.save(update_fields=fields)


def _admin(client):
    client.force_login(UserFactory(role=User.Role.OWNER_ADMIN))
    return client


def _workspace(client, lead: Lead) -> str:
    return client.get(reverse("lead_detail", args=[lead.pk])).content.decode()


def _header_button(html: str) -> str:
    """The header's send button: the one carrying `sendQuoteHeader` or `send()`."""
    start = html.index("data-order-actions")
    end = html.find("Book now", start)
    return html[start : end if end != -1 else start + 4000]


# --- the workspace header ----------------------------------------------------------------


def test_a_booked_unpaid_order_offers_send_payment_link_in_its_header(client):
    lead = _order()
    row = _header_button(_workspace(_admin(client), lead))
    assert "Send payment link" in row
    assert "sendPayLink('" + reverse("order_send_pay_link", args=[lead.pk]) + "')" in row
    assert "Send quote" not in row and "Resend quote" not in row
    assert "openSendQuoteModal()" not in row


def test_a_booked_order_with_the_deposit_paid_still_offers_the_payment_link(client):
    lead = _order()
    _collect(lead, "500.00")
    row = _header_button(_workspace(_admin(client), lead))
    assert "Send payment link" in row
    assert "Resend quote" not in row


def test_a_booked_order_paid_in_full_offers_no_send_in_its_header(client):
    lead = _order()
    _collect(lead, "1000.00", paid_in_full=True)
    row = _header_button(_workspace(_admin(client), lead))
    assert "Send payment link" not in row
    assert "Send quote" not in row and "Resend quote" not in row


def test_a_booked_order_on_account_offers_no_payment_link_in_its_header(client):
    lead = _order(billing_group=AccountGroupFactory())
    assert lead.on_account
    row = _header_button(_workspace(_admin(client), lead))
    assert "Send payment link" not in row
    assert "Send quote" not in row and "Resend quote" not in row


def test_a_booked_order_shows_no_send_to_staff_without_payments_access(client):
    lead = _order()
    client.force_login(UserFactory(role=User.Role.AGENT))
    row = _header_button(_workspace(client, lead))
    assert "Send payment link" not in row
    assert "Send quote" not in row and "Resend quote" not in row


@pytest.mark.parametrize("status", [Lead.Status.NEW, Lead.Status.QUOTED])
def test_a_new_or_quoted_order_still_sends_the_quote(client, status):
    lead = _order(status)
    row = _header_button(_workspace(_admin(client), lead))
    assert "openSendQuoteModal()" in row
    assert ("Resend quote" if lead.quote_sent_at else "Send quote") in row
    assert "sendPayLink(" not in row


# --- send_quote --------------------------------------------------------------------------


def test_send_quote_refuses_a_booked_unpaid_order():
    lead = _order()
    with patch("apps.integrations.podium.send_message") as send:
        result = services.send_quote(lead, base_url=BASE_URL)
    assert not result.ok and result.http_status == 400
    assert result.error == BOOKED_REFUSAL
    send.assert_not_called()


def test_send_quote_refuses_a_booked_order_paid_in_full():
    lead = _order()
    _collect(lead, "1000.00", paid_in_full=True)
    result = services.send_quote(lead, base_url=BASE_URL)
    assert not result.ok and result.error == BOOKED_REFUSAL


# --- the customer's page -----------------------------------------------------------------


def _public(client, lead: Lead) -> str:
    token = services.make_deposit_token(lead)
    return client.get(reverse("quote_page", args=[token])).content.decode()


def test_the_page_for_a_booked_unpaid_order_reads_as_a_booking_with_pay_deposit(client):
    lead = _order()
    html = _public(client, lead)
    assert f"<title>Booking {lead.quote_no}" in html
    assert f"<h1>Booking {lead.quote_no}</h1>" in html
    assert ">Pay deposit</a>" in html
    assert "Book Now" not in html
    assert "This quote is valid" not in html


def test_the_page_for_a_booked_order_with_a_balance_owing_offers_pay_balance(client):
    lead = _order()
    _collect(lead, "500.00")
    html = _public(client, lead)
    assert ">Pay balance</a>" in html
    assert "Pay deposit" not in html
    assert "This quote is valid" not in html


def test_the_page_for_a_booked_order_paid_in_full_keeps_the_already_booked_note(client):
    lead = _order()
    _collect(lead, "1000.00", paid_in_full=True)
    html = _public(client, lead)
    assert "already booked" in html
    assert "Pay deposit" not in html and "Pay balance" not in html
    assert f"<h1>Booking {lead.quote_no}</h1>" in html


def test_the_page_for_a_quoted_order_keeps_quote_wording(client):
    lead = _order(Lead.Status.QUOTED)
    html = _public(client, lead)
    assert f"<h1>Quote {lead.quote_no}</h1>" in html
    assert ">Book Now</a>" in html
    assert "This quote is valid until" in html
