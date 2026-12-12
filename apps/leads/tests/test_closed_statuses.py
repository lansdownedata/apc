"""Duplicate and Expired: closed like Lost everywhere an order is paid, booked or messaged."""

from decimal import Decimal

import pytest
from django.urls import reverse
from django.utils import timezone

from apps.billing import services as billing
from apps.billing.services import BillingError
from apps.imports.trips import ORDER_CLOSED, order_closed
from apps.leads import services
from apps.leads.factories import LeadFactory
from apps.leads.models import Lead
from apps.messaging import events, rules
from apps.messaging.models import MessageTemplate, TouchPoint
from apps.payments import services as payments
from apps.payments.factories import PaymentPlanFactory
from apps.reservations.factories import ReservationFactory

pytestmark = pytest.mark.django_db

S = Lead.Status
JSON = {"HTTP_ACCEPT": "application/json"}
BOTH = pytest.mark.parametrize("status", [S.DUPLICATE, S.EXPIRED])


def _priced(status) -> Lead:
    lead = LeadFactory(status=status, quote_sent_at=timezone.now())
    ReservationFactory(lead=lead, rate=Decimal("500"))
    return lead


def test_closed_is_lost_duplicate_and_expired():
    assert {s for s in S if Lead(status=s).is_closed} == {S.LOST, S.DUPLICATE, S.EXPIRED}


@BOTH
def test_a_closed_order_asks_for_no_payment(status):
    lead = _priced(status)
    PaymentPlanFactory(lead=lead, quote_total=Decimal("500"))
    assert payments.pay_state(lead) == (None, Decimal("0.00"))


@BOTH
def test_a_closed_order_cannot_be_booked(status):
    with pytest.raises(services.BookLeadError):
        services.book_lead(_priced(status))


@BOTH
def test_a_closed_order_sends_no_quote(status, settings):
    settings.OUTBOUND_ENABLED = True
    result = services.send_quote(_priced(status), base_url="https://x.test")
    assert not result.ok
    assert result.http_status == 400


@BOTH
def test_a_closed_order_is_not_billed_to_an_account(status):
    from apps.billing.factories import AccountGroupFactory

    lead = _priced(status)
    group = AccountGroupFactory(account__contact=lead.contact)
    with pytest.raises(BillingError):
        billing.bill_to_account(lead, group, po_number="", user=None)


@BOTH
def test_trips_are_not_imported_into_a_closed_order(status):
    assert order_closed(_priced(status)) == ORDER_CLOSED


@BOTH
def test_a_queued_message_on_a_closed_order_is_skipped(status):
    lead = _priced(status)
    row = MessageTemplate.objects.get(key="tp6_quote_followup")
    tp = TouchPoint.objects.create(lead=lead, message=row, kind=row.key)
    assert rules.check(tp, row, master=True) == ("skip", f"lead {status.upper()}")


@BOTH
def test_staff_reopen_a_closed_order(logged_in_client, status):
    lead = _priced(status)
    resp = logged_in_client.post(reverse("lead_reopen", args=[lead.pk]), **JSON)
    assert resp.json()["ok"] is True
    lead.refresh_from_db()
    assert lead.status == S.NEW
    assert lead.reopened_at is not None


@BOTH
def test_the_workspace_offers_reopen_and_no_sales_actions(logged_in_client, status):
    lead = _priced(status)
    page = logged_in_client.get(reverse("lead_detail", args=[lead.pk])).content.decode()
    assert reverse("lead_reopen", args=[lead.pk]) in page
    assert "form-mark-lost" not in page
    assert "form-mark-duplicate" not in page
    assert "openSendQuoteModal()" not in page


# --- marking a duplicate ---


@pytest.mark.parametrize("status", [S.NEW, S.QUOTED])
def test_staff_mark_an_open_lead_duplicate(logged_in_client, status):
    lead = _priced(status)
    events.emit("quote_sent", lead)
    resp = logged_in_client.post(reverse("lead_mark_duplicate", args=[lead.pk]), **JSON)
    assert resp.json() == {"ok": True, "status": "duplicate"}
    lead.refresh_from_db()
    assert lead.status == S.DUPLICATE
    assert not lead.touchpoints.filter(status=TouchPoint.Status.SCHEDULED).exists()


@pytest.mark.parametrize("status", [S.DRAFT, S.ENGAGED, S.BOOKED, S.LOST, S.EXPIRED])
def test_only_a_new_or_quoted_lead_can_be_a_duplicate(logged_in_client, status):
    lead = LeadFactory(status=status)
    resp = logged_in_client.post(reverse("lead_mark_duplicate", args=[lead.pk]), **JSON)
    assert resp.status_code == 400
    lead.refresh_from_db()
    assert lead.status == status


def test_a_pending_gnet_request_is_declined_not_marked_duplicate(logged_in_client):
    from apps.dispatch.factories import FarmInRequestFactory

    req = FarmInRequestFactory()
    resp = logged_in_client.post(reverse("lead_mark_duplicate", args=[req.lead_id]), **JSON)
    assert resp.status_code == 400
    assert "Decline" in resp.json()["error"]


@pytest.mark.parametrize("status", [S.NEW, S.QUOTED])
def test_the_workspace_offers_mark_duplicate_on_an_open_lead(logged_in_client, status):
    lead = LeadFactory(status=status)
    page = logged_in_client.get(reverse("lead_detail", args=[lead.pk])).content.decode()
    assert "form-mark-duplicate" in page


# --- what the customer sees ---


def test_an_expired_quotes_page_says_it_expired(client):
    lead = _priced(S.EXPIRED)
    token = services.make_deposit_token(lead)
    resp = client.get(reverse("quote_page", args=[token]))
    assert resp.status_code == 200
    assert resp.context["is_expired"] is True
    assert resp.context["is_active"] is False


def test_an_expired_lead_never_quoted_has_no_quote_page(client):
    lead = LeadFactory(status=S.EXPIRED)
    ReservationFactory(lead=lead)
    resp = client.get(reverse("quote_page", args=[services.make_deposit_token(lead)]))
    assert resp.status_code == 404


def test_a_duplicates_quote_page_is_gone_and_its_pay_page_is_closed(client):
    token = services.make_deposit_token(_priced(S.DUPLICATE))
    assert client.get(reverse("quote_page", args=[token])).status_code == 404
    pay = client.get(reverse("quote_pay", args=[token]))
    assert pay.context["is_closed"] is True
    assert pay.context["pay_kind"] is None
