"""The seam between the Payment setup actions and Discard / Change customer (final review).

A staff-started New order is taken through each setup action in turn. After each one the
test reads what `can_discard` says and what `change_customer` leaves behind: either the
change is refused, or the order holds nothing of the old customer's payment setup (no plan
carrying their Stripe customer or card, no waiting-on-account flag)."""

from decimal import Decimal
from unittest.mock import MagicMock, patch

import pytest
from django.urls import reverse

from apps.accounts.factories import UserFactory
from apps.billing import services as billing
from apps.contacts.factories import ContactFactory
from apps.integrations.podium import PodiumAPIError
from apps.leads import services
from apps.leads.factories import LeadFactory
from apps.leads.models import Lead
from apps.payments import reports
from apps.payments import services as payments
from apps.payments.models import PaymentPlan
from apps.reservations.factories import TransferReservationFactory

pytestmark = pytest.mark.django_db

OLD_CUSTOMER = "cus_old"


@pytest.fixture(autouse=True)
def _quiet():
    with patch("apps.integrations.la_sync.push_lead_bookings"):
        yield


@pytest.fixture
def cashier(client):
    client.force_login(UserFactory(can_manage_payments=True))
    return client


@pytest.fixture
def outbound_on(settings):
    settings.OUTBOUND_ENABLED = True


def _order() -> Lead:
    contact = ContactFactory(
        phone="+15715551212", email="old@example.com", stripe_customer_id=OLD_CUSTOMER
    )
    lead = LeadFactory(status=Lead.Status.NEW, contact=contact, started_by=UserFactory())
    TransferReservationFactory(lead=lead, rate=Decimal("400.00"))
    return lead


def _fresh(lead) -> Lead:
    return Lead.objects.select_related("payment", "billing_group").get(pk=lead.pk)


def _assert_nothing_of_the_old_customer(lead) -> None:
    fresh = _fresh(lead)
    assert not PaymentPlan.objects.filter(lead=lead, stripe_customer_id=OLD_CUSTOMER).exists()
    assert not PaymentPlan.objects.filter(lead=lead).exclude(stripe_payment_method_id="").exists()
    assert fresh.awaiting_billing_account is False
    assert fresh.billing_group_id is None
    assert reports.payment_summary(fresh)["payment_state"] == "unset"


def _send_link(lead):
    return payments.send_pay_link(lead, base_url="https://x", sender_name="A")


def test_use_saved_card_then_change_customer_drops_the_card(cashier):
    lead = _order()
    card = MagicMock(brand="visa", last4="4242", exp_month=8, exp_year=2099)
    pm = MagicMock(id="pm_old", customer=OLD_CUSTOMER, card=card)
    with patch.object(payments.stripe.PaymentMethod, "retrieve", return_value=pm):
        resp = cashier.post(
            reverse("order_save_card", args=[lead.pk]), {"payment_method_id": "pm_old"}
        )
    assert resp.json()["ok"] is True
    assert PaymentPlan.objects.get(lead=lead).stripe_payment_method_id == "pm_old"
    assert services.can_discard(_fresh(lead))

    services.change_customer(_fresh(lead), ContactFactory())

    _assert_nothing_of_the_old_customer(lead)


def test_awaiting_account_then_change_customer_clears_the_flag():
    lead = _order()
    payments.set_awaiting_account(lead, True)
    assert services.can_discard(_fresh(lead))

    services.change_customer(_fresh(lead), ContactFactory())

    _assert_nothing_of_the_old_customer(lead)


def test_bill_to_account_refuses_the_change_until_back_on_card():
    lead = _order()
    group = billing.create_account(lead.contact, name="Acme", group_name="HQ").groups.get()
    billing.bill_to_account(lead, group, po_number="", user=None)
    assert not services.can_discard(_fresh(lead))
    with pytest.raises(services.LeadStateError):
        services.change_customer(_fresh(lead), ContactFactory())
    assert _fresh(lead).billing_group_id == group.pk

    billing.bill_to_card(_fresh(lead), user=None)
    assert services.can_discard(_fresh(lead))

    services.change_customer(_fresh(lead), ContactFactory())

    _assert_nothing_of_the_old_customer(lead)


def test_a_pay_link_that_reached_nobody_then_change_customer_drops_its_plan(outbound_on):
    lead = _order()
    contact = lead.contact
    contact.phone = contact.email = ""
    contact.save(update_fields=["phone", "email", "updated_at"])
    with pytest.raises(payments.PaymentError):
        _send_link(_fresh(lead))
    plan = PaymentPlan.objects.get(lead=lead)
    assert plan.pay_link_sent_at is None
    assert services.can_discard(_fresh(lead))

    services.change_customer(_fresh(lead), ContactFactory())

    assert not PaymentPlan.objects.filter(lead=lead).exists()
    _assert_nothing_of_the_old_customer(lead)


def test_a_pay_link_podium_refused_is_unclaimed_but_its_failed_send_refuses_the_change(
    outbound_on,
):
    """The stamp is put back, but the failed send's touch-point counts as touched."""
    lead = _order()
    lead.contact.email = ""
    lead.contact.save(update_fields=["email"])
    with (
        patch("apps.integrations.podium.send_message", side_effect=PodiumAPIError("boom")),
        pytest.raises(payments.PayLinkNotSent),
    ):
        _send_link(_fresh(lead))
    assert PaymentPlan.objects.get(lead=lead).pay_link_sent_at is None
    assert not services.can_discard(_fresh(lead))

    with pytest.raises(services.LeadStateError):
        services.change_customer(_fresh(lead), ContactFactory())

    assert _fresh(lead).contact.stripe_customer_id == OLD_CUSTOMER


def test_a_pay_link_that_went_out_refuses_the_change(outbound_on):
    lead = _order()
    old = lead.contact
    with patch("apps.integrations.podium.send_message", return_value={"uid": "m1"}):
        _send_link(_fresh(lead))
    assert not services.can_discard(_fresh(lead))

    with pytest.raises(services.LeadStateError):
        services.change_customer(_fresh(lead), ContactFactory())

    fresh = _fresh(lead)
    assert fresh.contact == old
    assert PaymentPlan.objects.get(lead=lead).pay_link_sent_at is not None
