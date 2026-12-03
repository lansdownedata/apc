"""Missing driver details report (spec 2026-12-02 §8.4): one row per trip with confirmed
affiliate coverage whose required driver details are not on file."""

from datetime import UTC, date, datetime, time, timedelta
from types import SimpleNamespace

import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.urls import reverse

from apps.dispatch import reports
from apps.dispatch.factories import AssignmentFactory
from apps.dispatch.models import Assignment, DispatchAlertConfig, DispatchException
from apps.leads.factories import LeadFactory
from apps.leads.models import Lead
from apps.reports import registry
from apps.reports.query import ReportQuery
from apps.reports.ranges import resolve
from apps.reservations.factories import TransferReservationFactory
from apps.reservations.models import Reservation
from apps.vendors.factories import VendorFactory

pytestmark = pytest.mark.django_db

# 19:14 UTC = 2:14 PM EST on Dec 2.
NOW = datetime(2026, 12, 2, 19, 14, tzinfo=UTC)
TODAY = date(2026, 12, 2)
RANGE = resolve({"preset": "n7"}, "n7", TODAY)
CS = Assignment.Status.CONFIRMED


def _trip(
    day=3, at=time(18, 0), tz="America/New_York", status=Reservation.TripStatus.ASSIGNED, **kw
):
    lead = kw.pop("lead", None) or LeadFactory(status=Lead.Status.BOOKED)
    return TransferReservationFactory(
        lead=lead,
        pickup_date=TODAY + timedelta(days=day),
        pickup_time=at,
        pickup_timezone=tz,
        trip_status=status,
        **kw,
    )


def _covered(trip, status=CS, **kw):
    return AssignmentFactory(reservation=trip, status=status, **kw)


def _rows(rng=RANGE):
    return reports.missing_driver_rows(rng, NOW)


def test_confirmed_affiliate_without_driver_lists():
    trip = _trip()
    _covered(trip)
    (row,) = _rows()
    assert row.id == f"trip-{trip.pk}"
    assert row.tags == frozenset({"ok"}) and row.overdue is False


def test_in_house_is_excluded():
    _covered(_trip(), in_house=True)
    assert _rows() == []


def test_offered_only_is_excluded():
    _covered(_trip(), status=Assignment.Status.OFFERED)
    assert _rows() == []


def test_uncovered_trip_is_excluded():
    _trip()
    assert _rows() == []


def test_all_required_details_on_file_is_excluded():
    _covered(_trip(), driver_name="Sam", driver_cell="+12025550100")
    assert _rows() == []


def test_partly_filled_details_still_list():
    _covered(_trip(), driver_name="Sam", driver_cell="")
    assert len(_rows()) == 1


def test_required_fields_follow_the_config():
    cfg = DispatchAlertConfig.load()
    cfg.require_vehicle_number = True
    cfg.save()
    trip = _trip()
    _covered(trip, driver_name="Sam", driver_cell="+12025550100")
    assert len(_rows()) == 1
    cfg.require_driver_cell = False
    cfg.require_vehicle_number = False
    cfg.save()
    assert _rows() == []


def test_past_pickup_is_excluded():
    _covered(_trip(day=0, at=time(9, 0)))
    _covered(_trip(day=-2))
    assert _rows() == []


def test_cancelled_late_cancel_and_no_show_are_excluded():
    for status in (
        Reservation.TripStatus.CANCELLED,
        Reservation.TripStatus.LATE_CANCEL,
        Reservation.TripStatus.NO_SHOW,
    ):
        _covered(_trip(status=status))
    assert _rows() == []


def test_unbooked_order_is_excluded():
    _covered(_trip(lead=LeadFactory(status=Lead.Status.QUOTED)))
    assert _rows() == []


def test_range_is_strict_for_custom_and_future_dates():
    _covered(_trip(day=3))
    _covered(_trip(day=20))
    assert len(_rows()) == 1


def test_central_trip_shows_cst():
    _covered(_trip(day=3, at=time(6, 0), tz="America/Chicago"))
    (row,) = _rows()
    assert row.cells["pickup"] == "Dec 5, 6:00 AM CST"


def test_sorted_by_pickup_instant():
    # Dec 4 9:00 AM CT is 10:00 AM ET, later than Dec 4 9:30 AM ET.
    central = _trip(day=2, at=time(9, 0), tz="America/Chicago")
    eastern = _trip(day=2, at=time(9, 30))
    soon = _trip(day=1, at=time(8, 0))
    for t in (central, eastern, soon):
        _covered(t)
    assert [r.id for r in _rows()] == [f"trip-{t.pk}" for t in (soon, eastern, central)]


@pytest.mark.parametrize(
    "day, at, text, tone, problem",
    [
        (1, time(8, 0), "17 hrs", "danger", True),
        (0, time(14, 59), "45 min", "danger", True),
        (0, time(15, 30), "1 hr", "danger", True),
        (1, time(15, 0), "1 day", "warn", False),
        (2, time(8, 0), "1 day 17 hrs", "warn", False),
        (2, time(14, 14), "2 days", "quiet", False),
        (3, time(9, 0), "2 days 18 hrs", "quiet", False),
    ],
)
def test_time_to_pickup_and_tone(day, at, text, tone, problem):
    # NOW is 2:14 PM EST; each duration is the floor of what remains.
    _covered(_trip(day=day, at=at))
    (row,) = _rows()
    assert row.cells["time_to_pickup"] == text
    assert row.tone == tone and row.problem is problem
    assert row.tags == frozenset({"problem" if problem else "ok"})


def test_cells_and_detail():
    vendor = VendorFactory(name="Capital Coach Partners", phone="+12025550148", email="d@cc.test")
    lead = LeadFactory(status=Lead.Status.BOOKED)
    trip = _trip(day=1, at=time(8, 0), lead=lead, passengers=1)
    a = _covered(trip, vendor=vendor, payout=140)
    a.resolved_at = datetime(2026, 12, 1, 15, 5, tzinfo=UTC)
    a.save(update_fields=["resolved_at"])
    (row,) = _rows()
    assert row.cells["affiliate"] == "Capital Coach Partners · (202) 555-0148"
    assert row.cells["order"] == f"{lead.quote_no} · {trip.vehicle.name} · 1 passenger"
    assert row.cells["affiliate_email"] == "d@cc.test"
    assert row.cells["accepted_at"] == "Dec 1, 10:05 AM EST"
    assert row.cells["payout"] == "$140.00"
    assert (
        row.url == f"{reverse('dispatch_board')}?day={trip.pickup_date.isoformat()}&trip={trip.pk}"
    )
    assert row.status == "Under 24 hours"


def test_visible_columns_at_most_four():
    report = registry.get("missing-driver-details")
    assert [c.key for c in report.columns if c.visible] == [
        "affiliate",
        "pickup",
        "order",
        "time_to_pickup",
    ]
    assert report.default_preset == "n7" and report.group == "Dispatch"
    assert report.filters == (("problem", "Within 24 hours"), ("ok", "Later"))


def test_card_empty():
    card = reports.missing_driver_card([], RANGE, NOW)
    assert (card.big, card.big_label, card.stat_value) == (
        "0",
        "trips within 24 hours have no driver",
        "0",
    )
    assert card.tone == "ok" and card.next == "" and card.rows == []
    assert [b["value"] for b in card.visual["buckets"]] == [0, 0, 0]


def test_card_counts_buckets_and_next():
    vendor = VendorFactory(name="Capital Coach Partners", phone="+12025550148")
    _covered(_trip(day=1, at=time(8, 0)), vendor=vendor)
    _covered(_trip(day=2, at=time(8, 0)))
    for d in (4, 5, 6):
        _covered(_trip(day=d))
    rows = _rows()
    card = reports.missing_driver_card(rows, RANGE, NOW)
    assert card.big == "1" and card.big_label == "trip within 24 hours has no driver"
    assert card.stat_value == "5" and card.stat_text == "without a driver in these dates"
    assert card.tone == "danger"
    assert card.next == "Capital Coach Partners · Dec 3, 8:00 AM EST · (202) 555-0148"
    assert card.visual == {
        "kind": "buckets",
        "buckets": [
            {"label": "Under 24 hours", "value": 1, "tone": "danger"},
            {"label": "24 to 48 hours", "value": 1, "tone": "warn"},
            {"label": "Later", "value": 3, "tone": "quiet"},
        ],
    }
    assert len(card.rows) == 3


def test_card_tone_warn_without_urgent_rows():
    _covered(_trip(day=2, at=time(8, 0)))
    card = reports.missing_driver_card(_rows(), RANGE, NOW)
    assert card.tone == "warn" and card.big == "0"


def test_query_count_is_constant():
    _covered(_trip(day=1))
    reports.missing_driver_rows(RANGE, NOW)  # warm the config row and zone caches
    with CaptureQueriesContext(connection) as few:
        reports.missing_driver_rows(RANGE, NOW)
    for d in range(2, 7):
        _covered(_trip(day=d))
    with CaptureQueriesContext(connection) as many:
        assert len(reports.missing_driver_rows(RANGE, NOW)) == 6
    assert len(many) == len(few)


def test_west_coast_trip_is_never_overdue():
    # 11:30 PM PT on Dec 2 is Dec 3 UTC but still Dec 2 locally: the business date, not late.
    _covered(_trip(day=0, at=time(23, 30), tz="America/Los_Angeles"))
    (row,) = _rows()
    assert row.overdue is False


def test_trip_without_a_pickup_time_lists_from_the_start_of_its_day():
    # pickup_at treats a blank time as 00:00 local, so a future date still lists.
    _covered(_trip(day=2, at=None))
    (row,) = _rows()
    assert row.cells["pickup"] == "Dec 4"
    assert row.cells["time_to_pickup"] == "1 day 9 hrs"


def test_last_alert_is_when_the_monitor_raised_the_exception():
    trip = _trip(day=1)
    _covered(trip)
    DispatchException.objects.create(
        reservation=trip,
        kind=DispatchException.Kind.NO_DRIVER_INFO,
        opened_at=datetime(2026, 12, 2, 15, 0, tzinfo=UTC),
        notified_tier="warning",
    )
    (row,) = _rows()
    assert row.cells["last_alert"] == "Dec 2, 10:00 AM EST"


def test_last_alert_none_when_never_alerted_or_other_kind():
    quiet = _trip(day=1)
    other = _trip(day=2)
    unsent = _trip(day=3)
    for t in (quiet, other, unsent):
        _covered(t)
    DispatchException.objects.create(reservation=other, kind=DispatchException.Kind.UNASSIGNED)
    DispatchException.objects.create(
        reservation=unsent, kind=DispatchException.Kind.NO_DRIVER_INFO, notified_tier=""
    )
    assert {r.cells["last_alert"] for r in _rows()} == {"None"}


def _exc(opened_hour, resolved=False, kind=DispatchException.Kind.NO_DRIVER_INFO, tier="warning"):
    return SimpleNamespace(
        kind=kind,
        notified_tier=tier,
        opened_at=datetime(2026, 12, 2, opened_hour, 0, tzinfo=UTC),
        resolved_at=NOW if resolved else None,
    )


def _with_exceptions(*excs):
    return SimpleNamespace(
        pickup_timezone="America/New_York", dispatch_exceptions=SimpleNamespace(all=lambda: excs)
    )


def test_last_alert_prefers_the_open_exception_whatever_the_order():
    trip = _with_exceptions(_exc(17, resolved=True), _exc(14), _exc(18, resolved=True))
    assert reports._last_alert(trip) == "Dec 2, 9:00 AM EST"


def test_last_alert_falls_back_to_the_latest_opened_whatever_the_order():
    trip = _with_exceptions(
        _exc(15, resolved=True),
        _exc(18, kind=DispatchException.Kind.UNASSIGNED),
        _exc(17, resolved=True),
        _exc(19, resolved=True, tier=""),
    )
    assert reports._last_alert(trip) == "Dec 2, 12:00 PM EST"


def test_time_to_pickup_column_sorts_by_time_left_not_its_text():
    _covered(_trip(day=0, at=time(14, 59)))
    _covered(_trip(day=1, at=time(8, 0)))
    report = registry.get("missing-driver-details")
    query = ReportQuery.from_params(report, {"sort": "time_to_pickup", "desc": "1"}, TODAY)
    assert [r.cells["time_to_pickup"] for r in query.apply(_rows())] == ["17 hrs", "45 min"]
