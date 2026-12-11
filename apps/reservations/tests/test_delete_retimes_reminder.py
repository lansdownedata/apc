"""Deleting a booked order's trip moves its payment reminder with the due date.

The balance is charged 30 days before the earliest pickup and the 72-hour notice is
queued from that date. A trip edit, an added trip and a cancelled trip all re-time it;
a deleted trip did not, so removing the earliest trip left the notice at the old date
(bug hunt 2026-12-11)."""

from datetime import time, timedelta

import pytest
from django.urls import reverse
from django.utils import timezone

from apps.accounts.factories import UserFactory
from apps.messaging.tests.test_payment_reminder import _booked_ahead, _reminder, _reminder_at
from apps.reservations.factories import ReservationFactory

pytestmark = pytest.mark.django_db


def test_deleting_the_earliest_trip_moves_the_reminder_to_the_next(client):
    lead, earliest = _booked_ahead(days=60)
    later = timezone.localdate() + timedelta(days=120)
    ReservationFactory(lead=lead, pickup_date=later, pickup_time=time(9))

    client.force_login(UserFactory())
    client.post(reverse("reservation_delete", args=[earliest.pk]))

    assert not lead.reservations.filter(pk=earliest.pk).exists()
    assert _reminder(lead).get().scheduled_for == _reminder_at(later)
