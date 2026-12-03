from collections.abc import Callable
from dataclasses import dataclass
from datetime import date, datetime

from apps.accounts.models import User

from .ranges import PRESETS, DateRange


@dataclass(frozen=True)
class Column:
    key: str
    label: str
    visible: bool = False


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
    visual: dict  # visual["kind"] in {"days", "split", "buckets"}
    rows: list[Row]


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


_REPORTS: dict[str, Report] = {}


def register(report: Report) -> None:
    if report.key in _REPORTS:
        raise ValueError(f"Report {report.key!r} is already registered")
    if report.default_preset not in PRESETS:
        raise ValueError(
            f"Report {report.key!r} has unknown default_preset {report.default_preset!r}"
        )
    _REPORTS[report.key] = report


def get(key: str) -> Report | None:
    return _REPORTS.get(key)


def visible_to(user: User) -> list[Report]:
    return [r for r in _REPORTS.values() if r.allowed(user)]
