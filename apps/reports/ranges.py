import calendar
from collections.abc import Collection, Mapping
from dataclasses import dataclass
from datetime import date, timedelta

PRESETS: dict[str, str] = {
    "n7": "Next 7 days",
    "n30": "Next 30 days",
    "n60": "Next 60 days",
    "p30n60": "Last 30 + next 60 days",
    "this_month": "This month",
    "next_month": "Next month",
    # Looking back, for the revenue reports (spec 2026-12-09).
    "ytd": "Year to date",
    "p365": "Past 365 days",
    "last_year": "Last year",
    "all": "All time",
}
# What a report's picker offers (Report.presets): the operational reports look ahead, the
# revenue reports look back. Backward presets end today or earlier, so nothing overdue
# rides along with them.
FORWARD = ("n7", "n30", "n60", "p30n60", "this_month", "next_month")
BACKWARD = ("ytd", "p365", "last_year", "all")
# "All time" starts here: before any trip the portal (or a LimoAnywhere backfill) holds.
ALL_TIME_START = date(2000, 1, 1)

CUSTOM = "custom"
# One calendar year, from `?year=` (Sales by month's year stepper). A report reads `?year=`
# only when YEAR is among its presets.
YEAR = "year"
MIN_YEAR, MAX_YEAR = 1900, 3000


@dataclass(frozen=True)
class DateRange:
    """Inclusive range of trip-local pickup dates."""

    start: date
    end: date
    preset: str
    include_overdue: bool

    @property
    def label(self) -> str:
        if self.preset == YEAR:
            return str(self.start.year)
        if self.preset in PRESETS:
            return PRESETS[self.preset]
        text = f"{self.start:%b} {self.start.day} to {self.end:%b} {self.end.day}"
        if self.end.year != self.start.year:
            text += f", {self.end.year}"
        return text

    def contains(self, day: date, today: date) -> bool:
        return self.start <= day <= self.end or (self.include_overdue and day < today)


def _month_bounds(year: int, month: int) -> tuple[date, date]:
    return date(year, month, 1), date(year, month, calendar.monthrange(year, month)[1])


def _preset(preset: str, today: date) -> DateRange:
    if preset == "n7":
        start, end = today, today + timedelta(days=7)
    elif preset == "n30":
        start, end = today, today + timedelta(days=30)
    elif preset == "n60":
        start, end = today, today + timedelta(days=60)
    elif preset == "p30n60":
        start, end = today - timedelta(days=30), today + timedelta(days=60)
    elif preset == "this_month":
        start, end = _month_bounds(today.year, today.month)
    elif preset == "next_month":
        year, month = (today.year + 1, 1) if today.month == 12 else (today.year, today.month + 1)
        start, end = _month_bounds(year, month)
    elif preset == "ytd":
        start, end = date(today.year, 1, 1), today
    elif preset == "p365":
        start, end = today - timedelta(days=364), today
    elif preset == "last_year":
        start, end = date(today.year - 1, 1, 1), date(today.year - 1, 12, 31)
    else:  # all
        start, end = ALL_TIME_START, today
    return DateRange(start, end, preset, preset in FORWARD)


def year_range(year: int) -> DateRange:
    return DateRange(date(year, 1, 1), date(year, 12, 31), YEAR, False)


def _year(value: str | None) -> int | None:
    try:
        year = int(value or "")
    except ValueError:
        return None
    return year if MIN_YEAR < year < MAX_YEAR else None


def resolve(
    params: Mapping[str, str],
    default: str,
    today: date,
    presets: Collection[str] = (*PRESETS, YEAR),
) -> DateRange:
    """Turn query params into a range; anything unusable, or a preset (or `?year=`) the
    report doesn't offer, falls back to `default`."""
    preset = params.get("preset")
    if preset in PRESETS and preset in presets:
        return _preset(preset, today)
    if "year" in params and YEAR in presets:
        year = _year(params.get("year"))
        return year_range(year) if year else _preset(default, today)
    try:
        start = date.fromisoformat(params.get("start", ""))
        end = date.fromisoformat(params.get("end", ""))
    except ValueError:
        return _preset(default, today)
    if start > end:
        return _preset(default, today)
    return DateRange(start, end, CUSTOM, False)


def query_params(rng: DateRange) -> dict[str, str]:
    if rng.preset == YEAR:
        return {"year": str(rng.start.year)}
    if rng.preset == CUSTOM:
        return {"start": rng.start.isoformat(), "end": rng.end.isoformat()}
    return {"preset": rng.preset}


def picker_config(
    rng: DateRange,
    today: date,
    picker_id: str,
    mode: str = "navigate",
    url: str = "",
    presets: Collection[str] = FORWARD,
) -> dict:
    """What the shared range picker (`templates/reports/_range_picker.html`) needs: its
    json_script id (`range-<picker_id>`, unique on the page), the current range, every
    preset's dates today, and how Apply acts (`mode` "navigate" moves the page's URL;
    "post" sends the range to `url`)."""
    return {
        "id": f"range-{picker_id}",
        "mode": mode,
        "url": url,
        "preset": rng.preset,
        "start": rng.start.isoformat(),
        "end": rng.end.isoformat(),
        "today": today.isoformat(),
        "presets": [
            {
                "id": key,
                "label": label,
                "start": span.start.isoformat(),
                "end": span.end.isoformat(),
            }
            for key, label in PRESETS.items()
            if key in presets
            for span in [_preset(key, today)]
        ],
    }
