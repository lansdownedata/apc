"""Building and previewing trip workbooks in tests (APC-144)."""

from datetime import timedelta
from decimal import Decimal

from django.core.files.base import ContentFile
from django.utils import timezone

from apps.imports import trips
from apps.imports.factories import ImportRunFactory
from apps.imports.models import ImportRun

from .helpers import make_xlsx

HEADERS = [c.name for c in trips.TRIP_COLUMNS]
WHITE_HOUSE = (Decimal("38.897700"), Decimal("-77.036500"))
WILLARD = (Decimal("38.896600"), Decimal("-77.032600"))
PLACES = {
    "1600 pennsylvania ave nw, washington, dc 20500": WHITE_HOUSE,
    "1401 pennsylvania ave nw, washington, dc 20004": WILLARD,
}


def _day(offset=10) -> str:
    return (timezone.localdate() + timedelta(days=offset)).isoformat()


def _row(**cells) -> dict:
    """A transfer from the White House to the Willard, ten days out, in a Sedan."""
    base = {
        "Date": _day(),
        "Pickup time": "14:30",
        "Trip type": "Transfer",
        "Vehicle": "Sedan",
        "Pickup street": "1600 Pennsylvania Ave NW",
        "Pickup city": "Washington",
        "Pickup state": "DC",
        "Pickup ZIP": "20500",
        "Drop-off place name": "The Willard",
        "Drop-off street": "1401 Pennsylvania Ave NW",
        "Drop-off city": "Washington",
        "Drop-off state": "DC",
        "Drop-off ZIP": "20004",
    }
    base.update(cells)
    return base


def _workbook(rows, *, headers=HEADERS) -> bytes:
    body = make_xlsx(headers, [[r.get(h, "") for h in headers] for r in rows], sheet="Trips")
    return body.read()


def _upload(lead, rows, *, headers=HEADERS, **fields) -> ImportRun:
    run = ImportRunFactory(
        screen=ImportRun.Screen.TRIPS, lead=lead, filename="trips.xlsx", **fields
    )
    run.file.save("trips.xlsx", ContentFile(_workbook(rows, headers=headers)))
    trips.start_preview(run)
    run.refresh_from_db()
    return run


def _resolved(lead, rows, **kw) -> ImportRun:
    run = _upload(lead, rows, **kw)
    while trips.resolve_batch(run.pk)["pending"]:
        pass
    run.refresh_from_db()
    return run


def _reasons(run) -> list[str]:
    return [r["reason"] for r in run.rows if r["outcome"] == "error"]
