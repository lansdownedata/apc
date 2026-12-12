"""Lifetime value adds up the trips' saved prices, the same on all three screens."""

from decimal import Decimal

import pytest
from django.urls import reverse

from apps.contacts.factories import CompanyFactory, ContactFactory
from apps.contacts.selectors import directory, lifetime_value_expr
from apps.leads.factories import LeadFactory
from apps.leads.models import Lead
from apps.payments.factories import PaymentPlanFactory
from apps.reservations.factories import ReservationFactory
from apps.reservations.models import Reservation

pytestmark = pytest.mark.django_db


def _order(contact, *prices, status=Lead.Status.BOOKED) -> Lead:
    lead = LeadFactory(contact=contact, status=status)
    for price in prices:
        ReservationFactory(lead=lead, rate=Decimal(price), hours=1)
    return lead


def three_screens(client, contact) -> tuple[Decimal, Decimal, Decimal]:
    listing = client.get(reverse("contact_list")).context["contacts"]
    profile = client.get(reverse("contact_detail", args=[contact.pk]))
    company = client.get(reverse("company_detail", args=[contact.company_id]))
    return (
        next(c for c in listing if c.pk == contact.pk).lifetime_value,
        profile.context["stats"]["ltv"],
        company.context["stats"]["ltv"],
    )


def test_a_trip_added_after_booking_counts_on_all_three_screens(logged_in_client):
    contact = ContactFactory(company=CompanyFactory())
    lead = _order(contact, "1000")
    plan = PaymentPlanFactory(lead=lead, quote_total=Decimal("1000.00"))
    ReservationFactory(lead=lead, rate=Decimal("357"), hours=1, booked_total=0)

    assert three_screens(logged_in_client, contact) == (Decimal("1357.00"),) * 3
    plan.refresh_from_db()
    assert plan.quote_total == Decimal("1000.00")  # what the deposit is worked out from


def test_each_live_trip_of_a_booked_order_counts_once(logged_in_client):
    contact = ContactFactory(company=CompanyFactory())
    first = _order(contact, "100", "100")
    _order(contact, "100", "100")
    ReservationFactory(
        lead=first,
        rate=Decimal("800"),
        hours=1,
        revenue_status=Reservation.RevenueStatus.REVERSED,
    )
    for status, price in (
        (Lead.Status.LOST, "9999"),
        (Lead.Status.DRAFT, "700"),
        (Lead.Status.QUOTED, "500"),
    ):
        _order(contact, price, status=status)

    assert three_screens(logged_in_client, contact) == (Decimal("400.00"),) * 3


def test_a_company_adds_up_its_contacts(logged_in_client):
    company = CompanyFactory()
    _order(ContactFactory(company=company), "100")
    _order(ContactFactory(company=company), "250")
    _order(ContactFactory(company=CompanyFactory()), "9000")
    page = logged_in_client.get(reverse("company_detail", args=[company.pk]))
    assert page.context["stats"]["ltv"] == Decimal("350.00")


def test_the_directory_stays_one_query(django_assert_num_queries):
    for price in ("100", "200", "300"):
        _order(ContactFactory(), price, price)
    with django_assert_num_queries(1):
        rows = list(directory("customers", "").annotate(lifetime_value=lifetime_value_expr()))
    assert sorted(c.lifetime_value for c in rows) == [200, 400, 600]
