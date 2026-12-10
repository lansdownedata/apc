from collections.abc import Callable
from dataclasses import dataclass
from datetime import date, datetime

from apps.accounts.models import User

from .ranges import FORWARD, PRESETS, YEAR, DateRange


@dataclass(frozen=True)
class Column:
    key: str
    label: str
    visible: bool = False
    # Figures: right-aligned in the table so the digits line up.
    numeric: bool = False


@dataclass
class Row:
    id: str
    cells: dict[str, str]
    sort: dict[str, object]
    tags: frozenset[str]
    problem: bool
    tone: str  # "danger" | "warn" | "quiet"
    status: str
    pickup_date: date
    overdue: bool
    url: str


@dataclass
class Card:
    big: str
    big_label: str
    stat_value: str
    stat_text: str
    tone: str  # "danger" | "warn" | "ok"
    next: str
    visual: dict  # visual["kind"] in {"days", "split", "buckets", "ranked", "pairs", "bars"}
    rows: list[Row]
    # The trend beside the big number, e.g. "+12%" and "vs same dates last year"; its tone
    # is "ok", "danger" or "quiet".
    trend: str = ""
    trend_label: str = ""
    trend_tone: str = "quiet"


@dataclass(frozen=True)
class Report:
    key: str
    title: str
    group: str
    question: str
    description: str
    default_preset: str
    filters: tuple[tuple[str, str], ...]
    columns: tuple[Column, ...]
    rows: Callable[[DateRange, datetime], list[Row]]
    card: Callable[[list[Row], DateRange, datetime], Card]
    # A dashboard card's row: the first cell key is the lead (main line, then the muted
    # rest), the others join into the middle cell. Empty = the first visible column, then
    # the pickup (or the next visible column).
    card_columns: tuple[str, ...] = ()
    allowed: Callable[[User], bool] = lambda u: u.is_owner_admin
    # The date control: "range" (the range picker), "year" (a year stepper, `?year=`) or
    # "none" (the report reads no dates).
    dates: str = "range"
    # False for reports with no problems to put first: the toggle is hidden and rows keep
    # the report's own order.
    problems_toggle: bool = True
    # The last visible column is the row's status pill; False shows it as a plain cell.
    status_pill: bool = True
    # The date presets its picker offers (ranges.FORWARD or ranges.BACKWARD); add
    # ranges.YEAR to read `?year=`.
    presets: tuple[str, ...] = FORWARD


DATES = ("range", "year", "none")

_REPORTS: dict[str, Report] = {}


def register(report: Report) -> None:
    if report.key in _REPORTS:
        raise ValueError(f"Report {report.key!r} is already registered")
    unknown = set(report.presets) - set(PRESETS) - {YEAR}
    if unknown:
        raise ValueError(f"Report {report.key!r} offers unknown presets {sorted(unknown)!r}")
    if report.default_preset not in PRESETS or report.default_preset not in report.presets:
        raise ValueError(
            f"Report {report.key!r} has unknown default_preset {report.default_preset!r}"
        )
    if report.dates not in DATES:
        raise ValueError(f"Report {report.key!r} has unknown dates {report.dates!r}")
    _REPORTS[report.key] = report


def get(key: str) -> Report | None:
    return _REPORTS.get(key)


def visible_to(user: User) -> list[Report]:
    return [r for r in _REPORTS.values() if r.allowed(user)]
