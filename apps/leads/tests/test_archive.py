"""The archive rule: a closed order whose last activity is more than a year old leaves the
pipeline and waits in the Leads list's Archived tab. One rule, on the Lead queryset."""

from datetime import date, datetime, time, timedelta

import pytest
from django.utils import timezone

from apps.leads.factories import LeadFactory
from apps.leads.models import Lead, archive_cutoff
from apps.reservations.factories import ReservationFactory

pytestmark = pytest.mark.django_db

TODAY = date(2026, 12, 11)
A_YEAR_AGO = date(2025, 12, 11)


def _lead(status=Lead.Status.LOST, came_in: date = TODAY, at: time = time(12, 0)) -> Lead:
    """A lead that came in on the business's local `came_in` date."""
    lead = LeadFactory(status=status)
    when = datetime.combine(came_in, at, tzinfo=timezone.get_default_timezone())
    Lead.objects.filter(pk=lead.pk).update(created_at=when)
    return lead


def _archived(lead: Lead) -> bool:
    archived = Lead.objects.archived(today=TODAY).filter(pk=lead.pk).exists()
    current = Lead.objects.not_archived(today=TODAY).filter(pk=lead.pk).exists()
    assert archived != current, "archived() and not_archived() must split every lead"
    return archived


def test_the_statuses_that_archive_live_in_one_constant():
    assert set(Lead.ARCHIVE_STATUSES) == {Lead.Status.BOOKED, Lead.Status.LOST}


def test_the_cutoff_is_one_year_before_today():
    assert archive_cutoff(TODAY) == A_YEAR_AGO
    # No Feb 29 a year before a leap day: the day before stands in.
    assert archive_cutoff(date(2028, 2, 29)) == date(2027, 2, 28)


@pytest.mark.parametrize("status", [Lead.Status.LOST, Lead.Status.BOOKED])
def test_a_closed_order_older_than_a_year_is_archived(status):
    assert _archived(_lead(status, came_in=A_YEAR_AGO - timedelta(days=1)))


@pytest.mark.parametrize("status", [Lead.Status.LOST, Lead.Status.BOOKED])
def test_exactly_one_year_old_is_not_archived(status):
    assert not _archived(_lead(status, came_in=A_YEAR_AGO))


def test_the_boundary_is_the_local_date_not_the_utc_one():
    # 23:30 local on the last archived day is already the next day in UTC.
    assert _archived(_lead(came_in=A_YEAR_AGO - timedelta(days=1), at=time(23, 30)))
    assert not _archived(_lead(came_in=A_YEAR_AGO, at=time(0, 5)))


@pytest.mark.parametrize(
    "status",
    [Lead.Status.NEW, Lead.Status.QUOTED, Lead.Status.ENGAGED, Lead.Status.DRAFT],
)
def test_an_open_lead_is_never_archived(status):
    assert not _archived(_lead(status, came_in=date(2020, 1, 1)))


def test_an_old_order_with_a_recent_trip_is_not_archived():
    lead = _lead(Lead.Status.BOOKED, came_in=date(2023, 3, 1))
    ReservationFactory(lead=lead, pickup_date=date(2024, 1, 5))
    ReservationFactory(lead=lead, pickup_date=A_YEAR_AGO)
    assert not _archived(lead)


def test_an_old_order_whose_last_trip_is_over_a_year_ago_is_archived():
    lead = _lead(Lead.Status.BOOKED, came_in=date(2023, 3, 1))
    ReservationFactory(lead=lead, pickup_date=date(2024, 1, 5))
    ReservationFactory(lead=lead, pickup_date=A_YEAR_AGO - timedelta(days=1))
    assert _archived(lead)


def test_a_trip_with_no_date_is_ignored():
    lead = _lead(Lead.Status.LOST, came_in=date(2023, 3, 1))
    ReservationFactory(lead=lead, pickup_date=None)
    assert _archived(lead)


def test_a_recent_order_with_an_old_trip_is_not_archived():
    lead = _lead(Lead.Status.BOOKED, came_in=TODAY - timedelta(days=30))
    ReservationFactory(lead=lead, pickup_date=date(2022, 6, 1))
    assert not _archived(lead)


def test_today_defaults_to_the_business_date():
    old = _lead(came_in=timezone.localdate() - timedelta(days=800))
    new = _lead(came_in=timezone.localdate())
    assert list(Lead.objects.archived()) == [old]
    assert list(Lead.objects.not_archived()) == [new]


def test_came_in_filters_by_the_local_date_both_ends_inclusive():
    before = _lead(came_in=date(2026, 5, 31), at=time(23, 30))
    first = _lead(came_in=date(2026, 6, 1), at=time(0, 5))
    last = _lead(came_in=date(2026, 6, 30), at=time(23, 30))
    after = _lead(came_in=date(2026, 7, 1), at=time(0, 5))
    june = set(Lead.objects.came_in(date(2026, 6, 1), date(2026, 6, 30)))
    assert june == {first, last}
    assert set(Lead.objects.came_in(date(2026, 6, 1), None)) == {first, last, after}
    assert set(Lead.objects.came_in(None, date(2026, 6, 30))) == {before, first, last}
    assert Lead.objects.came_in(None, None).count() == 4
