"""The order's Payment button and modal (spec 2026-12-04 §5.5).

The header button reads the order's payment choice at a glance; the modal behind it holds
the setup controls that used to sit in the money card (bill to account, invoice-goes-to,
PO, the card on this order, the pay link) plus the waiting-on-billing-account switch. The
same partials render on the quote workspace and on the order page, once each.
"""

import re
from decimal import Decimal
from unittest.mock import patch

import pytest
from django.urls import reverse

from apps.accounts.factories import UserFactory
from apps.accounts.models import User
from apps.billing import services as billing
from apps.contacts.factories import ContactFactory
from apps.leads.factories import LeadFactory
from apps.leads.models import Lead
from apps.payments.factories import PaymentPlanFactory
from apps.payments.models import SavedCard
from apps.reservations.factories import TransferReservationFactory

pytestmark = pytest.mark.django_db


@pytest.fixture(autouse=True)
def _quiet():
    with patch("apps.integrations.la_sync.push_lead_bookings"):
        yield


@pytest.fixture
def staff_client(client):
    client.force_login(UserFactory(can_manage_payments=True))
    return client


@pytest.fixture
def staff_client_no_payments(client):
    client.force_login(UserFactory(role=User.Role.AGENT, can_manage_payments=False))
    return client


@pytest.fixture
def outbound_on(settings):
    settings.OUTBOUND_ENABLED = True


@pytest.fixture
def podium_stub():
    with patch("apps.integrations.podium.send_message", return_value={"uid": "m1"}) as send:
        yield send


def _order(*, status=Lead.Status.NEW, trip=True, **contact_kw):
    contact_kw.setdefault("phone", "+15715551212")
    contact_kw.setdefault("email", "rider@example.com")
    lead = LeadFactory(status=status, contact=ContactFactory(**contact_kw))
    if trip:
        TransferReservationFactory(lead=lead, rate=Decimal("400.00"))
    return lead


def _group(lead):
    return billing.create_account(
        lead.contact,
        name="Ridgeline Partners",
        group_name="Accounts Payable",
        invoice_email="ap@ridgeline.example",
    ).groups.get()


def _page(client, name, lead) -> str:
    resp = client.get(reverse(name, args=[lead.pk]))
    assert resp.status_code == 200
    return resp.content.decode()


def _button(html: str) -> str:
    """The Payment button's own markup, from its marker to its closing tag."""
    match = re.search(r"<button[^>]*data-payment-button.*?</button>", html, re.S)
    assert match, "no Payment button on the page"
    return match.group(0)


# --- the button -------------------------------------------------------------------------


def test_button_shows_the_label_on_the_quote_workspace(staff_client):
    lead = _order()
    button = _button(_page(staff_client, "lead_detail", lead))
    assert "Payment not set" in button


def test_button_shows_on_account_label_on_the_order_page(staff_client):
    lead = _order(status=Lead.Status.BOOKED)
    PaymentPlanFactory(lead=lead)
    billing.bill_to_account(lead, _group(lead), po_number="", user=None)
    button = _button(_page(staff_client, "order_detail", lead))
    assert "On account · Ridgeline Partners — Accounts Payable" in button


def test_no_button_without_trips(staff_client):
    lead = _order(trip=False)
    assert "data-payment-button" not in _page(staff_client, "lead_detail", lead)


def test_no_button_on_a_lost_order(staff_client):
    lead = _order(status=Lead.Status.LOST)
    assert "data-payment-button" not in _page(staff_client, "lead_detail", lead)


# --- one copy of the setup controls ---------------------------------------------------


@pytest.mark.parametrize("page", ["lead_detail", "order_detail"])
def test_setup_controls_render_once_per_page(staff_client, page):
    lead = _order(status=Lead.Status.BOOKED)
    PaymentPlanFactory(lead=lead)
    _group(lead)
    html = _page(staff_client, page, lead)
    assert html.count("data-payment-setup") == 1
    assert html.count("billToAccount(") == 1
    assert html.count('id="billing-picker"') == 1
    assert html.count(reverse("order_send_pay_link", args=[lead.pk])) == 1
    assert html.count('id="payment-awaiting"') == 1


@pytest.mark.parametrize("page", ["lead_detail", "order_detail"])
def test_the_po_field_renders_once_on_an_account_order(staff_client, page):
    lead = _order(status=Lead.Status.BOOKED)
    PaymentPlanFactory(lead=lead)
    billing.bill_to_account(lead, _group(lead), po_number="4471", user=None)
    html = _page(staff_client, page, lead)
    assert html.count("orderPo(") == 1
    assert html.count("Invoice goes to") == 1
    # on account: no card to send a link for, and nothing to wait for
    assert reverse("order_send_pay_link", args=[lead.pk]) not in html
    assert 'id="payment-awaiting"' not in html


@pytest.mark.parametrize("page", ["lead_detail", "order_detail"])
def test_money_card_keeps_charges_and_journal(staff_client, settings, page):
    settings.STRIPE_PUBLISHABLE_KEY = "pk_test_123"
    lead = _order(status=Lead.Status.BOOKED)
    plan = PaymentPlanFactory(lead=lead, quote_total=Decimal("400.00"))
    plan.record_charge(kind="deposit", amount=Decimal("200.00"))
    _group(lead)  # so the bill-to switch has somewhere to render
    html = _page(staff_client, page, lead)
    for kept in ("Payments &amp; Ledger", "Journal entries", "Charges", "Take payment"):
        assert kept in html, kept
    assert reverse("order_refund", args=[lead.pk]) in html
    # The money card is the totals and the history; the setup lives in the modal only.
    card = html[html.index("<!-- Payments & Ledger -->") :]
    assert "data-payment-setup" not in card
    assert "billToAccount(" not in card


def test_card_on_this_order_shows_in_the_modal_once(staff_client):
    lead = _order(status=Lead.Status.BOOKED)
    PaymentPlanFactory(lead=lead, card_brand="visa", card_last4="4242")
    html = _page(staff_client, "order_detail", lead)
    setup = html[html.index("data-payment-setup") :]
    assert "4242" in setup[: setup.index("</section>")]
    assert _button(html).count("Card on file") == 1


def test_a_profile_card_is_offered_for_this_order(staff_client):
    lead = _order()
    lead.contact.stripe_customer_id = "cus_contact"
    lead.contact.save(update_fields=["stripe_customer_id", "updated_at"])
    SavedCard.objects.create(
        contact=lead.contact,
        stripe_payment_method_id="pm_vault",
        brand="mastercard",
        last4="5454",
        exp_month=8,
        exp_year=2099,
    )
    html = _page(staff_client, "lead_detail", lead)
    assert "useCard('pm_vault')" in html
    assert reverse("order_save_card", args=[lead.pk]) in html


def test_a_profile_card_is_not_offered_to_an_order_on_another_stripe_customer(staff_client):
    """An order paid before the vault has its own Stripe customer, and Stripe can't move a
    card between customers."""
    lead = _order()
    lead.contact.stripe_customer_id = "cus_contact"
    lead.contact.save(update_fields=["stripe_customer_id", "updated_at"])
    PaymentPlanFactory(lead=lead, stripe_customer_id="cus_legacy_order")
    SavedCard.objects.create(
        contact=lead.contact,
        stripe_payment_method_id="pm_vault",
        last4="5454",
        exp_month=8,
        exp_year=2099,
    )
    assert "useCard(" not in _page(staff_client, "lead_detail", lead)


def test_modal_is_read_only_without_payments_access(staff_client_no_payments):
    lead = _order(status=Lead.Status.BOOKED)
    PaymentPlanFactory(lead=lead, card_brand="visa", card_last4="4242")
    _group(lead)
    html = _page(staff_client_no_payments, "order_detail", lead)
    assert "data-payment-button" in html
    assert "data-payment-setup" in html
    for name in ("order_send_pay_link", "order_awaiting_account", "order_save_card"):
        assert reverse(name, args=[lead.pk]) not in html, name
    assert "billToAccount(" not in html


# --- the endpoints answer the button's new label ---------------------------------------


def test_send_pay_link_response_carries_label_and_state(staff_client, outbound_on, podium_stub):
    lead = _order()
    resp = staff_client.post(reverse("order_send_pay_link", args=[lead.pk]))
    assert resp.status_code == 200
    assert resp.json() == {
        "ok": True,
        "channel": "sms",
        "label": "Card · link sent",
        "state": "set",
    }


def test_bill_to_account_response_carries_label_and_state(staff_client):
    lead = _order(status=Lead.Status.BOOKED)
    PaymentPlanFactory(lead=lead)
    group = _group(lead)
    resp = staff_client.post(
        reverse("order_bill_to_account", args=[lead.pk]), {"group": group.pk, "po_number": ""}
    )
    assert resp.json() == {
        "ok": True,
        "label": "On account · Ridgeline Partners — Accounts Payable",
        "state": "set",
    }


def test_bill_to_card_response_carries_label_and_state(staff_client):
    lead = _order(status=Lead.Status.BOOKED)
    PaymentPlanFactory(lead=lead)
    billing.bill_to_account(lead, _group(lead), po_number="", user=None)
    resp = staff_client.post(reverse("order_bill_to_card", args=[lead.pk]))
    assert resp.json() == {"ok": True, "label": "Payment not set", "state": "unset"}
