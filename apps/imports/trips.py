"""Trips imported into one order from a workbook (APC-144).

One row is one trip: a pickup and a drop-off, Transfer or Hourly, priced from the sheet with
blanks taken from the vehicle's rate card. Upload parses every row with no network call;
`resolve_batch` then looks up each distinct street address once (LocationIQ allows about one
request a second) and prices the rows that are complete; `apply_batch` saves the ready rows
through the trip editor's own `save_reservation_from_draft`. Both batch functions stop
starting work after a time budget, so a polling page drives them under Heroku's 30 s limit.
"""

from __future__ import annotations

import io
import logging
import re
import time
from datetime import date, datetime, timedelta
from datetime import time as clock
from decimal import Decimal, InvalidOperation
from zoneinfo import ZoneInfo

import tablib
from django.conf import settings
from django.db import DatabaseError, transaction
from django.db.models.functions import Lower
from django.utils import timezone

from apps.addresses.models import PRIVATE_AIRLINE_IATA, Airline, Airport
from apps.audit.context import audit_context
from apps.core.phone import to_e164
from apps.integrations import geocoding
from apps.leads.models import HISTORY_CLOSED, Lead, ServiceType, VehicleType
from apps.leads.services import leave_draft
from apps.reservations import timezones
from apps.reservations.drafts import (
    FLIGHT_RE,
    TAIL_RE,
    DraftError,
    parse_draft,
    save_reservation_from_draft,
)
from apps.reservations.models import Reservation, TripExtra

from .models import ImportRun
from .services import (
    ALREADY_APPLIED,
    EXPIRED,
    MAX_BYTES,
    NO_ROWS,
    NOT_APPLICABLE,
    TOO_BIG,
    UPLOAD_MISSING,
    ApplyRefused,
)
from .xlsx import ROW_COLUMN, Column, FileError, SheetSpec, read_rows, write_workbook

logger = logging.getLogger(__name__)

SHEET = "Trips"
MAX_TRIPS = 200
TOO_MANY_TRIPS = (
    "This file has {n:,} trips. Import at most 200 at a time — split it into smaller files."
)
# LocationIQ refuses a second request inside a second; every lookup waits this long after the
# one before it. Tests set it to 0.
LOOKUP_SPACING = 1.1
LOOKUP_TIMEOUT = 5
MAX_ATTEMPTS = 5
# After a busy answer an address waits this many seconds per attempt so far (5, 10, 15, 20)
# before it is asked again, so back-to-back polls don't spend every attempt in a second.
BACKOFF_SECONDS = 5
BUDGET_SECONDS = 15.0
CENTS = Decimal("0.01")
ORDER_CLOSED = "Trips can't be added to this order: it is lost or a GNet request."
STILL_CHECKING = "Addresses are still being checked. Wait for the preview to finish."

ENDS = (("pickup", "Pickup"), ("dropoff", "Drop-off"))
END_FIELDS = (
    "place name",
    "street",
    "street 2",
    "city",
    "state",
    "ZIP",
    "airport code",
    "airline code",
    "flight number",
)
TRIP_TYPES = {"transfer": Reservation.TripType.TRANSFER, "hourly": Reservation.TripType.HOURLY}
MONEY_COLUMNS = (
    "Rate",
    "Hours",
    "Travel time",
    "Garage time",
    "Gratuity %",
    "Gratuity $",
    "Discount %",
    "Discount $",
    "Tolls",
    "Parking",
    "Other charge",
)


def _end_columns(title: str) -> tuple[Column, ...]:
    return tuple(
        Column(f"{title} {field}", text=field in ("ZIP", "flight number")) for field in END_FIELDS
    )


TRIP_COLUMNS: tuple[Column, ...] = (
    Column("Date", required=True, text=True),
    Column("Pickup time", required=True, text=True),
    Column("Trip type", required=True, choices="A"),
    Column("Service type", choices="C"),
    Column("Vehicle", required=True, choices="B"),
    Column("Passengers"),
    Column("Lead passenger"),
    Column("Lead passenger phone", text=True),
    Column("Notes"),
    *_end_columns("Pickup"),
    *_end_columns("Drop-off"),
    # Percent columns are text in the template: typing 20% into a number cell stores 0.2.
    *(Column(name, text=name.endswith("%")) for name in MONEY_COLUMNS),
    Column("Other charge label"),
)
COLUMN_NAMES = tuple(c.name for c in TRIP_COLUMNS)

RULES = (
    "One row is one trip, with one pickup and one drop-off.",
    "Type Date as 2026-12-31 or 12/31/2026 and Pickup time as 14:30 or 2:30 PM.",
    "For each end fill in Street, City and State, or an Airport code (it wins when both are set).",
    "Blank Rate, Hours, Travel time and Garage time come from the vehicle's rate card.",
    "Hours on an hourly trip are the billed hours; blank bills the vehicle's minimum.",
    "Fill in a percent or a dollar gratuity (and discount), not both.",
    "Rows whose Notes start with Example are skipped.",
    "An import only adds trips. Uploading the same file twice adds them twice.",
)


# ---- sheet -----------------------------------------------------------------------------


def _is_example(texts: dict[str, str]) -> bool:
    return texts.get("Notes", "").strip().lower().startswith("example")


def _active_names(model) -> tuple[str, ...]:
    rows = model.objects.filter(active=True).order_by("sort_order", "name")
    return tuple(rows.values_list("name", flat=True))


def spec() -> SheetSpec:
    accepted = (
        ("Trip type", ("Transfer", "Hourly")),
        ("Vehicle", _active_names(VehicleType)),
        ("Service type", _active_names(ServiceType)),
    )
    return SheetSpec(SHEET, TRIP_COLUMNS, accepted, RULES)


def _examples() -> list[list[str]]:
    day = (timezone.localdate() + timedelta(days=30)).isoformat()

    def seats(party: int) -> str:
        """The first active vehicle that seats the example's party, so a copied row works."""
        rows = VehicleType.objects.filter(active=True, capacity__gte=party)
        return rows.order_by("sort_order", "name").values_list("name", flat=True).first() or ""

    note = "Example — delete this row"
    blank_end = {field: "" for field in END_FIELDS}
    transfer = {
        "Date": day,
        "Pickup time": "14:30",
        "Trip type": "Transfer",
        "Vehicle": seats(2),
        "Passengers": "2",
        "Lead passenger": "Jordan Example",
        "Lead passenger phone": "(202) 555-0143",
        "Notes": note,
        **{f"Pickup {k}": v for k, v in blank_end.items()},
        "Pickup airport code": "IAD",
        "Pickup airline code": "UA",
        "Pickup flight number": "919",
        "Drop-off place name": "The Willard",
        "Drop-off street": "1401 Pennsylvania Ave NW",
        "Drop-off city": "Washington",
        "Drop-off state": "DC",
        "Drop-off ZIP": "20004",
    }
    hourly = {
        "Date": day,
        "Pickup time": "9:00 AM",
        "Trip type": "Hourly",
        "Vehicle": seats(4),
        "Passengers": "4",
        "Notes": note,
        "Pickup street": "1600 Pennsylvania Ave NW",
        "Pickup city": "Washington",
        "Pickup state": "DC",
        "Pickup ZIP": "20500",
        "Drop-off street": "1401 Pennsylvania Ave NW",
        "Drop-off city": "Washington",
        "Drop-off state": "DC",
        "Drop-off ZIP": "20004",
        "Hours": "4",
        "Gratuity %": "20",
    }
    return [[row.get(name, "") for name in COLUMN_NAMES] for row in (transfer, hourly)]


def template_bytes() -> bytes:
    return write_workbook(spec(), tablib.Dataset(*_examples(), headers=list(COLUMN_NAMES)))


def error_rows(run: ImportRun) -> bytes:
    """The rows that were not added, as uploaded, with a last Reason column."""
    dataset = tablib.Dataset(headers=[*COLUMN_NAMES, "Reason"])
    for row in run.rows:
        if row["outcome"] == "error":
            values = row.get("values", {})
            dataset.append([values.get(name, "") for name in COLUMN_NAMES] + [row["reason"]])
    return write_workbook(spec(), dataset)


# ---- parsing one row -------------------------------------------------------------------


class RowError(Exception):
    """A row that can't become a trip; str(e) is the reason."""


def _cell(values: dict, column: str) -> str:
    return (values.get(column) or "").strip()


def _date(text: str) -> date:
    for fmt in ("%Y-%m-%d", "%m/%d/%Y"):
        try:
            return datetime.strptime(text, fmt).date()
        except ValueError:
            continue
    raise RowError("Date must look like 2026-12-31 or 12/31/2026")


def _time(text: str) -> clock:
    compact = re.sub(r"\s+", " ", text.upper().replace(".", ""))
    for fmt in ("%H:%M", "%I:%M %p", "%I:%M%p", "%I %p", "%I%p"):
        try:
            return datetime.strptime(compact, fmt).time()
        except ValueError:
            continue
    raise RowError("Pickup time must look like 14:30 or 2:30 PM")


HOURS_MAX = Decimal("999.99")  # the hour fields are 5 digits, 2 after the point
PERCENT_MAX = Decimal("100")
MONEY_MAX = Decimal("99999999.99")  # MoneyField and an extra's amount: 10 digits, 2 after


def _limit(column: str) -> tuple[Decimal, str]:
    if column.endswith("%"):
        return PERCENT_MAX, "100"
    if column in ("Hours", "Travel time", "Garage time"):
        return HOURS_MAX, "999.99"
    return MONEY_MAX, "99,999,999.99"


def _number(values: dict, column: str) -> Decimal | None:
    """A money / hours / percent cell: blank is None; "$1,200" and "20%" read as numbers.
    Anything the trip's column could not hold is refused here, not by the database later."""
    text = _cell(values, column).replace("$", "").replace(",", "").replace("%", "").strip()
    if not text:
        return None
    try:
        number = Decimal(text)
    except InvalidOperation:
        raise RowError(f"{column} must be a number") from None
    if not number.is_finite():
        raise RowError(f"{column} must be a number")
    if number < 0:
        raise RowError(f"{column} can't be negative")
    top, shown = _limit(column)
    if number > top:
        raise RowError(f"{column} can't be more than {shown}")
    if column.endswith("%") and 0 < number < 1:
        raise RowError(f"Type {column} as a whole percent, like 20 for 20%")
    return number


def _money(value: Decimal | None) -> str:
    return str(Decimal(value or 0).quantize(CENTS))


def _end(values: dict, title: str, lookups: dict) -> dict:
    """One end of the trip: an airport by code, or a street address to look up."""
    get = {field: _cell(values, f"{title} {field}") for field in END_FIELDS}
    name = get["place name"][:160]
    code = get["airport code"]
    if code:
        airport = lookups["airports"].get(code.upper())
        if airport is None:
            raise RowError(f'Unknown airport code "{code}"')
        airline = None
        if get["airline code"]:
            airline = lookups["airlines"].get(get["airline code"].upper())
            if airline is None:
                raise RowError(f'Unknown airline code "{get["airline code"]}"')
        flight = get["flight number"]
        if flight:
            private = airline is not None and airline.iata == PRIVATE_AIRLINE_IATA
            flight = flight.upper() if private else flight
            if not (TAIL_RE if private else FLIGHT_RE).match(flight):
                raise RowError(
                    f"{title} tail number must start with N (up to 6 characters)"
                    if private
                    else f"{title} flight number must be digits (up to 6)"
                )
        place = f"{airport.iata} - {airport.name}"
        head = airport.line1 or airport.name
        where = ", ".join(
            p for p in (airport.city, f"{airport.state} {airport.postal}".strip()) if p
        )
        return {
            "kind": "airport",
            "airport": airport.pk,
            "airline": airline.pk if airline else None,
            "flight": flight,
            "name": name or place,
            "address": ", ".join(p for p in (head, where) if p)[:255],
            "lat": str(airport.latitude),
            "lng": str(airport.longitude),
            "zone": airport.timezone,
        }
    if not (get["street"] and get["city"] and get["state"]):
        raise RowError(f"{title}: fill in Street, City and State, or an Airport code")
    region = f"{get['state']} {get['ZIP']}".strip()
    query = ", ".join((get["street"], get["city"], region))
    head = ", ".join(p for p in (get["street"], get["street 2"]) if p)
    return {
        "kind": "street",
        "key": query.lower(),
        "query": query,
        "name": name,
        "address": ", ".join((head, get["city"], region))[:255],
    }


def _vehicle_hours(value: Decimal | None, fallback) -> Decimal:
    return value if value is not None else Decimal(fallback or 0)


def parse_row(values: dict, lookups: dict) -> dict:
    """The row as a trip (vehicle and rate card applied, ends not yet placed), or RowError.

    Every problem the row has is reported, joined, so one round of fixes is enough."""
    problems: list[str] = []

    def check(fn, *args):
        try:
            return fn(*args)
        except RowError as error:
            problems.append(str(error))
            return None

    day = check(_date, _cell(values, "Date"))
    at = check(_time, _cell(values, "Pickup time"))
    trip_type = TRIP_TYPES.get(_cell(values, "Trip type").lower())
    if trip_type is None:
        problems.append("Trip type must be Transfer or Hourly")
    vehicle_name = _cell(values, "Vehicle")
    vehicle = lookups["vehicles"].get(vehicle_name.lower())
    if vehicle is None:
        problems.append(f'Unknown vehicle "{vehicle_name}"')
    service_name = _cell(values, "Service type")
    service = None
    if service_name:
        service = lookups["services"].get(service_name.lower())
        if service is None:
            problems.append(f'Unknown service type "{service_name}"')
    pax_text = _cell(values, "Passengers")
    pax = 1
    if pax_text:
        try:
            pax = int(Decimal(pax_text)) if Decimal(pax_text) % 1 == 0 else None
        except InvalidOperation:
            pax = None
        if pax is None or pax < 1:
            problems.append("Passengers must be a whole number")
            pax = 1
    if vehicle is not None and pax > vehicle.capacity:
        problems.append(
            f"{pax} passengers is more than the {vehicle.name} seats ({vehicle.capacity})"
        )
    phone = _cell(values, "Lead passenger phone")
    if phone and not to_e164(phone):
        problems.append("Lead passenger phone isn't a valid phone number")
    notes = _cell(values, "Notes")
    if len(notes) > 255:
        problems.append("Notes can't be longer than 255 characters")
    money = {column: check(_number, values, column) for column in MONEY_COLUMNS}
    for kind in ("Gratuity", "Discount"):
        if money[f"{kind} %"] and money[f"{kind} $"]:
            problems.append(f"Fill in {kind} % or {kind} $, not both")
    for column in ("Travel time", "Garage time"):
        if money[column] is not None and money[column] > 24:
            problems.append("Travel time and garage time must be between 0 and 24 hours")
            break
    label = _cell(values, "Other charge label")[:80]
    if money["Other charge"] and not label:
        problems.append("Name the other charge")
    ends = [check(_end, values, title, lookups) for _key, title in ENDS]
    if problems:
        raise RowError("; ".join(dict.fromkeys(problems)))

    hourly = trip_type == Reservation.TripType.HOURLY
    return {
        "date": day.isoformat(),
        "time": at.strftime("%H:%M"),
        "trip_type": trip_type,
        "service_type": service.pk if service else None,
        "vehicle": vehicle.pk,
        "vehicle_name": vehicle.name,
        "pax": pax,
        "lead_name": _cell(values, "Lead passenger")[:120],
        "lead_phone": phone,
        "notes": notes,
        "rate": _money(money["Rate"] if money["Rate"] is not None else vehicle.rate),
        "hours": _money(money["Hours"]) if money["Hours"] else "",
        "min_hours": _money(vehicle.hourly_min_hours if hourly else vehicle.transfer_min_hours),
        "travel": _money(_vehicle_hours(money["Travel time"], vehicle.travel_hours)),
        "garage": _money(_vehicle_hours(money["Garage time"], vehicle.garage_hours)),
        "gratuity_pct": _money(money["Gratuity %"]),
        "gratuity_flat": _money(money["Gratuity $"]),
        "discount_pct": _money(money["Discount %"]),
        "discount_flat": _money(money["Discount $"]),
        "extras": [
            {"kind": kind, "label": text, "amount": _money(money[column])}
            for kind, column, text in (
                (TripExtra.Kind.TOLLS, "Tolls", ""),
                (TripExtra.Kind.PARKING, "Parking", ""),
                (TripExtra.Kind.OTHER, "Other charge", label),
            )
            if money[column]
        ],
        "ends": ends,
    }


def build_payload(trip: dict, ends: list[dict]) -> dict:
    """The draft the trip editor would post for this trip, with both ends placed."""
    passengers = []
    if trip["lead_name"] or trip["lead_phone"]:
        passengers = [
            {
                "name": trip["lead_name"],
                "mobile": trip["lead_phone"],
                "lead": bool(trip["lead_phone"]),
            }
        ]
    stops = []
    for i, end in enumerate(ends):
        stops.append(
            {
                "address": end["address"],
                "name": end["name"],
                "note": trip["notes"] if i == 0 else "",
                "time": "",
                "lat": end["lat"],
                "lng": end["lng"],
                "airport": end.get("airport") or "",
                "airline": end.get("airline") or "",
                "flight": end.get("flight") or "",
                "direction": "",
            }
        )
    return {
        "tripType": trip["trip_type"],
        "serviceType": trip["service_type"] or "",
        "date": trip["date"],
        "time": trip["time"],
        "vehicle": trip["vehicle"],
        "pax": trip["pax"],
        "rate": trip["rate"],
        "hours": trip["hours"],
        "minHours": trip["min_hours"],
        "travelHours": trip["travel"],
        "garageHours": trip["garage"],
        "gratuityPct": trip["gratuity_pct"],
        "gratuityFlat": trip["gratuity_flat"],
        "discountPct": trip["discount_pct"],
        "discountFlat": trip["discount_flat"],
        "overtimeHours": 0,
        "extras": trip["extras"],
        "passengerList": passengers,
        "international": False,
        "stops": stops,
    }


def line_total(payload: dict) -> Decimal:
    """What the trip will cost once saved: the editor's parse, priced on an unsaved trip.

    Parsed without the stops' coordinates: the price never depends on where the trip ends,
    and with them the parse would look the drive up again for the drop-off time."""
    unplaced = [stop | {"lat": "", "lng": ""} for stop in payload["stops"]]
    data = parse_draft(payload | {"stops": unplaced})
    extras = data.pop("extras")
    for key in ("stops", "passenger_list", "international", "greeters"):
        data.pop(key)
    trip = Reservation(**data)
    trip.extras_total = sum(
        (TripExtra(kind=e["kind"], amount=e["amount"]).signed_amount for e in extras),
        Decimal("0.00"),
    )
    return trip.line_total


# ---- upload ----------------------------------------------------------------------------


def _fail(run: ImportRun, error: str) -> None:
    run.status = ImportRun.Status.FAILED
    run.error = error
    run.save(update_fields=["status", "error", "updated_at"])


def _lookup_tables(dataset: tablib.Dataset) -> dict:
    """Vehicles, service types, airports and airlines the file names, keyed for matching."""
    codes = set()
    airline_codes = set()
    if len(dataset):
        for _key, title in ENDS:
            for column, bucket in (("airport code", codes), ("airline code", airline_codes)):
                name = f"{title} {column}"
                if name in dataset.headers:
                    bucket.update(v.strip().upper() for v in dataset[name] if v and v.strip())
    airports: dict[str, Airport] = {}
    rows = Airport.objects.filter(is_active=True, serves_ground_transport=True, iata__in=codes)
    # Large airports first, so a code two rows share resolves to the one people fly into.
    for airport in rows.order_by("size", "pk"):
        airports.setdefault(airport.iata.upper(), airport)
    return {
        "vehicles": {v.name.lower(): v for v in VehicleType.objects.filter(active=True)},
        "services": {
            s.name.lower(): s
            for s in ServiceType.objects.filter(active=True).order_by(Lower("name"))
        },
        "airports": airports,
        "airlines": {
            a.iata.upper(): a
            for a in Airline.objects.filter(is_active=True, iata__in=airline_codes)
        },
    }


def _error(row: int, values: dict, reason: str) -> dict:
    return {"row": row, "outcome": "error", "values": values, "reason": reason}


def start_preview(run: ImportRun) -> None:
    """Read the stored file into rows: every row is checked now, with no network call.

    Rows with street addresses wait as "pending" for `resolve_batch`; a file problem fails
    the run, exactly as the contacts import does."""
    try:
        if run.file.size > MAX_BYTES:
            return _fail(run, TOO_BIG)
        with run.file.open("rb") as stored:
            content = io.BytesIO(stored.read())
        parsed = read_rows(
            content, sheet=SHEET, columns=TRIP_COLUMNS, required="Date", is_example=_is_example
        )
    except FileError as exc:
        return _fail(run, str(exc))
    except OSError:
        logger.warning("Import run %s: uploaded file missing from storage", run.pk)
        return _fail(run, UPLOAD_MISSING)
    dataset = parsed.dataset
    total = len(dataset) + len(parsed.row_errors)
    if total > MAX_TRIPS:
        return _fail(run, TOO_MANY_TRIPS.format(n=total))
    if total == 0:
        return _fail(run, NO_ROWS)

    tables = _lookup_tables(dataset)
    rows = [
        _error(e["row"], e["values"], f"Type {e['column']} as text, not an Excel date")
        for e in parsed.row_errors
    ]
    lookups: dict[str, dict] = {}
    for raw in dataset.dict:
        number = int(raw.pop(ROW_COLUMN))
        values = {k: v for k, v in raw.items() if v}
        try:
            trip = parse_row(values, tables)
        except RowError as error:
            rows.append(_error(number, values, str(error)))
            continue
        for end in trip["ends"]:
            if end["kind"] == "street":
                lookups.setdefault(
                    end["key"], {"query": end["query"], "status": "pending", "attempts": 0}
                )
        rows.append({"row": number, "outcome": "pending", "values": values, "trip": trip})
    run.rows = sorted(rows, key=lambda r: r["row"])
    run.lookups = lookups
    run.preview_counts = {
        "examples": parsed.examples,
        "ignored_columns": parsed.ignored_columns,
    } | _tally(run)
    run.status = ImportRun.Status.PREVIEWED
    run.error = ""
    run.save(update_fields=["rows", "lookups", "preview_counts", "status", "error", "updated_at"])


def _tally(run: ImportRun) -> dict:
    tally = {"ready": 0, "errors": 0, "pending": 0, "added": 0}
    adds = Decimal("0.00")
    for row in run.rows:
        outcome = row["outcome"]
        if outcome == "ready":
            tally["ready"] += 1
            adds += Decimal(row["total"])
        elif outcome == "error":
            tally["errors"] += 1
        elif outcome == "pending":
            tally["pending"] += 1
        elif outcome == "added":
            tally["added"] += 1
            adds += Decimal(row["total"])
    before = run.lead.quote_total if run.lead_id else Decimal("0.00")
    return tally | {"adds": _money(adds), "before": _money(before)}


# ---- resolving addresses ----------------------------------------------------------------


class _Pacer:
    """Keeps LocationIQ calls LOOKUP_SPACING apart and stops starting them past the budget."""

    def __init__(self, budget: float) -> None:
        self.started = time.monotonic()
        self.budget = budget
        # The previous poll may have called LocationIQ a moment ago: the first call waits too.
        self.last = self.started

    @property
    def spent(self) -> bool:
        return time.monotonic() - self.started >= self.budget

    def wait(self) -> None:
        pause = LOOKUP_SPACING - (time.monotonic() - self.last)
        if pause > 0:
            time.sleep(pause)
        self.last = time.monotonic()


def _look_up(lookups: dict, pacer: _Pacer) -> None:
    """Geocode pending addresses until the budget runs out or LocationIQ is busy. An address
    that got a busy answer waits out its backoff before it is asked again."""
    now = timezone.now().timestamp()
    for entry in lookups.values():
        if entry["status"] != "pending" or entry.get("retry_at", 0) > now:
            continue
        if pacer.spent:
            return
        pacer.wait()
        try:
            lat, lng = geocoding.geocode_us(entry["query"], timeout=LOOKUP_TIMEOUT)
        except geocoding.GeocodeUnavailable:
            entry["attempts"] += 1
            if entry["attempts"] >= MAX_ATTEMPTS:
                entry["status"] = "failed"
            else:
                entry["retry_at"] = now + BACKOFF_SECONDS * entry["attempts"]
            return  # busy: stop asking for now
        except geocoding.GeocodeError:
            entry["status"] = "missing"
        else:
            entry.update(status="found", lat=str(lat), lng=str(lng))


def _zone(end: dict) -> str:
    return end.get("zone") or timezones.timezone_at(end["lat"], end["lng"]) or settings.TIME_ZONE


def _place(trip: dict, lookups: dict) -> list[dict] | None:
    """Both ends with coordinates; None while a lookup is pending; RowError when one failed."""
    placed = []
    for end, (_key, title) in zip(trip["ends"], ENDS, strict=True):
        if end["kind"] == "airport":
            placed.append(end)
            continue
        entry = lookups[end["key"]]
        if entry["status"] == "pending":
            return None
        if entry["status"] == "missing":
            raise RowError(f"{title} address not found in the US")
        if entry["status"] == "failed":
            raise RowError(f"Couldn't look up the {title} address — upload the file again later")
        placed.append(end | {"lat": entry["lat"], "lng": entry["lng"]})
    return placed


def pickup_passed(trip: dict, zone: str) -> bool:
    """True when the pickup is not after now, in the trip's own zone."""
    when = datetime.combine(
        date.fromisoformat(trip["date"]), clock.fromisoformat(trip["time"]), ZoneInfo(zone)
    )
    return when <= timezone.now()


def _finish(row: dict, ends: list[dict], pacer: _Pacer) -> bool:
    """Price a row whose ends are placed. False when the budget ran out first."""
    trip = row["trip"]
    zone = _zone(ends[0])
    if pickup_passed(trip, zone):
        raise RowError("Pickup is in the past")
    drive = None
    if trip["trip_type"] == Reservation.TripType.TRANSFER:
        if pacer.spent:
            return False
        pacer.wait()
        first, last = ends
        drive = geocoding.drive_seconds(
            first["lat"], first["lng"], last["lat"], last["lng"], timeout=LOOKUP_TIMEOUT
        )
    payload = build_payload(trip, ends)
    try:
        total = line_total(payload)
    except DraftError as error:
        raise RowError(str(error).capitalize()) from error
    row.update(outcome="ready", payload=payload, total=_money(total), zone=zone, drive=drive)
    return True


def resolve_batch(run_pk: int, *, budget: float = BUDGET_SECONDS) -> dict:
    """Look up addresses and price the rows that are complete, for about `budget` seconds.

    Holds the run's row lock, so a second tab polling the same run waits rather than asking
    LocationIQ the same questions. Returns how many rows still wait."""
    pacer = _Pacer(budget)
    with transaction.atomic():
        run = ImportRun.objects.select_for_update().select_related("lead").get(pk=run_pk)
        if run.status == ImportRun.Status.PREVIEWED and run.screen == ImportRun.Screen.TRIPS:
            _look_up(run.lookups, pacer)
            for row in run.rows:
                if row["outcome"] != "pending":
                    continue
                try:
                    ends = _place(row["trip"], run.lookups)
                    if ends is not None and not _finish(row, ends, pacer):
                        break
                except RowError as error:
                    row.update(outcome="error", reason=str(error))
            run.preview_counts = run.preview_counts | _tally(run)
            run.save(update_fields=["rows", "lookups", "preview_counts", "updated_at"])
        pending = sum(1 for row in run.rows if row["outcome"] == "pending")
        waits = [
            entry["retry_at"] - timezone.now().timestamp()
            for entry in run.lookups.values()
            if entry["status"] == "pending" and "retry_at" in entry
        ]
    # How long the page should wait before asking again: until the next address may be retried.
    wait = max(0, min(waits)) if pending and waits else 0
    return {"pending": pending, "done": pending == 0, "wait": round(wait, 1)}


# ---- applying -------------------------------------------------------------------------


def order_closed(lead: Lead) -> str:
    """Why trips can't be added to this order, or "" when they can. Not to a lost (or
    cancelled) order, a GNet request's, or one imported from LimoAnywhere as history."""
    if lead.imported_history:
        return HISTORY_CLOSED
    if lead.status == Lead.Status.LOST or lead.farm_in is not None:
        return ORDER_CLOSED
    return ""


def _add(lead: Lead, row: dict, user) -> None:
    """Save one ready row through the editor's save, or turn it into an error row."""
    trip = row["trip"]
    if pickup_passed(trip, row["zone"]):
        row.update(outcome="error", reason="Pickup is in the past")
        return
    stops = row["payload"]["stops"]
    if trip["trip_type"] == Reservation.TripType.TRANSFER:
        # The route was looked up at preview; this worker's cache may never have seen it.
        first, last = stops[0], stops[-1]
        geocoding.remember_drive_seconds(
            first["lat"], first["lng"], last["lat"], last["lng"], row.get("drive")
        )
    try:
        with transaction.atomic():
            saved = save_reservation_from_draft(lead, row["payload"], user=user)
    except DraftError as error:
        row.update(outcome="error", reason=str(error).capitalize())
        return
    except DatabaseError:
        # A value the parse let through but a column can't hold: this row only, never the
        # batch, or every retry would stop on the same row.
        logger.exception("Trip import: row %s could not be saved", row["row"])
        row.update(outcome="error", reason="This trip couldn't be saved. Check its numbers.")
        return
    row.update(outcome="added", trip_id=saved.pk, total=_money(saved.line_total))


def apply_batch(run_pk: int, *, user, budget: float = BUDGET_SECONDS) -> dict:
    """Add ready rows to the order for about `budget` seconds (at least one per call).

    Each call is one transaction holding the run's row lock, so a second tab waits and then
    finds the rows already added. The first call moves the run to APPLYING; the call that
    adds the last row takes a draft order out of Draft once and marks the run APPLIED.
    Every write is credited to `user` under cid "import-<run id>".
    """
    started = time.monotonic()
    with transaction.atomic():
        run = ImportRun.objects.select_for_update().get(pk=run_pk)
        if run.status == ImportRun.Status.APPLIED:
            raise ApplyRefused(ALREADY_APPLIED)
        applying = run.status == ImportRun.Status.APPLYING
        if run.screen != ImportRun.Screen.TRIPS or run.lead_id is None:
            raise ApplyRefused(NOT_APPLICABLE)
        if not applying:
            if run.status != ImportRun.Status.PREVIEWED:
                raise ApplyRefused(NOT_APPLICABLE)
            if run.is_expired:
                raise ApplyRefused(EXPIRED)
            if any(row["outcome"] == "pending" for row in run.rows):
                raise ApplyRefused(STILL_CHECKING)
        lead = Lead.objects.get(pk=run.lead_id)
        if closed := order_closed(lead):
            raise ApplyRefused(closed)
        if not applying:
            run.status = ImportRun.Status.APPLYING
            run.applied_by = user
            run.counts = {"before": _money(lead.quote_total)}
        added = 0
        with audit_context(actor=user, source=f"import: {run.filename}", cid=f"import-{run.pk}"):
            for row in run.rows:
                if row["outcome"] != "ready":
                    continue
                if added and time.monotonic() - started >= budget:
                    break
                _add(lead, row, user)
                added += 1
                # The first trip saved takes a draft order out of Draft, as by hand: a run
                # left partway must not hide the trips it added. Once; it reads NEW after.
                if row["outcome"] == "added" and lead.status == Lead.Status.DRAFT:
                    leave_draft(lead)
            remaining = sum(1 for row in run.rows if row["outcome"] == "ready")
            if remaining == 0:
                tally = _tally(run)
                run.counts = run.counts | {
                    "added": tally["added"],
                    "errors": tally["errors"],
                    "after": _money(lead.quote_total),
                }
                run.status = ImportRun.Status.APPLIED
                run.applied_at = timezone.now()
        run.save(
            update_fields=["rows", "counts", "status", "applied_by", "applied_at", "updated_at"]
        )
    done = sum(1 for row in run.rows if row["outcome"] == "added")
    return {"done": remaining == 0, "applied": done, "remaining": remaining}
