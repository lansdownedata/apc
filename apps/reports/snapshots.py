"""The Unpaid balances card's only stored history (spec 2026-12-02 §9)."""

from __future__ import annotations

from datetime import date, datetime, timedelta
from decimal import Decimal

from django.db import transaction
from django.db.models import Min
from django.utils import timezone

from apps.reports.models import BalanceSnapshot
from apps.reports.ranges import CUSTOM, DateRange, resolve

RETENTION_DAYS = 90


def record_balances(now: datetime) -> int:
    """Replace today's rows with every open balance (past pickups included) and drop rows
    older than the retention window. Returns the number of rows written."""
    from apps.payments.reports import balance_rows

    today = timezone.localdate(now)
    rows = balance_rows(DateRange(date.min, date.max, "custom", False), now)
    with transaction.atomic():
        BalanceSnapshot.objects.filter(day=today).delete()
        BalanceSnapshot.objects.filter(day__lt=today - timedelta(days=RETENTION_DAYS)).delete()
        # Two ticks at once can both pass the delete; the second's rows are the same
        # moment's figures, so a clash keeps the first and never raises.
        BalanceSnapshot.objects.bulk_create(
            [
                BalanceSnapshot(
                    day=today,
                    lead_id=int(row.id),
                    earliest_pickup=row.pickup_date,
                    owed=row.sort["owed"],
                    needs_action=row.problem,
                )
                for row in rows
            ],
            ignore_conflicts=True,
        )
    return len(rows)


def balance_series(rng: DateRange, today: date, days: int = 7) -> list[dict]:
    """The `days - 1` days before `today`, oldest first. Each day sums the snapshot rows
    whose pickup `rng` covers as of that day. Today is the caller's live figure. A day
    before the first snapshot ever taken has no data; a day after it with no rows is $0."""
    first = today - timedelta(days=days - 1)
    began = BalanceSnapshot.objects.aggregate(began=Min("day"))["began"]
    series = {
        first + timedelta(days=n): {
            "day": first + timedelta(days=n),
            "owed": Decimal("0"),
            "needs_action": Decimal("0"),
            "has_data": began is not None and first + timedelta(days=n) >= began,
        }
        for n in range(days - 1)
    }
    rows = BalanceSnapshot.objects.filter(day__gte=first, day__lt=today).values_list(
        "day", "earliest_pickup", "owed", "needs_action"
    )
    for day, pickup, owed, needs_action in rows:
        entry = series[day]
        # A preset moves with the calendar ("next 60 days" on Nov 28 is Nov 28 onward);
        # a custom range stays where the user put it.
        as_of = rng if rng.preset == CUSTOM else resolve({"preset": rng.preset}, rng.preset, day)
        if as_of.contains(pickup, day):
            entry["owed"] += owed
            if needs_action:
                entry["needs_action"] += owed
    return list(series.values())
