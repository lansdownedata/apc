"""Trips imported into an order: columns, row checks, address lookups (APC-144).

LocationIQ is never called: `geocode_us` and `drive_seconds` are replaced per test.
"""

from datetime import date, datetime, timedelta
from decimal import Decimal
from zoneinfo import ZoneInfo

import pytest
from django.core.files.base import ContentFile
from django.utils import timezone
from openpyxl import load_workbook

from apps.addresses.factories import AirlineFactory, AirportFactory
from apps.imports import trips
from apps.imports.factories import ImportRunFactory
from apps.imports.models import ImportRun
from apps.imports.xlsx import ACCEPTED_SHEET
from apps.integrations import geocoding
from apps.leads.factories import LeadFactory, ServiceTypeFactory, VehicleTypeFactory
from apps.reservations.drafts import save_reservation_from_draft

from .helpers import make_xlsx

pytestmark = pytest.mark.django_db

HEADERS = [c.name for c in trips.TRIP_COLUMNS]
WHITE_HOUSE = (Decimal("38.897700"), Decimal("-77.036500"))
WILLARD = (Decimal("38.896600"), Decimal("-77.032600"))
PLACES = {
    "1600 pennsylvania ave nw, washington, dc 20500": WHITE_HOUSE,
    "1401 pennsylvania ave nw, washington, dc 20004": WILLARD,
}


@pytest.fixture(autouse=True)
def _media(settings, tmp_path):
    settings.MEDIA_ROOT = tmp_path


@pytest.fixture(autouse=True)
def _no_pause(monkeypatch):
    monkeypatch.setattr(trips, "LOOKUP_SPACING", 0)


@pytest.fixture
def lookups(monkeypatch):
    """The fake LocationIQ: PLACES answer, anything else is not found. Records each query."""
    calls = []

    def fake(query, *, timeout=None):
        calls.append(query)
        try:
            return PLACES[query.lower()]
        except KeyError:
            raise geocoding.GeocodeError("no match") from None

    monkeypatch.setattr(trips.geocoding, "geocode_us", fake)
    monkeypatch.setattr(trips.geocoding, "drive_seconds", lambda *a, **k: 1800)
    return calls


@pytest.fixture
def sedan():
    return VehicleTypeFactory(
        name="Sedan",
        capacity=3,
        rate=Decimal("100"),
        transfer_min_hours=Decimal("1"),
        hourly_min_hours=Decimal("3"),
        travel_hours=Decimal("0.5"),
        garage_hours=Decimal("0.25"),
    )


@pytest.fixture
def lead():
    return LeadFactory()


def _day(offset=10) -> str:
    return (timezone.localdate() + timedelta(days=offset)).isoformat()


def _row(**cells) -> dict:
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


def _upload(lead, rows, *, headers=HEADERS) -> ImportRun:
    run = ImportRunFactory(screen=ImportRun.Screen.TRIPS, lead=lead, filename="trips.xlsx")
    body = make_xlsx(headers, [[r.get(h, "") for h in headers] for r in rows], sheet="Trips")
    run.file.save("trips.xlsx", ContentFile(body.read()))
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


# ---- reading ---------------------------------------------------------------------------


def test_upload_parses_rows_without_any_lookup(lead, sedan, lookups):
    run = _upload(lead, [_row(), _row(**{"Pickup time": "2:30 PM"})])
    assert run.status == ImportRun.Status.PREVIEWED
    assert [r["outcome"] for r in run.rows] == ["pending", "pending"]
    assert lookups == []
    assert sorted(run.lookups) == sorted(PLACES)
    assert run.preview_counts["pending"] == 2


def test_starred_headers_unknown_columns_examples_and_blank_rows(lead, sedan, lookups):
    headers = [f"{h}*" if h in ("Date", "Vehicle") else h for h in HEADERS] + ["Driver"]
    rows = [_row(Notes="Example — delete this row"), _row(), {}]
    run = _upload(lead, rows, headers=headers)
    assert len(run.rows) == 1
    assert run.preview_counts["examples"] == 1
    assert run.preview_counts["ignored_columns"] == ["Driver"]


def test_a_file_with_more_than_200_trips_fails(lead, sedan):
    run = _upload(lead, [_row()] * 201)
    assert run.status == ImportRun.Status.FAILED
    assert run.error == trips.TOO_MANY_TRIPS.format(n=201)


def test_a_file_without_a_date_column_fails(lead, sedan):
    run = _upload(lead, [_row()], headers=[h for h in HEADERS if h != "Date"])
    assert run.status == ImportRun.Status.FAILED
    assert "no Date column" in run.error


@pytest.mark.parametrize(
    "cells,reason",
    [
        ({"Vehicle": "Hovercraft"}, 'Unknown vehicle "Hovercraft"'),
        ({"Service type": "Parade"}, 'Unknown service type "Parade"'),
        ({"Trip type": "Shuttle"}, "Trip type must be Transfer or Hourly"),
        ({"Date": "31.12.2026"}, "Date must look like 2026-12-31 or 12/31/2026"),
        ({"Pickup time": "half past two"}, "Pickup time must look like 14:30 or 2:30 PM"),
        (
            {"Pickup street": "", "Pickup city": ""},
            "Pickup: fill in Street, City and State, or an Airport code",
        ),
        ({"Drop-off airport code": "ZZZ"}, 'Unknown airport code "ZZZ"'),
        ({"Gratuity %": "20", "Gratuity $": "50"}, "Fill in Gratuity % or Gratuity $, not both"),
        ({"Discount %": "10", "Discount $": "5"}, "Fill in Discount % or Discount $, not both"),
        ({"Rate": "lots"}, "Rate must be a number"),
        ({"Tolls": "-5"}, "Tolls can't be negative"),
        ({"Travel time": "30"}, "Travel time and garage time must be between 0 and 24 hours"),
        ({"Passengers": "4"}, "4 passengers is more than the Sedan seats (3)"),
        ({"Passengers": "2.5"}, "Passengers must be a whole number"),
        ({"Lead passenger phone": "12"}, "Lead passenger phone isn't a valid phone number"),
        ({"Other charge": "40"}, "Name the other charge"),
        ({"Notes": "x" * 256}, "Notes can't be longer than 255 characters"),
    ],
)
def test_row_errors(lead, sedan, lookups, cells, reason):
    ServiceTypeFactory(name="Wedding")
    run = _upload(lead, [_row(**cells), _row()])
    assert _reasons(run) == [reason]
    assert run.rows[1]["outcome"] == "pending"


def test_airline_and_flight_number_are_checked(lead, sedan, lookups):
    AirportFactory(iata="QZX")
    AirlineFactory(iata="Q9")
    airport = {"Pickup street": "", "Pickup airport code": "qzx"}
    run = _upload(
        lead,
        [
            _row(**airport, **{"Pickup airline code": "Q8"}),
            _row(**airport, **{"Pickup airline code": "Q9", "Pickup flight number": "Q9919"}),
        ],
    )
    assert _reasons(run) == [
        'Unknown airline code "Q8"',
        "Pickup flight number must be digits (up to 6)",
    ]


def test_an_excel_date_cell_asks_for_text(lead, sedan):
    run = _upload(lead, [_row(Date=datetime(2026, 12, 31))])
    assert _reasons(run) == ["Type Date as text, not an Excel date"]


# ---- resolving ------------------------------------------------------------------------


def test_each_distinct_address_is_looked_up_once(lead, sedan, lookups):
    run = _resolved(lead, [_row(), _row(), _row(**{"Pickup time": "18:00"})])
    assert sorted(lookups) == sorted(
        [
            "1600 Pennsylvania Ave NW, Washington, DC 20500",
            "1401 Pennsylvania Ave NW, Washington, DC 20004",
        ]
    )
    assert [r["outcome"] for r in run.rows] == ["ready"] * 3
    assert run.lookups["1600 pennsylvania ave nw, washington, dc 20500"]["lat"] == "38.897700"


def test_an_address_not_found_is_a_row_error(lead, sedan, lookups):
    run = _resolved(lead, [_row(**{"Drop-off street": "1 Nowhere Rd"}), _row()])
    assert _reasons(run) == ["Drop-off address not found in the US"]
    assert run.rows[1]["outcome"] == "ready"


def test_a_busy_service_is_retried_then_given_up(lead, sedan, monkeypatch):
    calls = []

    def busy(query, *, timeout=None):
        calls.append(query)
        raise geocoding.GeocodeUnavailable("429")

    monkeypatch.setattr(trips.geocoding, "geocode_us", busy)
    run = _upload(lead, [_row()])
    progress = trips.resolve_batch(run.pk)
    assert progress == {"pending": 1, "done": False}
    assert len(calls) == 1  # a busy answer ends the batch
    while trips.resolve_batch(run.pk)["pending"]:
        pass
    run.refresh_from_db()
    assert len(calls) == 2 * trips.MAX_ATTEMPTS  # both ends, each given up on
    assert _reasons(run) == ["Couldn't look up the Pickup address — upload the file again later"]


def test_the_budget_ends_a_batch_and_the_next_one_continues(lead, sedan, lookups):
    run = _upload(lead, [_row()])
    assert trips.resolve_batch(run.pk, budget=0)["pending"] == 1
    assert lookups == []
    assert trips.resolve_batch(run.pk)["done"]


def test_airport_ends_need_no_lookup(lead, sedan, lookups):
    iad = AirportFactory(
        iata="QZX",
        name="Quartz Field International Airport",
        city="Dulles",
        state="VA",
        timezone="America/New_York",
    )
    united = AirlineFactory(iata="Q9", name="Quartz Air")
    run = _resolved(
        lead,
        [
            _row(
                **{
                    "Pickup street": "1600 Pennsylvania Ave NW",
                    "Pickup airport code": "qzx",
                    "Pickup airline code": "Q9",
                    "Pickup flight number": "919",
                }
            )
        ],
    )
    assert lookups == ["1401 Pennsylvania Ave NW, Washington, DC 20004"]
    pickup = run.rows[0]["payload"]["stops"][0]
    assert pickup["airport"] == iad.pk
    assert pickup["airline"] == united.pk
    assert pickup["flight"] == "919"
    assert pickup["name"] == "QZX - Quartz Field International Airport"
    assert pickup["lat"] == str(iad.latitude)


def test_pickup_in_the_past_is_judged_in_the_trips_zone(lead, sedan, lookups, monkeypatch):
    # 03:00 UTC on Dec 20 is 22:00 on Dec 19 in Washington.
    now = datetime(2026, 12, 20, 3, 0, tzinfo=ZoneInfo("UTC"))
    monkeypatch.setattr(trips.timezone, "now", lambda: now)
    run = _resolved(
        lead,
        [
            _row(Date="2026-12-19", **{"Pickup time": "23:00"}),
            _row(Date="2026-12-19", **{"Pickup time": "21:00"}),
        ],
    )
    assert run.rows[0]["outcome"] == "ready"
    assert run.rows[0]["zone"] == "America/New_York"
    assert _reasons(run) == ["Pickup is in the past"]


# ---- prices ---------------------------------------------------------------------------


def test_blank_price_cells_take_the_vehicle_rate_card(lead, sedan, lookups):
    run = _resolved(lead, [_row(), _row(**{"Trip type": "Hourly"})])
    transfer, hourly = (r["payload"] for r in run.rows)
    assert transfer["rate"] == "100.00"
    assert transfer["minHours"] == "1.00"
    assert hourly["minHours"] == "3.00"
    assert transfer["travelHours"] == "0.50"
    assert transfer["garageHours"] == "0.25"
    # rate x (1 + 0.5 + 0.25) and rate x (3 + 0.75)
    assert [r["total"] for r in run.rows] == ["175.00", "375.00"]


def test_sheet_prices_win_and_total_matches_the_editors_save(lead, sedan, lookups):
    cells = {
        "Trip type": "Hourly",
        "Rate": "$1,200",
        "Hours": "4",
        "Travel time": "1",
        "Garage time": "0",
        "Gratuity %": "20%",
        "Discount $": "50",
        "Tolls": "12.50",
        "Parking": "20",
        "Other charge": "30",
        "Other charge label": "Red carpet",
        "Passengers": "3",
        "Lead passenger": "Pat Example",
        "Lead passenger phone": "(202) 555-0143",
        "Notes": "Gate code 1234",
    }
    run = _resolved(lead, [_row(**cells)])
    row = run.rows[0]
    saved = save_reservation_from_draft(lead, row["payload"])
    assert row["total"] == str(saved.line_total)
    assert saved.rate == Decimal("1200.00")
    assert saved.hours == Decimal("4.00")
    assert saved.travel_hours == Decimal("1.00")
    assert saved.gratuity_pct == Decimal("20.00")
    assert saved.discount_flat == Decimal("50.00")
    assert sorted((e.kind, e.label, e.amount) for e in saved.extras.all()) == [
        ("other", "Red carpet", Decimal("30.00")),
        ("parking", "Parking", Decimal("20.00")),
        ("tolls", "Tolls", Decimal("12.50")),
    ]
    stops = list(saved.stops.order_by("sequence"))
    assert stops[0].note == "Gate code 1234"
    assert stops[0].address == "1600 Pennsylvania Ave NW, Washington, DC 20500"
    assert stops[1].name == "The Willard"
    assert (stops[1].latitude, stops[1].longitude) == WILLARD
    assert [(p.name, p.is_lead) for p in saved.named_passengers.all()] == [("Pat Example", True)]


def test_counts_show_the_order_total_before_and_the_amount_added(lead, sedan, lookups):
    run = _resolved(lead, [_row(), _row(Vehicle="Nope")])
    counts = run.preview_counts
    assert (counts["ready"], counts["errors"], counts["pending"]) == (1, 1, 0)
    assert counts["before"] == "0.00"
    assert counts["adds"] == "175.00"


# ---- template ---------------------------------------------------------------------------


def test_template_has_text_date_columns_and_accepted_values(sedan):
    ServiceTypeFactory(name="Wedding")
    wb = load_workbook(__import__("io").BytesIO(trips.template_bytes()))
    sheet = wb["Trips"]
    header = [c.value for c in sheet[1]]
    assert header[:3] == ["Date*", "Pickup time*", "Trip type*"]
    assert sheet.column_dimensions["A"].number_format == "@"
    assert all(str(r[8].value).startswith("Example") for r in sheet.iter_rows(min_row=2))
    accepted = wb[ACCEPTED_SHEET]
    assert [c.value for c in accepted[1]][:3] == ["Trip type", "Vehicle", "Service type"]
    assert "Sedan" in [c.value for c in accepted["B"]]
    assert "Wedding" in [c.value for c in accepted["C"]]


def test_template_examples_are_skipped_when_uploaded_back(lead, sedan):
    run = ImportRunFactory(screen=ImportRun.Screen.TRIPS, lead=lead, filename="t.xlsx")
    run.file.save("t.xlsx", ContentFile(trips.template_bytes()))
    trips.start_preview(run)
    run.refresh_from_db()
    assert run.status == ImportRun.Status.FAILED
    assert run.error == trips.NO_ROWS


def test_dates_accept_us_style(lead, sedan, lookups):
    day = timezone.localdate() + timedelta(days=10)
    run = _upload(lead, [_row(Date=f"{day.month}/{day.day}/{day.year}")])
    assert run.rows[0]["trip"]["date"] == day.isoformat()
    assert isinstance(date.fromisoformat(run.rows[0]["trip"]["date"]), date)
