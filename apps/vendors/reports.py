"""Affiliate revenue vs paid out (spec 2026-12-09, report 4): per farm-out affiliate, what
customers were charged for the trips it covered against what we paid it and still owe.

Charged is the trip's sale (`reports.sales`, so it matches Sales to date), $0 on a sold
trip that kept nothing (the affiliate may still have been paid). Paid out is the
payable marked Paid, at its invoice amount when one is on file, else the expected amount.
Still owed is every other payable at the same figure, and the agreed payout for a trip not
in review yet (no payable; a plain cancellation never gets one, so it owes nothing).

Greeters (spec 2026-12-11). A trip-level greeter's price is inside its trip's charge, so its
pay is that trip's cost too, on the same row, whoever it is paid to ("what we keep",
`Assignment.margin`): its payable at the same figures, else its pay, owed (nothing on a plain
cancellation, as for the trip). An order-level greeter paid to a vendor counts on that
vendor's row: its sale is charged (`sales.sold_greeters`, the same figure Sales to date has)
and its pay is costed the same way. It is not a trip, so Trips counts only the farm-outs."""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date, datetime
from decimal import Decimal

from django.db.models import Q
from django.urls import reverse

from apps.core.templatetags.phone_filters import phone_display
from apps.dispatch.models import Assignment
from apps.payments.models import AffiliatePayable
from apps.reports.format import money
from apps.reports.ranges import DateRange
from apps.reports.registry import Card, Column, Row
from apps.reports.revenue import TOP, percent, share
from apps.reports.sales import ZERO, sale_lines, sold_greeters, sold_trips
from apps.reservations.models import Greeter, Reservation

AFFILIATE_COLUMNS = (
    Column("affiliate", "Affiliate", visible=True),
    Column("trips", "Trips", visible=True, numeric=True),
    Column("charged", "Customer charged", visible=True, numeric=True),
    Column("paid", "Paid out", visible=True, numeric=True),
    Column("owed", "Still owed", visible=True, numeric=True),
    Column("margin", "Margin"),
    Column("margin_pct", "Margin %"),
    Column("email", "Affiliate email"),
)


@dataclass
class _Tally:
    vendor: object
    trips: int = 0
    charged: Decimal = ZERO
    paid: Decimal = ZERO
    owed: Decimal = ZERO
    days: list[date] = field(default_factory=list)


def _bill(payable: AffiliatePayable) -> Decimal:
    """What the affiliate is paid for the trip: its invoice, else what we expected."""
    amount = payable.invoice_amount
    return Decimal(payable.expected_amount if amount is None else amount)


def _cost(tally: _Tally, payable: AffiliatePayable | None, agreed: Decimal) -> None:
    """Add one job's pay: its payable's bill, paid or owed; else the `agreed` pay, owed."""
    if payable is None:
        tally.owed += agreed
    elif payable.status == AffiliatePayable.Status.PAID:
        tally.paid += _bill(payable)
    else:
        tally.owed += _bill(payable)


def _row(t: _Tally) -> Row:
    vendor = t.vendor
    margin = t.charged - t.paid - t.owed
    phone = phone_display(vendor.phone)
    owed = t.owed > 0
    return Row(
        id=f"vendor-{vendor.pk}",
        cells={
            "affiliate": f"{vendor.name} · {phone}" if phone else vendor.name,
            "trips": str(t.trips),
            "charged": money(t.charged, cents=True),
            "paid": money(t.paid, cents=True),
            "owed": money(t.owed, cents=True),
            "margin": money(margin, cents=True),
            "margin_pct": percent(share(margin, t.charged)) if t.charged else "",
            "email": vendor.email,
            # Not a column: the plain name for the card.
            "name": vendor.name,
        },
        sort={
            "affiliate": vendor.name.casefold(),
            "trips": t.trips,
            "charged": t.charged,
            "paid": t.paid,
            "owed": t.owed,
        },
        tags=frozenset({"problem" if owed else "ok"}),
        problem=owed,
        tone="warn" if owed else "quiet",
        status=f"{money(t.owed)} still owed" if owed else "Paid in full",
        pickup_date=min(t.days),
        overdue=False,
        url=reverse("vendor_detail", args=[vendor.pk]),
    )


def affiliate_rows(rng: DateRange, now: datetime) -> list[Row]:
    """One row per affiliate whose confirmed farm-outs, or paid order-level greeters, were
    sold in the range, highest charged first."""
    lines = sale_lines(rng.start, rng.end)
    charged = {line.trip_id: line.amount for line in lines if line.trip_id is not None}
    # Every sold trip, $0 ones too: a late cancel that kept nothing still cost the fee.
    assignments = list(
        Assignment.objects.filter(
            reservation__in=sold_trips(rng.start, rng.end).values("pk"),
            status=Assignment.Status.CONFIRMED,
            vendor__isnull=False,
        ).select_related("vendor", "payable", "reservation")
    )
    tallies: dict[int, _Tally] = {}
    # Per covered trip: the row its charge is on, and whether it was a plain cancellation
    # (no payable, `payables.ensure_payable`: owes nothing).
    covering: dict[int, tuple[_Tally, bool]] = {}
    for a in assignments:
        tally = tallies.setdefault(a.vendor_id, _Tally(a.vendor))
        tally.trips += 1
        tally.charged += charged.get(a.reservation_id, ZERO)
        tally.days.append(a.reservation.pickup_date)
        cancelled = a.reservation.trip_status == Reservation.TripStatus.CANCELLED
        covering[a.reservation_id] = (tally, cancelled)
        _cost(tally, getattr(a, "payable", None), ZERO if cancelled else Decimal(a.payout or 0))
    # One read: the covered trips' own greeters and the order greeters paid to a vendor.
    order_level = sold_greeters(rng.start, rng.end).filter(vendor__isnull=False)
    greeters = Greeter.objects.filter(
        Q(pk__in=order_level.values("pk")) | Q(reservation_id__in=list(covering))
    ).select_related("vendor", "payable")
    for g in greeters.order_by("pk"):
        payable = getattr(g, "payable", None)
        if payable is None and not g.pay_amount:
            continue  # nobody is paid for it
        if g.reservation_id is not None:
            tally, cancelled = covering[g.reservation_id]
            _cost(tally, payable, ZERO if cancelled else Decimal(g.pay_amount))
            continue
        tally = tallies.setdefault(g.vendor_id, _Tally(g.vendor))
        tally.charged += g.total
        tally.days.append(g.service_date)
        _cost(tally, payable, Decimal(g.pay_amount))
    rows = [_row(t) for t in tallies.values()]
    rows.sort(key=lambda r: (-r.sort["charged"], r.sort["affiliate"]))
    return rows


def affiliate_card(rows: list[Row], rng: DateRange, now: datetime) -> Card:
    """Charged against paid out, what is still owed, the affiliate owed most."""
    totals: defaultdict[str, Decimal] = defaultdict(Decimal)
    for r in rows:
        for key in ("charged", "paid", "owed"):
            totals[key] += r.sort[key]
    owed = totals["owed"]
    most_owed = max((r for r in rows if r.problem), key=lambda r: r.sort["owed"], default=None)
    return Card(
        big=money(totals["charged"]),
        big_label="charged on affiliate trips",
        stat_value=money(totals["paid"]),
        stat_text=f"paid out, {money(owed)} still owed" if owed else "paid out, nothing owed",
        tone="warn" if owed else "ok",
        next=f"{most_owed.cells['name']} · {most_owed.status}" if most_owed else "",
        visual={
            "kind": "ranked",
            "empty": "No affiliate trips in these dates.",
            "items": [
                {
                    "label": r.cells["name"],
                    "value": r.sort["charged"],
                    "note": f"paid {money(r.sort['paid'])}",
                    "url": r.url,
                }
                for r in rows[:TOP]
            ],
        },
        rows=[],
    )
