"""Discarding an untouched order, and the daily sweep of stale empty drafts."""

from datetime import timedelta
from unittest import mock

import pytest
from django.contrib.contenttypes.models import ContentType
from django.test import Client
from django.urls import reverse
from django.utils import timezone

from apps.accounts.factories import UserFactory
from apps.audit.models import AuditEntry
from apps.billing.factories import AccountGroupFactory
from apps.contacts.models import Contact
from apps.customers.factories import CustomerAccountFactory
from apps.customers.models import CustomerRequest
from apps.dispatch.factories import FarmInRequestFactory
from apps.leads import services
from apps.leads.factories import LeadFactory
from apps.leads.models import Lead
from apps.messaging.factories import TouchPointFactory
from apps.messaging.models import TouchPoint
from apps.payments.factories import ChargeFactory, PaymentPlanFactory
from apps.payments.models import JournalEntry
from apps.planners.models import PlannerAccount, PlannerRequest
from apps.reservations.factories import TransferReservationFactory
from apps.reservations.models import Reservation

pytestmark = pytest.mark.django_db


@pytest.fixture
def staff_client(client):
    client.force_login(UserFactory())
    return client


def _staff_order(**over) -> Lead:
    return LeadFactory(status="new", started_by=UserFactory(), **over)


def _draft(updated: timezone.datetime | None = None) -> Lead:
    lead = LeadFactory(status="draft", started_by=UserFactory())
    if updated is not None:
        # Test setup only: backdate the auto_now column on this one row.
        Lead.objects.filter(pk=lead.pk).update(updated_at=updated)
    return lead


def test_can_discard_a_draft():
    assert services.can_discard(LeadFactory(status="draft", started_by=None))


def test_can_discard_a_staff_started_new_order_with_trips():
    lead = _staff_order()
    TransferReservationFactory(lead=lead)
    assert services.can_discard(lead)


def test_cannot_discard_a_customer_started_order():
    assert not services.can_discard(LeadFactory(status="new", started_by=None))


@pytest.mark.parametrize("status", ["quoted", "engaged", "booked", "lost"])
def test_cannot_discard_other_statuses(status):
    assert not services.can_discard(LeadFactory(status=status, started_by=UserFactory()))


def test_cannot_discard_after_quote_sent():
    lead = _staff_order(quote_sent_at=timezone.now())
    assert not services.can_discard(lead)


def test_can_discard_with_an_unsent_plan():
    lead = _staff_order()
    PaymentPlanFactory(lead=lead)
    assert services.can_discard(lead)


def test_cannot_discard_after_pay_link_sent():
    lead = _staff_order()
    PaymentPlanFactory(lead=lead, pay_link_sent_at=timezone.now())
    assert not services.can_discard(lead)


def test_cannot_discard_with_a_charge():
    lead = _staff_order()
    ChargeFactory(plan=PaymentPlanFactory(lead=lead))
    assert not services.can_discard(lead)


def test_cannot_discard_with_a_journal_entry():
    lead = _staff_order()
    JournalEntry.objects.create(
        lead=lead, kind=JournalEntry.Kind.ADJUSTMENT, idempotency_key="je-1"
    )
    assert not services.can_discard(lead)


def test_cannot_discard_on_account():
    lead = _staff_order()
    lead.billing_group = AccountGroupFactory(account__contact=lead.contact)
    lead.save(update_fields=["billing_group"])
    assert not services.can_discard(lead)


def test_cannot_discard_a_farm_in():
    assert not services.can_discard(FarmInRequestFactory().lead)


@pytest.mark.parametrize("status", ["sent", "failed"])
def test_cannot_discard_after_a_touchpoint_was_sent(status):
    lead = _staff_order()
    TouchPointFactory(lead=lead, status=status)
    assert not services.can_discard(lead)


def test_can_discard_with_only_queued_or_cancelled_touchpoints():
    lead = _staff_order()
    TouchPointFactory(lead=lead, status=TouchPoint.Status.SCHEDULED)
    TouchPointFactory(lead=lead, status=TouchPoint.Status.CANCELLED)
    assert services.can_discard(lead)


def test_discard_deletes_lead_trips_and_withdraws_queued_sends():
    lead = _staff_order()
    res = TransferReservationFactory(lead=lead)
    contact_pk = lead.contact_id
    with mock.patch("apps.messaging.events.cancel") as cancel:
        services.discard(lead)
    assert not Lead.objects.filter(pk=lead.pk).exists()
    assert not Reservation.objects.filter(pk=res.pk).exists()
    assert Contact.objects.filter(pk=contact_pk).exists()
    cancel.assert_called_once()


def test_discard_rechecks_under_lock():
    lead = _staff_order()
    stale = Lead.objects.get(pk=lead.pk)  # a second copy, read before the send
    lead.quote_sent_at = timezone.now()
    lead.save(update_fields=["quote_sent_at", "updated_at"])
    with pytest.raises(services.LeadStateError, match="can no longer be discarded"):
        services.discard(stale)  # the stale copy still looks discardable
    assert Lead.objects.filter(pk=lead.pk).exists()


def test_discard_view_deletes_and_redirects(staff_client):
    lead = LeadFactory(status="draft", started_by=UserFactory())
    resp = staff_client.post(reverse("lead_discard", args=[lead.pk]))
    assert resp.status_code == 302
    assert resp["Location"] == reverse("lead_list")
    assert not Lead.objects.filter(pk=lead.pk).exists()


def test_discard_view_json(staff_client):
    lead = _staff_order()
    resp = staff_client.post(
        reverse("lead_discard", args=[lead.pk]), HTTP_ACCEPT="application/json"
    )
    assert resp.json() == {"ok": True, "redirect": reverse("lead_list")}


def test_discard_view_refuses_and_keeps_the_order(staff_client):
    lead = LeadFactory(status="quoted", started_by=UserFactory())
    resp = staff_client.post(reverse("lead_discard", args=[lead.pk]))
    assert resp.status_code == 400
    assert Lead.objects.filter(pk=lead.pk).exists()


def test_discard_view_requires_login_and_post(staff_client):
    lead = _staff_order()
    url = reverse("lead_discard", args=[lead.pk])
    assert staff_client.get(url).status_code == 405
    assert Client().post(url).status_code == 302
    assert Lead.objects.filter(pk=lead.pk).exists()


def test_discard_is_recorded_in_the_audit_log():
    lead = _staff_order()
    pk = lead.pk
    services.discard(lead)
    entries = AuditEntry.objects.filter(
        content_type=ContentType.objects.get_for_model(Lead), object_id=pk
    )
    assert entries.filter(action=AuditEntry.Action.DELETE).exists()


def test_sweep_deletes_only_stale_empty_drafts():
    now = timezone.now()
    stale = _draft(now - timedelta(hours=25))
    fresh = _draft(now - timedelta(hours=23))
    with_trip = _draft(now - timedelta(hours=30))
    TransferReservationFactory(lead=with_trip)
    old_new = _staff_order()
    Lead.objects.filter(pk=old_new.pk).update(updated_at=now - timedelta(hours=30))
    assert services.discard_stale_drafts(now) == 1
    assert not Lead.objects.filter(pk=stale.pk).exists()
    assert set(Lead.objects.values_list("pk", flat=True)) == {fresh.pk, with_trip.pk, old_new.pk}


def test_sweep_job_is_registered():
    from apps.core import cron

    assert cron.JOBS["discard-stale-drafts"] is services.discard_stale_drafts


def test_cannot_discard_while_a_send_is_in_flight():
    lead = _staff_order()
    tp = TouchPointFactory(lead=lead, status=TouchPoint.Status.SCHEDULED)
    # Test setup: the sender's lease is `updated_at` moved ahead of now.
    TouchPoint.objects.filter(pk=tp.pk).update(updated_at=timezone.now() + timedelta(minutes=5))
    assert not services.can_discard(lead)


def test_can_discard_with_a_queued_unleased_touchpoint():
    lead = _staff_order()
    TouchPointFactory(
        lead=lead,
        status=TouchPoint.Status.SCHEDULED,
        scheduled_for=timezone.now() + timedelta(days=1),
    )
    assert services.can_discard(lead)


def test_can_discard_when_a_lease_has_expired():
    lead = _staff_order()
    tp = TouchPointFactory(lead=lead, status=TouchPoint.Status.SCHEDULED)
    TouchPoint.objects.filter(pk=tp.pk).update(updated_at=timezone.now() - timedelta(minutes=1))
    assert services.can_discard(lead)


def test_cannot_discard_after_a_planner_request():
    lead = _staff_order()
    account = PlannerAccount.objects.create(
        contact=lead.contact, email="planner@example.com", password="x"
    )
    PlannerRequest.objects.create(account=account, lead=lead)
    assert not services.can_discard(lead)


def test_cannot_discard_after_a_customer_request():
    lead = _staff_order()
    res = TransferReservationFactory(lead=lead)
    CustomerRequest.objects.create(
        account=CustomerAccountFactory(contact=lead.contact),
        reservation=res,
        kind=CustomerRequest.Kind.CHANGE,
    )
    assert not services.can_discard(lead)


def test_sweep_survives_a_failing_draft(caplog):
    now = timezone.now()
    bad = _draft(now - timedelta(hours=30))
    good = _draft(now - timedelta(hours=31))
    real = services.discard

    def flaky(lead):
        if lead.pk == bad.pk:
            raise RuntimeError("lock wait timeout")
        return real(lead)

    with mock.patch.object(services, "discard", side_effect=flaky):
        assert services.discard_stale_drafts(now) == 1
    assert Lead.objects.filter(pk=bad.pk).exists()
    assert not Lead.objects.filter(pk=good.pk).exists()
    assert "lock wait timeout" in caplog.text


def test_sweep_skips_a_draft_the_guard_refuses():
    now = timezone.now()
    held = _draft(now - timedelta(hours=30))
    PaymentPlanFactory(lead=held, pay_link_sent_at=now)
    assert services.discard_stale_drafts(now) == 0
    assert Lead.objects.filter(pk=held.pk).exists()
