"""Synthetic LimoAnywhere exports for the backfill tests (APC-146).

The headers are the real ones, File B's repeated names included; every value is made up.
`c_row` / `b_row` give one trip in each file, keyed so a test overrides only what it is about.
File B's second "Airport Code", "Airline Code" and "Flight Number" (the drop-off set) are
overridden as "Drop-Off Airport Code" and so on.
"""

import csv
import io

from apps.imports import la_parse

PICKUP = "1600 Pennsylvania Ave NW, Washington, DC, 20500, US"
DROPOFF = "1401 Pennsylvania Ave NW, Washington, DC, 20004, US"


def c_row(**cells) -> dict:
    base = {
        "Conf#": "50001",
        "Type": "FARM_OUT",
        "PU Date": "03/14/2025",
        "PU Time": "02:30 PM",
        "DO Time": "06:30 PM",
        "Billing Contact": "Jordan Example",
        "Passenger Name": "Pat Rider",
        "Pickup Address": PICKUP,
        "Drop-Off Address": DROPOFF,
        "Pax #": "3",
        "Vehicle Type": "Luxury Sedans",
        "Service Type": "Hourly/As Directed",
        "Date Time Created": "03/01/2025 09:15 AM",
        "Status": "Done",
        "Pmt Method Name": "Direct Bill/Invoice",
        "Trip Total": "1,681.63",
        "Affiliate Total Net Pay": "1,200.00",
    }
    base.update(cells)
    return base


def b_row(**cells) -> dict:
    base = {
        "PU Date": "03/14/2025",
        "PU Time": "02:30 PM",
        "Pickup Address": PICKUP,
        "Pickup City": "Washington",
        "State": "DC",
        "Pickup Postal Code": "20500",
        "Pickup Latitude": "38.8977",
        "Pickup Longitude": "-77.0365",
        "Drop-Off Address": DROPOFF,
        "Drop-Off City": "Washington",
        "Drop-Off State": "DC",
        "Drop-Off Postal Code": "20004",
        "Drop-Off Latitude": "38.8966",
        "Drop-Off Longitude": "-77.0326",
        "Billing Contact": "Jordan Example",
        "Passenger First Name": "Pat",
        "Passenger Last Name": "Rider",
        "Passenger Phone": "+12025550143",
        "Passenger Email Address": "pat.rider@example.com",
        "Booking Contact First Name": "Jordan",
        "Booking Contact Last Name": "Example",
        "Conf#": "50001",
        "Payment Status": "PAID",
        "Total Payments": "1,681.63",
        "Affiliate Name": "Example Coach, Inc",
        "Pax #": "3",
        "Service Type": "Hourly/As Directed",
        "Type": "FARM_OUT",
        "Vehicle Type": "Luxury Sedans",
        "Date Time Created": "03/01/2025 09:15 AM",
        "Duration": "4",
        "Invoice #": "",
    }
    base.update(cells)
    return base


def _cells(columns: tuple[str, ...], keys: tuple[str, ...], row: dict) -> list[str]:
    return [row.get(key, "") for key in keys]


def c_bytes(rows: list[dict], *, headers=None) -> bytes:
    headers = list(headers or la_parse.C_COLUMNS)
    return _csv(headers, [[r.get(h, "") for h in headers] for r in rows])


def b_bytes(rows: list[dict], *, headers=None) -> bytes:
    headers = list(headers or la_parse.B_COLUMNS)
    keys = la_parse.B_KEYS if headers == list(la_parse.B_COLUMNS) else headers
    return _csv(headers, [[r.get(k, "") for k in keys] for r in rows])


def _csv(headers: list[str], rows: list[list[str]]) -> bytes:
    out = io.StringIO()
    writer = csv.writer(out)
    writer.writerow(headers)
    writer.writerows(rows)
    return out.getvalue().encode("utf-8")


def stray_quote(content: bytes, conf: str) -> bytes:
    """The real export's broken row: a stray quote in the pickup address splits it into extra
    cells. Rewrites `conf`'s row so its pickup address reads `Hangar 5, WV, 25405"` unquoted."""
    lines = content.decode("utf-8").splitlines(keepends=True)
    for i, line in enumerate(lines):
        if f",{conf}," in line or line.startswith(f"{conf},"):
            lines[i] = line.replace(f'"{PICKUP}"', 'Hangar 5, WV, 25405"', 1)
    return "".join(lines).encode("utf-8")


def la_day(offset: int) -> str:
    """A pickup date `offset` days from today, as LimoAnywhere writes it."""
    from datetime import timedelta

    from django.utils import timezone

    return (timezone.localdate() + timedelta(days=offset)).strftime("%m/%d/%Y")


def trip_pair(conf: str, offset: int, **cells) -> tuple[dict, dict]:
    """One trip in both files, `offset` days from today; `cells` go to whichever file has
    that column (both, for the shared ones)."""
    c = c_row(**{"Conf#": conf, "PU Date": la_day(offset)})
    b = b_row(**{"Conf#": conf, "PU Date": la_day(offset)})
    for key, value in cells.items():
        if key in la_parse.C_COLUMNS:
            c[key] = value
        if key in la_parse.B_KEYS:
            b[key] = value
    return c, b


def preview(pairs, *, user=None, filename="report.csv"):
    """A LimoAnywhere run previewed from `(c_row, b_row)` pairs."""
    from apps.imports import la_import
    from apps.imports.factories import ImportRunFactory
    from apps.imports.models import ImportRun

    fields = {"screen": ImportRun.Screen.LA_TRIPS, "filename": filename}
    if user is not None:
        fields["user"] = user
    run = ImportRunFactory(**fields)
    la_import.start_preview(run, c_bytes([c for c, _ in pairs]), b_bytes([b for _, b in pairs]))
    run.refresh_from_db()
    return run


def apply_all(run, user, **kw):
    from apps.imports import la_import

    while not la_import.apply_batch(run.pk, user=user, **kw)["done"]:
        pass
    run.refresh_from_db()
    return run
