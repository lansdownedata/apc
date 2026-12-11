"""The `run-tasks` cron (APC-51) — keeps tasks correct without anyone touching them.

Every 15 minutes via cron-job.org → `POST /cron/run-tasks/`. Idempotent: a second tick
with nothing new changes nothing and returns 0. Each tick:

1. **Sweep** — unresolved tasks on an order that's no longer booked, or on a cancelled
   trip, become not-applicable. The cancel hooks (`release_trips`) catch most of these;
   this catches a status written by a path with no hook.
2. **Open** — scheduled tasks whose `opens_at` has passed.
3. **Re-evaluate** — auto-complete predicates over every unresolved task, plus the
   system-closed tasks on upcoming trips (so a withdrawn offer reopens its task). This is
   what closes work whose data arrived with no seam hook: the GNet callback, the admin,
   the LA webhook, a touch-point the send loop just delivered.
4. **Vendor tasks** (APC-71) — insurance renewals created, following their policy's
   expiry (closed when renewed), retired with an inactive vendor (`vendor_tasks`).
5. **Post-trip** (APC-58) — trips that finished (Done, or past their scheduled end plus
   the grace with no status) enter the post-trip workflow, and any stage whose
   predecessors closed through a path with no hook opens its successors.
6. **Escalate** — overdue tasks (APC-52), vendor tasks included.

The cost is a fixed handful of queries per batch of orders, not per task — plus one
`ensure_tasks` per order that actually has a stage to open this tick.
"""

from __future__ import annotations

import logging
from datetime import timedelta

from django.db.models import Exists, OuterRef, Q
from django.utils import timezone

from apps.dispatch.selectors import CANCELLED_STATUSES
from apps.leads.models import Lead
from apps.reports.snapshots import record_balances
from apps.reservations.models import Reservation

from . import escalation, exceptions, post_trip, vendor_tasks
from .definitions import (
    POST_TRIP_KINDS,
    PREDECESSOR_KINDS,
    REGISTRY,
    Level,
    _always,
    _order_finished,
)
from .facts import load_facts
from .models import Task, TaskConfig
from .services import _evaluate_many, _predecessors_closed, sync

logger = logging.getLogger(__name__)

BATCH = 200
# System-closed tasks are re-checked only while their order still has a trip ahead (or
# just behind) — a finished order's history shouldn't be re-litigated every 15 minutes.
REOPEN_LOOKBACK = timedelta(days=1)


def _sweep(now) -> int:
    na = {
        "status": Task.Status.NOT_APPLICABLE,
        "completed_at": now,
        "completed_by": None,
        "updated_at": now,
    }
    # Order tasks only — a vendor task has no lead, and `vendor_tasks` retires its own.
    unresolved = Task.objects.filter(status__in=Task.UNRESOLVED, lead__isnull=False)
    count = unresolved.exclude(lead__status=Lead.Status.BOOKED).update(**na)
    count += unresolved.filter(reservation__trip_status__in=CANCELLED_STATUSES).update(**na)
    return count


def _open(now) -> int:
    return Task.objects.filter(status=Task.Status.SCHEDULED, opens_at__lte=now).update(
        status=Task.Status.OPEN, updated_at=now
    )


def _evaluate(now) -> list[Task]:
    cutoff = (now - REOPEN_LOOKBACK).date()
    upcoming = Lead.objects.filter(
        status=Lead.Status.BOOKED, reservations__pickup_date__gte=cutoff
    ).values("pk")
    candidates = Task.objects.filter(lead__status=Lead.Status.BOOKED).filter(
        Q(status__in=Task.UNRESOLVED)
        | Q(status=Task.Status.DONE, completed_by__isnull=True, lead_id__in=upcoming)
    )
    lead_ids = sorted(set(candidates.values_list("lead_id", flat=True)))
    changed: list[Task] = []
    for start in range(0, len(lead_ids), BATCH):
        chunk = lead_ids[start : start + BATCH]
        facts = load_facts(Lead.objects.filter(pk__in=chunk))
        changed += _evaluate_many(candidates.filter(lead_id__in=chunk), facts)
    return changed


def _entering(config: TaskConfig, now) -> set[int]:
    """Orders with a trip that has just finished and has no `ops_review` yet (APC-102: per
    trip), or that has just finished as a whole (the thank-you and payables). Two queries;
    the finish rules run in Python."""
    grace = timedelta(hours=config.post_trip_grace_hours)
    today = now.date()
    # ±1 day around the window: `pickup_date` is trip-local, `now` is UTC.
    window = (today - post_trip.LOOKBACK - timedelta(days=1), today + timedelta(days=1))
    candidates = set(
        Reservation.objects.filter(lead__status=Lead.Status.BOOKED, pickup_date__range=window)
        .exclude(trip_status__in=CANCELLED_STATUSES)
        .exclude(lead__imported_history=True)
        .exclude(Exists(Task.objects.filter(reservation=OuterRef("pk"), kind="ops_review")))
        .values_list("lead_id", flat=True)
    )
    trips: dict[int, list] = {}
    for trip in Reservation.objects.filter(lead_id__in=candidates):
        trips.setdefault(trip.lead_id, []).append(trip)
    return {
        lead_id
        for lead_id, rows in trips.items()
        if post_trip.order_entered(rows, now=now, grace=grace)
        or bool(post_trip.entered_trips(rows, now=now, grace=grace))
    }


def _stalled(now) -> set[int]:
    """Orders where a post-trip stage closed but the next one never opened — closed in the
    admin, or a hook that failed. Only kinds that always follow count as missing: a payable
    that doesn't exist on an in-house trip isn't a gap."""
    recent = Task.objects.filter(
        kind__in=PREDECESSOR_KINDS,
        status__in=Task.CLOSED,
        completed_at__gte=now - post_trip.LOOKBACK,
        lead__status=Lead.Status.BOOKED,
    ).values("lead_id")
    rows = Task.objects.filter(kind__in=POST_TRIP_KINDS, lead_id__in=recent).values_list(
        "lead_id", "reservation_id", "kind", "status"
    )
    statuses: dict[int, dict] = {}
    for lead_id, trip_id, kind, status in rows:
        statuses.setdefault(lead_id, {})[(trip_id, kind)] = status
    # Trip-level only: an order-level follower waits on every trip, and the hook on the
    # last one to close is what opens it.
    # `_order_finished` followers (the thank-you) count too: re-syncing an order that has
    # not finished yet costs a sync and creates nothing.
    followers = [
        k
        for k in REGISTRY
        if k.opens_after and k.applies in (_always, _order_finished) and k.level == Level.TRIP
    ]
    stalled = set()
    for lead_id, by_key in statuses.items():
        trips = {trip_id for trip_id, _ in by_key}
        for kind in followers:
            if any(
                (trip_id, kind.key) not in by_key and _predecessors_closed(kind, trip_id, by_key)
                for trip_id in trips
            ):
                stalled.add(lead_id)
    return stalled


def _post_trip(config: TaskConfig, now, evaluated: list[Task]) -> int:
    advanced = {t.lead_id for t in evaluated if t.kind in PREDECESSOR_KINDS and t.is_closed}
    lead_ids = _entering(config, now) | _stalled(now) | advanced
    return sum(len(sync(Lead(pk=lead_id))) for lead_id in sorted(lead_ids))


def run_tasks() -> int:
    now = timezone.now()
    # The Unpaid balances card's 7-day bars (spec 2026-12-02 §9). Recorded even while task
    # processing is off, and not counted as work done. A report must never stop the tasks.
    try:
        record_balances(now)
    except Exception:
        logger.exception("balance snapshot failed")
    config = TaskConfig.load()
    if not config.enabled:
        return 0
    processed = _sweep(now)
    processed += _open(now)
    evaluated = _evaluate(now)
    processed += len(evaluated)
    processed += _post_trip(config, now, evaluated)
    processed += vendor_tasks.run(now, config=config)
    processed += escalation.run(config, now)
    # The dashboard's daily trend point (APC-69). Not counted as work done: a tick that
    # only took the snapshot still reports processed: 0.
    exceptions.snapshot(config, now)
    return processed
