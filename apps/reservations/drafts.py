"""Parse + persist the Alpine reservation 'draft' payload (leads/quotes spec §4)."""

from __future__ import annotations

import re
from datetime import date, time
from decimal import Decimal, InvalidOperation

from django.core.exceptions import ValidationError
from django.core.validators import validate_email
from django.db import transaction

from apps.audit.children import track_children
from apps.core.phone import to_e164

from .flights import link_flights
from .greeters import replace_trip_greeters
from .models import STOP_DIRECTION_DEFAULT, Reservation, Stop, position_type
from .passengers import parse_passengers, save_passengers
from .services import initial_status, sheet_signature

TRANSFER_STOP_LIMIT = "Transfers allow one extra stop. Switch the trip to Hourly to add more."
HOURLY_TO_TRANSFER_STOPS = "Remove extra stops first: a transfer allows one."


class DraftError(ValueError):
    """Invalid reservation draft payload — surfaced to the client as HTTP 400."""


def _money(value) -> Decimal:
    try:
        amount = Decimal(str(value if value not in (None, "") else 0))
    except (InvalidOperation, TypeError) as exc:
        raise DraftError(f"invalid number: {value!r}") from exc
    # JSON allows a bare NaN, and comparing a NaN raises: refuse it before the sign check.
    if not amount.is_finite():
        raise DraftError(f"invalid number: {value!r}")
    if amount < 0:
        raise DraftError("amounts cannot be negative")
    # To the cent here, not only in the database, so the price worked out on save is the
    # price the saved numbers come to.
    try:
        return amount.quantize(Decimal("0.01"))
    except InvalidOperation as exc:
        raise DraftError(f"invalid number: {value!r}") from exc


def _whole_hours(value) -> Decimal:
    """Overtime is billed in whole hours (APC-91); the editor's box only steps by 1, but a
    hand-built POST must not land a fraction on the trip."""
    hours = _money(value)
    if hours != hours.to_integral_value():
        raise DraftError("overtime is billed in whole hours")
    return hours


POSITIONING_RANGE = "travel and garage time must be between 0 and 24 hours"


def _positioning_hours(value) -> Decimal:
    """Travel or garage time (APC-142): 0 to 24 hours, the Settings range."""
    hours = _money(value)
    if hours > 24:
        raise DraftError(POSITIONING_RANGE)
    return hours.quantize(Decimal("0.01"))


def _extras(raw) -> list[dict]:
    """The editor posts the full list of a trip's extras; each row is a kind, a label and a
    positive amount. Garbled input raises, never coerces. Only a Custom ("other") extra
    carries the agent's name for it; a preset takes its kind's name (a saved one keeps its
    stored name, see `pricing.replace_extras`)."""
    from .models import TripExtra

    rows = []
    for item in raw or []:
        if not isinstance(item, dict):
            raise DraftError("invalid extra")
        kind = str(item.get("kind") or "")
        if kind not in TripExtra.Kind.values:
            raise DraftError("unknown extra kind")
        amount = _money(item.get("amount"))
        if amount <= 0:
            raise DraftError("extra amounts must be above zero")
        if kind == TripExtra.Kind.OTHER:
            label = str(item.get("label") or "").strip()[:80]
            if not label:
                raise DraftError("name the custom extra")
        else:
            label = TripExtra.Kind.default_label(kind)
        rows.append({"id": _pk(item.get("id")), "kind": kind, "label": label, "amount": amount})
    return rows


GREETER_MAX = Decimal("99999999.99")  # the money column: 10 digits, 2 decimals


def _greeter_money(value) -> Decimal:
    amount = _money(value)
    if amount > GREETER_MAX:
        raise DraftError("greeter prices are too large")
    return amount


def _greeters(raw) -> list[dict] | None:
    """The editor posts the full list of a trip's greeters. None (key absent: the wedding
    builder has no greeter block) means leave the saved ones alone. A fixed greeter carries
    an amount (0 allowed: a free greeter still gets named); an hourly one a rate and
    hours above zero. Only the figures of the chosen pricing are kept. Garbled input
    raises, never coerces."""
    from .models import Greeter

    if raw is None:
        return None
    if not isinstance(raw, list):
        raise DraftError("invalid greeters")
    rows = []
    for number, item in enumerate(raw, start=1):
        if not isinstance(item, dict):
            raise DraftError("invalid greeter")
        pricing = str(item.get("pricing") or "")
        if pricing not in Greeter.Pricing.values:
            raise DraftError("unknown greeter pricing")
        amount = rate = hours = Decimal("0")
        if pricing == Greeter.Pricing.HOURLY:
            rate = _greeter_money(item.get("rate"))
            hours = _money(item.get("hours"))
            if hours <= 0:
                raise DraftError("an hourly greeter needs hours above zero")
            if hours > Decimal("999.99"):
                raise DraftError("greeter hours are too large")
        else:
            amount = _greeter_money(item.get("amount"))
        email = str(item.get("email") or "").strip()
        if email:
            try:
                validate_email(email)
            except ValidationError as exc:
                raise DraftError(f"Greeter {number}'s email isn't valid.") from exc
        mobile_raw = str(item.get("mobile") or "").strip()
        mobile = ""
        if mobile_raw:
            mobile = to_e164(mobile_raw)
            if not mobile:
                raise DraftError(f"Greeter {number}'s mobile isn't a valid phone number.")
        row = {
            "id": _pk(item.get("id")),
            "pricing": pricing,
            "amount": amount,
            "rate": rate,
            "hours": hours,
            "first_name": str(item.get("firstName") or "").strip()[:80],
            "last_name": str(item.get("lastName") or "").strip()[:80],
            "email": email[:254],
            "mobile": mobile,
            "notes": str(item.get("notes") or "").strip()[:255],
        }
        rows.append(row | _greeter_pay(item, number))
    return rows


def _greeter_pay(item: dict, number: int) -> dict:
    """Who greeter `number` is paid (`vendor`, a Vendor id, blank for nobody) and how much
    (`payAmount`), as `vendor_id` / `pay_amount`. Only the keys posted come back, so a row
    without them leaves the saved pay alone. Pay above zero needs someone to pay."""
    from apps.vendors.models import Vendor

    out: dict = {}
    if "vendor" in item:
        raw = item.get("vendor")
        vendor_id = None
        if raw not in (None, ""):
            vendor_id = _pk(raw)
            if vendor_id is None or not Vendor.objects.filter(pk=vendor_id).exists():
                raise DraftError(f"Greeter {number}'s vendor wasn't found.")
        out["vendor_id"] = vendor_id
    if "payAmount" in item:
        out["pay_amount"] = _greeter_money(item.get("payAmount"))
    if out.get("pay_amount", 0) > 0 and "vendor_id" in out and out["vendor_id"] is None:
        raise DraftError(f"Pick who greeter {number} is paid to, or set the pay to 0.")
    return out


def _cost_ratio(value) -> Decimal:
    """The vendor's share of the sell price, 1-100. Blank or 0 means "the Settings
    standard", which `Reservation.save` fills in. The range used to live only on the
    Settings form and in the editor's HTML attributes, so a hand-built POST could save a
    300% factor that then priced every calculation off it."""
    ratio = _money(value)
    if ratio and not Decimal("1") <= ratio <= Decimal("100"):
        raise DraftError("vendor share must be between 1 and 100 percent")
    return ratio


def _date(value) -> date | None:
    if not value:
        return None
    try:
        return date.fromisoformat(value)
    except (ValueError, TypeError) as exc:
        raise DraftError(f"invalid date: {value!r}") from exc


def _time(value) -> time | None:
    if not value:
        return None
    try:
        return time.fromisoformat(value)
    except (ValueError, TypeError) as exc:
        raise DraftError(f"invalid time: {value!r}") from exc


def _vehicle_id(value) -> int | None:
    try:
        return int(value) if value not in (None, "") else None
    except (ValueError, TypeError):
        return None


def _coord(value, limit: int) -> Decimal | None:
    """A stop coordinate from the editor. Out-of-range or unparseable → None, so a
    malformed client payload degrades to 'geocode it later' rather than 400-ing a save."""
    if value in (None, ""):
        return None
    try:
        coord = Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError):
        return None
    if not -limit <= coord <= limit:
        return None
    return coord.quantize(Decimal("0.000001"))


FLIGHT_RE = re.compile(r"^\d{1,6}$")  # public: imported cross-module by apps/reservations/views.py
# A US-registered tail number: "N" + up to 5 alphanumerics (e.g. "N561FX") — the only shape
# `Stop.flight_number` holds for the seeded Private carrier (2026-08-29 §2). `Stop.flight_number`
# is already `max_length=6`, exactly wide enough, so no column change was needed.
TAIL_RE = re.compile(r"^N[0-9A-Z]{1,5}$")  # public: imported cross-module by views.py


def _pk(value) -> int | None:
    try:
        return int(value) if value not in (None, "") else None
    except (ValueError, TypeError):
        return None


def _raw_flight_number(value) -> str:
    """Just the trimmed text — format isn't validated until `_validate_flight_info` knows
    which airline was chosen (a tail number is only valid for the Private carrier)."""
    return str(value or "").strip()


def _validated_flight_number(value: str, *, is_private: bool) -> str:
    """Digits only for a real carrier; a tail number (case-insensitive on input, stored
    upper-case) for the seeded Private one."""
    if not value:
        return value
    if is_private:
        text = value.upper()
        if not TAIL_RE.match(text):
            raise DraftError("tail number must start with N (up to 6 characters)")
        return text
    if not FLIGHT_RE.match(value):
        raise DraftError("flight number must be digits (up to 6)")
    return value


_DIRECTIONS = ("", "arrival", "departure")


def _direction(value) -> str:
    text = str(value or "").strip().lower()
    if text not in _DIRECTIONS:
        raise DraftError("choose arriving or departing")
    return text


def _apply_flight_directions(stops: list[dict]) -> None:
    """The ends are fixed — the first stop (a pickup) meets an arrival, the last (a
    drop-off) catches a departure — whatever the client sent. A middle stop keeps its
    choice; with none it takes its type's side (APC-143: pickup arriving, drop-off
    departing, a plain stop none). No airport → no direction (spec §4.2)."""
    last = len(stops) - 1
    for i, stop in enumerate(stops):
        if stop["airport_id"] is None:
            stop["flight_direction"] = ""
        elif i == 0:
            stop["flight_direction"] = "arrival"
        elif i == last:
            stop["flight_direction"] = "departure"
        elif not stop["flight_direction"]:
            stop["flight_direction"] = STOP_DIRECTION_DEFAULT[stop["stop_type"]]


STOP_ENDS_MESSAGE = "A trip starts with a pickup and ends with a drop-off."


def _stop_types(raw_stops: list[dict]) -> list[str]:
    """Each stop's type (APC-143). A stop posted without one takes it from its place, so
    the public widget, the customer form and farm-in, which never send types, keep
    working. The first must be a Pickup and the last a Drop-off."""
    count = len(raw_stops)
    types = []
    for i, s in enumerate(raw_stops):
        kind = str(s.get("type") or "").strip() or position_type(i, count)
        if kind not in Stop.StopType.values:
            raise DraftError("unknown stop type")
        types.append(kind)
    if types[0] != Stop.StopType.PICKUP or types[-1] != Stop.StopType.DROPOFF:
        raise DraftError(STOP_ENDS_MESSAGE)
    return types


def _validate_flight_info(
    stops: list[dict], grandfathered_airline_ids: frozenset[int] = frozenset()
) -> None:
    """Airline / flight only mean anything at an airport, and both the airport and the
    airline must be real rows — the client only ever sends what search / the picker
    handed it, so anything else is a stale or forged payload. Two queries, not two per
    stop.

    A carrier retired (`is_active=False`) after a stop was booked stays on that stop
    across unrelated edits (spec §3.1): its pk is passed in via
    `grandfathered_airline_ids` and skips the active-airline check. New choices still
    come from the active list only.

    Each stop's `flight_number` arrives here as trimmed-but-unvalidated text
    (`_raw_flight_number`) — its format depends on which airline was chosen (a tail
    number is only valid for the seeded Private carrier), which this function is the
    first place to actually know, so the digits-vs-tail-number check happens here too,
    on the same airline query, rather than costing a third.
    """
    from apps.addresses.models import PRIVATE_AIRLINE_IATA, Airline, Airport

    for stop in stops:
        if stop["airport_id"] is None:
            stop["airline_id"], stop["flight_number"] = None, ""
    airport_ids = {s["airport_id"] for s in stops if s["airport_id"] is not None}
    if airport_ids:
        zones = dict(Airport.objects.filter(pk__in=airport_ids).values_list("pk", "timezone"))
        if airport_ids - set(zones):
            raise DraftError("unknown airport")
        # Kept for `_zone`, so the pickup's zone costs no query of its own.
        for stop in stops:
            stop["airport_timezone"] = zones.get(stop["airport_id"], "")
    airline_ids = {s["airline_id"] for s in stops if s["airline_id"] is not None}
    unknown = airline_ids - grandfathered_airline_ids
    private_ids: set[int] = set()
    if airline_ids:
        rows = Airline.objects.filter(pk__in=airline_ids).values_list("pk", "iata", "is_active")
        active_pks = set()
        for pk, iata, is_active in rows:
            if is_active:
                active_pks.add(pk)
            if iata == PRIVATE_AIRLINE_IATA:
                private_ids.add(pk)
        if unknown - active_pks:
            raise DraftError("choose an airline from the list")
    for stop in stops:
        stop["flight_number"] = _validated_flight_number(
            stop["flight_number"], is_private=stop["airline_id"] in private_ids
        )


def parse_draft(payload: dict, *, grandfathered_airline_ids: frozenset[int] = frozenset()) -> dict:
    """Validate + normalise a draft into model kwargs (+ a `stops` list)."""
    trip_type = payload.get("tripType") or payload.get("trip_type")
    if trip_type not in (Reservation.TripType.TRANSFER, Reservation.TripType.HOURLY):
        raise DraftError(f"invalid trip type: {trip_type!r}")

    raw_stops = [s for s in (payload.get("stops") or []) if isinstance(s, dict)]
    # The editor always posts two stop rows, so the ends must carry an address too: blank
    # rows passed a count-only check and saved a trip going from '—' to '—' (LEAD-04).
    if len(raw_stops) < 2 or not all(
        str(s.get("address") or "").strip() for s in (raw_stops[0], raw_stops[-1])
    ):
        raise DraftError("a reservation needs at least a pickup and a drop-off")

    stop_types = _stop_types(raw_stops)

    try:
        pax = max(1, int(payload.get("pax") or 1))
    except (ValueError, TypeError) as exc:
        raise DraftError("invalid passenger count") from exc

    data = {
        "trip_type": trip_type,
        "service_type_id": _pk(payload.get("serviceType")),
        "pickup_date": _date(payload.get("date")),
        "pickup_time": _time(payload.get("time")),
        "vehicle_id": _vehicle_id(payload.get("vehicle")),
        "passengers": pax,
        "rate": _money(payload.get("rate")),
        "hours": _money(payload.get("hours")),
        "min_hours": _money(payload.get("minHours")),
        # Priced at the rate, never part of the billed hours the drop-off is derived from.
        "travel_hours": _positioning_hours(payload.get("travelHours")),
        "garage_hours": _positioning_hours(payload.get("garageHours")),
        "gratuity_pct": _money(payload.get("gratuityPct")),
        "gratuity_flat": _money(payload.get("gratuityFlat")),
        "discount_pct": _money(payload.get("discountPct")),
        "discount_flat": _money(payload.get("discountFlat")),
        "overtime_hours": _whole_hours(payload.get("overtimeHours")),
        "extras": _extras(payload.get("extras")),
        "greeters": _greeters(payload.get("greeters")),
        # Cost-based pricing inputs (spec 2026-09-05). Stored as the audit trail behind the
        # rate — "paid 1,000, targeted 65%, sold 1,538.50" — so a price stays explainable
        # long after the calculator ran. A flat `affiliateCost` is what the vendor is paid;
        # blank means they are paid by the factor. Garbled input raises, never coerces.
        "affiliate_cost": _money(payload.get("affiliateCost")),
        "cost_ratio_pct": _cost_ratio(payload.get("costRatioPct")),
        "dropoff_date": _date(payload.get("dropoffDate")),
        "dropoff_time": _time(payload.get("dropoffTime")),
        # None = the surface posted no list (wedding builder): leave the saved one alone.
        "passenger_list": parse_passengers(payload.get("passengerList")),
        # None = the surface has no International box (wedding builder): leave it alone.
        "international": (bool(payload["international"]) if "international" in payload else None),
        "stops": [
            {
                "stop_type": kind,
                "address": (s.get("address") or "").strip()[:255],
                "note": (s.get("note") or "").strip()[:255],
                "name": (s.get("name") or "").strip()[:160],
                "scheduled_time": _time(s.get("time")),
                "latitude": _coord(s.get("lat"), 90),
                "longitude": _coord(s.get("lng"), 180),
                "airport_id": _pk(s.get("airport")),
                "airline_id": _pk(s.get("airline")),
                # No airport → the flight is dropped anyway, so a stale/garbled value
                # must not 400 the save (spec: "no airport → airline and flight are dropped").
                # Format (digits vs. tail number) isn't validated until
                # `_validate_flight_info` knows which airline was chosen.
                "flight_number": (
                    _raw_flight_number(s.get("flight")) if _pk(s.get("airport")) is not None else ""
                ),
                # Same rule as the flight number: without an airport it is dropped, so a
                # garbled value never 400s the save.
                "flight_direction": (
                    _direction(s.get("direction")) if _pk(s.get("airport")) is not None else ""
                ),
            }
            for s, kind in zip(raw_stops, stop_types, strict=True)
        ],
    }
    _validate_flight_info(data["stops"], grandfathered_airline_ids)
    _apply_flight_directions(data["stops"])
    _derive_dropoff_and_hours(data, trip_type)
    _derive_endpoint_stop_times(data)
    return data


def _derive_endpoint_stop_times(data: dict) -> None:
    """Give the first/last stop the trip's pickup / drop-off time when they carry none.

    The editor asks for the trip's times once, so the two endpoint stops would otherwise
    reach the customer's itinerary (`public/quote.html`) with no time against them. Run
    after `_derive_dropoff_and_hours` so an hourly trip mirrors its *derived* drop-off.
    An explicit stop time always wins.
    """
    stops = data["stops"]
    if stops[0]["scheduled_time"] is None:
        stops[0]["scheduled_time"] = data.get("pickup_time")
    if stops[-1]["scheduled_time"] is None:
        stops[-1]["scheduled_time"] = data.get("dropoff_time")


def _derive_dropoff_and_hours(data: dict, trip_type: str) -> None:
    """When the trip ends.

    Hourly: pickup + billed hours, as it always has been.

    Transfer: pickup + whichever is longer, the billed minimum or the actual drive — but
    only when the agent left the drop-off blank. A transfer used to carry no end time at
    all, which left dispatch and the affiliate trip sheet with an open-ended job; the
    minimum alone would promise an end a long drive cannot make.

    `hours` is the agent's override and is stored exactly as posted for both types; a
    transfer no longer derives it from drop-off − pickup (it is priced at the rate-card
    minimum unless overridden — spec 2026-08-28).
    """
    from datetime import datetime

    from .services import derive_dropoff

    pd, pt = data.get("pickup_date"), data.get("pickup_time")
    if trip_type == Reservation.TripType.HOURLY:
        billed = data["hours"] if data["hours"] > 0 else data["min_hours"]
        end = derive_dropoff(pd, pt, billed_hours=billed, drive_seconds=None, zone=_zone(data))
        if end is not None:
            data["dropoff_date"], data["dropoff_time"] = end
            # Derived from the billed hours, not typed — same standing as a transfer's.
            data["dropoff_estimated"] = True
        return

    dd, dt_ = data.get("dropoff_date"), data.get("dropoff_time")
    if dd and dt_:
        if pd and pt and datetime.combine(dd, dt_) <= datetime.combine(pd, pt):
            raise DraftError("drop-off must be after pickup")
        data["dropoff_estimated"] = False
        return
    _derive_transfer_dropoff(data)


def _zone(data: dict) -> str:
    """The zone the trip will be saved in, read from the parsed pickup stop the way
    `Reservation.refresh_pickup_timezone` reads the saved one; TIME_ZONE when it has
    neither an airport nor coordinates. Drop-off times are worked out in it, so a span
    across a DST change ends when the hours have actually run."""
    from types import SimpleNamespace

    from django.conf import settings

    from .timezones import resolve

    stops = data.get("stops") or []
    if not stops:
        return settings.TIME_ZONE
    first = stops[0]
    pickup = SimpleNamespace(
        airport=SimpleNamespace(timezone=first.get("airport_timezone") or ""),
        latitude=first.get("latitude"),
        longitude=first.get("longitude"),
    )
    return resolve(pickup) or settings.TIME_ZONE


def _derive_transfer_dropoff(data: dict) -> None:
    """Fill a transfer's blank drop-off from the minimum and the drive.

    The drive is looked up from the route's two endpoints. It is a cached network call, so
    it costs nothing on a repeat of a route we have seen, and it returns None rather than
    raising whenever it cannot answer — no key configured, no coordinates on the stops, a
    rate limit — in which case the billed minimum alone decides.
    """
    from apps.integrations import geocoding

    from .services import derive_dropoff

    stops = data.get("stops") or []
    drive = None
    if len(stops) >= 2:
        first, last = stops[0], stops[-1]
        drive = geocoding.drive_seconds(
            first.get("latitude"),
            first.get("longitude"),
            last.get("latitude"),
            last.get("longitude"),
        )
    billed = data["hours"] if data["hours"] > 0 else data["min_hours"]
    end = derive_dropoff(
        data.get("pickup_date"),
        data.get("pickup_time"),
        billed_hours=billed,
        drive_seconds=drive,
        zone=_zone(data),
    )
    if end is not None:
        data["dropoff_date"], data["dropoff_time"] = end
        data["dropoff_estimated"] = True


def _check_transfer_stops(payload: dict, instance: Reservation | None) -> None:
    """A transfer is pickup, drop-off and at most one extra stop; more is an Hourly trip.

    A saved transfer that already has more stops is grandfathered while the edit adds none,
    so an unrelated change (a new rate) never blocks it. Runs before anything is written."""
    trip_type = payload.get("tripType") or payload.get("trip_type")
    if trip_type != Reservation.TripType.TRANSFER:
        return
    count = len([s for s in (payload.get("stops") or []) if isinstance(s, dict)])
    if count - 2 <= 1:
        return
    if instance is None:
        raise DraftError(TRANSFER_STOP_LIMIT)
    if instance.trip_type == Reservation.TripType.HOURLY:
        raise DraftError(HOURLY_TO_TRANSFER_STOPS)
    if count > instance.stops.count():
        raise DraftError(TRANSFER_STOP_LIMIT)


@transaction.atomic
def save_reservation_from_draft(
    lead, payload: dict, instance: Reservation | None = None, *, user=None
) -> Reservation:
    """Create or update one reservation (+ its ordered stops and extras) from a draft.
    `user` is stamped on the extras and on an overtime decision made here."""
    from . import pricing

    if instance is not None:
        # Hold the trip row for the whole save: a GNet requester update rewrites the same
        # trip (farm_in_order.apply_update) and the two must not interleave.
        Reservation.objects.select_for_update(of=("self",)).filter(pk=instance.pk).exists()
    _check_transfer_stops(payload, instance)
    kept = (
        frozenset(instance.stops.exclude(airline_id=None).values_list("airline_id", flat=True))
        if instance is not None
        else frozenset()
    )
    data = parse_draft(payload, grandfathered_airline_ids=kept)
    stops = data.pop("stops")
    extras = data.pop("extras")
    greeter_rows = data.pop("greeters")
    passenger_list = data.pop("passenger_list")
    international = data.pop("international")
    if international is not None:
        data["international"] = international
    # A departure at the drop-off flies on the drop-off's day (an 11 PM run to the airport).
    link_flights(stops, data.get("pickup_date"), dropoff_date=data.get("dropoff_date"))
    is_new = instance is None
    prev_pickup = None if is_new else (instance.pickup_date, instance.pickup_time)
    # Only a booked order's trips have messages to re-send (below): nothing to read else.
    booked = lead.status == lead.Status.BOOKED
    prev_sheet = sheet_signature(instance) if booked and not is_new else None
    prev_overtime = None if is_new else Decimal(instance.overtime_hours or 0)
    if instance is None:
        instance = Reservation(lead=lead)
        last = lead.reservations.order_by("-sort_order").first()
        instance.sort_order = (last.sort_order + 1) if last else 0
        instance.trip_status = initial_status(lead)
        # A trip added to a booked order has no prepaid money behind it: its booked
        # total is 0, so processing charges its whole price (spec 2026-10-25 §4.4).
        if lead.status == lead.Status.BOOKED:
            instance.booked_total = Decimal("0.00")
    for field, value in data.items():
        setattr(instance, field, value)
    instance.save()
    pricing.replace_extras(instance, extras, user=user)
    if greeter_rows is not None:
        replace_trip_greeters(instance, greeter_rows, user=user)
    if prev_overtime != Decimal(instance.overtime_hours or 0):
        pricing.apply_trip_overtime(instance, user=user)
    with track_children(instance, route=True, passengers=False):
        instance.stops.all().delete()
        Stop.objects.bulk_create(
            [
                Stop(
                    reservation=instance,
                    sequence=i,
                    stop_type=s["stop_type"],
                    address=s["address"],
                    note=s["note"],
                    name=s["name"],
                    scheduled_time=s["scheduled_time"],
                    latitude=s["latitude"],
                    longitude=s["longitude"],
                    airport_id=s["airport_id"],
                    airline_id=s["airline_id"],
                    flight_number=s["flight_number"],
                    flight_direction=s["flight_direction"],
                    flight_id=s["flight_id"],
                )
                for i, s in enumerate(stops)
            ]
        )
    instance.refresh_pickup_timezone()
    if passenger_list is not None:
        save_passengers(instance, passenger_list)

    after_trip_saved(lead, instance, is_new=is_new, prev_sheet=prev_sheet, prev_pickup=prev_pickup)
    return instance


def after_trip_saved(
    lead,
    trip: Reservation,
    *,
    is_new: bool,
    prev_sheet: tuple | None,
    prev_pickup: tuple | None,
) -> None:
    """Keep the per-trip service-date messaging (APC-18-22) in step with a booked order: a
    new trip gets its rows; a moved or changed trip sheet re-sends them and asks the
    customer and the affiliate to confirm again (MSG-05). Then the order's tasks follow.

    `prev_sheet` / `prev_pickup` are the trip's `sheet_signature` and (date, time) from
    before the change (None for a new trip). Shared by the editor's save and every other
    in-place change to a trip (Reverse route), so none of them skips this."""
    if lead.status != lead.Status.BOOKED:
        return
    from apps.messaging import events

    if is_new:
        events.schedule_dates(lead)
    elif prev_sheet != sheet_signature(trip):
        events.reschedule_trip(trip)
        events.sync_waiting(trip)

    from apps.tasks import services as tasks

    tasks.ensure_tasks(lead)
    if not is_new and prev_pickup != (trip.pickup_date, trip.pickup_time):
        tasks.reschedule(lead)
