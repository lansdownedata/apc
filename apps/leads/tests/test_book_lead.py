"""Manual Mark booked: status, plan, touch-points, LA push — no payment recorded."""

from decimal import Decimal
from unittest.mock import patch

import pytest
from django.urls import reverse
from django.utils import timezone

from apps.dispatch.factories import FarmInRequestFactory
from apps.dispatch.models import FarmInRequest
from apps.leads import services
from apps.leads.factories import LeadFactory
from apps.leads.models import Lead
from apps.messaging.models import TouchPoint
from apps.payments.models import PaymentPlan
from apps.reservations.factories import ReservationFactory, TransferReservationFactory

pytestmark = pytest.mark.django_db

JSON_HEADERS = {"HTTP_ACCEPT": "application/json"}


def _quoted_lead(**kwargs):
    kwargs.setdefault("status", Lead.Status.QUOTED)
    lead = LeadFactory(**kwargs)
    TransferReservationFactory(lead=lead, rate=Decimal("500.00"))
    return lead


def test_book_lead_sets_booked_and_creates_plan():
    lead = _quoted_lead()
    with patch("apps.integrations.la_sync.push_lead_bookings") as push:
        services.book_lead(lead)
    lead.refresh_from_db()
    assert lead.status == Lead.Status.BOOKED
    plan = PaymentPlan.objects.get(lead=lead)
    assert plan.quote_total == Decimal("500.00")
    push.assert_called_once()
    assert push.call_args.args[0].pk == lead.pk


def test_book_lead_is_idempotent_when_already_booked():
    lead = _quoted_lead(status=Lead.Status.BOOKED)
    with patch("apps.integrations.la_sync.push_lead_bookings"):
        services.book_lead(lead)
        services.book_lead(lead)
    assert PaymentPlan.objects.filter(lead=lead).count() == 1
    lead.refresh_from_db()
    assert lead.status == Lead.Status.BOOKED


def test_book_lead_refuses_lost():
    lead = LeadFactory(status=Lead.Status.LOST)
    with pytest.raises(services.BookLeadError):
        services.book_lead(lead)
    lead.refresh_from_db()
    assert lead.status == Lead.Status.LOST


def test_book_lead_cancels_pending_touchpoints():
    lead = _quoted_lead()
    TouchPoint.objects.create(
        lead=lead, kind=TouchPoint.Kind.TP3_QUOTE_SENT_SMS, status=TouchPoint.Status.SCHEDULED
    )
    with patch("apps.integrations.la_sync.push_lead_bookings"):
        services.book_lead(lead)
    assert not TouchPoint.objects.filter(lead=lead, status=TouchPoint.Status.SCHEDULED).exists()


def test_book_lead_la_failure_still_books():
    lead = _quoted_lead()
    with patch("apps.integrations.la_sync.push_lead_bookings", side_effect=RuntimeError("boom")):
        services.book_lead(lead)
    lead.refresh_from_db()
    assert lead.status == Lead.Status.BOOKED


def test_mark_booked_endpoint_books_quoted(logged_in_client):
    lead = _quoted_lead()
    with patch("apps.integrations.la_sync.push_lead_bookings"):
        resp = logged_in_client.post(reverse("lead_mark_booked", args=[lead.pk]), **JSON_HEADERS)
    assert resp.status_code == 200
    assert resp.json()["ok"] is True
    lead.refresh_from_db()
    assert lead.status == Lead.Status.BOOKED


def test_mark_booked_books_a_new_lead_with_trips(logged_in_client):
    """Phone bookings: no quote email, no payment — straight to Booked."""
    lead = _quoted_lead(status=Lead.Status.NEW)
    with patch("apps.integrations.la_sync.push_lead_bookings"):
        resp = logged_in_client.post(reverse("lead_mark_booked", args=[lead.pk]), **JSON_HEADERS)
    assert resp.status_code == 200
    lead.refresh_from_db()
    assert lead.status == Lead.Status.BOOKED


def test_mark_booked_refuses_a_new_lead_with_no_trips(logged_in_client):
    lead = LeadFactory(status=Lead.Status.NEW)
    resp = logged_in_client.post(reverse("lead_mark_booked", args=[lead.pk]), **JSON_HEADERS)
    assert resp.status_code == 400
    assert resp.json()["error"] == "Add at least one trip before booking."
    lead.refresh_from_db()
    assert lead.status == Lead.Status.NEW


def test_mark_booked_refuses_lost(logged_in_client):
    lead = LeadFactory(status=Lead.Status.LOST)
    resp = logged_in_client.post(reverse("lead_mark_booked", args=[lead.pk]), **JSON_HEADERS)
    assert resp.status_code == 400
    assert "new or quoted" in resp.json()["error"]


def test_mark_booked_refuses_a_lead_with_a_pending_gnet_request(logged_in_client):
    lead = LeadFactory(status=Lead.Status.NEW)
    FarmInRequestFactory(lead=lead, reservation=ReservationFactory(lead=lead))
    resp = logged_in_client.post(reverse("lead_mark_booked", args=[lead.pk]), **JSON_HEADERS)
    assert resp.status_code == 400
    assert resp.json()["error"] == "Use Accept on the GNet request"
    lead.refresh_from_db()
    assert lead.status == Lead.Status.NEW


def test_mark_booked_allows_a_lead_whose_gnet_request_is_decided(logged_in_client):
    lead = LeadFactory(status=Lead.Status.NEW)
    FarmInRequestFactory(
        lead=lead,
        reservation=ReservationFactory(lead=lead),
        status=FarmInRequest.Status.ACCEPTED,
    )
    with patch("apps.integrations.la_sync.push_lead_bookings"):
        resp = logged_in_client.post(reverse("lead_mark_booked", args=[lead.pk]), **JSON_HEADERS)
    assert resp.status_code == 200


def test_mark_booked_requires_login(client):
    lead = _quoted_lead()
    resp = client.post(reverse("lead_mark_booked", args=[lead.pk]))
    assert resp.status_code == 302
    assert "/login" in resp.url


def test_book_lead_from_new_creates_an_unsent_deposit_plan():
    lead = _quoted_lead(status=Lead.Status.NEW)
    with patch("apps.integrations.la_sync.push_lead_bookings"):
        services.book_lead(lead)
    plan = PaymentPlan.objects.get(lead=lead)
    assert plan.deposit_status == PaymentPlan.DepositStatus.UNSENT
    assert plan.quote_total == Decimal("500.00")


def _book_button(html: str) -> str:
    """The Book now button's tag + attributes. Found from its icon+label, not a regex over
    the tag: the @click attribute holds an arrow function, so `>` appears inside it."""
    end = html.find("</i> Book now")
    assert end != -1, "no Book now button"
    return html[html.rfind("<button", 0, end) : end]


def test_lead_detail_shows_book_now_for_new_and_quoted(logged_in_client):
    for status in (Lead.Status.NEW, Lead.Status.QUOTED):
        lead = _quoted_lead(status=status)
        body = logged_in_client.get(reverse("lead_detail", args=[lead.pk])).content.decode()
        assert "Mark booked" not in body
        assert reverse("lead_mark_booked", args=[lead.pk]) in body
        assert 'title="Add a trip first"' not in _book_button(body)


def test_lead_detail_disables_book_now_without_trips(logged_in_client):
    lead = LeadFactory(status=Lead.Status.NEW)
    body = logged_in_client.get(reverse("lead_detail", args=[lead.pk])).content.decode()
    assert 'disabled title="Add a trip first"' in _book_button(body)


def test_lead_detail_hides_book_now_once_booked(logged_in_client):
    lead = _quoted_lead(status=Lead.Status.BOOKED)
    body = logged_in_client.get(reverse("lead_detail", args=[lead.pk])).content.decode()
    assert "Book now" not in body


def test_send_link_label_follows_whether_the_link_was_sent(logged_in_client):
    lead = _quoted_lead(status=Lead.Status.BOOKED)
    PaymentPlan.objects.create(lead=lead, quote_total=Decimal("500.00"))
    body = logged_in_client.get(reverse("lead_detail", args=[lead.pk])).content.decode()
    assert "Send quote" in body and "Resend quote" not in body

    lead.quote_sent_at = timezone.now()
    lead.save(update_fields=["quote_sent_at"])
    body = logged_in_client.get(reverse("lead_detail", args=[lead.pk])).content.decode()
    assert "Resend quote" in body


def _send_quote_button(html: str) -> str:
    end = html.find("openSendQuoteModal()")
    assert end != -1, "no Send quote button"
    return html[html.rfind("<button", 0, end) : html.find("</button>", end)]


def test_a_booked_order_does_not_lead_with_the_quote(logged_in_client):
    """A booked order still unpaid may resend its quote (the customer pays the deposit
    from it), but that is no longer the order's main action, and the quote's expiry no
    longer matters: the order is booked."""
    lead = _quoted_lead(status=Lead.Status.BOOKED)
    lead.quote_sent_at = timezone.now()
    lead.quote_expires_at = timezone.now() + timezone.timedelta(days=40)
    lead.save(update_fields=["quote_sent_at", "quote_expires_at"])
    PaymentPlan.objects.create(lead=lead, quote_total=Decimal("500.00"))

    body = logged_in_client.get(reverse("lead_detail", args=[lead.pk])).content.decode()

    button = _send_quote_button(body)
    assert "Resend quote" in button
    assert "btn-gold" not in button
    assert "Quote expires" not in body


def test_a_quoted_order_still_leads_with_the_quote(logged_in_client):
    lead = _quoted_lead(status=Lead.Status.QUOTED)
    lead.quote_sent_at = timezone.now()
    lead.quote_expires_at = timezone.now() + timezone.timedelta(days=10)
    lead.save(update_fields=["quote_sent_at", "quote_expires_at"])

    body = logged_in_client.get(reverse("lead_detail", args=[lead.pk])).content.decode()

    assert "btn-gold" in _send_quote_button(body)
    assert "Quote expires" in body


def test_lead_detail_take_payment_replaces_offline_for_admins(client):
    from apps.accounts.factories import UserFactory
    from apps.accounts.models import User

    lead = _quoted_lead()
    client.force_login(UserFactory(role=User.Role.OWNER_ADMIN))
    body = client.get(reverse("lead_detail", args=[lead.pk])).content.decode()
    assert "Take payment" in body
    assert "Charge card" in body
    assert "Mark paid (offline)" not in body


def test_mark_booked_refuses_an_engaged_order(logged_in_client):
    """An Engaged order's deposit is only held: Book now would book it with nothing captured
    and the pay page would then ask for the deposit again (a second hold). Its one way to
    Booked is Confirm & capture, which needs payment access."""
    lead = _quoted_lead(status=Lead.Status.ENGAGED)
    with patch("apps.integrations.la_sync.push_lead_bookings") as push:
        resp = logged_in_client.post(reverse("lead_mark_booked", args=[lead.pk]), **JSON_HEADERS)
    assert resp.status_code == 400
    assert "Confirm" in resp.json()["error"]
    push.assert_not_called()
    lead.refresh_from_db()
    assert lead.status == Lead.Status.ENGAGED


def test_lead_detail_hides_book_now_on_an_engaged_order(logged_in_client):
    lead = _quoted_lead(status=Lead.Status.ENGAGED)
    body = logged_in_client.get(reverse("lead_detail", args=[lead.pk])).content.decode()
    assert reverse("lead_mark_booked", args=[lead.pk]) not in body
