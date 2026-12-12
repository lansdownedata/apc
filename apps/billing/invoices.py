"""Customer invoices (APC-106): pure helpers for due dates and the QuickBooks line text. A
greeter is a line of its own (spec 2026-12-11): a trip's after its trip, an order's after the
trips."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from decimal import Decimal
from zoneinfo import ZoneInfo

from django.conf import settings
from django.db import IntegrityError, transaction
from django.db.models import Exists, OuterRef, Prefetch, Q
from django.utils import timezone

from apps.reservations import greeters as greeters_module
from apps.reservations.models import Greeter, Reservation, Stop
from apps.reservations.processing import TERMINAL, _day, _short, _with_route

from . import qbo_sync
from . import terms as terms_module
from .models import (
    AccountGroup,
    BillingAccount,
    Invoice,
    InvoiceLine,
    QboAccountMapping,
    SyncState,
)

# --- Terms ---------------------------------------------------------------------------------


def due_date(invoice_date: date, terms: str) -> date:
    return terms_module.due(terms, invoice_date)


# --- Line text -----------------------------------------------------------------------------


def trip_figure(trip) -> Decimal:
    """The trip's price before gratuity: discounted base + overtime + extras, less its
    greeters, which are their own lines (`trip_greeters`). `trip.greeters` should be
    prefetched."""
    return trip.discounted_base + trip.overtime_amount + trip.extras_total - trip.greeter_total


def trip_greeters(trip) -> list[Greeter]:
    """The trip's greeters that are their own invoice lines, after the trip's: priced above
    $0 (a free one is left off). A trip's greeter is never cancelled or reversed on its own,
    it goes with its trip. Reads a prefetched `trip.greeters` without a query."""
    return [g for g in trip.greeters.all() if g.total > 0]


def greeter_day(greeter: Greeter) -> date | None:
    """The day the greeter meets, as its own zone reads it: its trip's pickup date, or an
    order greeter's own date."""
    if greeter.reservation_id is not None:
        return greeter.reservation.pickup_date
    return greeter.service_date


def greeter_line_description(greeter: Greeter) -> str:
    """ "Greeter · Tue Dec 1 · Ana Diaz": the person only while there is one to name
    (`greeters.person_of`: assigned, not cancelled)."""
    day = greeter_day(greeter)
    person = greeters_module.person_of(greeter)
    parts = [
        "Greeter",
        day.strftime("%a %b %-d") if day else "",
        person["name"] if person else "",
    ]
    return " \u00b7 ".join(part for part in parts if part)


def _money(amount: Decimal) -> str:
    return f"${amount:,.2f}"


def _hours(hours: Decimal) -> str:
    """`4` not `4.00`, `2.5` not `2.50`."""
    return f"{Decimal(hours).normalize():f}"


def _kind(trip) -> str:
    """ "Hourly, 4 hrs + 1 hr overtime" or "Transfer + 0.5 hrs travel + 2 hrs overtime".
    Travel and garage time (APC-142) are named so the extra money reads as what it is."""
    hourly = trip.trip_type == "hourly"
    kind = "Hourly" if hourly else "Transfer"
    if hourly:
        billed = Decimal(trip.billed_hours)
        kind += f", {_hours(billed)} {'hr' if billed == 1 else 'hrs'}"
    for hours, what in (
        (trip.travel_hours, "travel"),
        (trip.garage_hours, "garage"),
        (trip.overtime_hours, "overtime"),
    ):
        hours = Decimal(hours or 0)
        if hours > 0:
            kind += f" + {_hours(hours)} {'hr' if hours == 1 else 'hrs'} {what}"
    return kind


def line_head(trip) -> str:
    """The description's first line: "Trip #APC-600412 · Hourly, 4 hrs · Tue Dec 1 · Sedan".
    No money, so it reads neither the greeters nor the stops."""
    head = [
        f"Trip #{trip.reference}",
        _kind(trip),
        trip.pickup_date.strftime("%a %b %-d") if trip.pickup_date else "",
        trip.vehicle.name if trip.vehicle else "",
    ]
    return " · ".join(part for part in head if part)


def line_description(trip) -> str:
    """The two-line invoice description for one trip, its greeters left to their own lines.
    `trip.stops` (`order_by("sequence")`) and `trip.greeters` should be prefetched so this adds
    no queries."""
    stops = list(trip.stops.all())
    figure = f"Trip {_money(trip_figure(trip))}"
    discount = trip.subtotal - trip.discounted_base
    if discount > 0:
        figure += f" (after {_money(discount)} discount)"
    gratuity = f"Gratuity {_money(trip.gratuity)}" if trip.gratuity > 0 else ""
    route = (
        f"{_short(stops[0])} → {_short(stops[-1])}"
        if len(stops) > 1
        else _short(stops[0])
        if stops
        else ""
    )
    total, _ = _split(trip.line_total, trip_greeters(trip))
    tail = [route, figure, gratuity, f"Total {_money(total)}"]
    return "\n".join((line_head(trip), " · ".join(part for part in tail if part)))


# --- selectors -----------------------------------------------------------------------------


@dataclass
class BillingFilters:
    q: str = ""
    date_from: date | None = None
    date_to: date | None = None

    @classmethod
    def from_query(cls, query) -> BillingFilters:
        return cls(
            q=(query.get("q") or "").strip(),
            date_from=_day(query.get("from")),
            date_to=_day(query.get("to")),
        )


@dataclass
class GroupRow:
    group: AccountGroup
    trips: list[Reservation] = field(default_factory=list)
    # The order-level greeters ready to bill (a trip's own ride on its trip).
    greeters: list[Greeter] = field(default_factory=list)
    total: Decimal = Decimal("0")
    # "Net 30": the group's own terms, else its account's. `ready_accounts` passes it in,
    # resolved once per distinct term; built alone, the row resolves its own.
    terms_label: str = ""

    def __post_init__(self) -> None:
        if not self.terms_label:
            self.terms_label = terms_module.resolve(self.group.effective_terms).label


@dataclass
class AccountRow:
    account: BillingAccount
    groups: list[GroupRow] = field(default_factory=list)
    total: Decimal = Decimal("0")


def billable_amount(trip: Reservation) -> Decimal:
    """What the invoice bills for the trip, its greeters' lines included: its total, less its
    share of what the order paid in LimoAnywhere before it came in (APC-146). Only such an
    order reads the share."""
    if not trip.lead.paid_outside_amount:
        return trip.line_total
    from apps.payments import trip_money

    share = trip_money.allocation(trip.lead).get(trip.pk, Decimal("0"))
    return max(trip.line_total - share, Decimal("0"))


def _split(amount: Decimal, greeters: list[Greeter]) -> tuple[Decimal, list[tuple]]:
    """`amount` (a trip's figure, never below 0) shared out: each greeter in turn takes its
    total, or what is left of it; the trip keeps the remainder. A reduction (a credit bigger
    than the trip, money paid outside) comes off the trip's part first, so no part is ever
    negative and the parts add up to `amount` exactly. A greeter may take $0.00."""
    left = amount
    parts = []
    for greeter in greeters:
        take = min(greeter.total, left)
        left -= take
        parts.append((greeter, take))
    return left, parts


def split_trip(trip: Reservation) -> tuple[Decimal, list[tuple[Greeter, Decimal]]]:
    """The trip's invoice lines: its own amount and `(greeter, amount)` for each of its
    greeters (`trip_greeters`), adding up to `billable_amount` to the cent."""
    return _split(billable_amount(trip), trip_greeters(trip))


def greeter_amount(greeter: Greeter) -> Decimal:
    """An order-level greeter's line: its total, less its share of what the order paid in
    LimoAnywhere (APC-146), as a trip's is. A trip's greeter bills its whole total."""
    if greeter.reservation_id is not None or not greeter.lead.paid_outside_amount:
        return greeter.total
    from apps.payments import trip_money

    share = trip_money.greeter_allocation(greeter.lead).get(greeter.pk, Decimal("0"))
    return max(greeter.total - share, Decimal("0"))


def ready_queryset(filters: BillingFilters):
    """Trips ready to invoice: processed, on an account, on a booked order, on no invoice.
    A lost order's trips drop out; an invoice already made keeps its lines."""
    qs = (
        Reservation.objects.filter(
            lead__status="booked",
            lead__billing_group__isnull=False,
            review__processed_at__isnull=False,
            invoice_line__isnull=True,
            pickup_date__isnull=False,
        )
        .exclude(lead__imported_history=True)
        .select_related("lead__contact", "lead__billing_group__account", "vehicle", "review")
        .prefetch_related(
            Prefetch("stops", queryset=Stop.objects.order_by("sequence")),
            Prefetch("greeters", queryset=Greeter.objects.order_by("pk")),
        )
        .order_by("pickup_date", "pickup_time", "pk")
    )
    if filters.date_from is not None:
        qs = qs.filter(pickup_date__gte=filters.date_from)
    if filters.date_to is not None:
        qs = qs.filter(pickup_date__lte=filters.date_to)
    if filters.q:
        found = Q(lead__contact__name__icontains=filters.q)
        pk = Reservation.pk_from_reference(filters.q)
        if pk is not None:
            found |= Q(pk=pk)
        qs = qs.filter(found)
    return qs


def _ready_greeter_rows(filters: BillingFilters):
    """Order-level greeters that may be ready, by what SQL can say: on a booked order billed
    to an account (not a LimoAnywhere history one, as for trips), not refunded, not on an
    invoice, not priced at $0, dated no later than today anywhere, with no trip on the order
    still to come anywhere (not over and undated, or dated after today anywhere), so the
    Billing badge never loads a row that can't be ready. `_is_ready` decides the rest. Each
    carries its order's trips, prefetched."""
    cut = (timezone.now() + timedelta(days=1)).date()
    to_come = (
        Reservation.objects.filter(lead=OuterRef("lead"))
        .exclude(trip_status__in=TERMINAL)
        .filter(Q(pickup_date__isnull=True) | Q(pickup_date__gt=cut))
    )
    unpriced = Q(pricing=Greeter.Pricing.FIXED, amount__lte=0) | Q(
        Q(rate__lte=0) | Q(hours__lte=0), pricing=Greeter.Pricing.HOURLY
    )
    qs = (
        Greeter.objects.filter(
            reservation__isnull=True,
            lead__status="booked",
            lead__billing_group__isnull=False,
            invoice_line__isnull=True,
            service_date__isnull=False,
            service_date__lt=cut,
        )
        .exclude(lead__imported_history=True)
        .exclude(revenue_status=Reservation.RevenueStatus.REVERSED)
        .exclude(unpriced)
        .exclude(Exists(to_come))
        .select_related("lead__contact", "lead__billing_group__account")
        .prefetch_related("lead__reservations")
        .order_by("service_date", "start_time", "pk")
    )
    if filters.date_from is not None:
        qs = qs.filter(service_date__gte=filters.date_from)
    if filters.date_to is not None:
        qs = qs.filter(service_date__lte=filters.date_to)
    if filters.q:
        found = Q(lead__contact__name__icontains=filters.q)
        pk = Reservation.pk_from_reference(filters.q)
        if pk is not None:
            found |= Q(lead_id__in=Reservation.objects.filter(pk=pk).values("lead_id"))
        qs = qs.filter(found)
    return qs


def _local_today(zone, now: datetime) -> date:
    return now.astimezone(zone).date()


def _trip_over(trip: Reservation, now: datetime) -> bool:
    """In a terminal status (`processing.TERMINAL`: it ran, or was cancelled), or past its
    pickup date in its own zone."""
    if trip.trip_status in TERMINAL:
        return True
    if trip.pickup_date is None:
        return False
    zone = ZoneInfo(trip.pickup_timezone or settings.TIME_ZONE)
    return trip.pickup_date < _local_today(zone, now)


def _is_ready(greeter: Greeter, now: datetime) -> bool:
    """An order greeter is ready to bill once it is priced above $0, its date has passed in
    its own zone, and every trip on its order is over (`_trip_over`). Reads the order's
    prefetched trips."""
    if greeter.total <= 0 or greeter.service_date is None:
        return False
    if greeter.service_date >= _local_today(greeter.zone, now):
        return False
    return all(_trip_over(trip, now) for trip in greeter.lead.reservations.all())


def ready_greeters(filters: BillingFilters, group: AccountGroup | None = None) -> list[Greeter]:
    """Order-level greeters ready to invoice (`_is_ready`), in date order: two queries
    however many there are."""
    qs = _ready_greeter_rows(filters)
    if group is not None:
        qs = qs.filter(lead__billing_group=group)
    now = timezone.now()
    return [g for g in qs if _is_ready(g, now)]


def group_ready_greeters(group: AccountGroup, filters: BillingFilters) -> list[Greeter]:
    return ready_greeters(filters, group)


def ready_accounts(filters: BillingFilters) -> list[AccountRow]:
    """Ready trips and order greeters grouped account > group in Python after one query each
    (accounts and groups by name; trips in pickup order, then greeters by date)."""
    accounts: dict[int, AccountRow] = {}
    groups: dict[int, GroupRow] = {}
    trips = _with_route(list(ready_queryset(filters)))
    greeters = ready_greeters(filters)
    # Every group's label in one batch, not a lookup per group (APC-96).
    labels = terms_module.labels(
        item.lead.billing_group.effective_terms for item in [*trips, *greeters]
    )

    def row_for(group: AccountGroup) -> GroupRow:
        row = groups.get(group.pk)
        if row is None:
            label = labels[group.effective_terms]
            row = groups[group.pk] = GroupRow(group=group, terms_label=label)
            account = group.account
            accounts.setdefault(account.pk, AccountRow(account=account)).groups.append(row)
        return row

    for trip in trips:
        row = row_for(trip.lead.billing_group)
        row.trips.append(trip)
        row.total += billable_amount(trip)
    for greeter in greeters:
        row = row_for(greeter.lead.billing_group)
        row.greeters.append(greeter)
        row.total += greeter_amount(greeter)
    result = sorted(accounts.values(), key=lambda a: a.account.name.lower())
    for account in result:
        account.groups.sort(key=lambda g: g.group.name.lower())
        account.total = sum((g.total for g in account.groups), Decimal("0"))
    return result


def ready_count() -> int:
    """Trips and order greeters ready to invoice: the Billing badge."""
    return ready_queryset(BillingFilters()).count() + len(ready_greeters(BillingFilters()))


def group_ready_trips(group: AccountGroup, filters: BillingFilters) -> list[Reservation]:
    return _with_route(list(ready_queryset(filters).filter(lead__billing_group=group)))


def open_invoices(group: AccountGroup) -> list[Invoice]:
    return list(
        Invoice.objects.filter(group=group, status=Invoice.Status.OPEN)
        .select_related("edited_by")
        .prefetch_related("lines__reservation__stops")
        .order_by("-invoice_date", "-pk")
    )


def voids_waiting(group: AccountGroup) -> list[Invoice]:
    """This group's voided invoices whose QuickBooks void is still to go, or was refused. One
    whose create never reached QuickBooks has nothing there to void."""
    return list(
        Invoice.objects.filter(group=group, status=Invoice.Status.VOID)
        .select_related("replaced_by")
        .exclude(qbo_void_requested_at=None)
        .exclude(qbo_id="")
        .exclude(qbo_sync_state=SyncState.SYNCED)
        .order_by("-voided_at", "-pk")
    )


# --- services ------------------------------------------------------------------------------


class InvoiceError(ValueError):
    """A refusal the accountant can read as-is."""


def _lock_ready(group: AccountGroup, trip_ids: set[int]) -> list[Reservation]:
    """Lock the requested trips that are still ready and billed to `group`. `of=("self",)`
    because the ready filter joins nullable tables and Postgres refuses a plain FOR UPDATE
    there (APC-139)."""
    return list(
        ready_queryset(BillingFilters())
        .select_for_update(of=("self",))
        .filter(pk__in=trip_ids, lead__billing_group=group)
    )


def _lock_ready_greeters(group: AccountGroup, greeter_ids: set[int]) -> list[Greeter]:
    """Lock the requested order greeters that are still ready (`_is_ready`) and billed to
    `group`, as `_lock_ready` does for trips."""
    now = timezone.now()
    rows = (
        _ready_greeter_rows(BillingFilters())
        .select_for_update(of=("self",))
        .filter(pk__in=greeter_ids, lead__billing_group=group)
    )
    return [g for g in rows if _is_ready(g, now)]


def _fill_order_pos(leads, po: str) -> int:
    """Write the invoice's PO onto each order that has none (never over one already set).
    Returns how many orders were updated. A blank PO writes nothing (spec 8.3)."""
    po = (po or "").strip()[:64]
    if not po:
        return 0
    done = 0
    for lead in {lead.pk: lead for lead in leads}.values():
        if (lead.po_number or "").strip():
            continue
        lead.po_number = po
        lead.save(update_fields=["po_number", "updated_at"])
        done += 1
    return done


def _lines(trips: list[Reservation], greeters: list[Greeter]) -> list[dict]:
    """The invoice's lines in order: each trip, its own greeters after it, then the order
    greeters by date. A trip's lines add up to its `billable_amount` to the cent and none is
    negative (`split_trip`)."""
    lines = []
    for trip in trips:
        own, parts = split_trip(trip)
        lines.append({"reservation": trip, "description": line_description(trip), "amount": own})
        for greeter, amount in parts:
            greeter.reservation = trip  # its day is the trip's, already loaded
            lines.append(
                {
                    "greeter": greeter,
                    "description": greeter_line_description(greeter),
                    "amount": amount,
                }
            )
    for greeter in greeters:
        lines.append(
            {
                "greeter": greeter,
                "description": greeter_line_description(greeter),
                "amount": greeter_amount(greeter),
            }
        )
    return lines


def _already_on(line: dict) -> InvoiceError:
    """The refusal when a trip or greeter was invoiced while this one was being made."""
    if "reservation" in line:
        trip = line["reservation"]
        existing = InvoiceLine.objects.select_related("invoice").get(reservation=trip)
        return InvoiceError(f"Trip #{trip.reference} is already on {existing.invoice.label}")
    existing = InvoiceLine.objects.select_related("invoice").get(greeter=line["greeter"])
    return InvoiceError(f"{line['description']} is already on {existing.invoice.label}")


def create_invoice(
    group: AccountGroup,
    trip_ids: list[int],
    *,
    greeter_ids: list[int] = (),
    invoice_date: date,
    po_number: str,
    memo: str,
    user,
) -> Invoice:
    """Freeze the chosen trips and order greeters onto one open invoice: each line keeps its
    text and amount as of now, so later price edits never move it. A trip brings its own
    greeters as lines of their own. Posts nothing to the ledger."""
    wanted = set(trip_ids)
    wanted_greeters = set(greeter_ids)
    if not wanted and not wanted_greeters:
        raise InvoiceError("Pick at least one trip or greeter.")
    with transaction.atomic():
        trips = _lock_ready(group, wanted) if wanted else []
        if len(trips) != len(wanted):
            raise InvoiceError(
                "Pick trips that are processed, billed to this group and not yet invoiced."
            )
        greeters = _lock_ready_greeters(group, wanted_greeters) if wanted_greeters else []
        if len(greeters) != len(wanted_greeters):
            raise InvoiceError(
                "Pick greeters that are ready to bill, billed to this group and not yet invoiced."
            )
        trips = _with_route(trips)
        leads = [item.lead for item in [*trips, *greeters]]
        po = (po_number or "").strip()[:64] or (leads[0].po_number or "").strip()[:64]
        if group.po_required and not po:
            raise InvoiceError("This group needs a PO number.")
        lines = _lines(trips, greeters)
        invoice = Invoice.objects.create(
            group=group,
            invoice_date=invoice_date,
            due_date=due_date(invoice_date, group.effective_terms),
            po_number=po,
            memo=(memo or "").strip()[:255],
            total=sum((line["amount"] for line in lines), Decimal("0")),
            created_by=user,
        )
        for line in lines:
            try:
                with transaction.atomic():
                    InvoiceLine.objects.create(invoice=invoice, **line)
            except IntegrityError:
                raise _already_on(line) from None
        _fill_order_pos(leads, po)
    return invoice


def void_invoice(invoice: Invoice, *, reason: str, user) -> Invoice:
    """Void an invoice: its lines go, so the trips and greeters are ready to invoice again.
    One that is in QuickBooks (or whose create is in flight right now, and may land) is queued
    for the QuickBooks void, which the hourly sync or a Retry sends (APC-107). One in this
    company's books inside a closed period is refused; one never sent there may still be
    voided here (APC-109)."""
    reason = (reason or "").strip()
    if not reason:
        raise InvoiceError("Say why the invoice is voided.")
    with transaction.atomic():
        invoice = Invoice.objects.select_for_update().get(pk=invoice.pk)
        if invoice.status == Invoice.Status.VOID:
            raise InvoiceError("This invoice is already void.")
        if _in_quickbooks(invoice) and closed_in_quickbooks(invoice):
            raise InvoiceError(CLOSED_PERIOD_MESSAGE)
        if invoice.qbo_id or invoice.qbo_push_started_at:
            invoice.qbo_void_requested_at = timezone.now()
            invoice.qbo_sync_state = SyncState.NOT_SYNCED
            invoice.qbo_sync_error = ""
        invoice.lines.all().delete()
        invoice.status = Invoice.Status.VOID
        invoice.voided_at = timezone.now()
        invoice.voided_by = user
        invoice.void_reason = reason[:255]
        invoice.save()
    return invoice


EARLIEST_INVOICE_DATE = date(2020, 1, 1)
CLOSED_PERIOD_MESSAGE = "In a closed period. Correct it with a credit memo or a new invoice."


def _in_quickbooks(invoice: Invoice) -> bool:
    """Is the invoice in the connected company's books? Disconnected (no company to compare),
    one with a QuickBooks id counts as there."""
    if not invoice.qbo_id:
        return False
    realm = qbo_sync.current_realm()
    return not realm or invoice.qbo_realm_id == realm


def _refuse_before_start(invoice_date: date) -> None:
    """An invoice in QuickBooks can't move before the start date: the hourly run would never
    send it again."""
    start = QboAccountMapping.load().customer_docs_from
    if start is not None and invoice_date < start:
        raise InvoiceError(
            "Invoices already in QuickBooks can't be dated before the QuickBooks start "
            f"date ({start:%b %-d, %Y})."
        )


def in_closed_period(doc_date: date | None, config: QboAccountMapping | None = None) -> bool:
    """Is `doc_date` on or before the date the books are closed through in QuickBooks? Pass
    an already loaded `config` to check many dates without a query each."""
    if doc_date is None:
        return False
    closed = (config or QboAccountMapping.load()).book_close_date
    return closed is not None and doc_date <= closed


def closed_in_quickbooks(invoice: Invoice, config: QboAccountMapping | None = None) -> bool:
    """Is the invoice in a closed period by its own date or by the date QuickBooks holds it
    under (an edit that hasn't reached QuickBooks yet)? The earlier one decides."""
    dates = [d for d in (invoice.invoice_date, invoice.qbo_txn_date) if d]
    return in_closed_period(min(dates, default=None), config)


def _edit_note(invoice: Invoice, invoice_date: date, due: date, po: str, memo: str) -> str:
    """The changed parts only, e.g. "date 2026-11-01 → 2026-11-05 · due 2026-12-01 →
    2026-12-05 · PO 4471 → 4480"."""
    parts = []
    if invoice_date != invoice.invoice_date:
        parts.append(f"date {invoice.invoice_date:%Y-%m-%d} → {invoice_date:%Y-%m-%d}")
    if due != invoice.due_date:
        parts.append(f"due {invoice.due_date:%Y-%m-%d} → {due:%Y-%m-%d}")
    if po != invoice.po_number:
        parts.append(f"PO {invoice.po_number or 'none'} → {po or 'none'}")
    if memo != invoice.memo:
        parts.append("memo changed")
    return " · ".join(parts)[:255]


def _validate_edit_fields(invoice_date: date, po_number: str, memo: str) -> tuple[str, str]:
    """The checks an edit and a replacement share: the date inside the window create allows,
    the PO and memo within their columns. Returns the stripped PO and memo. (A blank PO on a
    group that needs one is the caller's to refuse: a replacement leaves it to
    `create_invoice`.)"""
    if not EARLIEST_INVOICE_DATE <= invoice_date <= timezone.localdate() + timedelta(days=365):
        raise InvoiceError("Enter a valid invoice date.")
    po = (po_number or "").strip()
    memo = (memo or "").strip()
    if len(po) > 64:
        raise InvoiceError("The PO number is too long (64 characters at most).")
    if len(memo) > 255:
        raise InvoiceError("The memo is too long (255 characters at most).")
    return po, memo


def edit_invoice(
    invoice: Invoice, *, invoice_date: date, po_number: str, memo: str, user
) -> Invoice:
    """Correct an open invoice's date, PO and memo. Lines and total never change; the due date
    moves only with the date (by the group's terms now). Refused when the invoice or its new
    date is in a closed period. An edit of an invoice in QuickBooks is queued to go there, and
    sent once connected again if made while disconnected (APC-109)."""
    with transaction.atomic():
        invoice = (
            Invoice.objects.select_for_update(of=("self",))
            .select_related("group")
            .get(pk=invoice.pk)
        )
        if invoice.status != Invoice.Status.OPEN:
            raise InvoiceError("Only an open invoice can be edited.")
        po, memo = _validate_edit_fields(invoice_date, po_number, memo)
        if invoice.group.po_required and not po:
            raise InvoiceError("This group needs a PO number.")
        if closed_in_quickbooks(invoice) or in_closed_period(invoice_date):
            raise InvoiceError(CLOSED_PERIOD_MESSAGE)
        linked = _in_quickbooks(invoice)
        if linked:
            _refuse_before_start(invoice_date)
        due = (
            invoice.due_date
            if invoice_date == invoice.invoice_date
            else due_date(invoice_date, invoice.group.effective_terms)
        )
        note = _edit_note(invoice, invoice_date, due, po, memo)
        if not note:
            return invoice
        if linked and invoice.qbo_txn_date is None:
            # Pushed before QuickBooks' date was kept (migration 0011): it holds this one.
            invoice.qbo_txn_date = invoice.invoice_date
        now = timezone.now()
        invoice.invoice_date = invoice_date
        invoice.due_date = due
        invoice.po_number = po
        invoice.memo = memo
        invoice.edited_at = now
        invoice.edited_by = user
        invoice.edit_note = note
        if linked:
            invoice.qbo_edit_requested_at = now
            invoice.qbo_sync_state = SyncState.NOT_SYNCED
            invoice.qbo_sync_error = ""
        invoice.save()
        _fill_order_pos(
            (
                line.lead
                for line in invoice.lines.select_related("reservation__lead", "greeter__lead")
            ),
            po,
        )
    return invoice


def _refuse_greeters_with_trips_to_come(greeter_ids: list[int]) -> None:
    """An order greeter is billed only once its order's trips are over (`_is_ready`): one
    whose order gained a trip since it was invoiced can't go on the replacement yet."""
    now = timezone.now()
    rows = (
        Greeter.objects.filter(pk__in=greeter_ids)
        .select_related("lead")
        .prefetch_related("lead__reservations")
    )
    for greeter in rows:
        if not all(_trip_over(trip, now) for trip in greeter.lead.reservations.all()):
            raise InvoiceError(
                f"Order {greeter.lead.quote_no} now has a trip still to come, so its greeter "
                "can't go on a new invoice until that trip is over. Void this invoice instead."
            )


def void_and_replace(
    invoice: Invoice, *, reason: str, invoice_date: date, po_number: str, memo: str, user
) -> Invoice:
    """Void an open invoice and issue a new one from the same trips and order greeters (each
    trip brings its own greeters again), all or nothing: if the new invoice is refused the old
    one stays open. The old invoice points at its replacement;
    the void queues the QuickBooks void when the old one is there (APC-109). The PO is the one
    entered: a blank clears it (`create_invoice` then takes the order's, or refuses when the
    group needs one)."""
    with transaction.atomic():
        old = (
            Invoice.objects.select_for_update(of=("self",))
            .select_related("group")
            .get(pk=invoice.pk)
        )
        if old.status != Invoice.Status.OPEN:
            raise InvoiceError("Only an open invoice can be voided and replaced.")
        po, memo = _validate_edit_fields(invoice_date, po_number, memo)
        if closed_in_quickbooks(old) or in_closed_period(invoice_date):
            raise InvoiceError(CLOSED_PERIOD_MESSAGE)
        if _in_quickbooks(old):
            _refuse_before_start(invoice_date)
        trip_ids = list(
            old.lines.filter(reservation__isnull=False).values_list("reservation_id", flat=True)
        )
        greeter_ids = list(
            old.lines.filter(greeter__reservation__isnull=True)
            .exclude(greeter=None)
            .values_list("greeter_id", flat=True)
        )
        _refuse_greeters_with_trips_to_come(greeter_ids)
        old = void_invoice(old, reason=reason, user=user)
        new = create_invoice(
            old.group,
            trip_ids,
            greeter_ids=greeter_ids,
            invoice_date=invoice_date,
            po_number=po,
            memo=memo or f"Replaces {old.label}",
            user=user,
        )
        old.replaced_by = new
        old.save(update_fields=["replaced_by"])
    return new
