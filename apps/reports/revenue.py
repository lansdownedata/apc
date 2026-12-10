"""The sales reports (spec 2026-12-09): Sales to date, Sales by month and Sales by year. All
three read `sales.sale_lines`, so their figures always agree with each other."""

from __future__ import annotations

from collections import defaultdict
from datetime import date, datetime
from decimal import ROUND_HALF_UP, Decimal

from .format import money
from .ranges import DateRange
from .registry import Card, Column, Row
from .sales import ZERO, SaleLine, change, change_text, sale_lines, total

TOP = 5


def plural(n: int, unit: str) -> str:
    return f"{n} {unit}" if n == 1 else f"{n} {unit}s"


def percent(value: Decimal) -> str:
    """ "31.2%", "60%": one decimal, a trailing .0 dropped."""
    text = f"{value.quantize(Decimal('0.1'), rounding=ROUND_HALF_UP):f}"
    return f"{text.removesuffix('.0')}%"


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


def sales_rows(rng: DateRange, now: datetime) -> list[Row]:
    """One row per customer (company, else contact) with sales in the range, biggest first."""
    lines = sale_lines(rng.start, rng.end)
    grand = total(lines)
    by_customer: dict[str, list[SaleLine]] = defaultdict(list)
    for line in lines:
        by_customer[line.customer_key].append(line)
    rows = []
    for key, mine in by_customer.items():
        first = mine[0]
        revenue, trips = total(mine), len(mine)
        pct = share(revenue, grand)
        rows.append(
            Row(
                id=key,
                cells={
                    "customer": first.customer,
                    "trips": str(trips),
                    "revenue": money(revenue, cents=True),
                    "share": percent(pct),
                    "per_trip": money(revenue / trips, cents=True),
                },
                sort={
                    "customer": first.customer.casefold(),
                    "trips": trips,
                    "revenue": revenue,
                    "share": pct,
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
        stat_value=money(revenue / trips if trips else ZERO),
        stat_text="per trip",
        tone="ok",
        next=(
            f"{top.cells['customer']} · {money(top.sort['revenue'])} · {top.cells['share']}"
            if top
            else ""
        ),
        visual={
            "kind": "ranked",
            "empty": "No trips in these dates.",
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
