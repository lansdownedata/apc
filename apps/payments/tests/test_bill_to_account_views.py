"""APC-105: choosing how an order is paid, from its money card (staff only, payments access)."""

from datetime import date
from decimal import Decimal
from unittest.mock import patch

import pytest
from django.urls import reverse

from apps.accounts.factories import UserFactory
from apps.billing import invoices
from apps.billing import services as billing
from apps.billing.tests._helpers import _processed_trip
from apps.leads.factories import LeadFactory
from apps.leads.models import Lead
from apps.payments.factories import PaymentPlanFactory
from apps.reservations.factories import TransferReservationFactory

pytestmark = pytest.mark.django_db


@pytest.fixture(autouse=True)
def _quiet():
    with (
        patch("apps.integrations.la_sync.push_lead_bookings"),
    ):
        yield


@pytest.fixture
def cashier(client):
    client.force_login(UserFactory(can_manage_payments=True))
    return client


@pytest.fixture
def accountant():
    return UserFactory(can_manage_payments=True)


@pytest.fixture
def staff(client):
    client.force_login(UserFactory())
    return client


def _order(*, account=True, po_required=False):
    lead = LeadFactory(status=Lead.Status.BOOKED)
    TransferReservationFactory(lead=lead)
    PaymentPlanFactory(lead=lead)
    group = None
    if account:
        group = billing.create_account(
            lead.contact,
            name="Ridgeline Partners",
            group_name="Accounts Payable",
            invoice_email="ap@ridgeline.example",
            po_required=po_required,
        ).groups.get()
    return lead, group


def _to_account(client, lead, group, po=""):
    return client.post(
        reverse("order_bill_to_account", args=[lead.pk]), {"group": group.pk, "po_number": po}
    )


def test_a_payments_user_bills_an_order_to_a_group(cashier):
    lead, group = _order()

    resp = _to_account(cashier, lead, group, po="4471")

    assert resp.json() == {
        "ok": True,
        "label": "On account · Ridgeline Partners — Accounts Payable",
        "state": "set",
    }
    lead.refresh_from_db()
    assert (lead.billing_group, lead.po_number) == (group, "4471")


def test_a_refusal_comes_back_as_an_error(cashier):
    lead, group = _order()
    other = billing.create_account(
        LeadFactory().contact,
        name="Elsewhere",
        group_name="AP",
        invoice_email="ap@elsewhere.example",
    ).groups.get()

    resp = _to_account(cashier, lead, other)

    assert resp.status_code == 400
    assert resp.json()["error"] == "AP isn't one of this customer's billing groups."


def test_an_unknown_group_is_an_error_not_a_500(cashier):
    lead, _ = _order()
    resp = cashier.post(reverse("order_bill_to_account", args=[lead.pk]), {"group": "x"})
    assert resp.status_code == 400


def test_back_to_card(cashier):
    lead, group = _order()
    _to_account(cashier, lead, group)

    resp = cashier.post(reverse("order_bill_to_card", args=[lead.pk]))

    assert resp.json() == {"ok": True, "label": "Payment not set", "state": "unset"}
    assert not Lead.objects.get(pk=lead.pk).on_account


@pytest.mark.parametrize("name", ["order_bill_to_account", "order_bill_to_card"])
def test_both_need_payments_access(staff, name):
    lead, group = _order()
    resp = staff.post(reverse(name, args=[lead.pk]), {"group": group.pk})
    assert resp.status_code == 403
    assert not Lead.objects.get(pk=lead.pk).on_account


@pytest.mark.parametrize("page", ["order_detail", "lead_detail"])
def test_a_card_order_offers_bill_to_account(cashier, page):
    lead, _ = _order()
    html = cashier.get(reverse(page, args=[lead.pk])).content.decode()

    assert "Paid by" in html
    assert "Bill to account instead" in html
    assert "Take payment" in html


@pytest.mark.parametrize("page", ["order_detail", "lead_detail"])
def test_an_account_order_shows_who_is_billed_and_no_card_actions(cashier, page):
    lead, group = _order()
    _to_account(cashier, lead, group, po="4471")

    html = cashier.get(reverse(page, args=[lead.pk])).content.decode()

    assert "Ridgeline Partners — Accounts Payable · PO 4471" in html
    assert "ap@ridgeline.example" in html
    assert "Not yet invoiced" in html
    for name in ("order_admin_intent", "order_send_pay_link", "order_retry_balance"):
        assert reverse(name, args=[lead.pk]) not in html


def test_no_account_points_to_the_profile(cashier):
    lead, _ = _order(account=False)
    html = cashier.get(reverse("order_detail", args=[lead.pk])).content.decode()

    assert "No billing account" in html
    assert reverse("contact_detail", args=[lead.contact.pk]) in html
    assert "Bill to account instead" not in html


def test_without_payments_access_the_choice_reads_but_cannot_change(staff):
    lead, group = _order()
    billing.bill_to_account(lead, group, po_number="", user=None)

    html = staff.get(reverse("order_detail", args=[lead.pk])).content.decode()

    assert "Ridgeline Partners — Accounts Payable" in html
    assert "billToAccount(" not in html


def test_refund_and_cancel_stay_on_an_account_order(cashier):
    lead, group = _order()
    billing.bill_to_account(lead, group, po_number="", user=None)

    html = cashier.get(reverse("order_detail", args=[lead.pk])).content.decode()

    assert reverse("order_refund", args=[lead.pk]) in html
    assert reverse("order_cancel_refund", args=[lead.pk]) in html


def test_the_staff_card_endpoints_refuse_an_account_order(cashier, settings):
    settings.OUTBOUND_ENABLED = True
    lead, group = _order()
    billing.bill_to_account(lead, group, po_number="", user=None)

    for name in ("order_admin_intent", "order_charge_saved", "order_send_pay_link"):
        resp = cashier.post(reverse(name, args=[lead.pk]), {"amount": "10.00"})
        assert resp.status_code == 400, name
        assert "billed to an account" in resp.json()["error"]


def test_the_order_page_query_count_does_not_grow_with_an_account(cashier):
    lead, group = _order()
    cashier.get(reverse("order_detail", args=[lead.pk]))  # warm caches (settings rows)
    from django.db import connection
    from django.test.utils import CaptureQueriesContext

    with CaptureQueriesContext(connection) as card:
        cashier.get(reverse("order_detail", args=[lead.pk]))
    billing.bill_to_account(lead, group, po_number="", user=None)
    with CaptureQueriesContext(connection) as account:
        cashier.get(reverse("order_detail", args=[lead.pk]))

    # an account order adds the money card's two invoice queries, and nothing per trip
    assert len(account) <= len(card) + 2


def test_the_orders_list_says_on_account(cashier):
    lead, group = _order()
    billing.bill_to_account(lead, group, po_number="", user=None)

    html = cashier.get(reverse("orders_list")).content.decode()

    assert "On account" in html


def test_an_account_order_keeps_its_change_button_when_its_group_is_no_longer_offered(cashier):
    from apps.contacts.factories import ContactFactory

    lead, group = _order()
    billing.bill_to_account(lead, group, po_number="", user=None)
    Lead.objects.filter(pk=lead.pk).update(contact=ContactFactory())

    html = cashier.get(reverse("order_detail", args=[lead.pk])).content.decode()

    assert "billToAccount(" in html


def test_the_workspace_query_count_does_not_grow_with_an_account(cashier):
    from django.db import connection
    from django.test.utils import CaptureQueriesContext

    lead, group = _order()
    Lead.objects.filter(pk=lead.pk).update(status=Lead.Status.QUOTED)
    cashier.get(reverse("lead_detail", args=[lead.pk]))
    with CaptureQueriesContext(connection) as card:
        cashier.get(reverse("lead_detail", args=[lead.pk]))
    billing.bill_to_account(lead, group, po_number="", user=None)
    with CaptureQueriesContext(connection) as account:
        cashier.get(reverse("lead_detail", args=[lead.pk]))

    # an account order adds the money card's two invoice queries, and nothing per trip
    assert len(account) <= len(card) + 2


@pytest.fixture
def _no_stripe(settings):
    settings.STRIPE_SECRET_KEY = ""


def test_money_card_lists_the_orders_invoices(cashier, accountant, _no_stripe):
    first = _processed_trip(accountant=accountant)
    lead = first.lead
    _processed_trip(accountant=accountant, lead=lead)
    invoice = invoices.create_invoice(
        lead.billing_group,
        [first.pk],
        invoice_date=date(2026, 11, 1),
        po_number="",
        memo="",
        user=accountant,
    )
    invoice.total = Decimal("1104.00")
    invoice.due_date = date(2026, 12, 1)
    invoice.save(update_fields=["total", "due_date"])
    response = cashier.get(reverse("lead_detail", args=[lead.pk]))
    html = response.content.decode()
    assert response.context["order_invoices"] == [invoice]
    assert response.context["uninvoiced_processed"] == 1
    assert f"{invoice.label}</a> &middot; $1,104.00 &middot; due Dec 1" in html
    assert f"{reverse('billing')}?group={lead.billing_group_id}&amp;invoice={invoice.pk}" in html
    assert "1 trip not yet invoiced" in html


def test_money_card_card_order_has_no_invoice_line(cashier):
    lead, _ = _order(account=False)
    response = cashier.get(reverse("lead_detail", args=[lead.pk]))
    assert response.context["order_invoices"] == []
    assert response.context["uninvoiced_processed"] == 0
    assert "not yet invoiced" not in response.content.decode()
