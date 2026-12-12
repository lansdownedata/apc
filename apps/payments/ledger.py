"""Double-entry posting service — the only writer of the ledger (spec §3–§4)."""

from decimal import Decimal

from django.db import IntegrityError, transaction
from django.db.models import Sum
from django.utils import timezone

from apps.core.choices import Account

from .models import JournalEntry, JournalLine

ZERO = Decimal("0.00")


class LedgerError(Exception):
    """Raised when an entry would be unbalanced."""


def post_entry(
    *,
    lead,
    kind,
    lines,
    idempotency_key,
    reservation=None,
    greeter=None,
    charge=None,
    source=JournalEntry.Source.SYSTEM,
    memo="",
    created_by=None,
    stripe_ref="",
):
    """Post one balanced entry. `lines` = list of (account, debit, credit). Idempotent."""
    existing = JournalEntry.objects.filter(idempotency_key=idempotency_key).first()
    if existing is not None:
        return existing

    total_debit = sum((debit for _, debit, _ in lines), ZERO)
    total_credit = sum((credit for _, _, credit in lines), ZERO)
    if total_debit != total_credit:
        raise LedgerError(
            f"Unbalanced entry {idempotency_key!r}: debit {total_debit} != credit {total_credit}"
        )

    try:
        with transaction.atomic():
            entry = JournalEntry.objects.create(
                lead=lead,
                reservation=reservation,
                greeter=greeter,
                kind=kind,
                source=source,
                memo=memo,
                charge=charge,
                created_by=created_by,
                stripe_ref=stripe_ref,
                idempotency_key=idempotency_key,
            )
            JournalLine.objects.bulk_create(
                [
                    JournalLine(entry=entry, account=account, debit=debit, credit=credit)
                    for account, debit, credit in lines
                ]
            )
    except IntegrityError:
        # Lost a race on idempotency_key — return the entry that won.
        return JournalEntry.objects.get(idempotency_key=idempotency_key)
    return entry


def account_balance(lead, account) -> Decimal:
    """Σ debit − Σ credit for one account on one order."""
    agg = JournalLine.objects.filter(entry__lead=lead, account=account).aggregate(
        d=Sum("debit"), c=Sum("credit")
    )
    return (agg["d"] or ZERO) - (agg["c"] or ZERO)


def order_balances(lead) -> dict:
    """Business-meaningful positive balances for an order.

    `refunded` is the Refunds contra account: earned revenue given back. All the cash
    refunded, deposits included, is `refunds_paid` (PAY-15)."""
    return {
        "collected": account_balance(lead, Account.CASH),
        "deferred": -account_balance(lead, Account.CUSTOMER_DEPOSITS),
        "ar": account_balance(lead, Account.ACCOUNTS_RECEIVABLE),
        "recognized": -account_balance(lead, Account.RECOGNIZED_REVENUE),
        "refunded": account_balance(lead, Account.REFUNDS),
    }


def collected_by_lead(lead_ids) -> dict[int, Decimal]:
    """`order_balances(lead)["collected"]` for many orders in one query: {lead id: cash}.
    An order with nothing in the ledger reads 0."""
    collected = dict.fromkeys(lead_ids, ZERO)
    if not collected:
        return collected
    rows = (
        JournalLine.objects.filter(entry__lead_id__in=collected, account=Account.CASH)
        .values("entry__lead_id")
        .annotate(d=Sum("debit"), c=Sum("credit"))
        .order_by()
    )
    for row in rows:
        collected[row["entry__lead_id"]] = (row["d"] or ZERO) - (row["c"] or ZERO)
    return collected


def refunds_paid(lead) -> Decimal:
    """Cash paid back to the customer: the Cash credits of every refund entry, including
    money refunded out of Customer Deposits before a trip ran, which never reaches the
    Refunds account."""
    agg = JournalLine.objects.filter(
        entry__lead=lead, entry__kind=JournalEntry.Kind.REFUND_ISSUED, account=Account.CASH
    ).aggregate(d=Sum("debit"), c=Sum("credit"))
    return (agg["c"] or ZERO) - (agg["d"] or ZERO)


def post_capture(
    *,
    lead,
    amount,
    kind,
    idempotency_key,
    charge=None,
    source=JournalEntry.Source.STRIPE,
    stripe_ref="",
    memo="",
    reservation=None,
):
    """Cash in. Clears any outstanding A/R first, then adds to deferred revenue."""
    amount = Decimal(amount)
    to_ar = min(amount, order_balances(lead)["ar"])
    to_deferred = amount - to_ar
    lines = [(Account.CASH, amount, ZERO)]
    if to_ar > ZERO:
        lines.append((Account.ACCOUNTS_RECEIVABLE, ZERO, to_ar))
    if to_deferred > ZERO:
        lines.append((Account.CUSTOMER_DEPOSITS, ZERO, to_deferred))
    return post_entry(
        lead=lead,
        kind=kind,
        lines=lines,
        idempotency_key=idempotency_key,
        charge=charge,
        source=source,
        stripe_ref=stripe_ref,
        memo=memo,
        reservation=reservation,
    )


def post_refund(
    *, lead, amount, idempotency_key, charge=None, created_by=None, memo="Refund", greeter=None
):
    """Cash out. Reverses deferred first; any excess reverses recognized revenue (Refunds).
    ``greeter`` names the order-level greeter it refunds."""
    amount = Decimal(amount)
    deferred = order_balances(lead)["deferred"]
    from_deferred = min(amount, deferred) if deferred > ZERO else ZERO
    from_refunds = amount - from_deferred
    lines = [(Account.CASH, ZERO, amount)]
    if from_deferred > ZERO:
        lines.append((Account.CUSTOMER_DEPOSITS, from_deferred, ZERO))
    if from_refunds > ZERO:
        lines.append((Account.REFUNDS, from_refunds, ZERO))
    return post_entry(
        lead=lead,
        kind=JournalEntry.Kind.REFUND_ISSUED,
        lines=lines,
        idempotency_key=idempotency_key,
        charge=charge,
        created_by=created_by,
        source=JournalEntry.Source.MANUAL,
        memo=memo,
        greeter=greeter,
    )


def post_trip_refund(
    *,
    lead,
    reservation,
    amount,
    idempotency_key,
    charge=None,
    created_by=None,
    memo="Refund",
    greeter=None,
):
    """Cash out for a trip whose revenue is already recognised (APC-101): straight to
    Refunds, the contra account every refund of earned money uses. Deferred revenue is
    untouched — that is other trips' money, not this one's. An order-level greeter already
    recognised is refunded the same way: ``greeter`` set, ``reservation`` None."""
    amount = Decimal(amount)
    return post_entry(
        lead=lead,
        reservation=reservation,
        greeter=greeter,
        kind=JournalEntry.Kind.REFUND_ISSUED,
        lines=[(Account.CASH, ZERO, amount), (Account.REFUNDS, amount, ZERO)],
        idempotency_key=idempotency_key,
        charge=charge,
        created_by=created_by,
        source=JournalEntry.Source.MANUAL,
        memo=memo,
    )


def post_overtime_refund(
    *, lead, base, gratuity, idempotency_key, charge=None, created_by=None, greeter=None
):
    """Cash out against a final bill's overtime (APC-75). Books to Refunds, the contra
    account every refund of earned money uses (Moe, 2026-10-24), base and gratuity as two
    lines — so "total refunded" includes it and Recognized keeps what was earned. Deferred
    revenue is untouched: the overtime was never deferred. ``greeter`` names the
    order-level greeter the refund is for."""
    base, gratuity = Decimal(base), Decimal(gratuity)
    lines = [(Account.CASH, ZERO, base + gratuity)]
    if base > ZERO:
        lines.append((Account.REFUNDS, base, ZERO))
    if gratuity > ZERO:
        lines.append((Account.REFUNDS, gratuity, ZERO))
    return post_entry(
        lead=lead,
        kind=JournalEntry.Kind.REFUND_ISSUED,
        lines=lines,
        idempotency_key=idempotency_key,
        charge=charge,
        created_by=created_by,
        source=JournalEntry.Source.MANUAL,
        memo="Refund (overtime)",
        greeter=greeter,
    )


def post_forfeit(*, lead, amount, idempotency_key, created_by=None, memo="Deposit forfeited"):
    """Cancellation: reclassify deferred cash to cancellation revenue. No cash moves."""
    amount = Decimal(amount)
    lines = [
        (Account.CUSTOMER_DEPOSITS, amount, ZERO),
        (Account.CANCELLATION_REVENUE, ZERO, amount),
    ]
    return post_entry(
        lead=lead,
        kind=JournalEntry.Kind.DEPOSIT_FORFEITED,
        lines=lines,
        idempotency_key=idempotency_key,
        created_by=created_by,
        source=JournalEntry.Source.MANUAL,
        memo=memo,
    )


def recognize_reservation(reservation):
    """Recognize one trip's revenue: draw deferred first, overflow to A/R. Idempotent."""
    from apps.reservations.models import Reservation

    lead = reservation.lead
    # A historical final bill (APC-60) credited this trip's overtime to revenue at capture;
    # the back-fill then put the hours on the trip. Don't book that part twice.
    amount = reservation.line_total - _final_overtime_booked_for(reservation)
    # Money paid in LimoAnywhere before the trip came in (APC-146) never reached these books.
    amount -= reservation.paid_outside_amount
    if amount <= ZERO:
        return None  # nothing to recognize (e.g. a comped $0 trip) — post no entry
    deferred = order_balances(lead)["deferred"]
    from_deferred = min(amount, deferred) if deferred > ZERO else ZERO
    to_ar = amount - from_deferred

    lines = [(Account.RECOGNIZED_REVENUE, ZERO, amount)]
    if from_deferred > ZERO:
        lines.append((Account.CUSTOMER_DEPOSITS, from_deferred, ZERO))
    if to_ar > ZERO:
        lines.append((Account.ACCOUNTS_RECEIVABLE, to_ar, ZERO))

    entry = post_entry(
        lead=lead,
        reservation=reservation,
        kind=JournalEntry.Kind.REVENUE_RECOGNIZED,
        lines=lines,
        idempotency_key=f"recognize-res{reservation.pk}",
        memo=f"Recognize {reservation.reference}",
    )
    if reservation.revenue_status != Reservation.RevenueStatus.RECOGNIZED:
        reservation.revenue_status = Reservation.RevenueStatus.RECOGNIZED
        reservation.recognized_at = timezone.now()
        reservation.recognized_amount = amount
        reservation.save(
            update_fields=["revenue_status", "recognized_at", "recognized_amount", "updated_at"]
        )
    return entry


def recognize_greeter(greeter):
    """Recognize an order-level greeter's revenue, as `recognize_reservation` does a trip's:
    its price less what was paid for it in LimoAnywhere, deferred first, overflow to A/R.

    The entry and the greeter's stamp are one transaction, under a lock on the greeter's
    row read afresh: a greeter no longer Deferred (refunded and Reversed, or recognised
    since it was read) is left alone. Idempotent on `recognize-greeter-<pk>`: an entry
    already there is never posted again, and a Deferred greeter beside it (a run that
    stopped before stamping it) is stamped from it. A trip-level greeter is part of its
    trip's `line_total` and is recognised with it, never on its own."""
    from apps.reservations.models import Greeter, Reservation

    if not greeter.is_order_level:
        return None
    key = f"recognize-greeter-{greeter.pk}"
    with transaction.atomic():
        locked = Greeter.objects.select_for_update().select_related("lead").get(pk=greeter.pk)
        entry = JournalEntry.objects.filter(idempotency_key=key).first()
        if locked.revenue_status != Reservation.RevenueStatus.DEFERRED:
            return entry
        if entry is not None:
            revenue = entry.lines.filter(account=Account.RECOGNIZED_REVENUE)
            amount = revenue.aggregate(c=Sum("credit"))["c"] or ZERO
        else:
            entry, amount = _post_greeter_recognition(locked, key)
            if entry is None:
                return None
        locked.revenue_status = Reservation.RevenueStatus.RECOGNIZED
        locked.recognized_at = timezone.now()
        locked.recognized_amount = amount
        locked.save(
            update_fields=["revenue_status", "recognized_at", "recognized_amount", "updated_at"]
        )
    for field in ("revenue_status", "recognized_at", "recognized_amount"):
        setattr(greeter, field, getattr(locked, field))
    return entry


def _post_greeter_recognition(greeter, key: str):
    """(the recognition entry, its amount) for `greeter`, or (None, 0) when the portal is
    owed nothing for it."""
    lead = greeter.lead
    amount = greeter.total - Decimal(greeter.paid_outside_amount or 0)
    if amount <= ZERO:
        return None, ZERO  # nothing the portal is owed for it — post no entry
    deferred = order_balances(lead)["deferred"]
    from_deferred = min(amount, deferred) if deferred > ZERO else ZERO
    to_ar = amount - from_deferred

    lines = [(Account.RECOGNIZED_REVENUE, ZERO, amount)]
    if from_deferred > ZERO:
        lines.append((Account.CUSTOMER_DEPOSITS, from_deferred, ZERO))
    if to_ar > ZERO:
        lines.append((Account.ACCOUNTS_RECEIVABLE, to_ar, ZERO))
    entry = post_entry(
        lead=lead,
        greeter=greeter,
        kind=JournalEntry.Kind.REVENUE_RECOGNIZED,
        lines=lines,
        idempotency_key=key,
        memo=f"Recognize greeter on {lead.quote_no}",
    )
    return entry, amount


def _final_overtime_booked_for(reservation) -> Decimal:
    """The overtime a historical FINAL charge (APC-60) already credited to revenue for this
    trip: its overtime lines, when the order paid a final bill and the trip's overtime was
    back-filled from it. Nothing creates FINAL charges since APC-101."""
    from .models import Charge

    paid_final = Charge.objects.filter(
        plan__lead=reservation.lead, kind=Charge.Kind.FINAL, status=Charge.Status.SUCCEEDED
    ).exists()
    if not paid_final:
        return ZERO
    return reservation.overtime_amount + reservation.overtime_gratuity


def effective_recognized(reservation) -> Decimal:
    """What this trip's revenue already stands at: what was recognised, less the refunds
    made for the trip (each posted contra-revenue when it happened), plus any overtime a
    historical final bill booked at capture."""
    from .models import Charge

    refunds = Charge.objects.filter(
        reservation=reservation, kind=Charge.Kind.REFUND, status=Charge.Status.SUCCEEDED
    )
    if reservation.recognized_at is not None:
        # A refund made before recognition came out of deferred cash, not revenue; the
        # recognition that followed already read the credit line it left on the trip.
        refunds = refunds.filter(created_at__gte=reservation.recognized_at)
    refunded = refunds.aggregate(s=Sum("amount"))["s"] or ZERO
    recognized = Decimal(reservation.recognized_amount or 0)
    return (recognized - Decimal(refunded) + _final_overtime_booked_for(reservation)).quantize(
        Decimal("0.01")
    )


def _adjustments(reservation) -> int:
    return JournalEntry.objects.filter(
        reservation=reservation, kind=JournalEntry.Kind.ADJUSTMENT
    ).count()


def true_up_recognition(reservation):
    """Processing's recognition step (spec 2026-10-25 §4.4): bring the trip's recognised
    revenue to its live `line_total`.

    A trip that is not earned (not Done, No Show or Late Cancel) is left alone. One not yet
    recognised is recognised now. Otherwise the difference against `effective_recognized`
    posts as an ADJUSTMENT: more revenue draws deferred cash first then A/R (recognition's
    rule); less revenue gives A/R back first, then deferred (an overpayment the customer
    can be refunded). Idempotent at the same total."""
    from apps.reservations.models import PROCESSED_EARNED_STATUSES, Reservation

    if reservation.trip_status not in PROCESSED_EARNED_STATUSES:
        return None
    if reservation.revenue_status != Reservation.RevenueStatus.RECOGNIZED:
        return recognize_reservation(reservation)
    lead = reservation.lead
    target = reservation.line_total
    delta = (target - effective_recognized(reservation)).quantize(Decimal("0.01"))
    if delta == ZERO:
        return None
    entry = post_entry(
        lead=lead,
        reservation=reservation,
        kind=JournalEntry.Kind.ADJUSTMENT,
        lines=_true_up_lines(lead, delta),
        idempotency_key=f"recognize-res{reservation.pk}-adj{_adjustments(reservation) + 1}",
        memo=f"Revenue true-up {reservation.reference}",
    )
    reservation.recognized_amount = Decimal(reservation.recognized_amount or 0) + delta
    reservation.save(update_fields=["recognized_amount", "updated_at"])
    return entry


def _true_up_lines(lead, delta: Decimal) -> list[tuple]:
    """The lines that move recognised revenue by ``delta``: more revenue draws deferred
    cash first, then A/R (recognition's rule); less gives A/R back first, then deferred (an
    overpayment the customer can be refunded)."""
    balances = order_balances(lead)
    if delta > ZERO:
        from_deferred = min(delta, balances["deferred"]) if balances["deferred"] > ZERO else ZERO
        lines = [(Account.RECOGNIZED_REVENUE, ZERO, delta)]
        if from_deferred > ZERO:
            lines.append((Account.CUSTOMER_DEPOSITS, from_deferred, ZERO))
        if delta - from_deferred > ZERO:
            lines.append((Account.ACCOUNTS_RECEIVABLE, delta - from_deferred, ZERO))
        return lines
    back = -delta
    to_ar = min(back, balances["ar"]) if balances["ar"] > ZERO else ZERO
    lines = [(Account.RECOGNIZED_REVENUE, back, ZERO)]
    if to_ar > ZERO:
        lines.append((Account.ACCOUNTS_RECEIVABLE, ZERO, to_ar))
    if back - to_ar > ZERO:
        lines.append((Account.CUSTOMER_DEPOSITS, ZERO, back - to_ar))
    return lines


def true_up_greeter(greeter):
    """Bring a recognised order-level greeter's revenue to its live price, as
    `true_up_recognition` does a trip's: the greeter's price less what was paid for it in
    LimoAnywhere (what `recognize_greeter` booked), against its `recognized_amount`. The
    difference posts as an ADJUSTMENT naming the greeter (`_true_up_lines`), and
    `recognized_amount` moves by exactly that, in one transaction under a lock on the
    greeter's row. A greeter not Recognized is left alone: the nightly job books whatever
    it then costs, and a Reversed one has left the total. Idempotent at the same price.

    A greeter's revenue moves only with its price: money it is paid lands in deferred or
    clears A/R (`post_capture`) and changes nothing here, and a greeter is never refunded
    without being cancelled, after which it can't be repriced."""
    from apps.reservations.models import Greeter, Reservation

    if not greeter.is_order_level:
        return None
    with transaction.atomic():
        locked = Greeter.objects.select_for_update().select_related("lead").get(pk=greeter.pk)
        if locked.revenue_status != Reservation.RevenueStatus.RECOGNIZED:
            return None
        target = max(locked.total - Decimal(locked.paid_outside_amount or 0), ZERO)
        recognized = Decimal(locked.recognized_amount or 0)
        delta = (target - recognized).quantize(Decimal("0.01"))
        if delta == ZERO:
            return None
        done = JournalEntry.objects.filter(
            greeter=locked, kind=JournalEntry.Kind.ADJUSTMENT
        ).count()
        entry = post_entry(
            lead=locked.lead,
            greeter=locked,
            kind=JournalEntry.Kind.ADJUSTMENT,
            lines=_true_up_lines(locked.lead, delta),
            idempotency_key=f"recognize-greeter-{locked.pk}-adj{done + 1}",
            memo=f"Revenue true-up greeter on {locked.lead.quote_no}",
        )
        locked.recognized_amount = recognized + delta
        locked.save(update_fields=["recognized_amount", "updated_at"])
    greeter.recognized_amount = locked.recognized_amount
    return entry
