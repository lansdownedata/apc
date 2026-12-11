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
from apps.leads.factories import ServiceTypeFactory
from apps.reservations.drafts import save_reservation_from_draft

from .trip_helpers import HEADERS, PLACES, WILLARD, _reasons, _resolved, _row, _upload

pytestmark = pytest.mark.django_db


@pytest.fixture(autouse=True)
def _media(settings, tmp_path):
    settings.MEDIA_ROOT = tmp_path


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


class _Clock:
    """`timezone.now` for the module under test, moved by hand."""

    def __init__(self):
        self.now = timezone.now()

    def __call__(self):
        return self.now

    def advance(self, seconds):
        self.now += timedelta(seconds=seconds)


def test_a_busy_service_is_retried_then_given_up(lead, sedan, monkeypatch):
    calls = []

    def busy(query, *, timeout=None):
        calls.append(query)
        raise geocoding.GeocodeUnavailable("429")

    clock = _Clock()
    monkeypatch.setattr(trips.timezone, "now", clock)
    monkeypatch.setattr(trips.geocoding, "geocode_us", busy)
    run = _upload(lead, [_row()])
    progress = trips.resolve_batch(run.pk)
    assert progress["pending"] == 1
    assert progress["wait"] > 0
    assert len(calls) == 1  # a busy answer ends the batch
    while trips.resolve_batch(run.pk)["pending"]:
        clock.advance(120)
    run.refresh_from_db()
    assert len(calls) == 2 * trips.MAX_ATTEMPTS  # both ends, each given up on
    assert _reasons(run) == ["Couldn't look up the Pickup address — upload the file again later"]


def test_a_busy_answer_waits_before_the_next_try(lead, sedan, lookups, monkeypatch):
    """Polls arrive back to back; a rate limit must not spend every attempt at once."""
    busy_left = [trips.MAX_ATTEMPTS]
    real = trips.geocoding.geocode_us

    def flaky(query, *, timeout=None):
        if busy_left[0]:
            busy_left[0] -= 1
            raise geocoding.GeocodeUnavailable("429")
        return real(query, timeout=timeout)

    clock = _Clock()
    monkeypatch.setattr(trips.timezone, "now", clock)
    monkeypatch.setattr(trips.geocoding, "geocode_us", flaky)
    run = _upload(lead, [_row()])
    for _ in range(10):
        trips.resolve_batch(run.pk)
    # One try per address (pickup, drop-off); the other polls waited out the backoff.
    assert busy_left[0] == trips.MAX_ATTEMPTS - 2
    while trips.resolve_batch(run.pk)["pending"]:
        clock.advance(120)
    run.refresh_from_db()
    assert run.rows[0]["outcome"] == "ready"


def test_each_poll_waits_its_spacing_before_its_first_lookup(lead, sedan, lookups, monkeypatch):
    monkeypatch.setattr(trips, "LOOKUP_SPACING", 1.1)
    pauses = []
    monkeypatch.setattr(trips.time, "sleep", pauses.append)
    run = _upload(lead, [_row()])
    trips.resolve_batch(run.pk)
    assert pauses[0] > 1  # the previous poll may have just called LocationIQ


def test_a_transfer_asks_for_its_drive_once(lead, sedan, lookups, monkeypatch):
    asked = []

    def drive(*coords, timeout=None):
        if None not in coords:
            asked.append(coords)
        return None  # busy: the price must not ask again (Heroku's 30 s)

    monkeypatch.setattr(trips.geocoding, "drive_seconds", drive)
    run = _resolved(lead, [_row()])
    assert run.rows[0]["outcome"] == "ready"
    assert len(asked) == 1


@pytest.mark.parametrize(
    "cells,reason",
    [
        ({"Trip type": "Hourly", "Hours": "1000"}, "Hours can't be more than 999.99"),
        ({"Gratuity %": "150"}, "Gratuity % can't be more than 100"),
        ({"Discount %": "101"}, "Discount % can't be more than 100"),
        ({"Rate": "100000000"}, "Rate can't be more than 99,999,999.99"),
        ({"Tolls": "100000000"}, "Tolls can't be more than 99,999,999.99"),
    ],
)
def test_values_too_big_to_save_are_row_errors(lead, sedan, lookups, cells, reason):
    run = _upload(lead, [_row(**cells)])
    assert _reasons(run) == [reason]


def test_a_percent_typed_as_an_excel_percentage_is_caught(lead, sedan, lookups):
    """Typing 20% into a number cell stores 0.2; billing 0.2% would be silently wrong."""
    run = _upload(lead, [_row(**{"Gratuity %": 0.2})])
    assert _reasons(run) == ["Type Gratuity % as a whole percent, like 20 for 20%"]


def test_percent_columns_are_text_in_the_template():
    names = {c.name: c for c in trips.TRIP_COLUMNS}
    assert names["Gratuity %"].text and names["Discount %"].text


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


def test_template_examples_pick_a_vehicle_that_seats_their_passengers(sedan):
    """A user who copies an example row must not get "4 passengers is more than the Sedan
    seats (3)": each example names the first vehicle big enough for its own party."""
    from apps.leads.factories import VehicleTypeFactory
    from apps.leads.models import VehicleType

    for other in VehicleType.objects.exclude(pk=sedan.pk):
        other.active = False
        other.save(update_fields=["active"])
    VehicleTypeFactory(name="Van", capacity=6, sort_order=sedan.sort_order + 1)
    rows = trips._examples()
    vehicle = trips.COLUMN_NAMES.index("Vehicle")
    passengers = trips.COLUMN_NAMES.index("Passengers")
    assert [(r[vehicle], r[passengers]) for r in rows] == [("Sedan", "2"), ("Van", "4")]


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
