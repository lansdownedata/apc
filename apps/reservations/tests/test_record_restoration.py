"""Restore trip: a plainly cancelled trip comes back, saying who and when."""

from unittest.mock import patch

import pytest
from django.contrib.contenttypes.models import ContentType

from apps.audit.models import AuditEntry
from apps.leads.factories import LeadFactory
from apps.leads.models import Lead
from apps.messaging import events
from apps.reservations.factories import ReservationFactory
from apps.reservations.models import Reservation, TripStatusEvent
from apps.reservations.services import record_cancellation, record_restoration

pytestmark = pytest.mark.django_db

TS = Reservation.TripStatus


def _cancelled(lead_status=Lead.Status.BOOKED, user=None):
    trip = ReservationFactory(lead=LeadFactory(status=lead_status), trip_status=TS.DISPATCHED)
    record_cancellation(trip, TS.CANCELLED, reason="Event called off", covid=True, user=user)
    return trip


def test_it_clears_the_cancel_fields_and_stamps_who_and_when(admin_user):
    trip = _cancelled(user=admin_user)

    event = record_restoration(trip, user=admin_user)

    for row in (trip, Reservation.objects.get(pk=trip.pk)):
        # Unassigned, not Dispatched: the cancel let the trip's coverage go.
        assert row.trip_status == TS.UNASSIGNED
        assert (row.cancel_reason, row.cancel_covid) == ("", False)
        assert row.cancelled_at is None and row.cancelled_by_id is None
        assert row.restored_at is not None and row.restored_by_id == admin_user.pk
    assert isinstance(event, TripStatusEvent)
    assert (event.status, event.changed_by) == (TS.UNASSIGNED, admin_user)


def test_a_trip_on_an_unbooked_order_comes_back_pending():
    trip = _cancelled(Lead.Status.NEW)
    record_restoration(trip)
    trip.refresh_from_db()
    assert trip.trip_status == TS.PENDING


@pytest.mark.parametrize("status", [TS.UNASSIGNED, TS.DONE, TS.NO_SHOW, TS.LATE_CANCEL])
def test_only_a_plainly_cancelled_trip_is_restored(status):
    trip = ReservationFactory(trip_status=TS.DISPATCHED)
    if status in (TS.NO_SHOW, TS.LATE_CANCEL):
        record_cancellation(trip, status, reason="Never came down")
    else:
        Reservation.objects.filter(pk=trip.pk).update(trip_status=status)

    with pytest.raises(ValueError, match="not cancelled"):
        record_restoration(trip)

    trip.refresh_from_db()
    assert trip.trip_status == status and trip.restored_at is None


def test_a_second_restore_finds_the_trip_live_and_changes_nothing(admin_user):
    trip = _cancelled()
    record_restoration(trip, user=admin_user)
    first = Reservation.objects.get(pk=trip.pk).restored_at

    with pytest.raises(ValueError):
        record_restoration(trip)

    assert Reservation.objects.get(pk=trip.pk).restored_at == first
    assert TripStatusEvent.objects.filter(reservation=trip, status=TS.UNASSIGNED).count() == 1


def test_restoring_fires_no_message_event():
    trip = _cancelled()
    with patch.object(events, "emit") as emit:
        record_restoration(trip)
    emit.assert_not_called()


def test_the_history_gets_the_restore_and_the_cleared_reason(admin_user):
    trip = _cancelled(user=admin_user)
    ct = ContentType.objects.get_for_model(Reservation)
    before = set(AuditEntry.objects.filter(content_type=ct).values_list("pk", flat=True))

    record_restoration(trip, user=admin_user)

    stamp, status = (
        AuditEntry.objects.filter(content_type=ct, trip_id=trip.pk)
        .exclude(pk__in=before)
        .order_by("pk")
    )
    assert stamp.changes["cancel_reason"] == ["Event called off", ""]
    assert stamp.changes["restored_at"][0] == "None"
    assert "restored_by" not in stamp.changes
    assert status.changes["trip_status"] == [TS.CANCELLED, TS.UNASSIGNED]


def test_a_copy_of_a_cancelled_trip_carries_no_refund_to_charge_back(admin_user):
    from decimal import Decimal

    from apps.reservations import groups

    trip = _cancelled()
    record_restoration(trip, user=admin_user)
    trip.cancel_refund, trip.cancel_refund_whole = Decimal("250.00"), True
    trip.save(update_fields=["cancel_refund", "cancel_refund_whole", "updated_at"])

    copy = groups.clone_reservation(trip, sort_order=5)

    copy.refresh_from_db()
    assert (copy.cancel_refund, copy.cancel_refund_whole) == (0, False)
    assert copy.restored_at is None and copy.restored_by_id is None
