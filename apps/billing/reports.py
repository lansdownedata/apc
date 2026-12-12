"""Missing PO report (spec 2026-12-02 §8.3): booked orders on a PO-required billing group
with no PO, so they can't be invoiced. A trip that has finished is the money stuck.

An order-level greeter (spec 2026-12-11) is its own row beside its order's, dated on its own
day in its own zone, and never inside the order row's amount: it is invoiced on its own line.
Its day passed (or cancelled with its money kept) is money stuck, as a finished trip is."""

from __future__ import annotations

from datetime import datetime, time
from decimal import Decimal

from django.db.models import Prefetch
from django.urls import reverse
from django.utils import timezone

from apps.core.clock import staff_clock
from apps.leads.models import Lead
from apps.payments.reports import (
    count_orders,
    customer_name,
    day_label,
    default_order,
    earliest_live_trip,
    pickup_cell,
)
from apps.reports.format import money
from apps.reports.ranges import DateRange
from apps.reports.registry import Card, Column, Row
from apps.reservations.greeters import person_of
from apps.reservations.models import Greeter, Reservation

from . import terms

MISSING_PO_COLUMNS = (
    Column("order", "Order", visible=True),
    Column("group", "Billing group", visible=True),
    Column("pickup", "Pickup", visible=True),
    Column("status", "Status", visible=True),
    Column("contact", "Contact"),
    Column("email", "Email"),
    Column("invoice_email", "Invoice email"),
    Column("trips", "Trips"),
    Column("order_total", "Order total"),
)

_DONE_STATUSES = frozenset(
    {
        Reservation.TripStatus.DONE,
        Reservation.TripStatus.LATE_CANCEL,
        Reservation.TripStatus.NO_SHOW,
    }
)
# The order's own greeters a row is made for: not refunded (`order_greeters` on the lead).
_GREETERS = Prefetch(
    "greeters",
    queryset=Greeter.objects.filter(reservation__isnull=True, service_date__isnull=False)
    .exclude(revenue_status=Reservation.RevenueStatus.REVERSED)
    .select_related("invoice_line"),
    to_attr="order_greeters",
)
ZERO = Decimal("0.00")
DONE_LABEL = "Done, can't invoice"
UPCOMING_LABEL = "Upcoming"


def _is_done(trip: Reservation) -> bool:
    review = getattr(trip, "review", None)
    return trip.trip_status in _DONE_STATUSES or bool(review and review.processed_at)


def _on_invoice(trip: Reservation) -> bool:
    return getattr(trip, "invoice_line", None) is not None


def _trips_text(done: int, upcoming: int) -> str:
    total = done + upcoming
    return f"{count_orders(total, 'trip')}: {done} done, {upcoming} upcoming"


def _live_trips(lead: Lead) -> list[Reservation]:
    return [r for r in lead.reservations.all() if r.trip_status != r.TripStatus.CANCELLED]


def _order_total(lead: Lead) -> Decimal:
    """Like `lead.quote_total` (gratuity included, reversed trips and greeters dropped) but
    also without cancelled trips: the figure in the Order total column of every row."""
    trips = sum(
        (r.line_total for r in _live_trips(lead) if r.revenue_status != r.RevenueStatus.REVERSED),
        ZERO,
    )
    return trips + sum((g.total for g in lead.order_greeters), ZERO)


def _group_cell(lead: Lead, term_labels: dict[str, str]) -> str:
    group = lead.billing_group
    return " · ".join(
        part
        for part in (group.account.name, group.name, term_labels[group.effective_terms])
        if part
    )


def _row(lead: Lead, trip: Reservation, today, term_labels: dict[str, str]) -> Row:
    live = _live_trips(lead)
    done = [r for r in live if _is_done(r)]
    problem = bool(done)
    # The trips only: each order greeter has its own row. Done rows count only the finished
    # trips not on an invoice yet, at the `line_total` an invoice line and the Billing page
    # use, so the split compares like with like.
    billable = [r for r in live if r.revenue_status != r.RevenueStatus.REVERSED]
    total = sum((r.line_total for r in billable), ZERO)
    amount = (
        sum((r.line_total for r in billable if _is_done(r) and not _on_invoice(r)), ZERO)
        if problem
        else total
    )
    group = lead.billing_group
    customer = customer_name(lead)
    status = DONE_LABEL if problem else UPCOMING_LABEL
    done_dates = [r.pickup_date for r in done if r.pickup_date]
    return Row(
        id=str(lead.pk),
        cells={
            "order": f"{lead.quote_no} · {customer} · {money(amount, cents=True)}",
            "group": _group_cell(lead, term_labels),
            "pickup": pickup_cell(trip),
            "status": status,
            "contact": lead.contact.name,
            "email": lead.contact.email or "",
            "invoice_email": group.invoice_email,
            "trips": _trips_text(len(done), len(live) - len(done)),
            "order_total": money(_order_total(lead), cents=True),
            # Dashboard card only (card_columns): not columns, so never on the page or export.
            "label": f"{lead.quote_no} · {customer}",
            "amount": money(amount),
            "pickup_day": day_label(trip.pickup_date),
        },
        sort={
            "order": lead.pk,
            "label": f"{lead.quote_no} · {customer}",
            "pickup": trip.pickup_at,
            "amount": amount,
            "status": 0 if problem else 1,
            "done_first": min(done_dates) if done_dates else None,
        },
        tags=frozenset({"problem" if problem else "ok"}),
        problem=problem,
        tone="danger" if problem else "quiet",
        status=status,
        pickup_date=trip.pickup_date,
        overdue=trip.pickup_date < today,
        url=reverse("order_detail", args=[lead.pk]),
    )


def _greeter_row(lead: Lead, greeter: Greeter, now: datetime, term_labels) -> Row:
    """An order-level greeter's own row: its day passed in its own zone (or cancelled with
    its money kept) is done, at its total unless it is on an invoice already."""
    day = greeter.service_date
    today = timezone.localtime(now, greeter.zone).date()
    problem = greeter.cancelled_at is not None or day < today
    on_invoice = getattr(greeter, "invoice_line", None) is not None
    amount = ZERO if problem and on_invoice else greeter.total
    customer = customer_name(lead)
    status = DONE_LABEL if problem else UPCOMING_LABEL
    clock = f"{staff_clock(greeter.start_time)} {greeter.zone_label}" if greeter.start_time else ""
    person = person_of(greeter)
    return Row(
        id=f"greeter-{greeter.pk}",
        cells={
            "order": f"{lead.quote_no} · {customer} · {money(amount, cents=True)}",
            "group": _group_cell(lead, term_labels),
            "pickup": f"{day_label(day)}, {clock}" if clock else day_label(day),
            "status": status,
            "contact": lead.contact.name,
            "email": lead.contact.email or "",
            "invoice_email": lead.billing_group.invoice_email,
            "trips": f"Greeter · {person['name']}" if person and person["name"] else "Greeter",
            "order_total": money(_order_total(lead), cents=True),
            # Dashboard card only (card_columns), as on the order's row.
            "label": f"{lead.quote_no} · {customer}",
            "amount": money(amount),
            "pickup_day": day_label(day),
        },
        sort={
            "order": lead.pk,
            "label": f"{lead.quote_no} · {customer}",
            "pickup": datetime.combine(day, greeter.start_time or time.min, tzinfo=greeter.zone),
            "amount": amount,
            "status": 0 if problem else 1,
            "done_first": day if problem else None,
        },
        tags=frozenset({"problem" if problem else "ok"}),
        problem=problem,
        tone="danger" if problem else "quiet",
        status=status,
        pickup_date=day,
        overdue=day < today,
        url=reverse("order_detail", args=[lead.pk]),
    )


def missing_po_rows(rng: DateRange, now: datetime) -> list[Row]:
    """One row per booked order on a PO-required group with no PO whose earliest live trip
    is in `rng`, and one per order-level greeter on such an order dated in `rng`, in the
    default order. `today` is `now` on the business calendar."""
    today = timezone.localdate(now)
    leads = list(
        Lead.objects.filter(
            status=Lead.Status.BOOKED, billing_group__po_required=True, po_number=""
        )
        .exclude(imported_history=True)
        .select_related("contact__company", "billing_group__account")
        .prefetch_related("reservations__review", "reservations__invoice_line", _GREETERS)
    )
    term_labels = terms.labels(lead.billing_group.effective_terms for lead in leads)
    rows = []
    for lead in leads:
        trip = earliest_live_trip(lead)
        if trip is not None and rng.contains(trip.pickup_date, today):
            rows.append(_row(lead, trip, today, term_labels))
        for greeter in lead.order_greeters:
            if greeter.total > 0 and rng.contains(greeter.service_date, today):
                rows.append(_greeter_row(lead, greeter, now, term_labels))
    rows.sort(key=default_order)
    return rows


def missing_po_card(rows: list[Row], rng: DateRange, now: datetime) -> Card:
    """The dashboard card: the value stuck on finished trips, how long the oldest has
    waited, and that value against what is still to come."""
    today = timezone.localdate(now)
    ordered = sorted(rows, key=default_order)
    done = [r for r in ordered if r.problem]
    upcoming = [r for r in ordered if not r.problem]

    def total(group: list[Row]) -> Decimal:
        return sum((r.sort["amount"] for r in group), ZERO)

    def orders(group: list[Row]) -> int:
        """An order and its greeters' rows are one order."""
        return len({r.sort["order"] for r in group})

    dates = [r.sort["done_first"] for r in done if r.sort["done_first"]]
    if dates:
        days = (today - min(dates)).days
        stat_value = f"{days} day" if days == 1 else f"{days} days"
        stat_text = "since the oldest finished trip, still no PO"
    elif done:
        # Finished trips with no pickup date: there is no age to show, so count the orders.
        stat_value = str(orders(done))
        stat_text = (
            "finished order still without a PO"
            if orders(done) == 1
            else "finished orders still without a PO"
        )
    else:
        stat_value, stat_text = "None", "of the finished trips are waiting on a PO"
    first = ordered[0] if ordered else None
    return Card(
        big=money(total(done)),
        big_label="can't be invoiced",
        stat_value=stat_value,
        stat_text=stat_text,
        tone="danger" if done else "ok",
        next=(
            f"{first.sort['label']} · {day_label(first.pickup_date)} · {first.status}"
            if first
            else ""
        ),
        visual={
            "kind": "split",
            "a": {"label": "Trips done", "amount": total(done), "orders": orders(done)},
            "b": {"label": "Upcoming", "amount": total(upcoming), "orders": orders(upcoming)},
        },
        rows=ordered[:3],
    )
