"""Daily balance snapshot and the 7-day bars (spec 2026-12-02 §9)."""

from datetime import date, timedelta
from decimal import Decimal
from unittest.mock import patch

import pytest
from django.db import connection
from django.db.models import QuerySet
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from apps.payments import ledger, reports
from apps.payments.models import JournalEntry
from apps.payments.tests.test_balance_report import NOW, TODAY, _order
from apps.reports import snapshots
from apps.reports.models import BalanceSnapshot
from apps.reports.ranges import DateRange, resolve
from apps.tasks.models import TaskConfig

pytestmark = pytest.mark.django_db

N60 = resolve({"preset": "n60"}, "n60", TODAY)


def _rows(day: date):
    return BalanceSnapshot.objects.filter(day=day)


def test_running_twice_leaves_one_row_per_order_with_latest_figures():
    lead = _order(TODAY + timedelta(days=45), total="2400.00")
    assert snapshots.record_balances(NOW) == 1
    snapshots.record_balances(NOW)
    row = _rows(TODAY).get()
    assert row.lead_id == lead.pk
    assert row.owed == Decimal("1200.00")
    assert row.earliest_pickup == TODAY + timedelta(days=45)
    assert row.needs_action is False


def test_an_order_paid_off_between_runs_disappears_from_today():
    lead = _order(TODAY + timedelta(days=10))
    snapshots.record_balances(NOW)
    ledger.post_capture(
        lead=lead,
        amount=Decimal("1200.00"),
        kind=JournalEntry.Kind.BALANCE_CAPTURED,
        idempotency_key="test-balance",
    )
    assert snapshots.record_balances(NOW) == 0
    assert not _rows(TODAY).exists()


def test_overdue_orders_are_recorded_and_old_rows_purged():
    lead = _order(TODAY - timedelta(days=3))
    old = _order(TODAY + timedelta(days=5))
    BalanceSnapshot.objects.create(
        day=TODAY - timedelta(days=91), lead=old, earliest_pickup=TODAY, owed=1
    )
    keep = BalanceSnapshot.objects.create(
        day=TODAY - timedelta(days=90), lead=old, earliest_pickup=TODAY, owed=1
    )
    snapshots.record_balances(NOW)
    assert set(_rows(TODAY).values_list("lead_id", flat=True)) == {lead.pk, old.pk}
    assert BalanceSnapshot.objects.filter(day=TODAY - timedelta(days=91)).count() == 0
    assert BalanceSnapshot.objects.filter(pk=keep.pk).exists()


def _snap(day, lead, pickup, owed, action=False):
    return BalanceSnapshot.objects.create(
        day=day, lead=lead, earliest_pickup=pickup, owed=owed, needs_action=action
    )


def test_series_filters_by_pickup_relative_to_each_day_and_flags_missing_days():
    a = _order(TODAY + timedelta(days=5))
    b = _order(TODAY + timedelta(days=5))
    d1 = TODAY - timedelta(days=1)
    d3 = TODAY - timedelta(days=3)
    # n60 is a preset: overdue (before that day) counts, beyond day+60 does not.
    _snap(d1, a, d1 - timedelta(days=2), Decimal("100"), True)
    _snap(d1, b, TODAY + timedelta(days=70), Decimal("50"))
    _snap(d3, b, d3 + timedelta(days=10), Decimal("70"))
    series = snapshots.balance_series(N60, TODAY)
    assert [s["day"] for s in series] == [TODAY - timedelta(days=n) for n in range(6, 0, -1)]
    by = {s["day"]: s for s in series}
    assert by[d1] == {
        "day": d1,
        "owed": Decimal("100"),
        "needs_action": Decimal("100"),
        "has_data": True,
    }
    assert by[d3]["owed"] == Decimal("70") and by[d3]["needs_action"] == Decimal("0")
    before = by[TODAY - timedelta(days=4)]
    assert before["has_data"] is False and before["owed"] == Decimal("0")


def test_a_day_after_snapshots_began_with_no_rows_reads_zero_not_no_data():
    a = _order(TODAY + timedelta(days=5))
    # Snapshots began well before the window; the window's days had nothing open.
    _snap(TODAY - timedelta(days=20), a, TODAY, Decimal("100"))
    series = snapshots.balance_series(N60, TODAY)
    assert all(s["has_data"] is True and s["owed"] == Decimal("0") for s in series)
    d3 = TODAY - timedelta(days=3)
    _snap(d3, a, TODAY, Decimal("40"))
    BalanceSnapshot.objects.filter(day__lt=d3).delete()
    by = {s["day"]: s for s in snapshots.balance_series(N60, TODAY)}
    assert by[d3 - timedelta(days=1)]["has_data"] is False
    assert by[TODAY - timedelta(days=2)] == {
        "day": TODAY - timedelta(days=2),
        "owed": Decimal("0"),
        "needs_action": Decimal("0"),
        "has_data": True,
    }


def test_a_preset_is_re_anchored_to_each_snapshot_day():
    a = _order(TODAY + timedelta(days=5))
    nov28 = date(2026, 11, 28)
    _snap(nov28, a, date(2026, 11, 30), Decimal("100"))
    assert {s["day"]: s for s in snapshots.balance_series(N60, TODAY)}[nov28]["owed"] == 100
    custom = DateRange(TODAY, TODAY + timedelta(days=60), "custom", False)
    assert {s["day"]: s for s in snapshots.balance_series(custom, TODAY)}[nov28]["owed"] == 0


def test_record_balances_query_count_does_not_grow_with_orders():
    _order(TODAY + timedelta(days=45))
    with CaptureQueriesContext(connection) as few:
        snapshots.record_balances(NOW)
    for _ in range(4):
        _order(TODAY + timedelta(days=45))
    with CaptureQueriesContext(connection) as many:
        assert snapshots.record_balances(NOW) == 5
    assert len(many) == len(few)


def test_a_custom_range_is_strict_in_the_series():
    a = _order(TODAY + timedelta(days=5))
    d1 = TODAY - timedelta(days=1)
    _snap(d1, a, d1 - timedelta(days=2), Decimal("100"))
    rng = DateRange(d1, d1 + timedelta(days=5), "custom", False)
    assert snapshots.balance_series(rng, TODAY)[-1]["owed"] == Decimal("0")
    assert snapshots.balance_series(rng, TODAY)[-1]["has_data"] is True


def test_series_query_count_is_constant():
    _snap(TODAY - timedelta(days=1), _order(TODAY), TODAY, Decimal("1"))
    with CaptureQueriesContext(connection) as few:
        snapshots.balance_series(N60, TODAY)
    for n in range(3):
        _snap(TODAY - timedelta(days=2), _order(TODAY + timedelta(days=n)), TODAY, Decimal("1"))
    with CaptureQueriesContext(connection) as many:
        snapshots.balance_series(N60, TODAY)
    assert len(many) == len(few) <= 2


def test_balance_card_appends_today_live():
    a = _order(TODAY + timedelta(days=45))
    d1 = TODAY - timedelta(days=1)
    _snap(d1, a, TODAY, Decimal("40"))
    rows = reports.balance_rows(N60, NOW)
    card = reports.balance_card(rows, N60, NOW)
    days = card.visual["days"]
    assert card.visual["kind"] == "days" and len(days) == 7
    assert days[-1] == {
        "day": TODAY,
        "owed": Decimal("1200.00"),
        "needs_action": Decimal("0"),
        "has_data": True,
        "label": "Today",
    }
    assert days[-2]["label"] == "Dec 1" and days[-2]["owed"] == Decimal("40")
    assert card.visual["max"] == Decimal("1200.00")


def test_run_tasks_records_even_when_tasks_are_disabled():
    from apps.tasks.jobs import run_tasks

    _order(timezone_today_plus(10))
    config = TaskConfig.load()
    config.enabled = False
    config.save()
    assert run_tasks() == 0
    assert BalanceSnapshot.objects.count() == 1


def test_run_tasks_records_when_tasks_are_enabled_too():
    from apps.tasks.jobs import run_tasks

    _order(timezone_today_plus(10))
    config = TaskConfig.load()
    config.enabled = True
    config.save()
    run_tasks()
    assert BalanceSnapshot.objects.count() == 1


def test_run_tasks_still_does_its_work_when_the_snapshot_fails(caplog):
    from apps.tasks import jobs

    config = TaskConfig.load()
    config.enabled = True
    config.save()
    with (
        patch.object(jobs, "record_balances", side_effect=RuntimeError("boom")),
        patch.object(jobs, "_sweep", return_value=2) as sweep,
        patch.object(jobs.exceptions, "snapshot") as trend,
    ):
        assert jobs.run_tasks() >= 2
    sweep.assert_called_once()
    trend.assert_called_once()
    assert "balance snapshot failed" in caplog.text


def test_an_insert_that_races_another_tick_does_not_raise():
    lead = _order(TODAY + timedelta(days=45), total="2400.00")
    # Another tick wrote today's row after this one's delete ran.
    _snap(TODAY, lead, TODAY, Decimal("5"))
    real_delete = QuerySet.delete

    def keep_todays_rows(qs):
        if qs.model is BalanceSnapshot and qs.filter(day=TODAY).exists():
            return 0, {}
        return real_delete(qs)

    with patch.object(QuerySet, "delete", keep_todays_rows):
        snapshots.record_balances(NOW)
    assert _rows(TODAY).get().lead_id == lead.pk


def timezone_today_plus(days: int) -> date:
    return timezone.localdate(timezone.now()) + timedelta(days=days)
