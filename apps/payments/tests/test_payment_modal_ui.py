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
from apps.payments import reports
from apps.payments.factories import PaymentPlanFactory
from apps.payments.models import PaymentPlan, SavedCard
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


def _page(client, name, lead, **kw) -> str:
    resp = client.get(reverse(name, args=[lead.pk]), **kw)
    assert resp.status_code == 200
    return resp.content.decode()


def _block(html: str, marker: str) -> str:
    """The one element carrying `marker`, up to the next marker-free closing point: enough
    to check what it says without parsing the page."""
    assert html.count(marker) == 1, f"{marker} renders {html.count(marker)} times"
    return html[html.index(marker) :][:2500]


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


@pytest.mark.parametrize("page", ["lead_detail", "order_detail"])
def test_no_button_on_a_lost_order(staff_client, page):
    """The order page serves booked orders only and sends a lost one to the workspace."""
    lead = _order(status=Lead.Status.LOST)
    assert "data-payment-button" not in _page(staff_client, page, lead, follow=True)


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
    # The quote workspace's header carries the same send beside the Payment button.
    expected_sends = 2 if page == "lead_detail" else 1
    assert html.count(reverse("order_send_pay_link", args=[lead.pk])) == expected_sends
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


def test_an_expired_profile_card_is_not_offered():
    lead = _order()
    lead.contact.stripe_customer_id = "cus_contact"
    lead.contact.save(update_fields=["stripe_customer_id", "updated_at"])
    live = SavedCard.objects.create(
        contact=lead.contact,
        stripe_payment_method_id="pm_live",
        last4="5454",
        exp_month=8,
        exp_year=2099,
    )
    SavedCard.objects.create(
        contact=lead.contact,
        stripe_payment_method_id="pm_old",
        last4="0005",
        exp_month=1,
        exp_year=2020,
    )
    assert reports.profile_cards(lead) == [live]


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


@pytest.mark.parametrize("page", ["lead_detail", "order_detail"])
def test_modal_is_read_only_without_payments_access(staff_client_no_payments, page):
    lead = _order(status=Lead.Status.BOOKED)
    PaymentPlanFactory(lead=lead, card_brand="visa", card_last4="4242")
    _group(lead)
    html = _page(staff_client_no_payments, page, lead)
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
    body = resp.json()
    assert body.pop("link").endswith("/pay/")
    assert body == {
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


# --- without the modal (lost or no trips), the money card still says what is on file ------

# Where the modal is absent. The order page serves booked orders only, so a lost order is
# checked on the workspace and a trip-less booked one on the order page.
NO_MODAL = [
    ("lead_detail", Lead.Status.LOST, True),
    ("lead_detail", Lead.Status.NEW, False),
    ("order_detail", Lead.Status.BOOKED, False),
]


@pytest.mark.parametrize(("page", "status", "trip"), NO_MODAL)
def test_without_the_modal_the_money_card_shows_the_card_on_file(staff_client, page, status, trip):
    lead = _order(status=status, trip=trip)
    PaymentPlanFactory(lead=lead, card_brand="visa", card_last4="4242", quote_total=0)
    html = _page(staff_client, page, lead)
    assert "data-payment-button" not in html
    assert "visa ···· 4242" in _block(html, "data-card-on-file")
    card = html[html.index("<!-- Payments & Ledger -->") :]
    assert "data-card-on-file" in card


@pytest.mark.parametrize(("page", "status", "trip"), NO_MODAL)
def test_without_the_modal_the_money_card_shows_the_account_billing(
    staff_client, page, status, trip
):
    lead = _order(status=Lead.Status.BOOKED, trip=trip)
    PaymentPlanFactory(lead=lead, quote_total=0)
    billing.bill_to_account(lead, _group(lead), po_number="4471", user=None)
    Lead.objects.filter(pk=lead.pk).update(status=status)
    resp = staff_client.get(reverse(page, args=[lead.pk]))
    html = resp.content.decode()
    assert "data-payment-button" not in html
    block = _block(html, "data-account-billing")
    for shown in ("ap@ridgeline.example", resp.context["billed_terms"], "4471"):
        assert shown in block, shown
    assert "orderPo(" not in html  # read-only: no edit control without the modal
    card = html[html.index("<!-- Payments & Ledger -->") :]
    assert "data-account-billing" in card


@pytest.mark.parametrize("page", ["lead_detail", "order_detail"])
def test_with_the_modal_the_card_and_account_show_once_inside_it(staff_client, page):
    card_order = _order(status=Lead.Status.BOOKED)
    PaymentPlanFactory(lead=card_order, card_brand="visa", card_last4="4242")
    html = _page(staff_client, page, card_order)
    setup = html[html.index("data-payment-setup") :]
    assert html.count("data-card-on-file") == 1 and "data-card-on-file" in setup

    account_order = _order(
        status=Lead.Status.BOOKED, phone="+15715551313", email="office@example.com"
    )
    PaymentPlanFactory(lead=account_order)
    billing.bill_to_account(account_order, _group(account_order), po_number="4471", user=None)
    html = _page(staff_client, page, account_order)
    setup = html[html.index("data-payment-setup") :]
    assert html.count("data-account-billing") == 1 and "data-account-billing" in setup


# --- browser-pass fixes ------------------------------------------------------------------


def _account_cells(html: str) -> str:
    """The account billing cells, from their marker to the last cell's text."""
    start = html.index("data-account-billing")
    return html[start : html.index("Not yet invoiced", start)]


@pytest.mark.parametrize(
    ("page", "status", "trip"),
    [("lead_detail", Lead.Status.BOOKED, True), *NO_MODAL],
)
def test_the_po_shows_once_in_the_account_cells(staff_client, page, status, trip):
    """The PO's value and a "PO 4471" chip said the same thing twice, in the modal and in
    the money card alike."""
    lead = _order(status=Lead.Status.BOOKED, trip=trip)
    PaymentPlanFactory(lead=lead, quote_total=0)
    billing.bill_to_account(lead, _group(lead), po_number="4471", user=None)
    Lead.objects.filter(pk=lead.pk).update(status=status)
    cells = _account_cells(_page(staff_client, page, lead))
    assert cells.count("4471") == 1
    assert "PO 4471" not in cells


def test_a_required_but_missing_po_still_warns(staff_client):
    lead = _order(status=Lead.Status.BOOKED)
    PaymentPlanFactory(lead=lead)
    group = _group(lead)
    group.po_required = True
    group.save(update_fields=["po_required"])
    billing.bill_to_account(lead, group, po_number="", user=None)
    assert "PO missing" in _account_cells(_page(staff_client, "lead_detail", lead))


def test_payment_modal_error_toasts_use_the_danger_type():
    """The toast component draws an icon for success/danger/info/gold only; "error" left the
    icon box empty."""
    from pathlib import Path

    source = (Path(__file__).resolve().parents[3] / "static" / "js" / "app.js").read_text()
    toasts = (
        Path(__file__).resolve().parents[3] / "templates" / "components" / "toasts.html"
    ).read_text()
    assert "t.type==='danger'" in toasts
    for name in ("function sendPayLink(", "function paymentModal("):
        start = source.index(name)
        body = source[start : source.index("\nwindow.", start)]
        assert 'type: "error"' not in body, name
        assert 'type: "danger"' in body, name


# --- a draft has no payment setup (final review M-2) -------------------------------------


def _draft():
    return _order(status=Lead.Status.DRAFT, trip=False)


def _refused(resp) -> None:
    assert resp.status_code == 400
    assert resp.json() == {"ok": False, "error": "Add a trip before setting up payment."}


def test_save_card_refuses_a_draft(staff_client):
    lead = _draft()
    with patch("apps.payments.services.save_payment_method") as save:
        resp = staff_client.post(
            reverse("order_save_card", args=[lead.pk]), {"payment_method_id": "pm_x"}
        )
    _refused(resp)
    save.assert_not_called()
    assert not PaymentPlan.objects.filter(lead=lead).exists()


def test_admin_intent_refuses_a_draft(staff_client):
    lead = _draft()
    with patch("apps.payments.services.create_admin_payment_intent") as create:
        resp = staff_client.post(reverse("order_admin_intent", args=[lead.pk]), {"amount": "50.00"})
    _refused(resp)
    create.assert_not_called()
    assert not PaymentPlan.objects.filter(lead=lead).exists()


def test_bill_to_account_refuses_a_draft(staff_client):
    lead = _draft()
    group = _group(lead)
    resp = staff_client.post(
        reverse("order_bill_to_account", args=[lead.pk]), {"group": group.pk, "po_number": ""}
    )
    _refused(resp)
    lead.refresh_from_db()
    assert lead.billing_group_id is None


def test_awaiting_account_refuses_a_draft(staff_client):
    lead = _draft()
    resp = staff_client.post(reverse("order_awaiting_account", args=[lead.pk]), {"on": "1"})
    _refused(resp)
    lead.refresh_from_db()
    assert lead.awaiting_billing_account is False


def test_send_pay_link_refuses_a_draft(staff_client, outbound_on, podium_stub):
    lead = _draft()
    resp = staff_client.post(reverse("order_send_pay_link", args=[lead.pk]))
    assert resp.status_code == 400
    assert resp.json()["ok"] is False
    podium_stub.assert_not_called()
    assert not PaymentPlan.objects.filter(lead=lead).exists()
