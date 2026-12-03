"""Missing driver details report (spec 2026-12-02 §8.4): confirmed affiliate coverage whose
required driver details are not on file yet, one row per trip. A trip whose pickup has
passed is not listed: it is no longer something dispatch can still fix in time."""

from __future__ import annotations

from datetime import datetime, timedelta

from django.db.models import Exists, OuterRef, Prefetch
from django.urls import reverse
from django.utils import timezone
from django.utils.http import urlencode

from apps.core.templatetags.phone_filters import phone_display
from apps.core.templatetags.time_filters import trip_clock_tz
from apps.leads.models import Lead
from apps.payments.reports import default_order, pickup_cell
from apps.reports.format import money
from apps.reports.ranges import DateRange
from apps.reports.registry import Card, Column, Row
from apps.reservations.models import Reservation

from .models import Assignment, DispatchAlertConfig, DispatchException
from .selectors import CANCELLED_STATUSES, confirmed_assignment
from .services import driver_details_ready

MISSING_DRIVER_COLUMNS = (
    Column("affiliate", "Affiliate", visible=True),
    Column("pickup", "Pickup", visible=True),
    Column("order", "Order", visible=True),
    Column("time_to_pickup", "Time to pickup", visible=True),
    Column("affiliate_email", "Affiliate email"),
    Column("accepted_at", "Accepted at"),
    Column("payout", "Payout"),
    Column("customer", "Customer"),
    Column("last_alert", "Last alert sent"),
)

URGENT_HOURS = 24
SOON_HOURS = 48
UNDER_24 = "Under 24 hours"
UNDER_48 = "24 to 48 hours"
LATER = "Later"


def _plural(n: int, unit: str) -> str:
    return f"{n} {unit}" if n == 1 else f"{n} {unit}s"


def time_to_pickup(hours: float) -> str:
    """ "45 min", "5 hrs", "1 day 6 hrs": the whole units still left, rounded down."""
    minutes = int(hours * 60)
    if minutes < 60:
        return f"{max(minutes, 1)} min"
    whole_hours = minutes // 60
    if whole_hours < 24:
        return _plural(whole_hours, "hr")
    days, rest = divmod(whole_hours, 24)
    return _plural(days, "day") + (f" {_plural(rest, 'hr')}" if rest else "")


def _bucket(hours: float) -> tuple[str, str]:
    if hours < URGENT_HOURS:
        return UNDER_24, "danger"
    if hours < SOON_HOURS:
        return UNDER_48, "warn"
    return LATER, "quiet"


def _order_cell(trip: Reservation) -> str:
    vehicle = trip.vehicle.name if trip.vehicle else "No vehicle"
    return f"{trip.lead.quote_no} · {vehicle} · {_plural(trip.passengers, 'passenger')}"


def _affiliate_cell(name: str, phone: str) -> str:
    return f"{name} · {phone}" if phone else name


def _customer(lead: Lead) -> str:
    company = lead.contact.company
    return company.name if company else lead.contact.name


def _last_alert(trip: Reservation) -> str:
    """When the monitor raised this trip's driver-info exception and told staff, else None.
    The open one wins, else the latest opened, whatever order the prefetch returns.

    `opened_at` is the only alert time the exception keeps: an escalation re-notifies but
    stamps nothing, so this is the first alert of the current breach."""
    alerted = [
        exc
        for exc in trip.dispatch_exceptions.all()
        if exc.kind == DispatchException.Kind.NO_DRIVER_INFO and exc.notified_tier
    ]
    if not alerted:
        return "None"
    latest = max(alerted, key=lambda exc: (exc.resolved_at is None, exc.opened_at))
    return trip_clock_tz(latest.opened_at, trip)


def _row(trip: Reservation, assignment: Assignment, hours: float) -> Row:
    bucket, tone = _bucket(hours)
    problem = tone == "danger"
    accepted = assignment.resolved_at or assignment.offer_accepted_at
    vendor = assignment.vendor
    phone = phone_display(vendor.phone)
    params = {"day": trip.pickup_date.isoformat(), "trip": trip.pk}
    return Row(
        id=f"trip-{trip.pk}",
        cells={
            "affiliate": _affiliate_cell(vendor.name, phone),
            "pickup": pickup_cell(trip),
            "order": _order_cell(trip),
            "time_to_pickup": time_to_pickup(hours),
            "affiliate_email": vendor.email,
            "accepted_at": trip_clock_tz(accepted, trip),
            "payout": money(assignment.payout, cents=True),
            "customer": _customer(trip.lead),
            "last_alert": _last_alert(trip),
        },
        sort={
            "order": trip.pk,
            "pickup": trip.pickup_at,
            "time_to_pickup": hours,
            "affiliate": vendor.name,
            "phone": phone,
        },
        tags=frozenset({"problem" if problem else "ok"}),
        problem=problem,
        tone=tone,
        status=bucket,
        pickup_date=trip.pickup_date,
        # Past pickups are never listed, and a west-coast local date can trail the business
        # date without being late, so nothing here is overdue.
        overdue=False,
        # The board shows that day and `openLinkedTrip()` (app.js) opens the trip's drawer.
        url=f"{reverse('dispatch_board')}?{urlencode(params)}",
    )


def missing_driver_rows(rng: DateRange, now: datetime) -> list[Row]:
    """One row per upcoming trip whose confirmed affiliate has not given the required
    driver details (the rule the dispatch monitor uses), soonest pickup first."""
    today = timezone.localdate(now)
    config = DispatchAlertConfig.load()
    trips = (
        Reservation.objects.filter(
            lead__status=Lead.Status.BOOKED,
            pickup_date__isnull=False,
            # One day of slack either side of "now": the trip's own zone decides the rest.
            pickup_date__gte=today - timedelta(days=1),
        )
        .filter(
            Exists(
                Assignment.objects.filter(
                    reservation=OuterRef("pk"), status=Assignment.Status.CONFIRMED
                )
            )
        )
        .exclude(trip_status__in=CANCELLED_STATUSES)
        .select_related("lead__contact__company", "vehicle")
        .prefetch_related(
            "dispatch_exceptions",
            Prefetch(
                "assignments",
                queryset=Assignment.objects.select_related("vendor", "driver", "vehicle"),
            ),
        )
    )
    rows = []
    for trip in trips:
        assignment = confirmed_assignment(trip)
        if assignment is None or assignment.is_in_house:
            continue
        if driver_details_ready(assignment, config):
            continue
        pickup = trip.pickup_at
        if pickup is None or pickup <= now:
            continue
        if not rng.contains(trip.pickup_date, today):
            continue
        rows.append(_row(trip, assignment, (pickup - now).total_seconds() / 3600))
    rows.sort(key=default_order)
    return rows


def _next_text(row: Row) -> str:
    parts = [row.sort["affiliate"], row.cells["pickup"], row.sort["phone"]]
    return " · ".join(p for p in parts if p)


def missing_driver_card(rows: list[Row], rng: DateRange, now: datetime) -> Card:
    """The dashboard card: trips inside a day with no driver, the total, the soonest."""
    ordered = sorted(rows, key=default_order)
    counts = {UNDER_24: 0, UNDER_48: 0, LATER: 0}
    for row in ordered:
        counts[row.status] += 1
    urgent = counts[UNDER_24]
    first = ordered[0] if ordered else None
    return Card(
        big=str(urgent),
        big_label=(
            "trip within 24 hours has no driver"
            if urgent == 1
            else "trips within 24 hours have no driver"
        ),
        stat_value=str(len(ordered)),
        stat_text="without a driver in these dates",
        tone="danger" if urgent else "warn" if ordered else "ok",
        next=_next_text(first) if first else "",
        visual={
            "kind": "buckets",
            "buckets": [
                {"label": UNDER_24, "value": counts[UNDER_24], "tone": "danger"},
                {"label": UNDER_48, "value": counts[UNDER_48], "tone": "warn"},
                {"label": LATER, "value": counts[LATER], "tone": "quiet"},
            ],
        },
        rows=ordered[:3],
    )
