"""Changing the customer on an untouched, staff-started order."""

from unittest import mock

import pytest
from django.urls import reverse

from apps.accounts.factories import UserFactory
from apps.contacts.factories import ContactFactory
from apps.leads import services
from apps.leads.factories import LeadFactory
from apps.leads.models import LeadContact
from apps.messaging import events
from apps.messaging.models import TouchPoint
from apps.reservations.factories import TransferReservationFactory

pytestmark = pytest.mark.django_db


@pytest.fixture
def staff_client(client):
    client.force_login(UserFactory())
    return client


def _order(**over):
    return LeadFactory(status="new", started_by=UserFactory(), **over)


def _url(lead) -> str:
    return reverse("lead_change_customer", args=[lead.pk])


def _queued_welcome(lead) -> int:
    return TouchPoint.objects.filter(
        lead=lead, status=TouchPoint.Status.SCHEDULED, kind=TouchPoint.Kind.TP1_WELCOME
    ).count()


def test_change_customer_moves_the_order_and_keeps_trips():
    lead = _order()
    reservation = TransferReservationFactory(lead=lead)
    total = reservation.line_total
    new = ContactFactory()

    services.change_customer(lead, new)

    lead.refresh_from_db()
    assert lead.contact == new
    assert lead.reservations.count() == 1
    assert lead.reservations.get().line_total == total


def test_change_customer_same_contact_is_a_noop():
    lead = _order()
    with mock.patch.object(events, "cancel") as cancel:
        services.change_customer(lead, lead.contact)
    cancel.assert_not_called()


def test_change_customer_refused_when_not_discardable():
    lead = LeadFactory(status="quoted", started_by=UserFactory())
    with pytest.raises(services.LeadStateError, match="can no longer be changed"):
        services.change_customer(lead, ContactFactory())


def test_queued_welcome_goes_to_the_new_customer_not_the_old():
    lead = _order()
    events.emit("lead_created", lead)
    assert _queued_welcome(lead) == 1
    old_rows = set(TouchPoint.objects.filter(lead=lead).values_list("pk", flat=True))

    services.change_customer(lead, ContactFactory())

    old = TouchPoint.objects.filter(pk__in=old_rows)
    assert not old.filter(status=TouchPoint.Status.SCHEDULED).exists()
    assert _queued_welcome(lead) == 1
    assert (
        TouchPoint.objects.filter(
            lead=lead, status=TouchPoint.Status.SCHEDULED, kind=TouchPoint.Kind.TP1_WELCOME
        )
        .exclude(pk__in=old_rows)
        .exists()
    )


def test_booking_intent_order_gets_no_welcome_after_change():
    lead = _order()
    services.change_customer(lead, ContactFactory())
    assert not TouchPoint.objects.filter(lead=lead).exists()


def test_booking_contact_follows_to_the_new_customer():
    lead = _order()
    old = lead.contact
    row = LeadContact.objects.create(lead=lead, contact=old, role=LeadContact.Role.COUPLE)
    other = LeadContact.objects.create(
        lead=lead, contact=ContactFactory(), role=LeadContact.Role.EMERGENCY
    )
    new = ContactFactory()

    services.change_customer(lead, new)

    row.refresh_from_db()
    other.refresh_from_db()
    assert row.contact == new
    assert other.contact != new


def test_view_does_not_edit_the_picked_customers_profile(staff_client):
    lead = _order()
    target = ContactFactory(name="Right Person", email="right@example.com")

    response = staff_client.post(
        _url(lead),
        {"contact_id": target.pk, "name": "Typo Name", "email": "other@example.com"},
    )

    assert response.status_code == 302
    target.refresh_from_db()
    lead.refresh_from_db()
    assert target.name == "Right Person" and target.email == "right@example.com"
    assert lead.contact == target


def test_view_creates_a_new_customer_when_none_picked(staff_client):
    lead = _order()
    staff_client.post(_url(lead), {"name": "Brand New", "email": "brand@example.com", "phone": ""})
    lead.refresh_from_db()
    assert lead.contact.name == "Brand New"
    assert lead.contact.email == "brand@example.com"


def test_view_bad_phone_shows_the_fields_label_in_the_error(staff_client):
    lead = _order()
    old = lead.contact
    response = staff_client.post(_url(lead), {"name": "X", "phone": "abc"}, follow=True)
    lead.refresh_from_db()
    assert lead.contact == old
    assert "Phone: Enter a valid phone number." in response.content.decode()


def test_view_refuses_an_order_that_cannot_be_changed(staff_client):
    lead = LeadFactory(status="quoted", started_by=UserFactory())
    old = lead.contact
    response = staff_client.post(_url(lead), {"name": "X"}, follow=True)
    lead.refresh_from_db()
    assert lead.contact == old
    assert "can no longer be changed" in response.content.decode()


def test_change_link_renders_only_when_discardable(staff_client):
    ok = _order()
    sent = LeadFactory(status="quoted", started_by=UserFactory())
    assert (
        "data-change-customer"
        in staff_client.get(reverse("lead_detail", args=[ok.pk])).content.decode()
    )
    assert (
        "data-change-customer"
        not in staff_client.get(reverse("lead_detail", args=[sent.pk])).content.decode()
    )


def test_new_lead_modal_still_renders_its_fields(staff_client):
    html = staff_client.get(reverse("lead_list")).content.decode()
    for ident in ("nl-search", "nl-name", "nl-email"):
        assert f'id="{ident}"' in html
