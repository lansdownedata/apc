import calendar
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date, timedelta

PRESETS: dict[str, str] = {
    "n7": "Next 7 days",
    "n30": "Next 30 days",
    "n60": "Next 60 days",
    "p30n60": "Last 30 + next 60 days",
    "this_month": "This month",
    "next_month": "Next month",
}

CUSTOM = "custom"


@dataclass(frozen=True)
class DateRange:
    """Inclusive range of trip-local pickup dates."""

    start: date
    end: date
    preset: str
    include_overdue: bool

    @property
    def label(self) -> str:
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
    else:  # next_month
        year, month = (today.year + 1, 1) if today.month == 12 else (today.year, today.month + 1)
        start, end = _month_bounds(year, month)
    return DateRange(start, end, preset, True)


def resolve(params: Mapping[str, str], default: str, today: date) -> DateRange:
    """Turn query params into a range; anything unusable falls back to `default`."""
    preset = params.get("preset")
    if preset in PRESETS:
        return _preset(preset, today)
    try:
        start = date.fromisoformat(params.get("start", ""))
        end = date.fromisoformat(params.get("end", ""))
    except ValueError:
        return _preset(default, today)
    if start > end:
        return _preset(default, today)
    return DateRange(start, end, CUSTOM, False)


def query_params(rng: DateRange) -> dict[str, str]:
    if rng.preset == CUSTOM:
        return {"start": rng.start.isoformat(), "end": rng.end.isoformat()}
    return {"preset": rng.preset}


def picker_config(
    rng: DateRange, today: date, picker_id: str, mode: str = "navigate", url: str = ""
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
            for span in [_preset(key, today)]
        ],
    }
