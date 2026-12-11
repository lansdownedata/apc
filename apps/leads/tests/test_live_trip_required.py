"""Book now and Send quote need a trip that is still running, not just any trip.

Reopening a cancelled order (Lost -> New) leaves its trips cancelled. Booking it then made a
Booked order whose every trip is cancelled; sending it quoted trips that will never run.
"""

from decimal import Decimal
from unittest.mock import patch

import pytest
from django.urls import reverse

from apps.contacts.factories import ContactFactory
from apps.leads import services
from apps.leads.factories import LeadFactory
from apps.leads.models import Lead
from apps.reservations.factories import TransferReservationFactory
from apps.reservations.models import Reservation

pytestmark = pytest.mark.django_db

JSON_HEADERS = {"HTTP_ACCEPT": "application/json"}


def _reopened_cancelled_order(client) -> Lead:
    lead = LeadFactory(
        status=Lead.Status.LOST,
        contact=ContactFactory(email="rider@example.com", phone="(202) 555-0101"),
    )
    TransferReservationFactory(
        lead=lead, rate=Decimal("185.00"), trip_status=Reservation.TripStatus.CANCELLED
    )
    client.post(reverse("lead_reopen", args=[lead.pk]), **JSON_HEADERS)
    lead.refresh_from_db()
    assert lead.status == Lead.Status.NEW
    return lead


def test_book_now_refuses_an_order_whose_trips_are_all_cancelled(logged_in_client):
    lead = _reopened_cancelled_order(logged_in_client)
    with patch("apps.integrations.la_sync.push_lead_bookings"):
        resp = logged_in_client.post(reverse("lead_mark_booked", args=[lead.pk]), **JSON_HEADERS)
    assert resp.status_code == 400
    assert "cancelled" in resp.json()["error"]
    lead.refresh_from_db()
    assert lead.status == Lead.Status.NEW


def test_book_now_is_disabled_on_an_order_whose_trips_are_all_cancelled(logged_in_client):
    lead = _reopened_cancelled_order(logged_in_client)
    body = logged_in_client.get(reverse("lead_detail", args=[lead.pk])).content.decode()
    end = body.find("</i> Book now")
    button = body[body.rfind("<button", 0, end) : end]
    assert 'disabled title="Every trip is cancelled"' in button


def test_send_quote_refuses_an_order_whose_trips_are_all_cancelled(logged_in_client):
    lead = _reopened_cancelled_order(logged_in_client)
    with patch("apps.integrations.podium.send_message", return_value={}) as send:
        result = services.send_quote(lead, base_url="https://portal.example.com")
    assert not result.ok
    assert result.http_status == 400
    assert "cancelled" in result.error
    send.assert_not_called()
    lead.refresh_from_db()
    assert lead.status == Lead.Status.NEW
    assert lead.quote_sent_at is None


def test_one_live_trip_is_enough(logged_in_client):
    lead = _reopened_cancelled_order(logged_in_client)
    TransferReservationFactory(lead=lead, rate=Decimal("90.00"))
    with patch("apps.integrations.la_sync.push_lead_bookings"):
        resp = logged_in_client.post(reverse("lead_mark_booked", args=[lead.pk]), **JSON_HEADERS)
    assert resp.status_code == 200
    lead.refresh_from_db()
    assert lead.status == Lead.Status.BOOKED
