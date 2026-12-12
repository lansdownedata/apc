"""Lifetime value with greeters (spec 2026-12-11, Other flows): an order-level greeter's
booked total counts once, a trip-level greeter only inside its trip, a refunded one not at
all, and the directory, the contact profile and the company profile agree."""

from datetime import date
from decimal import Decimal

import pytest
from django.urls import reverse

from apps.contacts.factories import CompanyFactory, ContactFactory
from apps.imports.factories import ImportRunFactory
from apps.leads.factories import LeadFactory
from apps.leads.models import Lead
from apps.payments.factories import PaymentPlanFactory
from apps.reservations.factories import GreeterFactory, ReservationFactory
from apps.reservations.models import Reservation

pytestmark = pytest.mark.django_db

REVERSED = Reservation.RevenueStatus.REVERSED


def _trip(lead, rate="300.00"):
    trip = ReservationFactory(lead=lead, rate=Decimal(rate), hours=1, min_hours=0)
    return trip


def _freeze(trip):
    trip.refresh_from_db()
    trip.booked_total = trip.line_total
    trip.save(update_fields=["booked_total"])


def _order_greeter(lead, amount, **kw):
    greeter = GreeterFactory(
        order_level=True, lead=lead, amount=amount, service_date=date(2026, 6, 1), **kw
    )
    greeter.booked_total = greeter.total
    greeter.save(update_fields=["booked_total"])
    return greeter


def _ltvs(client, contact) -> tuple[Decimal, Decimal, Decimal]:
    """(directory, contact profile, company profile)."""
    listing = client.get(reverse("contact_list") + "?scope=all").context["contacts"]
    row = next(c for c in listing if c.pk == contact.pk)
    profile = client.get(reverse("contact_detail", args=[contact.pk])).context["stats"]["ltv"]
    company = client.get(reverse("company_detail", args=[contact.company_id])).context["stats"]
    return row.lifetime_value, profile, company["ltv"]


def test_an_imported_order_adds_its_order_greeters_once(logged_in_client):
    contact = ContactFactory(company=CompanyFactory())
    lead = LeadFactory(contact=contact, status=Lead.Status.BOOKED, imported_run=ImportRunFactory())
    trip = _trip(lead)
    GreeterFactory(reservation=trip, amount=40)  # inside the trip's booked total
    _freeze(trip)
    _order_greeter(lead, 150)
    _order_greeter(lead, 99, revenue_status=REVERSED)
    assert _ltvs(logged_in_client, contact) == (Decimal("490.00"),) * 3


def test_a_plan_order_counts_its_greeter_once_through_the_plan(logged_in_client):
    """The plan's total is the order's at booking (`Lead.quote_total`), greeters in it."""
    contact = ContactFactory(company=CompanyFactory())
    lead = LeadFactory(contact=contact, status=Lead.Status.BOOKED)
    _freeze(_trip(lead))
    _order_greeter(lead, 150)
    PaymentPlanFactory(lead=lead, quote_total=Lead.objects.get(pk=lead.pk).quote_total)
    assert _ltvs(logged_in_client, contact) == (Decimal("450.00"),) * 3


def test_a_greeter_on_an_order_that_is_not_booked_counts_nothing(logged_in_client):
    contact = ContactFactory(company=CompanyFactory())
    lead = LeadFactory(contact=contact, status=Lead.Status.LOST, imported_run=ImportRunFactory())
    _freeze(_trip(lead))
    _order_greeter(lead, 150)
    assert _ltvs(logged_in_client, contact) == (Decimal("0.00"),) * 3
