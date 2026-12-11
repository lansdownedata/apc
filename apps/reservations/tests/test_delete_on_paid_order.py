"""A trip on an order that has taken money can't be deleted: the deposit and balance are
order-level, so the trip's share of them would be stranded. Cancel trip refunds that share."""

import json
from decimal import Decimal

import pytest
from django.urls import reverse

from apps.accounts.factories import UserFactory
from apps.leads.factories import LeadFactory
from apps.leads.models import Lead
from apps.payments import ledger
from apps.payments.models import JournalEntry
from apps.reservations import groups
from apps.reservations.drafts import DraftError
from apps.reservations.factories import TransferReservationFactory
from apps.reservations.models import Reservation

pytestmark = pytest.mark.django_db


def _paid_order() -> Lead:
    lead = LeadFactory(status=Lead.Status.BOOKED)
    ledger.post_capture(
        lead=lead,
        amount=Decimal("185.00"),
        kind=JournalEntry.Kind.DEPOSIT_CAPTURED,
        idempotency_key=f"seed-{lead.pk}",
    )
    return lead


def test_delete_refuses_a_trip_on_an_order_that_took_money(client):
    lead = _paid_order()
    keep = TransferReservationFactory(lead=lead)
    trip = TransferReservationFactory(lead=lead)
    client.force_login(UserFactory())
    resp = client.post(reverse("reservation_delete", args=[trip.pk]), follow=True)
    assert Reservation.objects.filter(pk=trip.pk).exists()
    assert "Cancel" in resp.content.decode()
    assert Reservation.objects.filter(pk=keep.pk).exists()


def test_group_delete_refuses_on_an_order_that_took_money(client):
    lead = _paid_order()
    trip = TransferReservationFactory(lead=lead)
    groups.set_group_size(trip, 2)
    client.force_login(UserFactory())
    client.post(reverse("reservation_group_delete", args=[trip.pk]))
    assert lead.reservations.count() == 2


def test_shrinking_a_set_refuses_on_an_order_that_took_money():
    lead = _paid_order()
    trip = TransferReservationFactory(lead=lead)
    groups.set_group_size(trip, 3)
    with pytest.raises(DraftError):
        groups.set_group_size(trip, 1)
    assert lead.reservations.count() == 3


def test_the_editor_refuses_a_smaller_quantity_on_an_order_that_took_money(client):
    lead = _paid_order()
    trip = TransferReservationFactory(lead=lead, rate=Decimal("185.00"))
    groups.set_group_size(trip, 3)
    client.force_login(UserFactory())
    payload = {
        "lead_id": lead.pk,
        "id": trip.pk,
        "tripType": "transfer",
        "date": "2026-07-04",
        "time": "15:00",
        "vehicle": "",
        "pax": 2,
        "rate": 185,
        "hours": 1,
        "minHours": 0,
        "quantity": 1,
        "stops": [{"address": "A"}, {"address": "B"}],
    }
    resp = client.post(
        reverse("reservation_save"), data=json.dumps(payload), content_type="application/json"
    )
    assert resp.status_code == 400
    assert "Cancel" in resp.content.decode()
    assert lead.reservations.count() == 3


def test_delete_still_works_on_an_unpaid_booked_order(client):
    lead = LeadFactory(status=Lead.Status.BOOKED)
    trip = TransferReservationFactory(lead=lead)
    client.force_login(UserFactory())
    client.post(reverse("reservation_delete", args=[trip.pk]))
    assert not Reservation.objects.filter(pk=trip.pk).exists()


def test_delete_still_works_once_every_payment_was_refunded(client):
    lead = _paid_order()
    ledger.post_refund(lead=lead, amount=Decimal("185.00"), idempotency_key=f"r-{lead.pk}")
    trip = TransferReservationFactory(lead=lead)
    client.force_login(UserFactory())
    client.post(reverse("reservation_delete", args=[trip.pk]))
    assert not Reservation.objects.filter(pk=trip.pk).exists()
