from datetime import date, time

import pytest

from apps.reports.ranges import PRESETS, DateRange, query_params, resolve
from apps.reservations.factories import ReservationFactory

TODAY = date(2026, 12, 2)


def test_preset_ids_and_labels():
    assert list(PRESETS) == ["n7", "n30", "n60", "p30n60", "this_month", "next_month"]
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
