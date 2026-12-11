"""A staff-started booking is a Draft until its first trip (or wedding details) is saved."""

import json
from unittest import mock

import pytest
from django.urls import reverse

from apps.accounts.factories import UserFactory
from apps.leads import services
from apps.leads.factories import LeadFactory
from apps.leads.models import ALLOWED_TRANSITIONS, Lead
from apps.public.tests.test_wedding_form import _post as wedding_post
from apps.reservations.factories import TransferReservationFactory

pytestmark = pytest.mark.django_db


@pytest.fixture
def staff_user():
    return UserFactory()


@pytest.fixture
def staff_client(client, staff_user):
    client.force_login(staff_user)
    return client


def _contact(**over):
    data = {"name": "Ann Lee", "phone": "+12025550100", "channel": "phone"}
    data.update(over)
    return data


def _trip_payload(lead):
    return {
        "lead_id": lead.pk,
        "tripType": "transfer",
        "date": "2026-07-04",
        "time": "15:00",
        "pax": 4,
        "rate": 200,
        "hours": 1,
        "minHours": 0,
        "stops": [{"address": "A"}, {"address": "B"}],
    }


def _wedding_data():
    data = wedding_post()
    for field in ("name", "email", "phone", "company"):
        data.pop(field, None)
    return data


def test_booking_intent_creates_a_draft_started_by_the_agent(staff_client, staff_user):
    staff_client.post(reverse("lead_create"), _contact(intent="booking"))
    lead = Lead.objects.get()
    assert lead.status == Lead.Status.DRAFT
    assert lead.started_by == staff_user


def test_wedding_intent_creates_a_draft(staff_client):
    staff_client.post(reverse("lead_create"), _contact(intent="wedding"))
    assert Lead.objects.get().status == Lead.Status.DRAFT


def test_lead_intent_still_creates_new_and_sets_started_by(staff_client, staff_user):
    staff_client.post(reverse("lead_create"), _contact())
    lead = Lead.objects.get()
    assert lead.status == Lead.Status.NEW
    assert lead.started_by == staff_user


def test_first_trip_save_leaves_draft_without_lead_created(staff_client):
    lead = LeadFactory(status=Lead.Status.DRAFT)
    with mock.patch("apps.messaging.events.emit") as emit:
        staff_client.post(
            reverse("reservation_save"),
            data=json.dumps(_trip_payload(lead)),
            content_type="application/json",
        )
    lead.refresh_from_db()
    assert lead.reservations.count() == 1
    assert lead.status == Lead.Status.NEW
    assert not any(c.args[0] == "lead_created" for c in emit.call_args_list)


def test_first_wedding_details_save_leaves_draft(staff_client):
    lead = LeadFactory(status=Lead.Status.DRAFT)
    staff_client.post(reverse("lead_wedding_save", args=[lead.pk]), _wedding_data())
    lead.refresh_from_db()
    assert lead.status == Lead.Status.NEW


def test_leave_draft_is_idempotent():
    lead = LeadFactory(status=Lead.Status.DRAFT)
    assert services.leave_draft(lead) is True
    assert services.leave_draft(lead) is False
    lead.refresh_from_db()
    assert lead.status == Lead.Status.NEW


def test_leave_draft_ignores_a_quoted_lead():
    lead = LeadFactory(status=Lead.Status.QUOTED)
    assert services.leave_draft(lead) is False
    lead.refresh_from_db()
    assert lead.status == Lead.Status.QUOTED


def test_real_excludes_drafts():
    LeadFactory(status=Lead.Status.DRAFT)
    kept = LeadFactory(status=Lead.Status.NEW)
    assert list(Lead.objects.real()) == [kept]


def test_transitions_for_draft_and_new():
    assert ALLOWED_TRANSITIONS[Lead.Status.DRAFT] == {Lead.Status.NEW}
    assert Lead.Status.ENGAGED in ALLOWED_TRANSITIONS[Lead.Status.NEW]


@pytest.mark.parametrize("url_name", ["lead_mark_booked", "lead_send_quote", "lead_mark_lost"])
def test_draft_refuses_sales_actions(staff_client, url_name):
    lead = LeadFactory(status=Lead.Status.DRAFT)
    TransferReservationFactory(lead=lead)
    resp = staff_client.post(reverse(url_name, args=[lead.pk]), HTTP_ACCEPT="application/json")
    assert resp.status_code == 400
    lead.refresh_from_db()
    assert lead.status == Lead.Status.DRAFT


def test_mark_lost_on_a_draft_says_to_discard(staff_client):
    lead = LeadFactory(status=Lead.Status.DRAFT)
    resp = staff_client.post(reverse("lead_mark_lost", args=[lead.pk]))
    assert "Discard a draft instead." in resp.content.decode()


@pytest.mark.parametrize("url_name", ["quote_page", "quote_pay"])
def test_public_quote_urls_404_for_a_draft(client, url_name):
    lead = LeadFactory(status=Lead.Status.DRAFT)
    token = services.make_deposit_token(lead)
    assert client.get(reverse(url_name, args=[token])).status_code == 404
