"""The sales reports (spec 2026-12-09): Sales to date, Sales by month and Sales by year. All
three read `sales.sale_lines`, so their figures always agree with each other."""

from __future__ import annotations

import calendar
from collections import defaultdict
from datetime import date, datetime
from decimal import ROUND_HALF_UP, Decimal
from urllib.parse import urlencode

from django.urls import reverse
from django.utils import timezone

from .format import money
from .ranges import ALL_TIME_START, DateRange
from .registry import Card, Column, Row
from .sales import (
    ZERO,
    SaleLine,
    change,
    change_text,
    sale_lines,
    total,
    trip_count,
    trip_total,
)

TOP = 5


def plural(n: int, unit: str) -> str:
    return f"{n} {unit}" if n == 1 else f"{n} {unit}s"


def percent(value: Decimal) -> str:
    """ "31.2%", "60%", "−12.5%": one decimal, a trailing .0 dropped."""
    text = f"{abs(value).quantize(Decimal('0.1'), rounding=ROUND_HALF_UP):f}"
    sign = "−" if value < 0 else ""  # the true minus sign, as `change_text` and `money`
    return f"{sign}{text.removesuffix('.0')}%"


def share(part: Decimal, whole: Decimal) -> Decimal:
    if not whole or whole <= 0:
        return ZERO
    return (Decimal(part) / Decimal(whole) * 100).quantize(Decimal("0.1"), ROUND_HALF_UP)


def a_year_before(day: date) -> date:
    """The same date a year earlier; Feb 29 falls back to Feb 28."""
    try:
        return day.replace(year=day.year - 1)
    except ValueError:
        return day.replace(year=day.year - 1, day=28)


def trend_tone(current: Decimal, prior: Decimal) -> str:
    pct = change(current, prior)
    if pct is None or pct == 0:
        return "quiet"
    return "ok" if pct > 0 else "danger"


# --- Sales to date ---

SALES_COLUMNS = (
    Column("customer", "Customer", visible=True),
    Column("trips", "Trips", visible=True, numeric=True),
    Column("revenue", "Revenue", visible=True, numeric=True),
    Column("share", "Share", visible=True, numeric=True),
    Column("per_trip", "Revenue per trip"),
)


def _per_trip(lines: list[SaleLine]) -> str:
    """The trips' revenue over the trips (an order greeter's money is in the revenue, not
    here); blank with no trip (only a greeter's money in the dates)."""
    trips = trip_count(lines)
    return money(trip_total(lines) / trips, cents=True) if trips else ""


def sales_rows(rng: DateRange, now: datetime) -> list[Row]:
    """One row per customer (company, else contact) with sales in the range, biggest first.
    An order-level greeter's money is in the customer's revenue; it is not a trip."""
    lines = sale_lines(rng.start, rng.end)
    grand = total(lines)
    by_customer: dict[str, list[SaleLine]] = defaultdict(list)
    for line in lines:
        by_customer[line.customer_key].append(line)
    rows = []
    for key, mine in by_customer.items():
        first = mine[0]
        revenue, trips = total(mine), trip_count(mine)
        pct = share(revenue, grand)
        rows.append(
            Row(
                id=key,
                cells={
                    "customer": first.customer,
                    "trips": str(trips),
                    "revenue": money(revenue, cents=True),
                    "share": percent(pct),
                    "per_trip": _per_trip(mine),
                },
                sort={
                    "customer": first.customer.casefold(),
                    "trips": trips,
                    "revenue": revenue,
                    "share": pct,
                    # Not a column: the trips' own revenue, for the card's per-trip figure.
                    "trip_revenue": trip_total(mine),
                },
                tags=frozenset(),
                problem=False,
                tone="quiet",
                status=f"{percent(pct)} of revenue",
                pickup_date=min(line.day for line in mine),
                overdue=False,
                url=first.customer_url,
            )
        )
    rows.sort(key=lambda r: (-r.sort["revenue"], r.sort["customer"]))
    return rows


def sales_card(rows: list[Row], rng: DateRange, now: datetime) -> Card:
    """Revenue for the range, revenue per trip, the same dates a year earlier, and the
    top customers with their share."""
    revenue = sum((r.sort["revenue"] for r in rows), ZERO)
    trip_revenue = sum((r.sort["trip_revenue"] for r in rows), ZERO)
    trips = sum(r.sort["trips"] for r in rows)
    trend = label = ""
    tone = "quiet"
    if rng.preset != "all":
        prior = total(sale_lines(a_year_before(rng.start), a_year_before(rng.end)))
        trend = change_text(revenue, prior)
        label = "vs same dates last year" if trend else ""
        tone = trend_tone(revenue, prior)
    top = rows[0] if rows else None
    return Card(
        big=money(revenue),
        big_label=f"revenue from {plural(trips, 'trip')}",
        stat_value=money(trip_revenue / trips if trips else ZERO),
        stat_text="per trip",
        tone="ok",
        next=(
            f"{top.cells['customer']} · {money(top.sort['revenue'])} · {top.cells['share']}"
            if top
            else ""
        ),
        visual={
            "kind": "ranked",
            "empty": "Nothing sold in these dates.",
            "items": [
                {
                    "label": r.cells["customer"],
                    "value": r.sort["revenue"],
                    "note": f"{plural(r.sort['trips'], 'trip')} · {r.cells['share']}",
                    "url": r.url,
                }
                for r in rows[:TOP]
            ],
        },
        rows=[],
        trend=trend,
        trend_label=label,
        trend_tone=tone,
    )


# --- Sales by month ---

MONTH_COLUMNS = (
    Column("month", "Month", visible=True),
    Column("sales", "Sales", visible=True, numeric=True),
    Column("prior", "Year before", visible=True, numeric=True),
    Column("change", "Change", visible=True, numeric=True),
    Column("trips", "Trips"),
    Column("prior_trips", "Trips, year before"),
)


def _sales_link(start: date, end: date) -> str:
    """Sales to date for these dates: who the month's sales were to."""
    path = reverse("report_detail", args=["sales-to-date"])
    return f"{path}?{urlencode({'start': start.isoformat(), 'end': end.isoformat()})}"


def _by_month(lines: list[SaleLine]) -> dict[tuple[int, int], list[SaleLine]]:
    out: dict[tuple[int, int], list[SaleLine]] = defaultdict(list)
    for line in lines:
        out[(line.day.year, line.day.month)].append(line)
    return out


def month_rows(rng: DateRange, now: datetime) -> list[Row]:
    """The range's year month by month beside the year before; nothing when neither year
    has a sale."""
    year = rng.end.year
    lines = sale_lines(date(year - 1, 1, 1), date(year, 12, 31))
    if not lines:
        return []
    months = _by_month(lines)
    rows = []
    for month in range(1, 13):
        mine, before = months.get((year, month), []), months.get((year - 1, month), [])
        sales, prior = total(mine), total(before)
        start = date(year, month, 1)
        end = date(year, month, calendar.monthrange(year, month)[1])
        text = change_text(sales, prior)
        rows.append(
            Row(
                id=f"{year}-{month:02d}",
                cells={
                    "month": f"{calendar.month_name[month]} {year}",
                    "sales": money(sales, cents=True),
                    "prior": money(prior, cents=True),
                    "change": text,
                    "trips": str(trip_count(mine)),
                    "prior_trips": str(trip_count(before)),
                },
                sort={
                    "month": month,
                    "sales": sales,
                    "prior": prior,
                    "change": change(sales, prior),
                },
                tags=frozenset(),
                problem=False,
                tone="quiet",
                status=text or "No sales",
                pickup_date=start,
                overdue=False,
                url=_sales_link(start, end),
            )
        )
    return rows


def month_card(rows: list[Row], rng: DateRange, now: datetime) -> Card:
    """This month so far against the same days last year (a past year: the whole year
    against the one before), with the twelve months side by side."""
    year, today = rng.end.year, timezone.localdate(now)
    by_month = {r.sort["month"]: r for r in rows}
    groups = [
        {
            "label": calendar.month_abbr[m],
            "a": by_month[m].sort["sales"] if m in by_month else ZERO,
            "b": by_month[m].sort["prior"] if m in by_month else ZERO,
        }
        for m in range(1, 13)
    ]
    year_total = sum((g["a"] for g in groups), ZERO)
    if year == today.year:
        start = today.replace(day=1)
        lines = sale_lines(a_year_before(start), today)
        current = total([line for line in lines if line.day >= start])
        prior = total([line for line in lines if line.day <= a_year_before(today)])
        big_label = f"sales so far in {calendar.month_name[today.month]}"
        trend_label = "vs same days last year"
    else:
        current, prior = year_total, sum((g["b"] for g in groups), ZERO)
        big_label, trend_label = f"sales in {year}", f"vs {year - 1}"
    trend = change_text(current, prior)
    return Card(
        big=money(current),
        big_label=big_label,
        stat_value=money(year_total),
        stat_text=f"on the books for {year}",
        tone="ok",
        next="",
        visual={"kind": "pairs", "series": (str(year), str(year - 1)), "groups": groups},
        rows=[],
        trend=trend,
        trend_label=trend_label if trend else "",
        trend_tone=trend_tone(current, prior),
    )


# --- Sales by year ---

YEAR_COLUMNS = (
    Column("year", "Year", visible=True),
    Column("sales", "Sales", visible=True, numeric=True),
    Column("trips", "Trips", visible=True, numeric=True),
    Column("change", "Change", visible=True, numeric=True),
    Column("per_trip", "Revenue per trip"),
)
# Years the card draws; the page lists them all.
CARD_YEARS = 8
LAST_DAY = date(9999, 12, 31)


def year_rows(rng: DateRange, now: datetime) -> list[Row]:
    """Every year from the first sale to this year, plus any later year already booked,
    newest first, each against the whole year before; this year always shows. A year up to
    this one with no sales is a $0 row."""
    lines = sale_lines(ALL_TIME_START, LAST_DAY)
    if not lines:
        return []
    by_year: dict[int, list[SaleLine]] = defaultdict(list)
    for line in lines:
        by_year[line.day.year].append(line)
    this_year = timezone.localdate(now).year
    first = min(min(by_year), this_year)
    # Every year from the first sale to this one; a later year only when it has sales, so
    # a mistyped far-future pickup is one row, not a run of empty years.
    later = sorted((y for y in by_year if y > this_year), reverse=True)
    rows = []
    for year in [*later, *range(this_year, first - 1, -1)]:
        mine = by_year.get(year, [])
        sales, prior, trips = total(mine), total(by_year.get(year - 1, [])), trip_count(mine)
        text = change_text(sales, prior)
        rows.append(
            Row(
                id=str(year),
                cells={
                    "year": str(year),
                    "sales": money(sales, cents=True),
                    "trips": str(trips),
                    "change": text,
                    # An empty year reads $0.00; a year with only a greeter's money, blank.
                    "per_trip": _per_trip(mine) if mine else money(ZERO, cents=True),
                },
                sort={
                    "year": year,
                    "sales": sales,
                    "trips": trips,
                    "change": change(sales, prior),
                },
                tags=frozenset(),
                problem=False,
                tone="quiet",
                status=text or "No sales",
                pickup_date=date(year, 1, 1),
                overdue=False,
                url=_sales_link(date(year, 1, 1), date(year, 12, 31)),
            )
        )
    return rows


def year_card(rows: list[Row], rng: DateRange, now: datetime) -> Card:
    """This year to date against last year to the same day, with one bar per year."""
    today = timezone.localdate(now)
    start = date(today.year, 1, 1)
    lines = sale_lines(a_year_before(start), today)
    current = total([line for line in lines if line.day >= start])
    prior = total([line for line in lines if line.day <= a_year_before(today)])
    trend = change_text(current, prior)
    by_year = {r.sort["year"]: r.sort["sales"] for r in rows}
    shown = sorted(y for y in by_year if y <= today.year)[-CARD_YEARS:] or [today.year]
    return Card(
        big=money(current),
        big_label="sales so far this year",
        stat_value=money(by_year.get(today.year, ZERO)),
        stat_text=f"on the books for {today.year}",
        tone="ok",
        next="",
        visual={
            "kind": "bars",
            "bars": [
                {"label": str(y), "value": by_year.get(y, ZERO), "current": y == today.year}
                for y in shown
            ],
        },
        rows=[],
        trend=trend,
        trend_label="vs same day last year" if trend else "",
        trend_tone=trend_tone(current, prior),
    )
