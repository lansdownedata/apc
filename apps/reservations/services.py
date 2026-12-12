"""Reservation-level services — trip-sheet rendering + trip-status transitions.

The trip sheet is one shared shape (`trip_sheet_context`) rendered two ways: the public
acknowledgement pages (`components/trip_sheet.html`) and the plain-text `{trip_sheet}` /
`{trip_routing}` touch-point vars (`trip_sheet_text`).

`templates/email/vendor_offer.{txt,html}` deliberately stays on its own shape and is NOT
built on this (the 2026-09-04 spec assumed it would be — it shouldn't). Two reasons, both
regressions if it were forced onto this: its payout is the *offer's* (`assignment.payout`
on an OFFERED row), where this helper reads the *confirmed* assignment and would render
blank mid-offer; and it carries per-stop verified-flight detail — scheduled/actual time,
zone, terminal — that an offer needs and a summary sheet doesn't reduce to. What the two
do share is that detail's shape, so `flight_line()` below is the seam, not the template.
The offer templates still assemble that detail inline (they interleave it with each stop's
address, which this flat list can't express) — change one and change the other.
"""

from __future__ import annotations

import logging
from datetime import datetime
from decimal import Decimal

from django.db import transaction
from django.db.models import F, Prefetch
from django.utils import timezone as dj_timezone

from apps.audit.explicit import record_update

from .models import Flight, FlightDirection, Reservation, Stop, TripStatusEvent, round_to_dime

logger = logging.getLogger(__name__)


def solve_rate_from_cost(reservation: Reservation) -> Decimal | None:
    """The rate that prices `reservation` at its affiliate cost over its cost ratio.

    Returns the rate rather than saving it — the caller decides when to persist, and the
    editor's preview calls this too so what an agent sees is exactly what gets applied.

    `None` when there is nothing to solve: no cost, no ratio, or no billable hours (an
    hourly trip with neither an override nor a rate-card minimum divides by zero).

    Rounding lands on the rate, not the derived total, which keeps it idempotent —
    re-applying to a saved trip returns the same number instead of walking the price up a
    dime at a time. For a transfer (`billed_hours == 1`) the rate *is* the total.

    The price is spread over the travel and garage hours too, since they are charged at the
    same rate (APC-142); without billed hours there is still nothing to solve.
    """
    target = reservation.target_price
    if target <= 0 or reservation.billed_hours <= 0:
        return None
    return round_to_dime(target / (reservation.billed_hours + reservation.positioning_hours))


def is_wedding_trip(reservation: Reservation) -> bool:
    """A trip whose service type is the wedding one, or a legacy leg the retired wedding
    builder generated (`apps.public.services.WEDDING_SERVICE_NAME`). The single gate for "is this a
    wedding" — the T-7d touch-point (APC-18) and the workspace's day-of-details card both
    need it, and drifting between two copies would mean scheduling a message for a trip
    the screen doesn't think is a wedding, or the reverse.
    """
    from apps.public.services import WEDDING_SERVICE_NAME

    if reservation.source_leg_id:
        return True
    st = reservation.service_type
    return bool(st and st.name.strip().lower() == WEDDING_SERVICE_NAME.lower())


def is_order_keyed(reservation: Reservation, cache: dict | None = None) -> bool:
    """A trip confirmed through its order's own link, by the billing contact, with the fee
    acknowledgment: a wedding's (APC-94), or any held order's (APC-95, a booked card order
    with a cleaning-fee vehicle). The one decision the 72h notice and the T-24h chase list
    share. `cache` (lead id -> held) reads each order once; an `order_held` annotation on
    the trip (see `apps.reservations.reports`) spares the trip read entirely."""
    from apps.payments import holds

    if is_wedding_trip(reservation):
        return True
    if cache is not None and reservation.lead_id in cache:
        return cache[reservation.lead_id]
    held = holds.eligible(reservation.lead, has_held_trip=getattr(reservation, "order_held", None))
    if cache is not None:
        cache[reservation.lead_id] = held
    return held


def flight_line(stop: Stop) -> str:
    """One stop's flight detail, as far as it's verified: `"UA 123 · arr 7:30 PM EDT ·
    Terminal C"`, falling back to just the label when nothing has been looked up yet.
    Blank for a stop with no flight at all.

    A cancelled / diverted / incident flight says so *instead of* a time: its
    `scheduled_at` survives the cancellation, so rendering the time would tell an
    affiliate to go meet a plane that isn't coming. Same rule the pill follows.

    The shape the affiliate offer email has carried since the flight-verification work
    (2026-08-29) — an affiliate meeting a plane needs the time and terminal, not just a
    flight number. Shared so the T-48h confirmation sheet says the same thing the offer
    did; the offer email's own templates render it inline and stay as they are.

    Times come from the *airport's* zone via `Flight.time_local` / `tz_abbr`, never the
    trip's and never the viewer's — a DCA→LAX leg's flight clock is LA's, not the trip's.
    """
    label = stop.flight_label
    if not label:
        return ""
    flight = stop.flight if stop.flight_id else None
    if flight is None:
        return label
    parts = [label]
    if flight.pill_state == "cancelled":
        parts.append("Diverted" if flight.status == Flight.Status.DIVERTED else "Cancelled")
    elif flight.best_at:
        verb = "dep" if stop.flight_direction == FlightDirection.DEPARTURE else "arr"
        parts.append(f"{verb} {flight.time_local} {flight.tz_abbr}".strip())
        if flight.terminal:
            parts.append(f"Terminal {flight.terminal}")
    return " · ".join(parts)


# What a trip sheet reads off each stop (`Reservation.ordered_stops`' joins).
_SHEET_STOP_JOINS = ("airline", "airport", "flight", "flight__airport", "flight__airline")


def sheet_stops(lookup: str = "stops") -> Prefetch:
    """Prefetch a trip's stops with everything its trip sheet reads, so
    `trip_sheet_context` renders a batch of trips without a query per trip."""
    return Prefetch(
        lookup, queryset=Stop.objects.select_related(*_SHEET_STOP_JOINS).order_by("sequence")
    )


def wedding_day_group(lead, day) -> list[Reservation]:
    """A wedding order's live trips on one local pickup date, in running order (APC-94).
    The wedding's confirmation covers only its own order; `trip_day_group` covers the rest
    of the booker's day."""
    from apps.dispatch.selectors import CANCELLED_STATUSES
    from apps.leads.models import Lead

    return list(
        Reservation.objects.filter(lead=lead, lead__status=Lead.Status.BOOKED, pickup_date=day)
        .exclude(trip_status__in=CANCELLED_STATUSES)
        .select_related("lead", "lead__contact", "vehicle", "service_type")
        .prefetch_related(sheet_stops())
        .order_by(F("pickup_time").asc(nulls_first=True), "pk")
    )


def trip_day_group(contact, day) -> list[Reservation]:
    """Every live trip this customer has on one local pickup date, in running order.

    Deliberately keyed on the contact rather than the lead: a customer with two separate
    bookings on the same day gets one confirmation covering both (APC-19). Cancelled trips
    and trips on an unbooked order are not something to confirm, so they drop out.
    """
    from apps.dispatch.selectors import CANCELLED_STATUSES
    from apps.leads.models import Lead

    return list(
        Reservation.objects.filter(
            lead__contact=contact, lead__status=Lead.Status.BOOKED, pickup_date=day
        )
        .exclude(trip_status__in=CANCELLED_STATUSES)
        .select_related("lead", "lead__contact", "vehicle", "service_type")
        .prefetch_related(sheet_stops())
        .order_by(F("pickup_time").asc(nulls_first=True), "pk")
    )


def confirm_trip_day(trips) -> int:
    """Stamp the customer's acknowledgement on every not-yet-confirmed trip in a day group.

    Idempotent: an already-confirmed trip keeps its original timestamp, so re-opening the
    link never rewrites when the customer actually acknowledged. Returns the number stamped.
    """
    pending = [t.pk for t in trips if t.customer_confirmed_at is None]
    if not pending:
        return 0
    now = dj_timezone.now()
    stamped = Reservation.objects.filter(pk__in=pending, customer_confirmed_at__isnull=True).update(
        customer_confirmed_at=now, updated_at=now
    )
    if stamped:
        # Which trips this call won: a racing call stamps its own `now`, so only ours match.
        won = set(
            Reservation.objects.filter(pk__in=pending, customer_confirmed_at=now).values_list(
                "pk", flat=True
            )
        )
        for trip in trips:
            if trip.pk in won:
                record_update(trip, customer_confirmed_at=now)
    return stamped


def route_text(stops: list[Stop]) -> list[str]:
    """The route as text, one entry per stop with an address: the two ends read as their
    address (the arrows already say where the trip starts and ends), a stop between says
    what it is first, "Drop-off: 1200 K St" (APC-143)."""
    last = len(stops) - 1
    return [
        s.address if i in (0, last) else f"{s.get_stop_type_display()}: {s.address}"
        for i, s in enumerate(stops)
        if s.address
    ]


def trip_sheet_context(reservation: Reservation, *, affiliate: bool = False) -> dict:
    """The one trip-sheet shape. Times render in the trip's own timezone with its
    abbreviation (CLAUDE.md rules), never the viewer's. ``affiliate`` adds the payout row.
    """
    pickup_at = reservation.pickup_at
    # A caller that prefetched `sheet_stops()` pays no query here; anyone else gets the
    # same joined, ordered read.
    if "stops" in getattr(reservation, "_prefetched_objects_cache", {}):
        stops = list(reservation.stops.all())
    else:
        stops = list(reservation.ordered_stops)
    lead = reservation.lead
    ctx: dict = {
        "quote_no": lead.quote_no,
        "pickup_date": f"{pickup_at:%A, %B %-d, %Y}" if pickup_at else "",
        "pickup_time": (
            f"{pickup_at:%-I:%M %p} {reservation.pickup_tz_label}".strip()
            if pickup_at and reservation.pickup_time is not None
            else ""
        ),
        "routing": route_text(stops),
        "passengers": reservation.passengers,
        "vehicle": (
            (reservation.vehicle.name if reservation.vehicle else "")
            or (reservation.service_type.name if reservation.service_type else "")
        ),
        # Pre-rendered per stop so the HTML partial and the plain-text build read the
        # same strings rather than each assembling flight detail their own way.
        "flight_lines": [line for s in stops if (line := flight_line(s))],
    }
    if affiliate:
        from apps.dispatch.selectors import confirmed_assignment

        confirmed = confirmed_assignment(reservation)
        ctx["payout"] = f"${confirmed.payout:,.2f}" if confirmed else ""
    return ctx


def trip_sheet_text(reservation: Reservation) -> str:
    """Plain-text trip sheet for the SMS/email `{trip_sheet}` variable."""
    ctx = trip_sheet_context(reservation)
    lines = [f"Trip {ctx['quote_no']}"]
    if ctx["pickup_date"]:
        when = ctx["pickup_date"]
        if ctx["pickup_time"]:
            when = f"{when} at {ctx['pickup_time']}"
        lines.append(f"  {when}")
    if ctx["routing"]:
        lines.append(f"  Route: {' → '.join(ctx['routing'])}")
    lines.append(f"  Passengers: {ctx['passengers']}")
    if ctx["vehicle"]:
        lines.append(f"  Vehicle: {ctx['vehicle']}")
    for line in ctx["flight_lines"]:
        lines.append(f"  Flight: {line}")
    return "\n".join(lines)


def sheet_signature(reservation: Reservation) -> tuple:
    """What the customer and the affiliate confirm about a trip (MSG-05): its pickup, its
    route (stop types and addresses in order, the middle stops' times, each stop's flight), its
    vehicle and its head count. A change to any of it re-sends the trip's messages and asks
    both to confirm again (`messaging.events.reschedule_trip`). Price, extras, notes and the
    named passengers are not part of it. The two end stops' times are left out: they mirror
    the trip's pickup (already here) and its drop-off, and the editor fills them in on a
    trip saved without them, which is no change. One query."""
    stops = list(
        reservation.stops.order_by("sequence").values_list(
            "stop_type",
            "address",
            "scheduled_time",
            "airport_id",
            "airline_id",
            "flight_number",
            "flight_direction",
        )
    )
    route = tuple(
        (kind, address, at if 0 < i < len(stops) - 1 else None, *flight)
        for i, (kind, address, at, *flight) in enumerate(stops)
    )
    return (
        reservation.pickup_date,
        reservation.pickup_time,
        reservation.vehicle_id,
        reservation.passengers,
        route,
    )


# Trip statuses that are message events of their own (`status_<status>`).
_STATUS_EVENTS = frozenset(
    {
        Reservation.TripStatus.DISPATCHED,
        Reservation.TripStatus.ON_THE_WAY,
        Reservation.TripStatus.ARRIVED,
    }
)


def initial_status(lead) -> str:
    """The status a new trip on `lead` starts at: Unassigned once booked, else Pending."""
    if lead.status == lead.Status.BOOKED:
        return Reservation.TripStatus.UNASSIGNED
    return Reservation.TripStatus.PENDING


_CIRCLING_CLEARED_BY = (Reservation.TripStatus.CUSTOMER_IN_CAR, Reservation.TripStatus.DONE)
_CIRCLING_ALLOWED_AT = (Reservation.TripStatus.ON_THE_WAY, Reservation.TripStatus.ARRIVED)


def circling_is_over(trip: Reservation) -> bool:
    """True when the trip is past the point where circling can apply (the notice clears here)."""
    from apps.dispatch.selectors import CANCELLED_STATUSES

    return trip.trip_status in _CIRCLING_CLEARED_BY or trip.trip_status in CANCELLED_STATUSES


def set_circling(trip: Reservation, *, on: bool, source: str, user=None) -> None:
    """Raise or clear the circling notice: the driver is at pickup but has to keep moving.

    Turning it on is only legal while the trip is On the way or Arrived, and keeps the
    original time and source if it is already on. Turning it off blanks all three fields.
    """
    if on:
        if trip.trip_status not in _CIRCLING_ALLOWED_AT:
            raise ValueError("Circling can only be set while the trip is on the way or arrived.")
        if trip.circling_at is not None:
            return
        trip.circling_at = dj_timezone.now()
        trip.circling_source = source
        trip.circling_by = user
    else:
        if trip.circling_at is None and not trip.circling_source and trip.circling_by_id is None:
            return
        trip.circling_at = None
        trip.circling_source = ""
        trip.circling_by = None
    trip.save(update_fields=["circling_at", "circling_source", "circling_by", "updated_at"])


def set_trip_status(
    reservation: Reservation,
    status: str,
    *,
    user=None,
    source: str = TripStatusEvent.Source.MANUAL,
    emit: bool = True,
    assignment=None,
) -> TripStatusEvent | None:
    """Write a trip status, log the transition, and fire its message events.

    The single seam every status change routes through (LA webhook + the dispatch drawer),
    so the trip's message events have one home: the status itself (Dispatched, On the way,
    Arrived), the trip entering a cancelled status, the trip done; then the rows that wait
    for dispatch are brought up to date; a farmed-in trip reports the status to GNet.
    Returns the event, or None when the status is unchanged.

    The row is re-read under `select_for_update` so two dispatchers acting at once compare
    against what is stored, not what each of them loaded; the result is copied back onto
    ``reservation``. ``emit`` False skips only the message events (a caller that emits its
    own, as the order cancel does); everything else still happens.
    """
    from apps.dispatch.selectors import CANCELLED_STATUSES
    from apps.messaging import events

    with transaction.atomic():
        locked = Reservation.objects.select_for_update().get(pk=reservation.pk)
        reservation.trip_status = locked.trip_status
        if locked.trip_status == status:
            return None
        was_cancelled = locked.trip_status in CANCELLED_STATUSES
        locked.trip_status = status
        locked.save(update_fields=["trip_status", "updated_at"])
        if status not in _CIRCLING_ALLOWED_AT:
            # Circling only means something On The Way or Arrived: any other status
            # (moved on, moved back, sent back, cancelled) clears the notice.
            set_circling(locked, on=False, source="")
        for field in ("trip_status", "circling_at", "circling_source", "circling_by_id"):
            setattr(reservation, field, getattr(locked, field))
        event = TripStatusEvent.objects.create(
            reservation=reservation,
            status=status,
            source=source,
            changed_by=user,
            assignment=assignment,
        )
    lead = reservation.lead
    if emit:
        if status in _STATUS_EVENTS:
            events.emit(f"status_{status}", lead, reservation)
        if status in CANCELLED_STATUSES and not was_cancelled:
            events.emit("trip_cancelled", lead, reservation)
        if status == Reservation.TripStatus.DONE:
            events.emit("trip_done", lead, reservation)
    events.sync_waiting(reservation)
    if status == Reservation.TripStatus.DONE:
        # APC-58: a Done trip enters the post-trip workflow now, not on the next tick.
        from apps.tasks.services import sync

        sync(reservation.lead)
    # APC-135: a farmed-in trip reports the status back to GNet. Imported here: at module
    # level it cycles through apps.integrations.gnet -> apps.dispatch.models. A report that
    # fails to queue never undoes the status (the order cancel has already refunded). A
    # failed enqueue leaves no push row, so there is nothing on the request to retry: the
    # log line below is the only trace.
    from apps.dispatch import farm_in_push

    try:
        farm_in_push.after_trip_status(reservation, status)
    except Exception:  # noqa: BLE001 - a status write must never fail on its GNet report
        logger.exception("farm-in: %s push for trip %s failed to queue", status, reservation.pk)
    return event


_CANCEL_STATUSES = (
    Reservation.TripStatus.CANCELLED,
    Reservation.TripStatus.LATE_CANCEL,
    Reservation.TripStatus.NO_SHOW,
)


def record_cancellation(
    trip: Reservation,
    status: str,
    *,
    reason: str,
    covid: bool = False,
    user=None,
    emit: bool = True,
    at: datetime | None = None,
) -> TripStatusEvent | None:
    """Cancel a trip as Cancelled, Late Cancel or No Show, saying why, who and when.

    The one writer of the cancel fields. The reason is required; COVID-19 only qualifies a
    plain cancel (a late cancel or no-show is chargeable, whatever the cause). A plain
    cancel is final: its money has gone back, and a late cancel or no-show would claim it.
    The status goes through `set_trip_status` (``emit`` passed on), so every cancel leaves
    a `TripStatusEvent`. Repeating the trip's current cancel status changes nothing and
    returns None. ``at`` is the moment to record (now by default): a cancellation of several
    trips and the order's greeters stamps them all with one moment.
    """
    reason = (reason or "").strip()
    if status not in _CANCEL_STATUSES:
        raise ValueError("Pick Cancelled, Late cancel or No show.")
    if not reason:
        raise ValueError("Give a reason.")
    if covid and status != Reservation.TripStatus.CANCELLED:
        raise ValueError("COVID-19 only applies to a plain cancellation.")
    with transaction.atomic():
        locked = Reservation.objects.select_for_update().get(pk=trip.pk)
        if locked.trip_status == Reservation.TripStatus.CANCELLED and status != locked.trip_status:
            raise ValueError("This trip is already cancelled.")
        if locked.trip_status == status:
            # Already so: the first cancel's reason, who and when stand.
            return None
        locked.cancel_reason = reason[:255]
        locked.cancel_covid = covid
        locked.cancelled_at = at or dj_timezone.now()
        locked.cancelled_by = user
        fields = ["cancel_reason", "cancel_covid", "cancelled_at", "cancelled_by"]
        locked.save(update_fields=[*fields, "updated_at"])
        for field in ("cancel_reason", "cancel_covid", "cancelled_at", "cancelled_by_id"):
            setattr(trip, field, getattr(locked, field))
        return set_trip_status(trip, status, user=user, emit=emit)


def record_restoration(
    trip: Reservation, *, status: str | None = None, user=None
) -> TripStatusEvent | None:
    """Bring a plainly cancelled trip back, saying who and when: the reverse of
    `record_cancellation`, and the one writer that clears the cancel fields.

    Only a Cancelled trip: a late cancel or no-show is chargeable and keeps its status.
    The trip returns to ``status``, by default the one a new trip on its order starts at
    (Unassigned on a booked order: the cancel let its coverage go, so no later status
    would be true). The status goes through `set_trip_status`, so the restore leaves a
    `TripStatusEvent`; Unassigned and Pending fire no message and report nothing to GNet.
    Raises ValueError when the trip is not Cancelled (a second restore finds it live)."""
    with transaction.atomic():
        locked = Reservation.objects.select_for_update().get(pk=trip.pk)
        if locked.trip_status != Reservation.TripStatus.CANCELLED:
            raise ValueError("This trip is not cancelled.")
        locked.cancel_reason = ""
        locked.cancel_covid = False
        locked.cancelled_at = None
        locked.cancelled_by = None
        locked.restored_at = dj_timezone.now()
        locked.restored_by = user
        fields = [
            "cancel_reason",
            "cancel_covid",
            "cancelled_at",
            "cancelled_by",
            "restored_at",
            "restored_by",
        ]
        locked.save(update_fields=[*fields, "updated_at"])
        for field in ("cancel_reason", "cancel_covid", "cancelled_at", "cancelled_by_id"):
            setattr(trip, field, getattr(locked, field))
        trip.restored_at, trip.restored_by_id = locked.restored_at, locked.restored_by_id
        return set_trip_status(trip, status or initial_status(trip.lead), user=user)


# --- trip window -----------------------------------------------------------------------


def derive_dropoff(
    pickup_date, pickup_time, *, billed_hours, drive_seconds: int | None, zone: str = ""
) -> tuple | None:
    """When a trip ends: pickup + whichever is longer, the billed minimum or the drive.

    The minimum is what the customer is charged for; the drive is how long the vehicle is
    actually gone. Quoting the shorter of the two would put an end time on the sheet that
    the vehicle cannot make. Returns None when there is nothing to derive from — a blank
    pickup, or neither a minimum nor a drive time — rather than an end equal to the start.

    With the trip's `zone` the span is added in real time (through UTC), so a trip across
    a DST change ends when the hours have actually run; without it, on the wall clock.
    """
    from datetime import UTC, datetime, timedelta
    from zoneinfo import ZoneInfo

    if not (pickup_date and pickup_time):
        return None
    minimum = timedelta(hours=float(billed_hours or 0))
    drive = timedelta(seconds=drive_seconds or 0)
    span = max(minimum, drive)
    if not span:
        return None
    if zone:
        tz = ZoneInfo(zone)
        start = datetime.combine(pickup_date, pickup_time, tzinfo=tz)
        end = (start.astimezone(UTC) + span).astimezone(tz)
    else:
        end = datetime.combine(pickup_date, pickup_time) + span
    return end.date(), end.time()


def reservation_drive_seconds(reservation) -> int | None:
    """Drive time across a reservation's own route, or None when we cannot say.

    Endpoint to endpoint: intermediate stops add dwell time we do not model, and a wedding
    run's ends are the two the customer actually named. A stop with no coordinates — a
    "Getting-ready location" we have not confirmed yet — yields None, which falls the
    caller back to the billed minimum.
    """
    from apps.integrations import geocoding

    stops = list(reservation.stops.order_by("sequence"))
    if len(stops) < 2:
        return None
    first, last = stops[0], stops[-1]
    return geocoding.drive_seconds(first.latitude, first.longitude, last.latitude, last.longitude)
