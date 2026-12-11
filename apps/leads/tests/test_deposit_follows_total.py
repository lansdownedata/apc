"""The deposit is worked out from the plan's `quote_total` snapshot. Until money moves, that
snapshot must follow the order whenever its trips change: a trip edited, added or removed on
a Quoted order after Send quote otherwise leaves the deposit at 50% of the old total."""

import json
from decimal import Decimal
from unittest.mock import patch

import pytest
from django.urls import reverse

from apps.accounts.factories import UserFactory
from apps.contacts.factories import ContactFactory
from apps.leads import services
from apps.leads.factories import LeadFactory
from apps.leads.models import Lead
from apps.payments import services as payment_services
from apps.payments.factories import ChargeFactory
from apps.payments.models import Charge, PaymentPlan
from apps.reservations.factories import TransferReservationFactory

pytestmark = pytest.mark.django_db


def _sent_quote():
    lead = LeadFactory(
        status=Lead.Status.NEW,
        contact=ContactFactory(email="rider@example.com", phone="(202) 555-0101"),
    )
    trip = TransferReservationFactory(lead=lead, rate=Decimal("200.00"), hours=1, min_hours=0)
    with patch("apps.integrations.podium.send_message", return_value={}):
        assert services.send_quote(lead, base_url="https://portal.example.com").ok
    lead.refresh_from_db()
    assert lead.payment.quote_total == Decimal("200.00")
    return lead, trip


def _edit(client, lead, trip, rate):
    payload = {
        "lead_id": lead.pk,
        "id": trip.pk,
        "tripType": "transfer",
        "date": "2026-07-04",
        "time": "15:00",
        "vehicle": "",
        "pax": 2,
        "rate": rate,
        "hours": 1,
        "minHours": 0,
        "stops": [{"address": "A"}, {"address": "B"}],
    }
    return client.post(
        reverse("reservation_save"), data=json.dumps(payload), content_type="application/json"
    )


def _deposit(lead) -> tuple[str | None, Decimal]:
    return payment_services.pay_state(Lead.objects.get(pk=lead.pk))


def test_editing_a_trip_after_send_quote_moves_the_deposit(client):
    lead, trip = _sent_quote()
    client.force_login(UserFactory())
    assert _edit(client, lead, trip, 600).status_code == 302
    assert PaymentPlan.objects.get(lead=lead).quote_total == Decimal("600.00")
    assert _deposit(lead) == (Charge.Kind.DEPOSIT, Decimal("300.00"))


def test_adding_a_trip_after_send_quote_moves_the_deposit(client):
    lead, trip = _sent_quote()
    client.force_login(UserFactory())
    client.post(reverse("reservation_duplicate", args=[trip.pk]))
    assert PaymentPlan.objects.get(lead=lead).quote_total == Decimal("400.00")
    assert _deposit(lead) == (Charge.Kind.DEPOSIT, Decimal("200.00"))


def test_removing_a_trip_after_send_quote_moves_the_deposit(client):
    lead, trip = _sent_quote()
    other = TransferReservationFactory(lead=lead, rate=Decimal("100.00"), hours=1, min_hours=0)
    assert PaymentPlan.objects.get(lead=lead).quote_total == Decimal("300.00")
    client.force_login(UserFactory())
    client.post(reverse("reservation_delete", args=[other.pk]))
    assert PaymentPlan.objects.get(lead=lead).quote_total == Decimal("200.00")
    assert _deposit(lead) == (Charge.Kind.DEPOSIT, Decimal("100.00"))


def test_a_held_deposit_keeps_its_basis(client):
    """Once the customer has authorized the deposit, the amount they agreed to is fixed."""
    lead, trip = _sent_quote()
    plan = lead.payment
    ChargeFactory(plan=plan, amount=Decimal("100.00"), status=Charge.Status.AUTHORIZED)
    client.force_login(UserFactory())
    _edit(client, lead, trip, 600)
    assert PaymentPlan.objects.get(lead=lead).quote_total == Decimal("200.00")


def test_a_trip_edit_on_an_order_without_a_plan_makes_none(client):
    lead = LeadFactory(status=Lead.Status.NEW)
    trip = TransferReservationFactory(lead=lead, rate=Decimal("200.00"), hours=1, min_hours=0)
    client.force_login(UserFactory())
    _edit(client, lead, trip, 600)
    assert not PaymentPlan.objects.filter(lead=lead).exists()
