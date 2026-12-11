from datetime import date, time

import pytest

from apps.reports.ranges import (
    BACKWARD,
    FORWARD,
    PRESETS,
    YEAR,
    DateRange,
    picker_config,
    query_params,
    resolve,
    year_range,
)
from apps.reservations.factories import ReservationFactory

TODAY = date(2026, 12, 2)


def test_preset_ids_and_labels():
    assert list(PRESETS) == [
        "n7",
        "n30",
        "n60",
        "p30n60",
        "this_month",
        "next_month",
        "ytd",
        "p365",
        "last_year",
        "all",
    ]
    assert PRESETS["p30n60"] == "Last 30 + next 60 days"


def test_presets():
    assert resolve({"preset": "n60"}, "n7", TODAY) == DateRange(
        TODAY, date(2027, 1, 31), "n60", True
    )
    assert resolve({"preset": "n7"}, "n30", TODAY).end == date(2026, 12, 9)
    assert resolve({"preset": "n30"}, "n7", TODAY).end == date(2027, 1, 1)
    assert resolve({"preset": "p30n60"}, "n7", TODAY).start == date(2026, 11, 2)


def test_this_and_next_month():
    this = resolve({"preset": "this_month"}, "n7", TODAY)
    assert (this.start, this.end) == (date(2026, 12, 1), date(2026, 12, 31))
    nxt = resolve({"preset": "next_month"}, "n7", TODAY)
    assert (nxt.start, nxt.end) == (date(2027, 1, 1), date(2027, 1, 31))


def test_custom_range_is_strict():
    r = resolve({"start": "2026-12-05", "end": "2026-12-09"}, "n7", TODAY)
    assert r.preset == "custom"
    assert r.include_overdue is False
    assert not r.contains(date(2026, 11, 30), TODAY)
    assert r.contains(date(2026, 12, 9), TODAY)


def test_preset_includes_overdue():
    assert resolve({}, "n30", TODAY).contains(date(2026, 11, 1), TODAY)


@pytest.mark.parametrize(
    "params",
    [
        {"start": "x", "end": "2026-12-01"},
        {"start": "2026-12-01"},
        {"preset": "bogus"},
    ],
)
def test_bad_params_fall_back(params):
    assert resolve(params, "n30", TODAY).preset == "n30"


def test_reversed_custom_falls_back():
    r = resolve({"start": "2026-12-09", "end": "2026-12-05"}, "n30", TODAY)
    assert r.preset == "n30"


def test_preset_wins_over_custom():
    r = resolve({"preset": "n7", "start": "2026-12-05", "end": "2026-12-09"}, "n30", TODAY)
    assert r.preset == "n7"


def test_label():
    assert resolve({"preset": "n7"}, "n30", TODAY).label == "Next 7 days"
    assert (
        resolve({"start": "2026-12-02", "end": "2027-01-31"}, "n7", TODAY).label
        == "Dec 2 to Jan 31, 2027"
    )
    assert resolve({"start": "2026-12-02", "end": "2026-12-09"}, "n7", TODAY).label == (
        "Dec 2 to Dec 9"
    )


def test_query_params_round_trip():
    for params in ({"preset": "n60"}, {"start": "2026-12-05", "end": "2026-12-09"}):
        rng = resolve(params, "n7", TODAY)
        assert query_params(rng) == params
        assert resolve(query_params(rng), "n7", TODAY) == rng


@pytest.mark.django_db
def test_late_evening_trip_on_end_date_is_inside():
    trip = ReservationFactory(
        pickup_date=date(2026, 12, 9), pickup_time=time(23, 30), pickup_timezone="America/New_York"
    )
    assert resolve({"preset": "n7"}, "n30", TODAY).contains(trip.pickup_date, TODAY)


def test_backward_presets():
    """Revenue looks back (spec 2026-12-09): no overdue rows ride along."""
    expected = {
        "ytd": (date(2026, 1, 1), TODAY, "Year to date"),
        "p365": (date(2025, 12, 3), TODAY, "Past 365 days"),
        "last_year": (date(2025, 1, 1), date(2025, 12, 31), "Last year"),
        "all": (date(2000, 1, 1), TODAY, "All time"),
    }
    for preset, (start, end, label) in expected.items():
        rng = resolve({"preset": preset}, "n7", TODAY)
        assert (rng.start, rng.end, rng.label) == (start, end, label)
        assert rng.include_overdue is False


def test_year_param_round_trip():
    rng = resolve({"year": "2025"}, "ytd", TODAY)
    assert (rng.start, rng.end, rng.preset, rng.label) == (
        date(2025, 1, 1),
        date(2025, 12, 31),
        "year",
        "2025",
    )
    assert rng.include_overdue is False
    assert query_params(rng) == {"year": "2025"}
    assert resolve(query_params(rng), "ytd", TODAY) == rng
    assert year_range(2024) == resolve({"year": "2024"}, "ytd", TODAY)


@pytest.mark.parametrize("year", ["abc", "99999", "0", ""])
def test_bad_year_falls_back(year):
    assert resolve({"year": year}, "ytd", TODAY).preset == "ytd"


def test_a_report_resolves_only_its_own_presets():
    """Forward reports keep their six presets; the revenue reports get the four looking back."""
    assert resolve({"preset": "ytd"}, "n30", TODAY, FORWARD).preset == "n30"
    assert resolve({"preset": "n7"}, "ytd", TODAY, BACKWARD).preset == "ytd"
    assert resolve({"year": "2025"}, "n30", TODAY, FORWARD).preset == "n30"
    assert resolve({"year": "2025"}, "ytd", TODAY, (*BACKWARD, YEAR)).label == "2025"


def test_picker_offers_the_reports_presets():
    rng = resolve({}, "n30", TODAY)
    assert [p["id"] for p in picker_config(rng, TODAY, "x")["presets"]] == list(FORWARD)
    assert FORWARD == ("n7", "n30", "n60", "p30n60", "this_month", "next_month")
    backward = picker_config(rng, TODAY, "x", presets=(*BACKWARD, YEAR))["presets"]
    assert [p["id"] for p in backward] == ["ytd", "p365", "last_year", "all"]
