"""The Reports dashboard (spec 2026-12-02 §6): the saved cards, each resolved to its dates and
its report's card, with the visual turned into what the template draws. Generic over the
registry: nothing here is written for one report."""

from datetime import datetime
from decimal import ROUND_HALF_UP, Decimal
from urllib.parse import urlencode

from django.db import transaction
from django.urls import reverse
from django.utils import timezone

from apps.accounts.models import User

from . import ranges, registry, sales
from .format import SEPARATOR, money, split
from .models import DashboardCard
from .ranges import DateRange
from .registry import Report, Row

# Columns of the 12-column grid a card takes at each size.
SPANS: dict[str, int] = {"S": 3, "M": 4, "L": 6, "XL": 12}
LARGE = frozenset({"L", "XL"})
NO_DATA = "No data yet"
# Visuals the report page draws too, between its summary and its table.
PAGE_VISUALS = frozenset({"pairs", "bars"})


def card_range(entry: DashboardCard, report: Report, today) -> DateRange:
    """The card's saved preset, else its saved custom dates, else the report's default."""
    if entry.range_preset in report.presets:
        params = {"preset": entry.range_preset}
    elif entry.range_start and entry.range_end:
        params = {"start": entry.range_start.isoformat(), "end": entry.range_end.isoformat()}
    else:
        params = {}
    return ranges.resolve(params, report.default_preset, today, report.presets)


def _orders(n: int) -> str:
    return f"{n} order" if n == 1 else f"{n} orders"


def _pct(part: Decimal, whole: Decimal) -> float:
    """`part` as a share of `whole`, 0 to 100, one decimal; 0 when there is no whole."""
    if not whole or whole <= 0 or not part or part <= 0:
        return 0.0
    share = min(Decimal(part) / Decimal(whole) * 100, Decimal(100))
    return float(share.quantize(Decimal("0.1"), rounding=ROUND_HALF_UP))


def _days(visual: dict) -> dict:
    """One stacked bar per day: needs action at the bottom, scheduled above, both as a share
    of the tallest day. Today (the last day) is the one the readout starts on."""
    top = visual.get("max") or Decimal(0)
    days = []
    for d in visual["days"]:
        owed, needs = d["owed"] or Decimal(0), d["needs_action"] or Decimal(0)
        if d["has_data"]:
            readout = f"{d['label']}: {money(owed)} owed, {money(needs)} needs action"
            action = _pct(needs, top)
            scheduled = max(_pct(owed, top) - action, 0.0)
        else:
            readout, action, scheduled = f"{d['label']}: {NO_DATA}", 0.0, 0.0
        days.append(
            {
                "label": d["label"],
                "value": money(owed) if d["has_data"] else "",
                "readout": readout,
                "has_data": d["has_data"],
                "action_pct": action,
                "scheduled_pct": round(scheduled, 1),
            }
        )
    return {"kind": "days", "days": days, "today": len(days) - 1}


def _split(visual: dict) -> dict:
    """One bar in two parts; a zero total is an empty track."""
    a, b = visual["a"], visual["b"]
    total = (a["amount"] or Decimal(0)) + (b["amount"] or Decimal(0))
    parts = {}
    for name, part in (("a", a), ("b", b)):
        text = f"{part['label']}: {money(part['amount'])} on {_orders(part['orders'])}"
        parts[name] = {"text": text, "pct": _pct(part["amount"], total)}
    return {"kind": "split", **parts, "aria": f"{parts['a']['text']}. {parts['b']['text']}."}


def _buckets(visual: dict) -> dict:
    """Three tiles; a tile with nothing in it is quiet whatever its tone."""
    tiles = []
    for bucket in visual["buckets"]:
        value = bucket["value"]
        empty = value in (0, "0", "$0", "")
        tiles.append(
            {"label": bucket["label"], "value": value, "tone": "quiet" if empty else bucket["tone"]}
        )
    return {"kind": "buckets", "buckets": tiles}


def _of(value: Decimal, top: Decimal) -> float:
    return _pct(value or Decimal(0), top or Decimal(0))


def _ranked(visual: dict) -> dict:
    """A short ranked list (top customers, top affiliates), each bar a share of the
    largest. Draws instead of the card's rows."""
    items = visual.get("items") or []
    top = max((i["value"] or Decimal(0) for i in items), default=Decimal(0))
    return {
        "kind": "ranked",
        "replaces_rows": True,
        "empty": visual.get("empty", "Nothing in these dates."),
        "items": [
            {
                "label": i["label"],
                "note": i.get("note", ""),
                "url": i.get("url", ""),
                "text": money(i["value"]),
                "pct": _of(i["value"], top),
            }
            for i in items
        ],
    }


def _pairs(visual: dict) -> dict:
    """Two series side by side per group (this year's months beside last year's), both
    scaled to the one tallest bar so they compare."""
    a_name, b_name = visual["series"]
    groups = visual["groups"]
    top = max((max(g["a"] or 0, g["b"] or 0) for g in groups), default=Decimal(0))
    return {
        "kind": "pairs",
        "replaces_rows": True,
        "series": (a_name, b_name),
        "groups": [
            {
                "label": g["label"],
                "a_text": money(g["a"]),
                "b_text": money(g["b"]),
                "a_pct": _of(g["a"], top),
                "b_pct": _of(g["b"], top),
                "title": f"{g['label']}: {a_name} {money(g['a'])}, {b_name} {money(g['b'])}",
            }
            for g in groups
        ],
    }


def _bars(visual: dict) -> dict:
    """One series, one bar each (sales by year); `current` marks the year still running."""
    bars = visual["bars"]
    top = max((b["value"] or Decimal(0) for b in bars), default=Decimal(0))
    return {
        "kind": "bars",
        "replaces_rows": True,
        "bars": [
            {
                "label": b["label"],
                "text": money(b["value"]),
                "pct": _of(b["value"], top),
                "current": b.get("current", False),
                "title": f"{b['label']}: {money(b['value'])}",
            }
            for b in bars
        ],
    }


_VISUALS = {
    "days": _days,
    "split": _split,
    "buckets": _buckets,
    "ranked": _ranked,
    "pairs": _pairs,
    "bars": _bars,
}


def visual_for(visual: dict) -> dict | None:
    build = _VISUALS.get((visual or {}).get("kind"))
    return build(visual) if build else None


def _card_columns(report: Report) -> tuple[str, ...]:
    """The cell keys a card row shows (Report.card_columns), else the first visible column
    then the pickup (or the next visible column)."""
    if report.card_columns:
        return report.card_columns
    visible = [c.key for c in report.columns if c.visible]
    if not visible:
        return ()
    rest = visible[1:]
    return (visible[0], "pickup") if "pickup" in rest else tuple(visible[:2])


def _rows(report: Report, rows: list[Row]) -> list[dict]:
    """A card's top rows: the lead cell (main line, then the muted rest), the middle cell
    (the other card columns joined), and the status pill."""
    lead, *middle = _card_columns(report) or ("",)
    out = []
    for row in rows:
        primary, rest = split(row.cells.get(lead, ""))
        detail = SEPARATOR.join(v for v in (row.cells.get(k, "") for k in middle) if v)
        out.append(
            {
                "url": row.url,
                "primary": primary,
                "rest": rest,
                "detail": detail,
                "status": row.status,
                "tone": row.tone,
            }
        )
    return out


def cards_for(user: User, now: datetime) -> list[dict]:
    """Every saved card the user may see, in order, with its report's card for its dates.
    A key no longer registered, or a report the user can't see, is skipped. The sales are
    read once for all the cards (`sales.one_pass`)."""
    today = timezone.localdate(now)
    cards = []
    with sales.one_pass():
        for entry in DashboardCard.objects.all():
            report = registry.get(entry.report_key)
            if report is None or not report.allowed(user):
                continue
            cards.append(_card(report, entry, now, today))
    return cards


def _card(report: Report, entry: DashboardCard, now: datetime, today) -> dict:
    rng = card_range(entry, report, today)
    card = report.card(report.rows(rng, now), rng, now)
    path = reverse("report_detail", args=[report.key])
    return {
        "report": report,
        "card": card,
        "size": entry.size,
        "span": SPANS.get(entry.size, SPANS["L"]),
        "range": rng,
        "large": entry.size in LARGE,
        "link": f"{path}?{urlencode(ranges.query_params(rng))}",
        "picker": ranges.picker_config(
            rng,
            today,
            f"card-{report.key}",
            mode="post",
            url=reverse("reports_card_range", args=[report.key]),
            presets=report.presets,
        ),
        "visual": visual_for(card.visual),
        "rows": _rows(report, card.rows),
    }


def catalog(user: User) -> list[dict]:
    """The "Add a card" picker: every report the user may see, grouped, in registry order."""
    groups: dict[str, list[dict]] = {}
    for report in registry.visible_to(user):
        groups.setdefault(report.group, []).append(
            {"key": report.key, "title": report.title, "question": report.question}
        )
    return [{"group": name, "reports": items} for name, items in groups.items()]


class LayoutError(ValueError):
    """A layout that can't be saved; the message is shown to the admin."""


def save_layout(user: User, items: object) -> None:
    """Replace the dashboard with `items` ([{"key", "size"}, ...] in order). A surviving
    card keeps its dates; cards for reports this admin can't see stay, after the rest."""
    if not isinstance(items, list):
        raise LayoutError("Send the cards as a list.")
    allowed = {r.key for r in registry.visible_to(user)}
    layout: list[tuple[str, str]] = []
    for item in items:
        if not isinstance(item, dict):
            raise LayoutError("Each card needs a key and a size.")
        key, size = item.get("key"), item.get("size")
        if not isinstance(key, str) or key not in allowed:
            raise LayoutError("That report isn't available.")
        if not isinstance(size, str) or size not in SPANS:
            raise LayoutError("A card's size is S, M, L or XL.")
        if any(key == k for k, _ in layout):
            raise LayoutError("A report can be on the dashboard once.")
        layout.append((key, size))

    with transaction.atomic():
        existing = {c.report_key: c for c in DashboardCard.objects.select_for_update()}
        kept = [
            c
            for c in existing.values()
            if c.report_key not in allowed and registry.get(c.report_key) is not None
        ]
        wanted = {key for key, _ in layout} | {c.report_key for c in kept}
        for key, entry in existing.items():
            if key not in wanted:
                entry.delete()
        for position, (key, size) in enumerate(layout):
            entry = existing.get(key)
            if entry is None:
                DashboardCard.objects.create(report_key=key, position=position, size=size)
            elif (entry.position, entry.size) != (position, size):
                entry.position, entry.size = position, size
                entry.save(update_fields=["position", "size"])
        for position, entry in enumerate(sorted(kept, key=lambda c: c.position), len(layout)):
            if entry.position != position:
                entry.position = position
                entry.save(update_fields=["position"])


def next_position() -> int:
    last = DashboardCard.objects.order_by("-position").values_list("position", flat=True).first()
    return 0 if last is None else last + 1
