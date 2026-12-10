"""A report page's state, read from and written back to its URL (spec 2026-12-02 §7.2):
the dates, the Show filter, the column sort, problems first and the page."""

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date

from . import ranges
from .ranges import DateRange
from .registry import Report, Row

ALL = "all"


@dataclass(frozen=True)
class ReportQuery:
    range: DateRange
    show: str = ALL
    sort: str = ""
    desc: bool = False
    problems_first: bool = True
    page: int = 1

    @classmethod
    def from_params(cls, report: Report, params: Mapping[str, str], today: date) -> "ReportQuery":
        """Anything unusable falls back to the default: an unknown Show value to All, a sort
        on a column the table doesn't show to none, a bad page to 1. Sorting by a column
        turns problems first off."""
        show = params.get("show") or ALL
        if show not in {value for value, _ in report.filters}:
            show = ALL
        sort = params.get("sort") or ""
        if sort not in {c.key for c in report.columns if c.visible}:
            sort = ""
        try:
            page = max(1, int(params.get("page") or 1))
        except ValueError:
            page = 1
        return cls(
            range=ranges.resolve(params, report.default_preset, today, report.presets),
            show=show,
            sort=sort,
            desc=bool(sort) and params.get("desc") == "1",
            problems_first=not sort
            and (not report.problems_toggle or params.get("problems") != "0"),
            page=page,
        )

    def params(self) -> dict[str, str]:
        """The query string that reopens this view; defaults are left out."""
        out = ranges.query_params(self.range)
        if self.show != ALL:
            out["show"] = self.show
        if self.sort:
            out["sort"] = self.sort
            if self.desc:
                out["desc"] = "1"
        elif not self.problems_first:
            out["problems"] = "0"
        if self.page > 1:
            out["page"] = str(self.page)
        return out

    def apply(self, rows: list[Row]) -> list[Row]:
        """`rows` arrive in the report's default order (overdue, problems, pickup)."""
        if self.show != ALL:
            rows = [r for r in rows if self.show in r.tags]
        if self.sort:
            return _by_column(rows, self.sort, self.desc)
        if self.problems_first:
            return list(rows)
        return sorted(rows, key=lambda r: (not r.overdue, r.pickup_date, _pickup_key(r)))


def _pickup_key(row: Row) -> tuple:
    moment = row.sort.get("pickup")
    return (moment is None, moment)


def _value(row: Row, key: str):
    """The column's sort value; a column with none sorts by its text."""
    if key in row.sort:
        return row.sort[key]
    text = row.cells.get(key) or ""
    return text.casefold() or None


def _by_column(rows: list[Row], key: str, desc: bool) -> list[Row]:
    """Stable sort on one column; rows with no value go last whichever way it runs."""
    have = [r for r in rows if _value(r, key) is not None]
    missing = [r for r in rows if _value(r, key) is None]
    return sorted(have, key=lambda r: _value(r, key), reverse=desc) + missing
