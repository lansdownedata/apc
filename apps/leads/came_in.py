"""The "came in" date filter the pipeline and the Leads list share: a quick range
(`?range=month`) or a custom one (`?from=2026-01-01&to=2026-03-31`, either end optional),
read from the query string. Dates are the business's own (`settings.TIME_ZONE`), matched
against the day a lead came in by `LeadQuerySet.came_in`."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date, timedelta
from urllib.parse import urlencode

ALL = "all"
CUSTOM = "custom"
# In the order the chips show. Each range runs up to today: nothing comes in tomorrow.
QUICK: dict[str, str] = {
    "month": "This month",
    "30d": "Last 30 days",
    "year": "This year",
}


@dataclass(frozen=True)
class CameIn:
    """One resolved filter. `key` is `ALL`, a `QUICK` key or `CUSTOM`."""

    key: str = ALL
    start: date | None = None
    end: date | None = None

    @property
    def active(self) -> bool:
        return self.key != ALL

    @property
    def params(self) -> dict[str, str]:
        """The query-string params that bring this filter back; none for All."""
        if self.key == CUSTOM:
            ends = {"from": self.start, "to": self.end}
            return {name: day.isoformat() for name, day in ends.items() if day}
        return {"range": self.key} if self.active else {}

    @property
    def label(self) -> str:
        """E.g. "This month", "Jan 1, 2026 to Mar 31, 2026", "since Jan 1, 2026"."""
        if self.key in QUICK:
            return QUICK[self.key]
        if self.start and self.end:
            return f"{_day(self.start)} to {_day(self.end)}"
        if self.start:
            return f"since {_day(self.start)}"
        return f"up to {_day(self.end)}" if self.end else ""


def _day(day: date) -> str:
    return f"{day:%b} {day.day}, {day.year}"


def _date(value: str | None) -> date | None:
    try:
        return date.fromisoformat((value or "").strip())
    except ValueError:
        return None


def resolve(params: Mapping[str, str], today: date) -> CameIn:
    """The filter a query string asks for. A custom date wins over a quick range; anything
    unusable (a date that isn't one, a range that ends before it starts, an unknown quick
    range) is ignored rather than refused."""
    start, end = _date(params.get("from")), _date(params.get("to"))
    if start and end and start > end:
        start = end = None
    if start or end:
        return CameIn(CUSTOM, start, end)
    key = params.get("range", "")
    if key == "month":
        return CameIn(key, today.replace(day=1))
    if key == "30d":
        return CameIn(key, today - timedelta(days=29))
    if key == "year":
        return CameIn(key, date(today.year, 1, 1))
    return CameIn()


def chips(current: CameIn, path: str, keep: Mapping[str, str] | None = None) -> list[dict]:
    """The quick filters as plain links to `path`, All first. `keep` is the rest of the
    page's query string, carried by each."""
    keep = dict(keep or {})

    def url(key: str) -> str:
        params = {**({"range": key} if key != ALL else {}), **keep}
        return f"{path}?{urlencode(params)}" if params else path

    return [
        {
            "key": key,
            "label": label,
            "url": url(key),
            "active": current.key == key,
        }
        for key, label in ((ALL, "All"), *QUICK.items())
    ]
