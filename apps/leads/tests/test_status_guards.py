"""Lead status state machine: the rule table + view guards."""

import pytest
from django.urls import reverse

from apps.leads.factories import LeadFactory
from apps.leads.models import ALLOWED_TRANSITIONS, Lead

pytestmark = pytest.mark.django_db

JSON_HEADERS = {"HTTP_ACCEPT": "application/json"}


def test_transition_table_is_exactly_the_spec():
    S = Lead.Status
    assert ALLOWED_TRANSITIONS == {
        S.DRAFT: {S.NEW},
        S.NEW: {S.QUOTED, S.LOST, S.BOOKED, S.ENGAGED, S.DUPLICATE, S.EXPIRED},
        # QUOTED -> BOOKED stays legal alongside ENGAGED: staff "Book now" (direct
        # bookings) never involves a customer authorization (APC-26).
        S.QUOTED: {S.ENGAGED, S.LOST, S.BOOKED, S.DUPLICATE, S.EXPIRED},
        S.ENGAGED: {S.BOOKED, S.LOST},
        S.LOST: {S.NEW},
        S.DUPLICATE: {S.NEW},
        S.EXPIRED: {S.NEW},
        S.BOOKED: set(),
    }


def test_can_transition():
    lead = LeadFactory(status=Lead.Status.BOOKED)
    assert not lead.can_transition(Lead.Status.LOST)
    assert LeadFactory(status=Lead.Status.NEW).can_transition(Lead.Status.LOST)


def test_mark_lost_refuses_booked(logged_in_client):
    lead = LeadFactory(status=Lead.Status.BOOKED)
    resp = logged_in_client.post(
        reverse("lead_mark_lost", args=[lead.pk]), {"reason": "x"}, **JSON_HEADERS
    )
    assert resp.status_code == 400
    assert "Orders console" in resp.json()["error"]
    lead.refresh_from_db()
    assert lead.status == Lead.Status.BOOKED


def test_mark_lost_refuses_already_lost(logged_in_client):
    lead = LeadFactory(status=Lead.Status.LOST)
    resp = logged_in_client.post(
        reverse("lead_mark_lost", args=[lead.pk]), {"reason": "x"}, **JSON_HEADERS
    )
    assert resp.status_code == 400


def test_mark_lost_still_works_for_new_and_quoted(logged_in_client):
    for status in (Lead.Status.NEW, Lead.Status.QUOTED):
        lead = LeadFactory(status=status)
        resp = logged_in_client.post(
            reverse("lead_mark_lost", args=[lead.pk]), {"reason": "gone"}, **JSON_HEADERS
        )
        assert resp.json()["ok"] is True
        lead.refresh_from_db()
        assert lead.status == Lead.Status.LOST


def test_reopen_refuses_non_lost(logged_in_client):
    lead = LeadFactory(status=Lead.Status.BOOKED)
    resp = logged_in_client.post(reverse("lead_reopen", args=[lead.pk]), **JSON_HEADERS)
    assert resp.status_code == 400
    lead.refresh_from_db()
    assert lead.status == Lead.Status.BOOKED


def test_non_json_mark_lost_on_booked_redirects_without_change(logged_in_client):
    lead = LeadFactory(status=Lead.Status.BOOKED)
    resp = logged_in_client.post(reverse("lead_mark_lost", args=[lead.pk]), {"reason": "x"})
    assert resp.status_code in (302, 400)
    lead.refresh_from_db()
    assert lead.status == Lead.Status.BOOKED


def test_a_booked_order_does_not_offer_mark_lost(logged_in_client):
    """LEAD-12: Mark lost was offered on a Booked order, then refused on a bare 400 page.
    A booked order is cancelled from the Orders console."""
    booked = LeadFactory(status=Lead.Status.BOOKED)
    page = logged_in_client.get(reverse("lead_detail", args=[booked.pk])).content.decode()
    assert "form-mark-lost" not in page


@pytest.mark.parametrize("status", [Lead.Status.NEW, Lead.Status.QUOTED])
def test_open_leads_still_offer_mark_lost(logged_in_client, status):
    lead = LeadFactory(status=status)
    page = logged_in_client.get(reverse("lead_detail", args=[lead.pk])).content.decode()
    assert "form-mark-lost" in page


def test_reopen_refuses_a_draft(logged_in_client):
    """Final review M-1: a Draft may also move to New, but only by gaining a trip. Reopen is
    for a Lost order only."""
    lead = LeadFactory(status=Lead.Status.DRAFT)
    resp = logged_in_client.post(reverse("lead_reopen", args=[lead.pk]), **JSON_HEADERS)
    assert resp.status_code == 400
    lead.refresh_from_db()
    assert lead.status == Lead.Status.DRAFT


def test_reopen_still_reopens_a_lost_order(logged_in_client):
    lead = LeadFactory(status=Lead.Status.LOST, lost_reason="gone")
    resp = logged_in_client.post(reverse("lead_reopen", args=[lead.pk]), **JSON_HEADERS)
    assert resp.json()["ok"] is True
    lead.refresh_from_db()
    assert lead.status == Lead.Status.NEW


def test_mark_lost_refuses_an_engaged_order(logged_in_client):
    """An Engaged order holds the customer's deposit on their card. Lost would strand that
    hold: Confirm and Cancel both refuse a Lost order. Cancel order releases it."""
    lead = LeadFactory(status=Lead.Status.ENGAGED)
    resp = logged_in_client.post(
        reverse("lead_mark_lost", args=[lead.pk]), {"reason": "x"}, **JSON_HEADERS
    )
    assert resp.status_code == 400
    assert "Cancel order" in resp.json()["error"]
    lead.refresh_from_db()
    assert lead.status == Lead.Status.ENGAGED


def test_an_engaged_order_does_not_offer_mark_lost(logged_in_client):
    lead = LeadFactory(status=Lead.Status.ENGAGED)
    page = logged_in_client.get(reverse("lead_detail", args=[lead.pk])).content.decode()
    assert "form-mark-lost" not in page
