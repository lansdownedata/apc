"""Reading the two LimoAnywhere exports for the trip backfill (APC-146).

File C is the 27-column trip report plus `Affiliate Total Net Pay`; File B is the 53-column
report whose `Airport Code`, `Airline Code` and `Flight Number` appear twice (pickup set
first). Both are read by header name, order free and case-blind; B's repeated names by the
order they appear in, so its first `Airport Code` is the pickup's and the second the
drop-off's. The two join on `Conf#`. Nothing here touches the database.
"""

from __future__ import annotations

import csv
import io
import re
from datetime import date, datetime, timedelta
from decimal import Decimal, InvalidOperation

C_COLUMNS: tuple[str, ...] = (
    "Conf#",
    "PO/Client #",
    "Booker IATA",
    "Last Four of CC",
    "Type",
    "PU Date",
    "PU Time",
    "DO Time",
    "Primary Agent",
    "Company Id",
    "Affiliate First Name",
    "Affiliate Last Name",
    "Billing Contact",
    "Passenger Name",
    "Alias",
    "Group",
    "Pickup Address",
    "Drop-Off Address",
    "Pax #",
    "Primary Driver",
    "Primary Vehicle",
    "Vehicle Type",
    "Service Type",
    "Date Time Created",
    "Status",
    "Pmt Method Name",
    "Trip Total",
    "Affiliate Total Net Pay",
)

B_COLUMNS: tuple[str, ...] = (
    "PU Date",
    "PU Time",
    "DO Time",
    "Pickup Address",
    "Pickup City",
    "State",
    "Pickup Postal Code",
    "Pickup Latitude",
    "Pickup Longitude",
    "Airline Code",
    "Airport Code",
    "Flight Number",
    "POI Name",
    "Drop-Off Address",
    "Drop-Off City",
    "Drop-Off State",
    "Drop-Off Postal Code",
    "Drop-Off Latitude",
    "Drop-Off Longitude",
    "Airport Code",
    "Airline Code",
    "Flight Number",
    "Billing Contact",
    "Passenger First Name",
    "Passenger Last Name",
    "Passenger Phone",
    "Passenger Email Address",
    "Booking Contact First Name",
    "Booking Contact Last Name",
    "Conf#",
    "PO/Client #",
    "Voucher #",
    "Pmt Method Type",
    "Pmt Method Name",
    "Payment Status",
    "Last Four of CC",
    "Total Payments",
    "Primary Driver",
    "Affiliate Name",
    "Primary Agent",
    "Group",
    "Company Id",
    "Pax #",
    "Service Type",
    "Type",
    "Reservation State Type",
    "Vehicle Type",
    "Occasion",
    "Referral Source",
    "Date Time Created",
    "Duration",
    "Primary Vehicle",
    "Invoice #",
)

# B's columns under unique keys: a repeated name's second appearance is the drop-off's.
_DROP_OFF_REPEATS = {"Airport Code", "Airline Code", "Flight Number"}


def _b_keys() -> tuple[str, ...]:
    seen: set[str] = set()
    keys = []
    for name in B_COLUMNS:
        if name in _DROP_OFF_REPEATS:
            keys.append(f"Drop-Off {name}" if name in seen else f"Pickup {name}")
            seen.add(name)
        else:
            keys.append(name)
    return tuple(keys)


B_KEYS = _b_keys()

MAX_BYTES = 5 * 1024 * 1024
MAX_ROWS = 10_000

TOO_BIG = "{file} is over 5 MB. Export at most 10,000 trips at a time."
TOO_MANY = "{file} has {n:,} rows. Export at most 10,000 trips at a time."
NOT_CSV = "{file} isn't a CSV export. Export the report from LimoAnywhere as CSV."
MISSING = "{file} is missing these columns: {names}."
EMPTY = "{file} has no trips."


class FileProblem(Exception):
    """A file that can't be read at all; str(e) is the sentence for the page."""


class RowError(Exception):
    """A trip that can't be imported; str(e) is the reason."""


# ---- files ---------------------------------------------------------------------------


def _decode(content: bytes, label: str) -> str:
    for encoding in ("utf-8-sig", "cp1252"):
        try:
            return content.decode(encoding)
        except UnicodeDecodeError:
            continue
    raise FileProblem(NOT_CSV.format(file=label))


def _norm_header(name: str) -> str:
    return re.sub(r"\s+", " ", (name or "").strip()).casefold()


def _positions(header: list[str], columns: tuple[str, ...], label: str) -> list[int]:
    """The index in `header` of each of `columns`, a repeated name taking its next
    appearance; FileProblem naming every column not found."""
    taken: dict[str, int] = {}
    found, missing = [], []
    normed = [_norm_header(h) for h in header]
    for name in columns:
        key = _norm_header(name)
        start = taken.get(key, -1) + 1
        try:
            at = normed.index(key, start)
        except ValueError:
            missing.append(name)
            continue
        taken[key] = at
        found.append(at)
    if missing:
        names = ", ".join(dict.fromkeys(missing))
        raise FileProblem(MISSING.format(file=label, names=names))
    return found


def _clean_piece(text: str) -> str:
    return text.strip().strip('"').strip()


def mend(cells: list[str], width: int, spill: int) -> list[str]:
    """A row with more cells than headers: a stray quote inside the address at `spill` split
    it. The extra cells are that address's pieces, joined with ", " and stripped of quotes;
    every column before it and after it keeps its place."""
    extra = len(cells) - width
    if extra <= 0:
        return cells
    pieces = [_clean_piece(c) for c in cells[spill : spill + extra + 1]]
    merged = ", ".join(p for p in pieces if p)
    return [*cells[:spill], merged, *cells[spill + extra + 1 :]]


def read_file(
    content: bytes, columns: tuple[str, ...], keys: tuple[str, ...], label: str
) -> tuple[list[dict], list[dict]]:
    """(records, errors): each data row as {key: stripped text, "_row": line number}, and
    each row that can't be read as {"row", "reason"}. FileProblem for the file as a whole."""
    if len(content) > MAX_BYTES:
        raise FileProblem(TOO_BIG.format(file=label))
    text = _decode(content, label)
    try:
        rows = list(csv.reader(io.StringIO(text, newline="")))
    except csv.Error:
        raise FileProblem(NOT_CSV.format(file=label)) from None
    rows = [r for r in rows if any(c.strip() for c in r)]
    if not rows:
        raise FileProblem(EMPTY.format(file=label))
    header, body = rows[0], rows[1:]
    if len(body) > MAX_ROWS:
        raise FileProblem(TOO_MANY.format(file=label, n=len(body)))
    if not body:
        raise FileProblem(EMPTY.format(file=label))
    at = _positions(header, columns, label)
    spill = at[columns.index("Pickup Address")]
    records, errors = [], []
    for number, cells in enumerate(body, start=2):
        if len(cells) < len(header):
            errors.append({"row": number, "reason": f"{label}: this row is missing cells"})
            continue
        cells = mend(cells, len(header), spill)
        record = {key: cells[i].strip() for key, i in zip(keys, at, strict=True)}
        record["_row"] = number
        records.append(record)
    return records, errors


def read_c(content: bytes) -> tuple[list[dict], list[dict]]:
    return read_file(content, C_COLUMNS, C_COLUMNS, "The trip report")


def read_b(content: bytes) -> tuple[list[dict], list[dict]]:
    return read_file(content, B_COLUMNS, B_KEYS, "The address report")


# ---- cells ---------------------------------------------------------------------------


def money(text: str, column: str) -> Decimal:
    """ "$1,681.63" -> Decimal; blank is 0."""
    cleaned = (text or "").replace("$", "").replace(",", "").strip()
    if not cleaned:
        return Decimal("0.00")
    try:
        amount = Decimal(cleaned)
    except InvalidOperation:
        raise RowError(f"{column} isn't an amount") from None
    if not amount.is_finite() or amount < 0 or amount > Decimal("99999999.99"):
        raise RowError(f"{column} isn't an amount")
    return amount.quantize(Decimal("0.01"))


def day(text: str, column: str) -> date:
    try:
        return datetime.strptime(text.strip(), "%m/%d/%Y").date()
    except ValueError:
        raise RowError(f"{column} must look like 03/14/2025") from None


def clock(text: str, column: str):
    try:
        return datetime.strptime(re.sub(r"\s+", " ", text.strip().upper()), "%I:%M %p").time()
    except ValueError:
        raise RowError(f"{column} must look like 02:30 PM") from None


def stamp(text: str, column: str) -> datetime:
    try:
        return datetime.strptime(re.sub(r"\s+", " ", text.strip().upper()), "%m/%d/%Y %I:%M %p")
    except ValueError:
        raise RowError(f"{column} must look like 03/01/2025 09:15 AM") from None


def coordinate(text: str, limit: int) -> str:
    """A latitude/longitude as text, or "" when blank, zero or out of range."""
    try:
        value = Decimal((text or "").strip())
    except InvalidOperation:
        return ""
    if not value.is_finite() or value == 0 or abs(value) > limit:
        return ""
    return str(value.quantize(Decimal("0.000001")))


def duration(text: str) -> str:
    """LimoAnywhere's Duration in hours ("4", "4.5" or "4:30") as text, or "" when blank,
    zero or unreadable. It only describes the trip, so it never fails the row."""
    text = (text or "").strip()
    try:
        if ":" in text:
            whole, minutes = text.split(":", 1)
            value = Decimal(int(whole or 0)) + Decimal(int(minutes)) / 60
        else:
            value = Decimal(text)
    except (InvalidOperation, ValueError):
        return ""
    if not value.is_finite() or value <= 0 or value >= 1000:
        return ""
    return str(value.quantize(Decimal("0.01")))


def norm_name(name: str) -> str:
    """The matching key for a person or company name: casefold, no dots, single spaces."""
    return re.sub(r"\s+", " ", (name or "").replace(".", "").casefold()).strip()


# ---- one trip ------------------------------------------------------------------------


def _end(b: dict, title: str, address: str) -> dict:
    prefix = "Pickup" if title == "Pickup" else "Drop-Off"
    state = b.get("State" if title == "Pickup" else "Drop-Off State", "")
    return {
        "address": address[:255],
        "city": b.get(f"{prefix} City", ""),
        "state": state.upper(),
        "postal": b.get(f"{prefix} Postal Code", ""),
        "lat": coordinate(b.get(f"{prefix} Latitude", ""), 90),
        "lng": coordinate(b.get(f"{prefix} Longitude", ""), 180),
        "airport": b.get(f"{prefix} Airport Code", "").upper(),
        "airline": b.get(f"{prefix} Airline Code", "").upper(),
        "flight": b.get(f"{prefix} Flight Number", ""),
        "name": b.get("POI Name", "")[:160] if title == "Pickup" else "",
    }


def parse_trip(c: dict, b: dict) -> dict:
    """One joined trip as plain JSON-able values, or RowError with every problem joined."""
    problems: list[str] = []

    def check(fn, *args):
        try:
            return fn(*args)
        except RowError as error:
            problems.append(str(error))
            return None

    pickup_day = check(day, c.get("PU Date", ""), "PU Date")
    pickup_at = check(clock, c.get("PU Time", ""), "PU Time")
    drop_text = c.get("DO Time", "")
    drop_at = check(clock, drop_text, "DO Time") if drop_text else None
    created = check(stamp, c.get("Date Time Created", ""), "Date Time Created")
    total = check(money, c.get("Trip Total", ""), "Trip Total")
    net_pay = check(money, c.get("Affiliate Total Net Pay", ""), "Affiliate Total Net Pay")
    paid = check(money, b.get("Total Payments", ""), "Total Payments")
    other_day = b.get("PU Date", "")
    if pickup_day and other_day and check(day, other_day, "PU Date") not in (None, pickup_day):
        problems.append("The two files disagree on the pickup date")
    customer = re.sub(r"\s+", " ", c.get("Billing Contact", "")).strip()
    if not customer:
        problems.append("Billing Contact is blank")
    pax_text = c.get("Pax #", "").strip() or "1"
    try:
        pax = max(int(Decimal(pax_text)), 1)
    except (InvalidOperation, ValueError):
        problems.append("Pax # isn't a number")
        pax = 1
    if problems:
        raise RowError("; ".join(dict.fromkeys(problems)))

    drop_day = None
    if drop_at is not None:
        drop_day = pickup_day + timedelta(days=1) if drop_at < pickup_at else pickup_day
    passenger = " ".join(
        p for p in (b.get("Passenger First Name", ""), b.get("Passenger Last Name", "")) if p
    ) or c.get("Passenger Name", "")
    booker = " ".join(
        p
        for p in (b.get("Booking Contact First Name", ""), b.get("Booking Contact Last Name", ""))
        if p
    )
    return {
        "conf": c["Conf#"],
        "row": c["_row"],
        "type": c.get("Type", ""),
        "status": c.get("Status", ""),
        "customer": customer[:200],
        "customer_key": norm_name(customer),
        "booker": booker,
        "date": pickup_day.isoformat(),
        "time": pickup_at.strftime("%H:%M"),
        "drop_date": drop_day.isoformat() if drop_day else "",
        "drop_time": drop_at.strftime("%H:%M") if drop_at else "",
        "created": created.isoformat(),
        "pax": pax,
        "hours": duration(b.get("Duration", "")),
        "vehicle": c.get("Vehicle Type", ""),
        "service": c.get("Service Type", ""),
        "total": str(total),
        "net_pay": str(net_pay),
        "paid": str(paid),
        "payment_status": b.get("Payment Status", "").upper(),
        "invoice": b.get("Invoice #", "")[:64],
        "po": c.get("PO/Client #", "")[:120],
        "vendor": re.sub(r"\s+", " ", b.get("Affiliate Name", "")).strip(),
        "passenger": passenger[:120],
        "passenger_phone": b.get("Passenger Phone", ""),
        "passenger_email": b.get("Passenger Email Address", ""),
        "ends": [
            _end(b, "Pickup", c.get("Pickup Address", "")),
            _end(b, "Drop-off", c.get("Drop-Off Address", "")),
        ],
    }


def join(c_records: list[dict], b_records: list[dict]) -> tuple[list[dict], list[dict]]:
    """(trips, errors) of the two files joined on Conf#. A Conf# in only one file, repeated
    in either, or blank, is a row error; so is a row `parse_trip` refuses."""
    errors: list[dict] = []
    by_conf: dict[str, list[dict]] = {}
    for record in b_records:
        by_conf.setdefault(record.get("Conf#", ""), []).append(record)
    seen_c: dict[str, int] = {}
    for record in c_records:
        conf = record.get("Conf#", "")
        seen_c[conf] = seen_c.get(conf, 0) + 1
    trips = []
    for record in c_records:
        conf = record.get("Conf#", "")
        base = {"row": record["_row"], "conf": conf, "customer": record.get("Billing Contact", "")}
        if not conf:
            errors.append(base | {"reason": "Conf# is blank"})
            continue
        if seen_c[conf] > 1 or len(by_conf.get(conf, [])) > 1:
            errors.append(base | {"reason": f"Conf# {conf} appears more than once"})
            continue
        matches = by_conf.get(conf)
        if not matches:
            errors.append(base | {"reason": f"Conf# {conf} isn't in the address report"})
            continue
        try:
            trips.append(parse_trip(record, matches[0]))
        except RowError as error:
            errors.append(base | {"reason": str(error)})
    c_confs = set(seen_c)
    for conf, records in by_conf.items():
        if conf and conf not in c_confs:
            record = records[0]
            errors.append(
                {
                    "row": record["_row"],
                    "conf": conf,
                    "customer": record.get("Billing Contact", ""),
                    "reason": f"Conf# {conf} isn't in the trip report",
                }
            )
    return trips, errors
