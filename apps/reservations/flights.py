"""Flight verification service (spec 2026-08-29 §6).

`lookup` is the only path to the aviationstack cache: it validates, serves a cached row
while its re-check window is open, otherwise routes to the endpoint the date allows and
upserts the answer. Nothing is cached when the provider errors. `link_flights` derives a
stop's link to that cache on every save.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from datetime import date, time

from django.utils import timezone

from apps.addresses.models import Airline, Airport
from apps.integrations import aviationstack

from .models import LIVE_PHASE_DAYS, Flight, FlightDirection, Stop, today_at

log = logging.getLogger(__name__)

# Which endpoint answers which day, from probes on the client's key: /v1/flights is unusable
# on this plan (403 function_access_restricted, 2026-08-29); /v1/timetable is the day-of
# source; /v1/flightsFuture refused anything inside 7 days on 2026-08-29 but answered 1 and
# 2 days out on 2026-12-05 (UA 919 into IAD, 15:30), so it now covers tomorrow onward.
# `models.LIVE_PHASE_DAYS = 0` draws that line; there are no gap days left.

# 3-char codes only. Small fields carry local idents like "07FA" in `Airport.iata`; the API
# cannot look those up, and the factory's "T00"-style codes must still pass in tests.
_IATA_RE = re.compile(r"^[A-Z0-9]{3}$")

_KEY_FIELDS = ("airport_id", "airline_id", "flight_number", "flight_direction")


class FlightLookupError(ValueError):
    """Refused before any call: `code` ∈ no_iata · no_timezone · past_date."""

    def __init__(self, code: str, message: str):
        self.code = code
        self.message = message
        super().__init__(message)


def _other_airport_name(iata: str, icao: str = "") -> str:
    """Resolve the far-end airport's name from our own `addresses.Airport` table (3,637 rows
    since the 2026-08-29 global expansion for name resolution).

    Neither aviationstack endpoint ever sends an airport-name field (final review #1) — this
    is only ever reached when a call actually returned an airport code, never per render.

    Resolved by ICAO first: the global expansion introduced 16 duplicate IATA codes because
    the curated US rows put a local ident in `iata` for small fields (see `Airport`'s own
    docstring) — `iata` alone is not a safe key any more, and both aviationstack endpoints
    send `icaoCode` beside `iataCode` in every payload captured (task-3R-brief.md), so ICAO
    (globally unique) is tried first, one indexed query. Falls back to IATA only when there
    is no ICAO to try or it matches nothing we hold (a foreign airport outside our table) —
    on that fallback, a row with `has_scheduled_service` is preferred, which alone resolves 9
    of the 16 collisions (a live/military-field pair sharing a code); the remaining 7, where
    both rows have scheduled service (e.g. SAW: Istanbul Sabiha Gökçen vs. Marquette/Sawyer),
    need the ICAO match to disambiguate correctly.

    Blank when neither code is on file at all."""
    if icao:
        name = Airport.objects.filter(icao=icao).values_list("name", flat=True).first()
        if name:
            return name
    if not iata:
        return ""
    return (
        Airport.objects.filter(iata=iata)
        .order_by("-has_scheduled_service")
        .values_list("name", flat=True)
        .first()
        or ""
    )


def _keep(new: str, old: str) -> str:
    """A blank on a refresh means "not reported," never "erase" (final review #2) — timetable
    frequently sends null terminal/gate and no airport-name field at all, and overwriting a
    richer flightsFuture-sourced row with those blanks would drop detail a dispatcher already
    had. `old` is only ever the previously cached value, so there's nothing to keep on a
    first-ever lookup."""
    return new or old


def link_flights(
    stops: list[dict], pickup_date: date | None, *, dropoff_date: date | None = None
) -> None:
    """Set `flight_id` on each parsed stop dict from the cache — one query per save.

    A stop links when a cached row exists for its (airline, number, trip date, airport,
    direction). Editing any of those drops the link, so a verified stop stays verified
    across unrelated edits and reads as unverified the moment its flight changes.

    The trip date is the pickup's, except for a departure at the drop-off (the last
    stop), which flies on `dropoff_date` (`Reservation.dropoff_day`) when given.
    """
    for stop in stops:
        stop["flight_id"] = None
    keyed = [s for s in stops if all(s.get(f) for f in _KEY_FIELDS)]
    if pickup_date is None or not keyed:
        return
    last = stops[-1]

    def day(stop: dict) -> date:
        departs_at_dropoff = stop is last and stop["flight_direction"] == FlightDirection.DEPARTURE
        return (dropoff_date or pickup_date) if departs_at_dropoff else pickup_date

    rows = Flight.objects.filter(
        flight_date__in={day(s) for s in keyed}, airport_id__in={s["airport_id"] for s in keyed}
    ).values_list("pk", "airline_id", "flight_number", "airport_id", "direction", "flight_date")
    index = {(air, num, apt, dirn, on): pk for pk, air, num, apt, dirn, on in rows}
    for stop in keyed:
        key = (
            stop["airline_id"],
            stop["flight_number"],
            stop["airport_id"],
            stop["flight_direction"],
            day(stop),
        )
        stop["flight_id"] = index.get(key)


def link_stop(stop_id: int, flight: Flight) -> None:
    """Link one saved stop to the flight just verified — the drawer's own save path, since
    it has none through the editor (dispatch gap fix, 2026-08-29). Only called when the
    request carried a `stop` id; the editor's payload never does.

    Never raises and never fails the request it's called from: the lookup already
    succeeded and its pill is valid regardless of this write. A stop that no longer
    matches what was verified — most likely a stale drawer (the editor saves stops by
    delete-and-recreate, so ids churn on every save), possibly a forged id — is logged and
    skipped rather than linking an arbitrary stop to an arbitrary flight.
    """
    stop = Stop.objects.select_related("reservation").filter(pk=stop_id).first()
    if stop is None:
        log.warning("flight_verify: stop %s not found — not linking", stop_id)
        return
    if (
        stop.airport_id != flight.airport_id
        or stop.airline_id != flight.airline_id
        or stop.flight_number != flight.flight_number
        or stop.flight_direction != flight.direction
        or stop.flight_lookup_date != flight.flight_date
    ):
        log.warning(
            "flight_verify: stop %s no longer matches flight %s — not linking (stale drawer?)",
            stop_id,
            flight.pk,
        )
        return
    stop.flight = flight
    stop.save(update_fields=["flight"])


def lookup(
    *,
    airline: Airline,
    flight_number: str,
    airport: Airport,
    direction: str,
    flight_date: date,
    preferred_time: time | None = None,
) -> Flight:
    """Return the cached row for this flight-at-airport, refreshing it from aviationstack
    only when its re-check window has passed (spec §6.1). Raises FlightLookupError for
    input we refuse to send, AviationstackError when the provider fails (nothing cached)."""
    if airline.is_private:
        # A tail number (e.g. N561FX) has no airline code or flight number — aviationstack
        # indexes scheduled flights by exactly those, so there is nothing to send it.
        # Checked first, ahead of the airport/timezone/date guards below: it doesn't
        # depend on any of them (2026-08-29 §3).
        raise FlightLookupError(
            "private_flight", "Private flights aren't in any airline's schedule to verify."
        )
    iata = (airport.iata or "").upper()
    if not _IATA_RE.match(iata):
        raise FlightLookupError("no_iata", "This airport has no IATA code to look up.")
    if not airport.has_scheduled_service:
        # 391 of the 863 curated airports are military fields / GA relievers / private
        # strips with a real IATA code but no scheduled passenger service — refuse before
        # spending a call against the tightly rate-limited provider (spec 2026-08-29
        # finding 2, e.g. Andrews/ADW, Manassas/HEF).
        raise FlightLookupError(
            "no_scheduled_service", f"{iata} has no scheduled passenger service."
        )
    if not airport.timezone:
        log.warning("Airport %s has no timezone — flight lookup refused", iata)
        raise FlightLookupError("no_timezone", f"{iata} has no time zone on file.")
    today = today_at(airport.timezone)
    if flight_date < today:
        raise FlightLookupError("past_date", "The trip date has passed.")

    key = {
        "airline": airline,
        "flight_number": flight_number,
        "flight_date": flight_date,
        "airport": airport,
        "direction": direction,
    }
    now = timezone.now()
    existing = Flight.objects.select_related("airline", "airport").filter(**key).first()
    if existing is not None and now < existing.refresh_allowed_at:
        return existing  # the window decides; there is no force flag

    days_out = (flight_date - today).days
    common = {
        "airport_iata": iata,
        "direction": direction,
        "date": flight_date,
        "airline_iata": airline.iata,
        "flight_number": flight_number,
        "preferred_time": preferred_time,
    }
    if days_out > LIVE_PHASE_DAYS:
        result = aviationstack.future_schedule(airport_tz=airport.timezone, **common)
        source = Flight.Source.FUTURE
    else:
        result = aviationstack.live_flight(airport_tz=airport.timezone, **common)
        source = Flight.Source.LIVE

    if result.found:
        status = result.status
    elif result.status == Flight.Status.UNAVAILABLE:
        status = Flight.Status.UNAVAILABLE
    else:
        status = Flight.Status.NOT_FOUND
    other_airport_name = result.other_airport_name or _other_airport_name(
        result.other_airport_iata, result.other_airport_icao
    )
    row, _ = Flight.objects.update_or_create(
        **key,
        defaults={
            "status": status,
            "scheduled_at": result.scheduled_at,
            "estimated_at": result.estimated_at,
            "actual_at": result.actual_at,
            "delay_minutes": result.delay_minutes,
            "terminal": _keep(result.terminal, existing.terminal if existing else ""),
            "gate": _keep(result.gate, existing.gate if existing else ""),
            "other_airport_iata": _keep(
                result.other_airport_iata, existing.other_airport_iata if existing else ""
            ),
            "other_airport_name": _keep(
                other_airport_name, existing.other_airport_name if existing else ""
            ),
            "operated_by_iata": result.operated_by_iata,
            "operated_by_name": result.operated_by_name,
            "source": source,
            "checked_at": now,
            "raw": result.raw,
        },
    )
    return row


_OPPOSITE = {
    FlightDirection.ARRIVAL: FlightDirection.DEPARTURE,
    FlightDirection.DEPARTURE: FlightDirection.ARRIVAL,
}

# aviationstack refuses calls closer than ~11 s apart (probed on the live key, 2026-08-29),
# and this client does not pace them. When the other-direction call right after a fresh
# first one is refused, the editor checks once more after this many seconds.
RECHECK_SECONDS = 12
# Refusals that waiting can fix. A used-up quota, a bad key or a plan limit will not.
_RETRYABLE = frozenset({"rate_limited", "transport", "server"})


@dataclass(frozen=True)
class Verification:
    """What `verify` found for one stop: its own cached row, and `recheck_after` (seconds)
    when the look the other way could not be made yet and is worth one more try."""

    flight: Flight
    recheck_after: int | None = None

    def pill(self, position: str = "") -> dict:
        return self.flight.pill(position=position, recheck_after=self.recheck_after)


def verify(
    *,
    airline: Airline,
    flight_number: str,
    airport: Airport,
    direction: str,
    flight_date: date,
    preferred_time: time | None = None,
    recheck: bool = False,
) -> Verification:
    """`lookup` for a stop, plus one look the other way when its own direction comes back
    not found (feedback A6): a pickup booked on a flight that departs here, say. When the
    other direction was found, the stop's row pill reads `wrong_direction` (see
    `Flight.record_opposite`). Raises what `lookup` raises for the stop's own direction
    only.

    The second look goes through `lookup` too, so it is cached under its own direction and
    spends a call only when that row is missing or stale. Right after a fresh first call it
    is usually refused (the ~11 s spacing above): the answer then carries `recheck_after`
    and the editor verifies once more after that delay, passing `recheck=True`. That second
    request is cheap and correct: the stop's own not-found row is inside its re-check
    window (1 h for a future date, 5 min on the day), so it comes from the cache with no
    call, and the one call goes to the other direction, which nothing cached when it was
    refused. A refusal on the recheck, or one waiting cannot fix, is final: plain
    not found, no `recheck_after`, so there is never a loop."""
    row = lookup(
        airline=airline,
        flight_number=flight_number,
        airport=airport,
        direction=direction,
        flight_date=flight_date,
        preferred_time=preferred_time,
    )
    if row.status != Flight.Status.NOT_FOUND or direction not in _OPPOSITE:
        return Verification(row)
    try:
        other = lookup(
            airline=airline,
            flight_number=flight_number,
            airport=airport,
            direction=_OPPOSITE[direction],
            flight_date=flight_date,
            preferred_time=preferred_time,
        )
    except aviationstack.AviationstackError as exc:
        log.info("flight_verify: other-direction check for %s refused: %s", row, exc)
        retry = exc.code in _RETRYABLE and not recheck
        return Verification(row, RECHECK_SECONDS if retry else None)
    except FlightLookupError as exc:
        log.info("flight_verify: other-direction check for %s skipped: %s", row, exc)
        return Verification(row)
    row.record_opposite(other)
    return Verification(row)
