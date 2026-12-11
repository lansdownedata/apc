"""Dispatch exception monitoring (APC-23).

`run_dispatch_monitor` walks upcoming booked trips every cron tick and raises a tiered
`DispatchException` whenever an expected milestone is overdue:

- **No coverage** — no confirmed driver / affiliate as pickup approaches.
- **Not en route** — a covered trip still not marked On The Way near pickup.
- **Not arrived** — a covered trip still not marked Arrived after pickup.
- **Driver info missing** — a farmed-out trip still has no driver name / cell / vehicle
  on file as pickup approaches.

Thresholds come from the `DispatchAlertConfig` singleton (Settings screen). New and
escalated exceptions are pushed to the notification tray, an email digest, and — for the
critical tier — SMS. A milestone that has since been met resolves its exception silently.
"""

from __future__ import annotations

import logging
from datetime import timedelta

from django.conf import settings
from django.db.models import Prefetch
from django.utils import timezone

from apps.core.clock import staff_datetime
from apps.core.templatetags.time_filters import trip_clock
from apps.leads.models import Lead
from apps.notifications.models import Notification
from apps.reservations.models import Reservation

from .models import Assignment, DispatchAlertConfig, DispatchException
from .selectors import CANCELLED_STATUSES, COVERAGE_CONFIRMED, confirmed_assignment
from .services import driver_details_ready

log = logging.getLogger(__name__)

TS = Reservation.TripStatus
EN_ROUTE_OR_BEYOND = frozenset({TS.ON_THE_WAY, TS.ARRIVED, TS.CUSTOMER_IN_CAR, TS.DONE})
ARRIVED_OR_BEYOND = frozenset({TS.ARRIVED, TS.CUSTOMER_IN_CAR, TS.DONE})

_TIER_RANK = {DispatchException.Tier.WARNING: 1, DispatchException.Tier.CRITICAL: 2}
K = DispatchException.Kind
T = DispatchException.Tier


def _confirmed_assignment(trip: Reservation) -> Assignment | None:
    """The trip's active coverage, or None — the one place `evaluate()` needs the actual
    row (driver info), not just whether it's covered.

    `active_list` is set by the board prefetch (OFFERED + CONFIRMED); off the board,
    `dispatch.selectors.confirmed_assignment` reads through `_monitored_trips`'s own
    `assignments` prefetch instead of issuing a fresh query per trip.
    """
    rows = getattr(trip, "active_list", None)
    if rows is not None:
        return next((a for a in rows if a.status == COVERAGE_CONFIRMED), None)
    return confirmed_assignment(trip)


def evaluate(trip: Reservation, cfg: DispatchAlertConfig, now) -> dict[str, str]:
    """The milestones this trip is currently failing → the tier of each."""
    pickup = trip.pickup_at
    if pickup is None:
        return {}
    minutes_to = (pickup - now).total_seconds() / 60
    hours_to = minutes_to / 60
    confirmed = _confirmed_assignment(trip)
    covered = confirmed is not None
    status = trip.trip_status
    out: dict[str, str] = {}

    if not covered:
        if hours_to <= cfg.unassigned_critical_hours:
            out[K.UNASSIGNED] = T.CRITICAL
        elif hours_to <= cfg.unassigned_warn_hours:
            out[K.UNASSIGNED] = T.WARNING

    # The en-route / arrived / driver-info milestones only make sense once someone is
    # covering the trip — an uncovered trip's real problem is the one above. En route and
    # arrived are minutes against the pickup clock, so a trip with no pickup time (whose
    # `pickup_at` is a 00:00 placeholder) is never late by them.
    timed = trip.pickup_time is not None
    if covered and timed and status not in EN_ROUTE_OR_BEYOND:
        if minutes_to <= cfg.otw_critical_minutes:
            out[K.NOT_ON_THE_WAY] = T.CRITICAL
        elif minutes_to <= cfg.otw_warn_minutes:
            out[K.NOT_ON_THE_WAY] = T.WARNING

    if covered and timed and status not in ARRIVED_OR_BEYOND:
        minutes_past = -minutes_to
        if minutes_past >= cfg.arrived_critical_minutes:
            out[K.NOT_ARRIVED] = T.CRITICAL
        elif minutes_past >= cfg.arrived_warn_minutes:
            out[K.NOT_ARRIVED] = T.WARNING

    # "Driver info missing" (APC-21) — a farmed-out trip's driver name/cell/vehicle,
    # which we don't hold a roster for. An in-house assignment already carries this
    # (Driver + Vehicle), so only a blank required field (e.g. a driver with no phone) bites.
    # Gated on ARRIVED_OR_BEYOND like NOT_ARRIVED: once the trip has happened, releasing
    # driver info to the customer is moot — without this a DONE trip that never got info
    # entered stays CRITICAL (pickup is in the past, so `hours_to` is always inside the
    # window) for as long as it's still inside the monitor's lookback window.
    if covered and status not in ARRIVED_OR_BEYOND and not driver_details_ready(confirmed, cfg):
        if hours_to <= cfg.driver_info_critical_hours:
            out[K.NO_DRIVER_INFO] = T.CRITICAL
        elif hours_to <= cfg.driver_info_warn_hours:
            out[K.NO_DRIVER_INFO] = T.WARNING

    # "Affiliate unacknowledged" (APC-20) — a manual-channel farmed-out trip's T-48h
    # confirmation still has no acknowledgement on file. Warning only (the client asked
    # for a nudge, not an escalation), and — same reasoning as the two checks above —
    # gated on EN_ROUTE_OR_BEYOND rather than ARRIVED_OR_BEYOND: once the affiliate is
    # visibly underway the formal ack is moot. GNET is excluded: no email/ack-link flow
    # ever queues one for a GNet vendor (`messaging.events.schedule_dates`),
    # so affiliate_confirmed_at can never be set for one — this would otherwise flag
    # every GNet trip as unacknowledged forever with no way to clear it.
    if (
        covered
        and not confirmed.is_in_house
        and confirmed.channel != Assignment.Channel.GNET
        and status not in EN_ROUTE_OR_BEYOND
        and confirmed.affiliate_confirmed_at is None
        and hours_to <= cfg.affiliate_unacked_warn_hours
    ):
        out[K.AFFILIATE_UNACKED] = T.WARNING

    return out


def _monitored_trips(cfg: DispatchAlertConfig, now) -> list[Reservation]:
    """Booked, uncancelled trips whose pickup is close enough that a milestone could bite.

    The window is derived from the widest threshold so raising `unassigned_warn_hours` (or
    `driver_info_warn_hours` / `affiliate_unacked_warn_hours`) to days-out still works.
    """
    lookahead = timedelta(
        hours=max(
            cfg.unassigned_warn_hours, cfg.driver_info_warn_hours, cfg.affiliate_unacked_warn_hours
        )
    ) + timedelta(days=1)
    lookback = timedelta(minutes=cfg.arrived_critical_minutes) + timedelta(days=1)
    return list(
        Reservation.objects.filter(
            lead__status=Lead.Status.BOOKED,
            pickup_date__range=((now - lookback).date(), (now + lookahead).date()),
        )
        .exclude(trip_status__in=CANCELLED_STATUSES)
        .exclude(lead__imported_history=True)
        .select_related("lead", "lead__contact")
        .prefetch_related(
            Prefetch(
                "assignments",
                queryset=Assignment.objects.select_related("vendor", "driver", "vehicle"),
            ),
            "dispatch_exceptions",
        )
    )


def _record(trip: Reservation, kind: str, tier: str, now) -> tuple[DispatchException, bool]:
    """Open the exception, or escalate / reopen an existing one. Returns (row, notify?)."""
    exc, created = DispatchException.objects.get_or_create(
        reservation=trip, kind=kind, defaults={"tier": tier, "opened_at": now}
    )
    reopened = False
    if not created and exc.resolved_at is not None:
        exc.resolved_at = None
        exc.opened_at = now
        reopened = True
    if not created:
        exc.tier = tier
        exc.save(update_fields=["tier", "resolved_at", "opened_at", "updated_at"])
    return exc, (created or reopened or exc.notified_tier != tier)


def _resolve_cleared(trip: Reservation, still_open: set[str], now) -> None:
    for exc in trip.dispatch_exceptions.all():
        if exc.resolved_at is None and exc.kind not in still_open:
            exc.resolved_at = now
            exc.save(update_fields=["resolved_at", "updated_at"])


def run_dispatch_monitor() -> int:
    """One monitor pass. Returns how many exceptions were newly raised or escalated."""
    cfg = DispatchAlertConfig.load()
    if not cfg.enabled:
        return 0
    now = timezone.now()

    to_notify: list[DispatchException] = []
    for trip in _monitored_trips(cfg, now):
        breaches = evaluate(trip, cfg, now)
        for kind, tier in breaches.items():
            exc, notify = _record(trip, kind, tier, now)
            if notify:
                to_notify.append(exc)
        _resolve_cleared(trip, set(breaches), now)

    if to_notify:
        _raise_alerts(cfg, to_notify, now)
    return len(to_notify)


# --- alerting -------------------------------------------------------------------------


def _line(exc: DispatchException) -> dict:
    trip = exc.reservation
    return {
        "quote_no": trip.lead.quote_no,
        "customer": trip.lead.contact.name,
        "kind": exc.get_kind_display(),
        "tier": exc.tier,
        # `pickup_at` is already trip-local; `|date` in the template would shift it to TIME_ZONE.
        "pickup": (
            f"{staff_datetime(trip.pickup_at, 'D M j,')} {trip.pickup_tz_abbrev}".strip()
            if trip.pickup_at
            else ""
        ),
        "trip_id": trip.pk,
    }


def _raise_alerts(cfg: DispatchAlertConfig, excs: list[DispatchException], now) -> None:
    critical = [e for e in excs if e.tier == T.CRITICAL]

    # (a) notification tray — one row per exception, on its lead
    for exc in excs:
        Notification.notify(
            exc.reservation.lead,
            Notification.Kind.DISPATCH_EXCEPTION,
            title=f"{exc.get_tier_display()}: {exc.get_kind_display()}",
            detail=(
                f"Trip #{exc.reservation_id} · {exc.reservation.lead.contact.name} · "
                f"pickup {trip_clock(exc.reservation.pickup_at, exc.reservation)}"
                if exc.reservation.pickup_at
                else f"Trip #{exc.reservation_id}"
            ),
        )

    # (b) email digest, through the "Dispatch exceptions alert" message row
    from apps.messaging import rendering, sender

    lines = [_line(e) for e in excs]
    n = len(excs)
    context = {
        "lines": lines,
        "critical_count": len(critical),
        "now": now,
        "company_name": settings.COMPANY_NAME,
        "board_url": f"{settings.PUBLIC_BASE_URL}/portal/dispatch/"
        if settings.PUBLIC_BASE_URL
        else "",
    }
    sender.send_report(
        "dispatch_alert",
        "dispatch_exceptions",
        context,
        {
            "report_time": staff_datetime(timezone.localtime(now), "D M j,"),
            "critical_mark": "CRITICAL: " if critical else "",
            "alert_summary": (
                f"{n} dispatch exception{'s' if n != 1 else ''} "
                f"need{'' if n != 1 else 's'} attention"
            ),
            "exceptions": rendering.counted(n, "exception"),
            "critical_note": f" ({len(critical)} CRITICAL)" if critical else "",
        },
    )

    # (c) SMS — critical tier only
    if critical and cfg.sms_list:
        _text_critical(cfg.sms_list, critical)

    stamp = timezone.now()
    for exc in excs:
        exc.notified_tier = exc.tier
        exc.save(update_fields=["notified_tier", "updated_at"])
    log.info("dispatch monitor: %d exception(s) alerted at %s", len(excs), stamp)


def _text_critical(numbers: list[str], critical: list[DispatchException]) -> None:
    from apps.integrations import podium

    body = f"APC dispatch: {len(critical)} CRITICAL exception(s)."
    for exc in critical[:5]:
        who = exc.reservation.lead.contact.name
        body += f"\n• #{exc.reservation_id} {exc.get_kind_display()}: {who}"
    for number in numbers:
        try:
            podium.send_message(identifier=number, body=body, channel_type="phone", internal=True)
        except Exception:
            log.exception("dispatch monitor: SMS to %s failed", number)
