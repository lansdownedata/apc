"""The `expire-quotes` job: an unbooked quote expires once every trip's pickup has passed."""

from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal

import pytest
from django.urls import reverse

from apps.core import cron
from apps.leads import services
from apps.leads.factories import LeadFactory
from apps.leads.models import Lead
from apps.messaging import events
from apps.messaging.models import TouchPoint
from apps.reservations.factories import GreeterFactory, ReservationFactory
from apps.reservations.models import Reservation

pytestmark = pytest.mark.django_db

S = Lead.Status
# 13:00 in New York, 10:00 in Los Angeles.
NOW = datetime(2027, 3, 10, 18, 0, tzinfo=UTC)
TODAY = date(2027, 3, 10)


def _trip(lead, day=TODAY, clock=time(9, 0), zone="America/New_York", **kwargs):
    trip = ReservationFactory(lead=lead, pickup_date=day, pickup_time=clock, **kwargs)
    Reservation.objects.filter(pk=trip.pk).update(pickup_timezone=zone)
    return trip


def _status(lead) -> str:
    lead.refresh_from_db()
    return lead.status


@pytest.mark.parametrize("status", [S.NEW, S.QUOTED])
def test_a_quote_expires_once_its_only_pickup_has_passed(status):
    lead = LeadFactory(status=status)
    _trip(lead)
    assert services.expire_quotes(now=NOW) == 1
    assert _status(lead) == S.EXPIRED


def test_one_trip_still_to_run_keeps_the_quote_open():
    lead = LeadFactory(status=S.QUOTED)
    _trip(lead, TODAY - timedelta(days=3))
    _trip(lead, TODAY, time(14, 0))
    assert services.expire_quotes(now=NOW) == 0
    assert _status(lead) == S.QUOTED


def test_a_pickup_is_read_in_its_own_zone():
    """11:00 has passed in New York but not in Los Angeles."""
    east, west = LeadFactory(status=S.QUOTED), LeadFactory(status=S.QUOTED)
    _trip(east, clock=time(11, 0))
    _trip(west, clock=time(11, 0), zone="America/Los_Angeles")
    assert services.expire_quotes(now=NOW) == 1
    assert (_status(east), _status(west)) == (S.EXPIRED, S.QUOTED)


def test_a_trip_with_no_time_passes_when_its_day_ends():
    lead = LeadFactory(status=S.QUOTED)
    _trip(lead, clock=None)
    assert services.expire_quotes(now=NOW) == 0
    assert services.expire_quotes(now=NOW + timedelta(days=1)) == 1


def test_an_undated_trip_or_no_trip_never_expires():
    undated, empty = LeadFactory(status=S.QUOTED), LeadFactory(status=S.NEW)
    _trip(undated)
    _trip(undated, None, None)
    assert services.expire_quotes(now=NOW) == 0
    assert (_status(undated), _status(empty)) == (S.QUOTED, S.NEW)


def test_a_cancelled_trip_does_not_count_either_way():
    passed, gone = LeadFactory(status=S.QUOTED), LeadFactory(status=S.QUOTED)
    _trip(passed)
    _trip(passed, TODAY + timedelta(days=5), trip_status=Reservation.TripStatus.CANCELLED)
    _trip(gone, trip_status=Reservation.TripStatus.CANCELLED)
    assert services.expire_quotes(now=NOW) == 1
    assert (_status(passed), _status(gone)) == (S.EXPIRED, S.QUOTED)


@pytest.mark.parametrize("status", [S.DRAFT, S.ENGAGED, S.BOOKED, S.LOST, S.DUPLICATE])
def test_only_new_and_quoted_expire(status):
    lead = LeadFactory(status=status)
    _trip(lead)
    assert services.expire_quotes(now=NOW) == 0
    assert _status(lead) == status


def test_an_order_that_took_money_is_left_for_staff():
    lead = LeadFactory(status=S.QUOTED, paid_outside_amount=Decimal("100"))
    _trip(lead)
    assert services.expire_quotes(now=NOW) == 0


def test_imported_history_is_never_touched():
    lead = LeadFactory(status=S.QUOTED, imported_history=True)
    _trip(lead)
    assert services.expire_quotes(now=NOW) == 0


def test_a_pending_gnet_request_is_left_to_its_own_clock():
    from apps.dispatch.factories import FarmInRequestFactory

    req = FarmInRequestFactory()
    Reservation.objects.filter(lead=req.lead).update(pickup_date=TODAY, pickup_time=time(9, 0))
    assert services.expire_quotes(now=NOW) == 0


def test_expiring_withdraws_the_follow_ups_still_queued():
    lead = LeadFactory(status=S.QUOTED)
    _trip(lead)
    events.emit("quote_sent", lead)
    assert lead.touchpoints.filter(status=TouchPoint.Status.SCHEDULED).exists()
    services.expire_quotes(now=NOW)
    assert not lead.touchpoints.filter(status=TouchPoint.Status.SCHEDULED).exists()


def test_a_reopened_quote_stays_open_until_a_later_pickup_passes():
    """Reopening is how staff give an expired quote new dates: the next run must not close it
    again while the old dates are still on it."""
    lead = LeadFactory(status=S.NEW, reopened_at=NOW - timedelta(hours=1))
    _trip(lead)  # passed four hours before the run, three before the reopen
    assert services.expire_quotes(now=NOW) == 0
    _trip(lead, TODAY + timedelta(days=1))
    assert services.expire_quotes(now=NOW + timedelta(days=2)) == 1


def test_one_bad_order_does_not_stop_the_run(monkeypatch):
    first, second = LeadFactory(status=S.QUOTED), LeadFactory(status=S.QUOTED)
    _trip(first)
    _trip(second)
    real = events.cancel

    def cancel(lead, **kwargs):
        if lead.pk == first.pk:
            raise RuntimeError("boom")
        return real(lead, **kwargs)

    monkeypatch.setattr(events, "cancel", cancel)
    assert services.expire_quotes(now=NOW) == 1
    assert (_status(first), _status(second)) == (S.QUOTED, S.EXPIRED)


def test_an_order_greeter_does_not_hold_the_quote_open():
    lead = LeadFactory(status=S.QUOTED)
    _trip(lead)
    GreeterFactory(order_level=True, lead=lead, service_date=TODAY + timedelta(days=1))
    assert services.expire_quotes(now=NOW) == 1


def test_the_scan_costs_the_same_however_many_quotes_are_open(django_assert_num_queries):
    for _ in range(3):
        _trip(LeadFactory(status=S.QUOTED), TODAY + timedelta(days=30))
    with django_assert_num_queries(2):
        services.expire_quotes(now=NOW)


def test_the_job_is_registered(client, settings):
    settings.CRON_SECRET = "k"
    assert cron.JOBS["expire-quotes"] is services.expire_quotes
    resp = client.post(reverse("cron_job", args=["expire-quotes"]), headers={"X-Cron-Key": "k"})
    assert resp.json() == {"job": "expire-quotes", "processed": 0}
