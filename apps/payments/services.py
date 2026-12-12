"""Stripe payments service — deposit authorization + balance charge, both on our own
pages. Card data never touches our servers: it is entered into Stripe's own iframes and
we only ever hold a PaymentMethod id (hosted Checkout was retired 2026-08-30)."""

import logging
from collections.abc import Collection
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from typing import NamedTuple

import stripe
from django.conf import settings
from django.db import IntegrityError, transaction
from django.db.models import Sum
from django.utils import timezone

from apps.core import outbound
from apps.core.choices import Account
from apps.leads.models import HISTORY_CLOSED
from apps.messaging import events, rules
from apps.notifications.models import Notification
from apps.reservations.models import Greeter, Reservation

from . import ledger
from .models import Charge, JournalEntry, PaymentPlan

logger = logging.getLogger(__name__)

ZERO = Decimal("0.00")

# How long we assume a deposit authorization stays capturable (APC-26). The card networks
# set the real ceiling — commonly ~7 days on credit, often less on debit — so this drives
# the staff countdown and the expiry sweep, never the decision to attempt a capture.
AUTH_HOLD_DAYS = 7


class PaymentError(Exception):
    """User-facing payment failure (bad amount, incomplete intent, no card)."""


ON_ACCOUNT_MESSAGE = "This order is billed to an account. Switch it back to card first."


def _card_order_only(lead) -> None:
    """An order billed to an account is invoiced, never charged (APC-105): every door that
    opens or takes card money refuses it, so no page or button can slip past."""
    if lead.on_account:
        raise PaymentError(ON_ACCOUNT_MESSAGE)


def _live_order_only(lead) -> None:
    """An order imported from LimoAnywhere as history (APC-146) was closed as paid there: no
    card is taken, saved, charged or refunded on it, no trip is cancelled and refunded, and
    no quote, pay or terms link goes out."""
    if lead.imported_history:
        raise PaymentError(HISTORY_CLOSED)


def close_open_intents(lead) -> int:
    """Cancel every card payment still open on the order (APC-105, before it is billed to an
    account): a pay page left open in a customer's tab could otherwise take card money
    after the switch. Raises `PaymentError` when one turns out to have just gone through;
    the webhook or `reconcile-payments` records it, and the switch is refused. Returns how
    many were cancelled."""
    plan = getattr(lead, "payment", None)
    if plan is None:
        return 0
    cancelled = 0
    open_charges = (
        plan.charges.filter(status=Charge.Status.PENDING)
        .exclude(stripe_payment_intent_id="")
        .order_by("pk")
    )
    for charge in open_charges:
        try:
            _stripe().PaymentIntent.cancel(charge.stripe_payment_intent_id)
        except stripe.error.StripeError as exc:
            try:
                intent = _stripe().PaymentIntent.retrieve(charge.stripe_payment_intent_id)
            except stripe.error.StripeError as unreachable:
                raise PaymentError(
                    "Stripe couldn't be reached to close an open payment. Try again."
                ) from unreachable
            if getattr(intent, "status", "") in ("succeeded", "requires_capture", "processing"):
                raise PaymentError(
                    "A card payment on this order just went through. Reload the page."
                ) from exc
            # Otherwise it is already dead at Stripe: nothing can take money through it.
        charge.status = Charge.Status.FAILED
        charge.failure_reason = "Cancelled: the order is billed to an account"
        charge.save(update_fields=["status", "failure_reason", "updated_at"])
        cancelled += 1
    return cancelled


def _stripe():
    # None, not "": stripe-python sends a request with an empty key and lets the 401 refuse it.
    stripe.api_key = settings.STRIPE_SECRET_KEY or None
    return stripe


def _cents(amount) -> int:
    return int(round(float(amount) * 100))


def get_or_create_customer(plan: PaymentPlan) -> str:
    """The Stripe customer this order charges. An order that already has one keeps it (orders
    from before the card vault each made their own, and Stripe can't move a card between
    customers). A new order uses the contact's customer, so the cards it is paid with land in
    the customer's vault (APC-47). It never picks up a saved card by itself — an order holds
    a card once the customer pays on it (Moe, 2026-10-24)."""
    from . import cards

    if plan.stripe_customer_id:
        return plan.stripe_customer_id
    plan.stripe_customer_id = cards.contact_customer(plan.lead.contact)
    plan.save(update_fields=["stripe_customer_id", "updated_at"])
    return plan.stripe_customer_id


def open_intent_for(
    plan: PaymentPlan, *, kind: str, amount, reservation=None, **extra
) -> tuple[Charge, str]:
    """Reuse this plan's open intent for `kind` at `amount`, else create one.

    `record_charge()` mints a row per call, so a public endpoint calling it per page load
    would let a token-holder pile up unbounded PENDING charges. Reuse closes that.

    The check is deliberately local — no `PaymentIntent.retrieve`. A spent intent is already
    caught by the PENDING filter (both the customer's `complete` POST and the webhook flip the
    Charge to SUCCEEDED), the one place that cancels deposit/balance intents
    (`close_open_intents`) marks their rows FAILED as it goes, and a genuinely dead one
    only makes `confirmPayment` error client-side, which a refresh clears. That is worth not
    paying a Stripe round-trip on every hit of a public endpoint.

    A changed amount means a partial payment landed between page loads: a fresh Charge (and so
    a fresh idempotency key) is created and the old PENDING one is abandoned, not cancelled —
    Stripe expires unconfirmed intents on its own.
    """
    _live_order_only(plan.lead)
    _card_order_only(plan.lead)
    amount = Decimal(amount)
    existing = (
        plan.charges.filter(
            kind=kind, status=Charge.Status.PENDING, amount=amount, reservation=reservation
        )
        .exclude(stripe_payment_intent_id="")
        .exclude(stripe_client_secret="")
        .first()
    )
    if existing is not None:
        lines = extra.get("receipt_lines")
        note = extra.get("note", existing.note)
        if lines is not None and (existing.receipt_lines != lines or existing.note != note):
            # The same amount for different reasons: the receipt says what it is for now.
            existing.receipt_lines, existing.note = lines, note
            existing.save(update_fields=["receipt_lines", "note", "updated_at"])
        return existing, existing.stripe_client_secret

    customer = get_or_create_customer(plan)
    charge = plan.record_charge(kind=kind, amount=amount, reservation=reservation, **extra)
    metadata = {
        "lead_id": str(plan.lead_id),
        "kind": Charge.Kind(kind).value,
        "charge_id": str(charge.pk),
    }
    if reservation is not None:
        metadata["reservation_id"] = str(reservation.pk)
    extra = {}
    if kind == Charge.Kind.DEPOSIT:
        # APC-26: the deposit only *holds* at checkout. Availability can shift between
        # quote and booking, so nothing moves until a human at APC confirms the order.
        # A balance charge is money already owed on a confirmed booking — it still
        # captures automatically.
        extra["capture_method"] = "manual"
    try:
        intent = _stripe().PaymentIntent.create(
            amount=_cents(amount),
            currency="usd",
            customer=customer,
            allowed_payment_method_types=["card"],
            setup_future_usage="off_session",
            metadata=metadata,
            idempotency_key=charge.idempotency_key,
            **extra,
        )
    except stripe.error.StripeError as exc:
        # No intent, so no money in flight (PAY-08): the attempt is closed as FAILED, not
        # left PENDING, and the next one gets its own idempotency key (Stripe would replay
        # this refusal for the same key).
        charge.status = Charge.Status.FAILED
        charge.failure_reason = (getattr(exc, "user_message", None) or str(exc))[:255]
        charge.save(update_fields=["status", "failure_reason", "updated_at"])
        raise
    charge.stripe_payment_intent_id = intent.id
    charge.stripe_client_secret = intent.client_secret
    charge.save(update_fields=["stripe_payment_intent_id", "stripe_client_secret", "updated_at"])
    return charge, intent.client_secret


def charge_balance(plan: PaymentPlan) -> Charge:
    """Charge the saved card off-session for the balance (idempotent).

    Clamped to what the order still owes: once trips are charged on their own (APC-101) the
    frozen `balance_amount` can exceed the live remainder, and a retry must not collect
    money the trips already did. An attempt still in flight is re-sent under its own key
    rather than doubled (`_balance_attempt`)."""
    _live_order_only(plan.lead)
    _card_order_only(plan.lead)
    charge = _balance_attempt(plan)
    if charge is None:
        sync_plan_from_collected(plan)  # the flags catch up: this balance is settled
        raise PaymentError("Nothing is owed on this order.")
    try:
        intent = _stripe().PaymentIntent.create(
            amount=_cents(charge.amount),
            currency="usd",
            customer=plan.stripe_customer_id,
            payment_method=plan.stripe_payment_method_id,
            allowed_payment_method_types=["card"],
            off_session=True,
            confirm=True,
            metadata={
                "lead_id": str(plan.lead_id),
                "kind": Charge.Kind.BALANCE.value,
                "charge_id": str(charge.pk),
            },
            idempotency_key=charge.idempotency_key,
        )
    except (stripe.error.CardError, stripe.error.InvalidRequestError) as exc:
        # InvalidRequestError: the saved card is gone (detached) — a failed balance the
        # office must see, not an unhandled error that leaves a PENDING row (APC-47).
        return _record_failure(plan, charge, exc)

    charge.stripe_payment_intent_id = intent.id
    charge.save(update_fields=["stripe_payment_intent_id", "updated_at"])
    # Settled through the one reconcile every path shares (APC-126): the webhook for this
    # same intent may already have finished the row, and then this is a no-op.
    return record_payment(plan, intent.id, intent=intent, balance_settled=True)


IN_FLIGHT = "A card charge on this order is still going through. Reload in a minute."


def scheduled_balance(plan: PaymentPlan) -> Decimal:
    """What the scheduled balance run collects: the plan's frozen `balance_amount`, plus
    what the order's own greeters grew by since booking (spec 2026-12-11, Collection).

    An order-level greeter added after booking has a `booked_total` of 0 and no processing
    step, so nothing but this run collects it while the balance is still scheduled; a raised
    one owes its raise. Each live greeter adds `max(total - booked_total, 0)`, a kept late
    cancel too (it stays in the order total); a Reversed one adds nothing. A trip repriced
    after booking adds nothing: processing collects that when the trip is settled. The
    plan's `quote_total`, deposit and their statuses are left as they are."""
    growth = sum(
        (
            max(g.total - Decimal(g.booked_total or 0), ZERO)
            for g in Greeter.objects.filter(lead_id=plan.lead_id, reservation__isnull=True).exclude(
                revenue_status=Reservation.RevenueStatus.REVERSED
            )
        ),
        ZERO,
    )
    return (Decimal(plan.balance_amount) + growth).quantize(Decimal("0.01"), ROUND_HALF_UP)


def _balance_attempt(plan: PaymentPlan, amount: Decimal | None = None) -> Charge | None:
    """The off-session balance attempt to send now, chosen under a lock on the plan (the
    `trip_money.charge_trip` pattern): a double-click, or a retry after a timeout, finds the
    PENDING attempt still in flight and gets it back, to re-send under its own idempotency
    key, so Stripe replays the first result instead of charging the card again. Other
    attempts in flight count as collected. `amount` None is the scheduled balance, clamped
    to what is still owed; None comes back when nothing is. An attempt the pay page or the
    staff Payment element opened (it carries a client secret) is not off-session and
    never counts here."""
    with transaction.atomic():
        locked = PaymentPlan.objects.select_for_update().get(pk=plan.pk)
        in_flight = list(
            locked.charges.filter(
                kind=Charge.Kind.BALANCE, status=Charge.Status.PENDING, stripe_client_secret=""
            ).order_by("pk")
        )
        if amount is None:
            reusable = in_flight[0] if in_flight else None
        else:
            reusable = next((c for c in in_flight if Decimal(c.amount) == amount), None)
        others = sum((Decimal(c.amount) for c in in_flight if c is not reusable), ZERO)
        owed = remaining_balance(locked.lead) - others
        if reusable is not None:
            if Decimal(reusable.amount) > owed:
                raise PaymentError(IN_FLIGHT)
            return reusable
        if amount is None:
            amount = min(scheduled_balance(locked), owed)
            if amount <= ZERO:
                if others:
                    raise PaymentError(IN_FLIGHT)
                return None
        elif amount > owed:
            raise PaymentError(IN_FLIGHT if others else f"This order only owes ${owed:,.2f}.")
        return locked.record_charge(kind=Charge.Kind.BALANCE, amount=amount)


# Newest money back first (Moe, 2026-10-24): the trip's own charges (APC-101), then a
# cleaning hold captured for it (APC-95), then a historical final bill, then the balance,
# then the deposit.
_REFUND_ORDER = (
    Charge.Kind.TRIP,
    Charge.Kind.HOLD,
    Charge.Kind.FINAL,
    Charge.Kind.BALANCE,
    Charge.Kind.DEPOSIT,
)


def _refunded_on(plan, payment_intent_id: str) -> Decimal:
    from django.db.models import Sum

    return plan.charges.filter(
        kind=Charge.Kind.REFUND, stripe_payment_intent_id=payment_intent_id
    ).aggregate(s=Sum("amount"))["s"] or Decimal("0.00")


def _refundable_sources(
    plan, *, trip=None, order_only: bool = False
) -> list[tuple[Charge, Decimal]]:
    """(charge, still refundable) for every succeeded Stripe charge, in refund order. With
    `trip`, only that trip's own money counts — its TRIP charges and a cleaning hold
    captured for it (another trip's money is not this trip's to return); without, every
    one counts, newest first. ``order_only`` (an order-level greeter's refund) counts the
    order's own money alone, never any trip's. Only a captured hold is SUCCEEDED: one still
    on the card is not money."""
    rank = {kind: i for i, kind in enumerate(_REFUND_ORDER)}
    charges = plan.charges.filter(kind__in=_REFUND_ORDER, status=Charge.Status.SUCCEEDED)
    if order_only:
        charges = charges.exclude(kind__in=TRIP_MONEY_KINDS)
    elif trip is not None:
        charges = charges.exclude(kind__in=TRIP_MONEY_KINDS) | charges.filter(
            kind__in=TRIP_MONEY_KINDS, reservation=trip
        )
    out = []
    for src in sorted(charges, key=lambda c: (rank[c.kind], -c.pk)):
        if not src.stripe_payment_intent_id:
            continue
        left = Decimal(src.amount) - _refunded_on(plan, src.stripe_payment_intent_id)
        if left > Decimal("0.00"):
            out.append((src, left))
    return out


def _paid_back_off_card(plan) -> Decimal:
    """Refunds recorded as paid back outside Stripe (check, ACH, Zelle, other — APC-102)."""
    agg = (
        plan.charges.filter(kind=Charge.Kind.REFUND, status=Charge.Status.SUCCEEDED)
        .exclude(refund_method__in=("", Charge.RefundMethod.CARD))
        .aggregate(s=Sum("amount"))
    )
    return Decimal(agg["s"] or 0)


def refundable_total(plan, *, trip=None, order_only: bool = False) -> Decimal:
    """Everything still refundable to the card, trip charges and the final bill included
    (APC-75, APC-101) — less money already paid back off-card, which the card must never
    return a second time (APC-102). ``order_only`` as `_refundable_sources`."""
    sources = _refundable_sources(plan, trip=trip, order_only=order_only)
    on_card = sum((left for _src, left in sources), Decimal("0.00"))
    return max(on_card - _paid_back_off_card(plan), Decimal("0.00"))


@dataclass(frozen=True)
class MoneyBack:
    """Where an order's money stands for its cancellation notice: what was ever taken, what
    went back to the card, what was paid back another way, and whether a card hold was let
    go without being taken."""

    collected: Decimal
    to_card: Decimal
    off_card: Decimal
    hold_released: bool

    @property
    def kept(self) -> Decimal:
        return max(self.collected - self.to_card - self.off_card, Decimal("0.00"))


def money_back(plan, *, if_cancelled_now: bool = False) -> MoneyBack:
    """The order's money as its charges record it (`plan` may be None: nothing ever moved).

    Only a SUCCEEDED charge took money; a refund with no method is an older card refund. A
    hold counts as released once we let it go (RELEASED), not while it is still on the card
    or after the bank let it lapse. ``if_cancelled_now`` reads a live order as its whole
    cancellation would leave it (the editor's preview): everything refundable back on the
    card, and a hold still on the card released."""
    zero = Decimal("0.00")
    if plan is None:
        return MoneyBack(zero, zero, zero, hold_released=False)
    collected = to_card = off_card = zero
    released = [Charge.Status.RELEASED]
    if if_cancelled_now:
        released.append(Charge.Status.AUTHORIZED)
    hold_released = False
    for charge in plan.charges.all():
        if charge.kind != Charge.Kind.REFUND:
            if charge.status == Charge.Status.SUCCEEDED:
                collected += charge.amount
            hold_released = hold_released or charge.status in released
        elif charge.status == Charge.Status.SUCCEEDED:
            if charge.refund_method in ("", Charge.RefundMethod.CARD):
                to_card += charge.amount
            else:
                off_card += charge.amount
    if if_cancelled_now:
        to_card += refundable_total(plan)
    return MoneyBack(collected, to_card, off_card, hold_released=hold_released)


def record_manual_refund(
    plan,
    amount,
    *,
    method: str,
    reservation=None,
    reference: str = "",
    note: str = "",
    user=None,
    receipt: bool = False,
) -> Decimal:
    """Money paid back outside Stripe — a check, ACH, Zelle (APC-102). Nothing is sent
    anywhere: the refund is recorded with how it went back and its reference, and posted to
    the books exactly as a card refund is (Cash out; Refunds for a recognised trip, else
    Customer Deposits). The same refund recorded twice in a row is refused (a double-click).
    """
    from uuid import uuid4

    amount = Decimal(amount).quantize(Decimal("0.01"))
    reference = (reference or "").strip()[:120]
    with transaction.atomic():
        PaymentPlan.objects.select_for_update().get(pk=plan.pk)
        duplicate = plan.charges.filter(
            kind=Charge.Kind.REFUND,
            reservation=reservation,
            amount=amount,
            refund_method=method,
            reference=reference,
            created_at__gte=timezone.now() - timedelta(minutes=2),
        ).exists()
        if duplicate:
            raise PaymentError("That refund was just recorded.")
        key = f"manual-refund-{plan.pk}-{uuid4().hex[:16]}"
        charge = plan.charges.create(
            kind=Charge.Kind.REFUND,
            amount=amount,
            status=Charge.Status.SUCCEEDED,
            refund_method=method,
            reference=reference,
            reservation=reservation,
            note=(note or "")[:255],
            idempotency_key=key,
            receipt_due_at=timezone.now() if receipt else None,
        )
        memo = f"Refund by {Charge.RefundMethod(method).label}" + (
            f" {reference}" if reference else ""
        )
        recognised = (
            reservation is not None
            and reservation.revenue_status == Reservation.RevenueStatus.RECOGNIZED
        )
        if recognised:
            ledger.post_trip_refund(
                lead=plan.lead,
                reservation=reservation,
                amount=amount,
                charge=charge,
                idempotency_key=key,
                created_by=user,
                memo=memo,
            )
        else:
            ledger.post_refund(
                lead=plan.lead,
                amount=amount,
                charge=charge,
                idempotency_key=key,
                created_by=user,
                memo=memo,
            )
    if receipt:
        from . import receipts

        receipts.queue(charge)
    return amount


def _final_split(src: Charge, already: Decimal, portion: Decimal) -> tuple[Decimal, ...]:
    """(gratuity, base, balance part) of `portion` refunded against a FINAL charge, after
    `already` was refunded against it. Overtime first (Moe, 2026-10-24): the first dollars
    ever refunded on the charge come off the overtime gratuity, then the overtime base,
    then the balance part — so a second partial picks up exactly where the first stopped."""
    # Clamped so bad data (a gratuity above the overtime, overtime above the charge) can
    # never split into pieces that add up to more cash than Stripe refunded.
    total = Decimal(src.amount)
    overtime = min(max(Decimal(src.overtime_amount or 0), Decimal("0.00")), total)
    gratuity = min(max(Decimal(src.overtime_gratuity or 0), Decimal("0.00")), overtime)
    base = overtime - gratuity
    balance = total - overtime
    lo, hi = already, already + portion
    pieces, edge = [], Decimal("0.00")
    for size in (gratuity, base, balance):
        top = edge + size
        pieces.append(max(Decimal("0.00"), min(hi, top) - max(lo, edge)))
        edge = top
    return tuple(pieces)


def refund_payment(
    plan,
    amount,
    *,
    reservation=None,
    note: str = "",
    user=None,
    receipt: bool = False,
    recorded: list | None = None,
    notify: bool = False,
    memo: str = "Refund",
    order_only: bool = False,
    greeter=None,
):
    """Refund `amount` to the card — this trip's charges (APC-101) or the final bill first,
    then the balance, then the deposit (APC-75). Real Stripe refunds. `reservation` and
    `note` are stamped on every REFUND row the call makes.

    Caps each charge at its remaining refundable amount (captured − already refunded) so a
    repeated/duplicate call cannot over-refund, and records each Stripe refund + its ledger
    entry atomically so the books never desync from a recorded refund. A refund against a
    final bill reverses its overtime's Recognized Revenue first, then its balance part the
    way a balance refund does.

    `receipt` (a trip refund from processing, APC-103): the first row this call creates
    carries the customer's receipt (`receipt_due_at`), the rest point at it, and it is sent
    once the refund is recorded. Order-console refunds pass nothing and send no receipt.
    `recorded`, when given, collects the rows this call itself created — a concurrent
    duplicate is counted in the return value but recorded by the other request.
    `notify` (the order console's Refund button only) tells the customer: one
    `refund_issued` for the rows this call made, with their total. A cancellation's refund
    is told by its own message, a processing refund by its receipt.
    `memo` names the refund in the journal. ``order_only`` (an order-level greeter) refunds
    the order's own money alone, and every row it makes stays order-level (no trip).
    ``greeter`` (that greeter) is named on each journal entry, and once its revenue is
    recognised its refund goes to Refunds, never other trips' deferred money, as a
    recognised trip's does.
    """
    from . import receipts

    _live_order_only(plan.lead)

    # Never more than the card can still give back, net of anything paid back off-card.
    amount = min(Decimal(amount), refundable_total(plan, trip=reservation, order_only=order_only))
    remaining = amount
    heads: list[Charge] = []  # the first row this call creates: the receipt
    mine: list[Charge] = recorded if recorded is not None else []
    try:
        total_refunded = _refund_sources(
            plan,
            remaining,
            reservation=reservation,
            note=note,
            receipt=receipt,
            heads=heads,
            recorded=mine,
            memo=memo,
            order_only=order_only,
            greeter=greeter,
        )
    finally:
        # Even when a later Stripe call fails, the part that did move gets its receipt,
        # and its notice.
        if heads:
            receipts.queue(heads[0])
        if notify and mine:
            events.emit("refund_issued", plan.lead, values=rules.refund_values(mine))
    return total_refunded


def _refund_sources(
    plan,
    remaining,
    *,
    reservation,
    note,
    receipt,
    heads,
    recorded,
    memo: str = "Refund",
    order_only: bool = False,
    greeter=None,
) -> Decimal:
    total_refunded = Decimal("0.00")
    recognised = Reservation.RevenueStatus.RECOGNIZED
    head = None
    for src, refundable in _refundable_sources(plan, trip=reservation, order_only=order_only):
        if remaining <= Decimal("0.00"):
            break
        already = Decimal(src.amount) - refundable
        portion = min(remaining, refundable)
        refund = _stripe().Refund.create(
            payment_intent=src.stripe_payment_intent_id,
            amount=_cents(portion),
            idempotency_key=f"refund-{src.pk}-{_cents(already)}-{_cents(portion)}",
        )
        try:
            with transaction.atomic():
                gratuity = base = Decimal("0.00")
                balance_part = portion
                if src.kind == Charge.Kind.FINAL:
                    gratuity, base, balance_part = _final_split(src, already, portion)
                # The refund is about the trip asked for, else the trip whose charge it
                # reverses (so an order-level refund of a trip charge still lands on that
                # trip's figures), else nobody's: order-level money. An order-only refund
                # (an order-level greeter's) is always order-level.
                trip = reservation if reservation is not None else src.reservation
                if order_only:
                    trip = None
                charge = plan.charges.create(
                    kind=Charge.Kind.REFUND,
                    amount=portion,
                    status=Charge.Status.SUCCEEDED,
                    stripe_payment_intent_id=src.stripe_payment_intent_id,
                    stripe_refund_id=refund.id,
                    refund_method=Charge.RefundMethod.CARD,
                    idempotency_key=f"refund-{refund.id}",
                    overtime_amount=gratuity + base,
                    overtime_gratuity=gratuity,
                    reservation=trip,
                    note=note[:255],
                    # The card this money goes back to, for the receipt (APC-103).
                    card_brand=src.card_brand,
                    card_last4=src.card_last4,
                    receipt_due_at=timezone.now() if receipt and head is None else None,
                    receipt_parent=head if receipt else None,
                )
                earned = (trip is not None and trip.revenue_status == recognised) or (
                    greeter is not None and greeter.revenue_status == recognised
                )
                if earned:
                    # Earned money going back: contra revenue, never other trips' deferred
                    # cash (APC-101). An order-level greeter's the same way.
                    ledger.post_trip_refund(
                        lead=plan.lead,
                        reservation=trip,
                        amount=portion,
                        charge=charge,
                        idempotency_key=f"refund-{refund.id}",
                        memo=memo,
                        greeter=greeter,
                    )
                    balance_part = Decimal("0.00")
                elif src.kind == Charge.Kind.FINAL:
                    if gratuity + base > Decimal("0.00"):
                        ledger.post_overtime_refund(
                            lead=plan.lead,
                            base=base,
                            gratuity=gratuity,
                            charge=charge,
                            idempotency_key=f"refund-{refund.id}-overtime",
                            greeter=greeter,
                        )
                if balance_part > Decimal("0.00"):
                    ledger.post_refund(
                        lead=plan.lead,
                        amount=balance_part,
                        charge=charge,
                        idempotency_key=f"refund-{refund.id}",
                        memo=memo,
                        greeter=greeter,
                    )
        except IntegrityError:
            # A concurrent request sent Stripe the same key, got this same refund back, and
            # recorded it first. It is done: count it and stop here, never go on to refund
            # the next charge as well (a double-click must not refund twice).
            total_refunded += portion
            break
        recorded.append(charge)
        if receipt and head is None:
            head = charge
            heads.append(charge)
        total_refunded += portion
        remaining -= portion
    return total_refunded


def remaining_balance(lead) -> Decimal:
    """Total due minus collected cash. Never negative.

    Total due is the *live* order total — the sum of the trips' `line_total`, which carries
    overtime, extras and every refund's credit line on the trip itself (spec 2026-10-25
    §3, §4.7) — so a price edit on a booked order changes what is owed. The plan's
    `quote_total` snapshot stays the deposit basis only."""
    collected = ledger.order_balances(lead)["collected"] + lead.paid_outside_amount
    leftover = Decimal(lead.quote_total) - collected
    return leftover if leftover > ZERO else ZERO


def remaining_balances(leads, collected: dict[int, Decimal] | None = None) -> dict[int, Decimal]:
    """`remaining_balance` for many orders, {lead id: owed}, with one ledger query instead
    of several per order. Prefetch the leads' `reservations` (the total reads them). Pass
    `collected` from `ledger.collected_by_lead` when the caller already has it."""
    if collected is None:
        collected = ledger.collected_by_lead([lead.pk for lead in leads])
    owed = {}
    for lead in leads:
        paid = collected.get(lead.pk, ZERO) + lead.paid_outside_amount  # APC-146
        leftover = Decimal(lead.quote_total) - paid
        owed[lead.pk] = leftover if leftover > ZERO else ZERO
    return owed


def open_trip_link(plan: PaymentPlan) -> Charge | None:
    """The newest open pay-link intent for a trip that still owes exactly its amount."""
    from . import trip_money

    for link in (
        plan.charges.filter(kind=Charge.Kind.TRIP, status=Charge.Status.PENDING)
        .exclude(stripe_client_secret="")
        .exclude(reservation=None)
        .select_related("reservation")
        .order_by("-pk")
    ):
        if trip_money.money_for(link.reservation).difference == Decimal(link.amount):
            return link
    return None


def owed(lead) -> tuple[str | None, Decimal]:
    """(Charge.Kind, amount) for what the customer still owes, or (None, 0).

    Resolved from the ledger, never the plan flags alone — a partial staff charge must be
    reflected, and `deposit_status` can lag it. The deposit branch is clamped by the total
    still owed so a deposit percentage larger than the remainder can never over-charge.
    """
    plan = getattr(lead, "payment", None)
    if plan is None:
        return None, ZERO
    # A pay link sent for one trip (APC-101) asks for that trip, before anything else: a
    # card-less booking may have no deposit yet and still owe a processed trip. Only while
    # the trip still owes exactly that — an edit or a charge since makes the link stale.
    link = open_trip_link(plan)
    if link is not None:
        return Charge.Kind.TRIP, Decimal(link.amount)
    remaining = remaining_balance(lead)
    if remaining <= ZERO:
        return None, ZERO
    collected = ledger.order_balances(lead)["collected"]
    if collected < plan.deposit_amount:
        return Charge.Kind.DEPOSIT, min(plan.deposit_amount - collected, remaining)
    return Charge.Kind.BALANCE, remaining


def pay_state(lead) -> tuple[str | None, Decimal]:
    """`owed`, but gated on the states a pay form must not appear in. The pay page's answer,
    and so the answer of every page that links to it (the customer portal's "Pay now")."""
    from apps.leads.models import Lead

    if lead.status == Lead.Status.DRAFT or lead.is_closed:
        return None, ZERO
    if lead.status == Lead.Status.QUOTED and lead.quote_expired:
        return None, ZERO
    if lead.on_account:  # invoiced to their account; nothing is paid here (APC-105)
        return None, ZERO
    if lead.status == Lead.Status.ENGAGED:
        # Their deposit is authorized and held (APC-26). `owed` reads the ledger, which an
        # authorization deliberately never touches, so without this the pay page would ask
        # a customer who has already paid to place a second hold.
        return None, ZERO
    return owed(lead)


def ensure_plan(lead) -> PaymentPlan:
    """PaymentPlan for this lead, snapshotting quote total if new or still $0."""
    plan, created = PaymentPlan.objects.get_or_create(lead=lead)
    if created or plan.quote_total == 0:
        plan.snapshot_total()
    return plan


def sync_plan_from_collected(plan: PaymentPlan) -> None:
    """Flip deposit/balance flags from ledger collected vs the snapshotted total."""
    collected = ledger.order_balances(plan.lead)["collected"]
    total = Decimal(plan.quote_total)
    fields = ["updated_at"]
    if total > ZERO and collected >= total:
        plan.deposit_status = PaymentPlan.DepositStatus.PAID
        plan.balance_status = PaymentPlan.BalanceStatus.PAID
        fields += ["deposit_status", "balance_status"]
    elif collected >= plan.deposit_amount and plan.deposit_amount > ZERO:
        plan.deposit_status = PaymentPlan.DepositStatus.PAID
        if plan.balance_status == PaymentPlan.BalanceStatus.NA:
            plan.balance_status = PaymentPlan.BalanceStatus.SCHEDULED
        fields += ["deposit_status", "balance_status"]
    plan.save(update_fields=fields)

    if plan.balance_status == PaymentPlan.BalanceStatus.SCHEDULED:
        events.schedule_dates(plan.lead)
    if plan.lead.has_alert and plan.balance_status != PaymentPlan.BalanceStatus.FAILED:
        plan.lead.has_alert = False
        plan.lead.save(update_fields=["has_alert", "updated_at"])


def _parse_positive_amount(amount) -> Decimal:
    try:
        value = Decimal(amount)
    except (InvalidOperation, TypeError, ValueError) as exc:
        raise PaymentError("Enter a valid amount.") from exc
    if value <= ZERO:
        raise PaymentError("Enter an amount greater than zero.")
    return value


def _store_card(plan: PaymentPlan, payment_method, charge: Charge | None = None) -> None:
    """Update the card on file, and snapshot it onto the charge that used it.

    The two are not the same fact and must not be kept in one place. The plan holds the
    card the *next* charge will use, and `save_payment_method` overwrites it the moment the
    customer swaps cards. The charge holds what paid *it*, and must never move again.

    The charge is only written when a card actually came back. A webhook re-delivery can
    resolve no payment method at all, and a non-card method has no brand — neither is
    evidence the card changed, and writing "" for them would lose a card already recorded.
    """
    if payment_method is None:
        return
    fields = ["stripe_payment_method_id", "card_brand", "card_last4", "updated_at"]
    if plan.stripe_payment_method_id != payment_method.id:
        plan.card_changed_at = timezone.now()  # a first card counts as a change too
        fields.append("card_changed_at")
    plan.stripe_payment_method_id = payment_method.id
    card = getattr(payment_method, "card", None)
    plan.card_brand = card.brand if card else ""
    plan.card_last4 = card.last4 if card else ""
    plan.save(update_fields=fields)
    if charge is not None and (plan.card_brand or plan.card_last4):
        charge.card_brand = plan.card_brand
        charge.card_last4 = plan.card_last4
        charge.save(update_fields=["card_brand", "card_last4", "updated_at"])
    from . import cards

    cards.remember_card(plan, payment_method)  # APC-47: a card paid with joins the vault


def _snapshot_plan_card(plan: PaymentPlan, charge: Charge) -> None:
    """An off-session charge paid with the card on the plan: that card is what paid it
    (APC-40). Nothing is written when the plan knows no card, and a snapshot already on
    the row — the webhook resolved it from Stripe first — is left alone."""
    if charge.card_brand or charge.card_last4 or not (plan.card_brand or plan.card_last4):
        return
    charge.card_brand = plan.card_brand
    charge.card_last4 = plan.card_last4
    charge.save(update_fields=["card_brand", "card_last4", "updated_at"])


def _owed_amount(plan: PaymentPlan, amount) -> Decimal:
    """A staff card charge: more than zero and no more than the order still owes (PAY-10).
    Refunds are capped the same way; money beyond the order total has nowhere to go."""
    amount = _parse_positive_amount(amount)
    owed = remaining_balance(plan.lead)
    if owed <= ZERO:
        raise PaymentError("Nothing is owed on this order.")
    if amount > owed:
        raise PaymentError(f"This order only owes ${owed:,.2f}.")
    return amount


def create_admin_payment_intent(plan: PaymentPlan, amount) -> tuple[Charge, str]:
    """Create a PaymentIntent for the staff Payment Element. Returns (charge, client_secret).

    Routed through `open_intent_for`, which stops a repeated attempt minting a row per try.
    """
    amount = _owed_amount(plan, amount)
    return open_intent_for(plan, kind=Charge.Kind.BALANCE, amount=amount)


def save_payment_method(plan: PaymentPlan, payment_method_id: str) -> PaymentPlan:
    """Attach a Stripe PaymentMethod to the plan's customer and store brand/last4."""
    _live_order_only(plan.lead)
    customer = get_or_create_customer(plan)
    pm = _stripe().PaymentMethod.retrieve(payment_method_id)
    attached_to = getattr(pm, "customer", None)
    if attached_to != customer:
        # The attached card, not the one read before: only it names the customer, which
        # the vault checks before adopting the card (PAY-19).
        pm = _stripe().PaymentMethod.attach(payment_method_id, customer=customer)
    _store_card(plan, pm)
    return plan


# A charge of these kinds newly succeeding is a message event (spec C section 3).
_PAID_EVENTS = {Charge.Kind.DEPOSIT: "deposit_paid", Charge.Kind.BALANCE: "balance_paid"}

# Money for one trip: a trip charge, or a cleaning hold captured for a trip (APC-95), which
# posts, recognises and receipts exactly as a trip charge does.
TRIP_MONEY_KINDS = (Charge.Kind.TRIP, Charge.Kind.HOLD)


def _metadata(intent) -> dict:
    """The intent's metadata as a plain dict. A stripe-python 15 `StripeObject` is not a dict,
    so it is converted; a test double's dict passes through, anything else reads as none."""
    metadata = getattr(intent, "metadata", None)
    if isinstance(metadata, stripe.StripeObject):
        return metadata.to_dict()
    return metadata if isinstance(metadata, dict) else {}


def _charge_for(plan: PaymentPlan, intent, payment_intent_id: str, kind: str) -> Charge:
    """The Charge this intent pays, row-locked for the caller's transaction.

    By intent id first. Failing that, by the `charge_id` every path of ours puts in the
    intent's metadata — the only key that exists while an off-session charge is still
    between Stripe's reply and its own save, which is exactly when Stripe can deliver
    `succeeded` (APC-126). The lock is what makes the two writers take turns instead of
    each finishing its own copy. A row is minted only for an intent that carries neither,
    which nothing of ours creates today.
    """
    locked = plan.charges.select_for_update()
    charge = locked.filter(stripe_payment_intent_id=payment_intent_id).first()
    if charge is None:
        charge_id = _metadata(intent).get("charge_id")
        if charge_id:
            charge = locked.filter(
                pk=charge_id, stripe_payment_intent_id__in=("", payment_intent_id)
            ).first()
    if charge is None:
        amount = (Decimal(intent.amount) / Decimal(100)).quantize(Decimal("0.01"))
        reservation_id = _metadata(intent).get("reservation_id")
        charge = plan.record_charge(
            kind=kind,
            amount=amount,
            reservation_id=int(reservation_id) if reservation_id else None,
        )
    if charge.stripe_payment_intent_id != payment_intent_id:
        charge.stripe_payment_intent_id = payment_intent_id
        charge.save(update_fields=["stripe_payment_intent_id", "updated_at"])
    return charge


def _memo(charge: Charge) -> str:
    """What the ledger entry for a newly succeeded charge says."""
    if charge.kind == Charge.Kind.DEPOSIT:
        return "Deposit captured"
    if charge.kind == Charge.Kind.HOLD:
        if charge.reservation_id:
            return f"Cleaning fee from the hold ({charge.reservation.reference})"
        return "Cleaning hold captured"
    if charge.kind == Charge.Kind.TRIP:
        return f"Trip charge ({charge.reservation.reference})"
    return "Card payment"


def _settle(
    plan: PaymentPlan, charge: Charge, payment_intent_id: str, *, memo: str | None = None
) -> tuple[str | None, bool]:
    """Flip a locked charge to SUCCEEDED and post its money, once. Returns the message event
    a newly succeeded deposit or balance fires (else None) and whether a trip receipt is now
    due. An already-succeeded row — the other writer got here first — changes nothing."""
    if charge.status == Charge.Status.SUCCEEDED:
        return None, False
    if charge.kind == Charge.Kind.FINAL:
        charge.status = Charge.Status.SUCCEEDED
        charge.save(update_fields=["status", "updated_at"])
        _post_final(plan, charge, payment_intent_id)
        return None, False
    is_deposit = charge.kind == Charge.Kind.DEPOSIT
    is_trip = charge.kind in TRIP_MONEY_KINDS
    receipt_now = False
    charge.status = Charge.Status.SUCCEEDED
    # A trip charge is processing's money: its receipt is due from now (APC-103).
    if is_trip and charge.reservation_id and charge.receipt_due_at is None:
        charge.receipt_due_at = timezone.now()
        receipt_now = True
    charge.save(update_fields=["status", "receipt_due_at", "updated_at"])
    ledger.post_capture(
        lead=plan.lead,
        amount=charge.amount,
        kind=JournalEntry.Kind.DEPOSIT_CAPTURED
        if is_deposit
        else JournalEntry.Kind.BALANCE_CAPTURED,
        idempotency_key=f"capture-charge{charge.pk}",
        charge=charge,
        stripe_ref=payment_intent_id,
        memo=memo or _memo(charge),
        reservation=charge.reservation if is_trip else None,
    )
    return _PAID_EVENTS.get(charge.kind), receipt_now


def record_payment(
    plan: PaymentPlan,
    payment_intent_id: str,
    *,
    kind: str = Charge.Kind.BALANCE,
    intent=None,
    balance_settled: bool = False,
) -> Charge:
    """Reconcile a succeeded PaymentIntent: ledger, card, statuses, maybe book.

    The single reconcile for every surface — the customer pay page, the staff Payment
    Element, the webhook, the reconcile sweep and the off-session charges. `kind` selects
    the Charge kind and the matching journal entry; everything else is identical, which is
    the point. The row is found and settled under a lock (`_charge_for`, `_settle`), so two
    of these for one intent — the inline caller and the webhook — take turns, and the
    second changes nothing (APC-126).

    The `expand=["payment_method"]` retrieve is load-bearing, not redundant: webhook payloads
    carry `payment_method` as a bare ID (expanded payloads are opt-in and we don't use them),
    so this is what resolves the card on every path. An off-session caller passes the
    `intent` it confirmed instead: it charged the card on the plan by definition, so that
    card is snapshotted onto the charge with no Stripe round-trip. `balance_settled` is
    the balance cron's contract: its amount was clamped to what is still owed, so the plan's
    balance is PAID even when the live total has drifted under the snapshot
    `sync_plan_from_collected` measures against — and it is set before the tasks and the
    balance-paid message read the order.

    Plan flags are left to `sync_plan_from_collected` — it already sets deposit PAID +
    balance SCHEDULED once collected covers the deposit, so a deposit needs no special case.
    """
    from apps.leads.models import Lead
    from apps.leads.services import book_lead

    if intent is None:
        intent = _stripe().PaymentIntent.retrieve(payment_intent_id, expand=["payment_method"])
        payment_method = getattr(intent, "payment_method", None)
    else:
        payment_method = None
    if intent.status != "succeeded":
        raise PaymentError(f"Payment has not succeeded ({intent.status}).")

    with transaction.atomic():
        charge = _charge_for(plan, intent, payment_intent_id, kind)
        # Whether this call is the one that settles it: the webhook and the inline caller
        # both reconcile one intent, and only the first tells the customer.
        newly = charge.status != Charge.Status.SUCCEEDED
        if (
            charge.kind == Charge.Kind.HOLD
            and charge.reservation_id is None
            and charge.status != Charge.Status.SUCCEEDED
        ):
            # A cleaning hold is booked by its capture for a trip (`holds.capture_hold`),
            # never as order money for the whole authorization.
            raise PaymentError("A cleaning hold is booked only when captured for a trip.")
        paid_event, receipt_now = _settle(
            plan, charge, payment_intent_id, memo="Balance captured" if balance_settled else None
        )
        if balance_settled and plan.balance_status != PaymentPlan.BalanceStatus.PAID:
            plan.balance_status = PaymentPlan.BalanceStatus.PAID
            plan.save(update_fields=["balance_status", "updated_at"])

    if payment_method is not None:
        _store_card(plan, payment_method, charge)
    else:
        _snapshot_plan_card(plan, charge)
    sync_plan_from_collected(plan)
    if charge.kind == Charge.Kind.FINAL:
        _close_overtime_invoiced(plan.lead)
    elif charge.kind in TRIP_MONEY_KINDS and charge.reservation_id:
        # A captured cleaning hold pays the cleaning fee only: the trip's overtime is still
        # to collect, so only a trip charge closes its task.
        if charge.kind == Charge.Kind.TRIP:
            _close_overtime_invoiced(plan.lead, reservation_id=charge.reservation_id)
        # The trip's revenue follows its live total (spec 2026-10-25 §4.4): a charge on an
        # already-recognised trip moves the new money out of deferred into revenue.
        ledger.true_up_recognition(charge.reservation)
    plan.lead.refresh_from_db()
    _clear_awaiting_account(plan.lead)
    # ENGAGED is here because capture is exactly the moment a confirmed order becomes a
    # booking (APC-26) — `confirm_order` routes through this same tail.
    if plan.lead.status in (Lead.Status.NEW, Lead.Status.QUOTED, Lead.Status.ENGAGED):
        book_lead(plan.lead)  # syncs tasks itself
    else:
        from apps.tasks import services as tasks

        tasks.sync(plan.lead)
    if paid_event:
        # After the booking and the plan's flags: a message due now goes out on commit,
        # which outside a transaction is right here, and must read the order as it stands.
        events.emit(paid_event, plan.lead)
    if newly and _charged_without_customer(charge):
        events.emit("card_charged", plan.lead, values=rules.card_charge_values(charge))
    if receipt_now:
        # Last, so the card `_store_card` just wrote is on the row the receipt reads.
        from . import receipts

        receipts.queue(charge)
    return charge


def _charged_without_customer(charge: Charge) -> bool:
    """A card charge the customer wasn't there for, with no receipt of its own: off-session
    (no client secret: the balance run, Charge card, a restore's charge-back), order or trip
    money, and not a processing charge, which sends its receipt (`receipts.is_receipt`).
    A payment the customer made on the pay page, or staff took through the Payment
    Element, carries a client secret."""
    from . import receipts

    return (
        charge.kind in (Charge.Kind.BALANCE, Charge.Kind.TRIP)
        and charge.status == Charge.Status.SUCCEEDED
        and not charge.stripe_client_secret
        and not receipts.is_receipt(charge)
    )


# --- authorize → confirm → capture (APC-26) -------------------------------------------


def record_authorization(plan: PaymentPlan, payment_intent_id: str) -> Charge:
    """Reconcile a deposit authorization: hold recorded, card stored, lead ENGAGED.

    The mirror of `record_payment` for the half of the flow where *no money moves*. Called
    from the customer's inline `complete` POST and from the
    `payment_intent.amount_capturable_updated` webhook — under manual capture that event,
    not `succeeded`, is what says the customer paid.

    Deliberately posts **no ledger entry**: an authorization is not revenue, not cash, and
    may never become either. The books only learn about it at capture.

    A hold that lands on an order already closed (a pay page left open, or the
    reconcile sweep finding it late) is cancelled at Stripe instead of recorded: Confirm
    and Cancel both refuse a closed order, so a recorded hold would sit on the card with
    nothing able to let it go. That raises `PaymentError` for the page to show.
    """
    from apps.leads.models import Lead

    intent = _stripe().PaymentIntent.retrieve(payment_intent_id, expand=["payment_method"])
    if intent.status not in ("requires_capture", "succeeded"):
        raise PaymentError(f"Payment has not been authorized ({intent.status}).")
    if intent.status == "requires_capture" and (
        Lead.objects.filter(pk=plan.lead_id).values_list("status", flat=True).first()
        in Lead.CLOSED_STATUSES
    ):
        _release_lost_hold(plan, payment_intent_id)
        raise PaymentError("This booking is closed, so the hold on the card was released.")

    charge = plan.charges.filter(stripe_payment_intent_id=payment_intent_id).first()
    if charge is None:
        amount = (Decimal(intent.amount) / Decimal(100)).quantize(Decimal("0.01"))
        charge = plan.record_charge(kind=Charge.Kind.DEPOSIT, amount=amount)
        charge.stripe_payment_intent_id = payment_intent_id
        charge.save(update_fields=["stripe_payment_intent_id", "updated_at"])

    # The inline confirm and the webhook both land here, often together. Each status is
    # re-read under its row lock before it moves, so the later of the two can never write
    # an older state over a capture the other just made (PAY-11).
    with transaction.atomic():
        charge = Charge.objects.select_for_update().get(pk=charge.pk)
        if charge.status == Charge.Status.PENDING:
            now = timezone.now()
            charge.status = Charge.Status.AUTHORIZED
            charge.authorized_at = now
            charge.capture_expires_at = now + timedelta(days=AUTH_HOLD_DAYS)
            charge.save(
                update_fields=[
                    "status",
                    "authorized_at",
                    "capture_expires_at",
                    "updated_at",
                ]
            )

    _store_card(plan, getattr(intent, "payment_method", None), charge)
    with transaction.atomic():
        locked = PaymentPlan.objects.select_for_update().get(pk=plan.pk)
        if locked.deposit_status != PaymentPlan.DepositStatus.PAID:
            locked.deposit_status = PaymentPlan.DepositStatus.AUTHORIZED
            locked.save(update_fields=["deposit_status", "updated_at"])
        plan.deposit_status = locked.deposit_status

    lead = plan.lead
    lead.refresh_from_db()
    _clear_awaiting_account(lead)
    if lead.status in (Lead.Status.NEW, Lead.Status.QUOTED):
        lead.status = Lead.Status.ENGAGED
        lead.save(update_fields=["status", "updated_at"])
        # The customer has done their part — stop the quote-chasing program.
        events.cancel(lead)
    elif lead.status == Lead.Status.BOOKED:
        # PAY-11: a direct booking is confirmed already; nobody will press Confirm, so the
        # hold is taken now rather than left for the bank to drop.
        return _capture_held_deposit(plan, charge)
    return charge


def _release_lost_hold(plan: PaymentPlan, payment_intent_id: str) -> None:
    """Cancel a deposit hold placed on a Lost order and mark its row RELEASED. A cancel
    Stripe refuses because the intent is already cancelled (the webhook and the page both
    got here) is the same outcome; anything else is raised."""
    try:
        _stripe().PaymentIntent.cancel(payment_intent_id)
    except stripe.error.StripeError:
        intent = _stripe().PaymentIntent.retrieve(payment_intent_id)
        if getattr(intent, "status", "") != "canceled":
            raise
    with transaction.atomic():
        open_rows = plan.charges.select_for_update().filter(
            stripe_payment_intent_id=payment_intent_id,
            status__in=(Charge.Status.PENDING, Charge.Status.AUTHORIZED),
        )
        for charge in open_rows:
            charge.status = Charge.Status.RELEASED
            charge.failure_reason = "Released: the order was lost"
            charge.save(update_fields=["status", "failure_reason", "updated_at"])


def _clear_awaiting_account(lead) -> None:
    """A card payment or hold landed: the order is no longer waiting on a billing account
    (spec 2026-12-04 §5.5)."""
    if lead.awaiting_billing_account:
        lead.awaiting_billing_account = False
        lead.save(update_fields=["awaiting_billing_account", "updated_at"])


def set_awaiting_account(lead, on: bool) -> None:
    """Mark the order as waiting for the customer's billing account to be set up, or clear
    it. Moves no money. Refused on an order already billed to an account; read under the
    order's lock, which `bill_to_account` takes too."""
    from apps.leads.models import Lead

    with transaction.atomic():
        locked = Lead.objects.select_for_update().get(pk=lead.pk)
        if on and locked.on_account:
            raise PaymentError("This order is already billed to an account.")
        if locked.awaiting_billing_account != on:
            locked.awaiting_billing_account = on
            locked.save(update_fields=["awaiting_billing_account", "updated_at"])
    lead.awaiting_billing_account = on


def _authorized_deposit(plan: PaymentPlan) -> Charge | None:
    return plan.charges.filter(kind=Charge.Kind.DEPOSIT, status=Charge.Status.AUTHORIZED).first()


def _capture_held_deposit(plan: PaymentPlan, charge: Charge) -> Charge:
    """Capture an authorized deposit and post it. The row is locked first, so the inline
    reconcile and the webhook for the same hold capture it once between them."""
    with transaction.atomic():
        charge = Charge.objects.select_for_update().get(pk=charge.pk)
        if charge.status != Charge.Status.AUTHORIZED:
            return charge
        _stripe().PaymentIntent.capture(charge.stripe_payment_intent_id)
        charge.captured_at = timezone.now()
        # PENDING so `record_payment`'s own guard does the ledger post exactly once.
        charge.status = Charge.Status.PENDING
        charge.save(update_fields=["captured_at", "status", "updated_at"])
        return record_payment(plan, charge.stripe_payment_intent_id, kind=Charge.Kind.DEPOSIT)


def confirm_order(lead, *, user=None) -> Charge:
    """APC verified availability — capture the held deposit and book the order (APC-26).

    Everything downstream of "booked" is untouched: `record_payment` posts the ledger
    entry, stores the card, schedules the balance, pushes to LimoAnywhere and schedules the
    service-date touch-points via `book_lead`. Confirm just decides *when* that happens.

    Idempotent: an already-captured order returns its charge rather than double-capturing.
    """
    _card_order_only(lead)
    plan = getattr(lead, "payment", None)
    if plan is None:
        raise PaymentError("This order has no payment plan.")
    charge = _authorized_deposit(plan)
    if charge is None:
        captured = plan.charges.filter(
            kind=Charge.Kind.DEPOSIT, status=Charge.Status.SUCCEEDED
        ).first()
        if captured is not None:
            return captured
        raise PaymentError("This order has no authorized deposit to capture.")

    captured = _capture_held_deposit(plan, charge)
    # After book_lead, so the confirmation isn't swept up by its cancel.
    lead.refresh_from_db()
    events.emit("order_confirmed", lead)
    return captured


def cancel_order(lead, *, user=None, reason: str = "") -> Charge:
    """APC could not cover the trip — release the hold and lose the lead (APC-26).

    `PaymentIntent.cancel()` returns the held funds; no money ever moved, so there is
    nothing to refund and nothing for the ledger to say.
    """
    from apps.leads.models import Lead

    _card_order_only(lead)
    plan = getattr(lead, "payment", None)
    if plan is None:
        raise PaymentError("This order has no payment plan.")
    charge = _authorized_deposit(plan)
    if charge is None:
        raise PaymentError("This order has no authorized deposit to release.")

    _stripe().PaymentIntent.cancel(charge.stripe_payment_intent_id)
    charge.status = Charge.Status.RELEASED
    charge.save(update_fields=["status", "updated_at"])

    plan.deposit_status = PaymentPlan.DepositStatus.REQUESTED
    plan.save(update_fields=["deposit_status", "updated_at"])

    lead.status = Lead.Status.LOST
    lead.lost_reason = (reason or "Could not confirm availability")[:255]
    lead.save(update_fields=["status", "lost_reason", "updated_at"])
    # The order is lost with its trips still on it, so any cleaning hold goes regardless.
    _release_cleaning_hold(lead)
    events.cancel(lead, triggers=events.EVERY)
    # Queued *after* the sweep above, which cancels every pending message — the message
    # explaining the cancellation must not be cancelled by the cancellation.
    events.emit("order_cancelled", lead)
    return charge


# --- cancel & refund by trip (APC-127) ---------------------------------------------------


def _by_pickup(trips) -> list:
    return sorted(trips, key=lambda t: (t.pickup_date is None, t.pickup_date, t.pickup_time, t.pk))


def _live_trips(lead) -> list:
    """The order's trips not yet cancelled, in pickup order: the ones Cancel & refund can
    still cancel."""
    from apps.dispatch.selectors import CANCELLED_STATUSES

    return _by_pickup(r for r in lead.reservations.all() if r.trip_status not in CANCELLED_STATUSES)


def _earned_exits(lead) -> list:
    """The order's no-shows and late cancels: in the Cancelled phase, so never cancelled
    again, but chargeable (spec 2026-10-25 §4.1). Their money stays on the order."""
    from apps.dispatch.selectors import CANCELLED_STATUSES

    return [
        r
        for r in lead.reservations.all()
        if r.trip_status in CANCELLED_STATUSES and r.trip_status != Reservation.TripStatus.CANCELLED
    ]


def _live_greeters(lead) -> list:
    """The order's own greeters not yet cancelled, in pickup order with the trips' rule
    (`trip_money._when`): the ones a cancellation can still cancel."""
    from apps.reservations.models import Greeter

    from . import trip_money

    rows = Greeter.objects.filter(
        lead=lead, reservation__isnull=True, cancelled_at__isnull=True
    ).exclude(revenue_status=Reservation.RevenueStatus.REVERSED)
    return sorted(rows, key=trip_money._when)


def _kept_greeters(lead) -> list:
    """The order's own greeters cancelled with their money kept: like a late-cancelled
    trip, never cancelled again, and their prepaid share stays on the order."""
    from apps.reservations.models import Greeter

    return list(
        Greeter.objects.filter(
            lead=lead, reservation__isnull=True, cancelled_at__isnull=False
        ).exclude(revenue_status=Reservation.RevenueStatus.REVERSED)
    )


def greeter_reference(greeter) -> str:
    """`Greeter · Ana Diaz`, or `Greeter` with nobody named: the greeter's line in the cancel
    dialog."""
    name = greeter.person_name
    return f"Greeter \u00b7 {name}" if name else "Greeter"


class CancelShares(NamedTuple):
    """What comes back to the card for each live trip ({reservation pk: share}) and each
    live order-level greeter ({greeter pk: share}) if it alone is cancelled."""

    trips: dict[int, Decimal]
    greeters: dict[int, Decimal]


def cancel_shares(lead) -> CancelShares:
    """What comes back to the card for each live trip and each live order-level greeter if
    it alone is cancelled (`_cancel_shares`)."""
    return _cancel_shares(lead)[0]


def _cancel_shares(lead) -> tuple[CancelShares, dict[int, Decimal]]:
    """`cancel_shares`, and the order-level greeters' prepaid shares it read (by greeter
    pk: what the order holds for each), from the same allocation pass.

    What comes back to the card for each live trip and each live order-level greeter if
    it alone is cancelled.

    Every trip's own refundable charges are its own. Of the order-level money (deposit,
    balance), a no-show or late cancel, and a greeter cancelled with its money kept, keeps
    its prepaid share (`trip_money.allocations_with_greeters`), and a processed trip keeps
    the share it was settled against: none of that is any other trip's refund. A live
    greeter takes its slice of the rest by price, capped at its own prepaid share and at
    what the order's own money can still refund, so an unpaid greeter never takes trip
    money. The rest is split across the unprocessed live trips in proportion to their
    prices, rounded down to cents with the remainder on the last of them by pickup. With
    nothing kept and every greeter paid, the shares add up to everything refundable
    (`refundable_total`, net of money paid back off-card). An order with no live trip
    still offers its greeters'."""
    from collections import defaultdict
    from decimal import ROUND_DOWN

    from apps.reservations.models import TripReview

    from . import trip_money

    cents = Decimal("0.01")
    live = _live_trips(lead)
    greeters = _live_greeters(lead)
    plan = getattr(lead, "payment", None)
    if not live and not greeters:
        return CancelShares({}, {}), {}
    if plan is None:
        zeros = {g.pk: ZERO for g in greeters}
        return CancelShares({t.pk: ZERO for t in live}, dict(zeros)), zeros
    total = refundable_total(plan)
    kept = _earned_exits(lead)
    # A plain-cancelled trip's own money left on the card is the order's, as it always was.
    owners = {t.pk for t in live} | {t.pk for t in kept}
    own: dict[int, Decimal] = defaultdict(lambda: ZERO)
    for src, left in _refundable_sources(plan):
        if src.reservation_id in owners:
            own[src.reservation_id] += left
    pool = max(total - sum(own.values(), ZERO), ZERO)
    trip_alloc, greeter_alloc = trip_money.allocations_with_greeters([lead])
    prepaid, greeter_prepaid = trip_alloc[lead.pk], greeter_alloc[lead.pk]
    for trip in kept:
        pool = max(pool - prepaid.get(trip.pk, ZERO), ZERO)
    for greeter in _kept_greeters(lead):
        pool = max(pool - greeter_prepaid.get(greeter.pk, ZERO), ZERO)
    processed = set(
        TripReview.objects.filter(
            reservation__in=live, processed_at__isnull=False, prepaid_share__isnull=False
        ).values_list("reservation_id", flat=True)
    )
    trips: dict[int, Decimal] = {}
    for trip in live:
        if trip.pk in processed:
            settled = min(prepaid.get(trip.pk, ZERO), pool)
            trips[trip.pk] = (own[trip.pk] + settled).quantize(cents)
            pool -= settled
    open_ = [t for t in live if t.pk not in processed]
    # A greeter's share is never more than was collected for it (its prepaid share) nor
    # more than the order's own money can give back (a greeter refund draws on nothing
    # else, `refund_payment(order_only=True)`); within that it is its slice of the pool
    # by price, like a trip's. What it does not take stays with the trips.
    greeter_shares: dict[int, Decimal] = {}
    if greeters:
        weight_sum = sum((t.line_total for t in open_), ZERO) + sum(
            (g.total for g in greeters), ZERO
        )
        claimants = len(open_) + len(greeters)
        available = refundable_total(plan, order_only=True)
        for greeter in greeters:
            slice_ = pool * greeter.total / weight_sum if weight_sum else pool / claimants
            share = min(slice_, greeter_prepaid.get(greeter.pk, ZERO), available)
            share = max(share, ZERO).quantize(cents, rounding=ROUND_DOWN)
            greeter_shares[greeter.pk] = share
            available -= share
        pool -= sum(greeter_shares.values(), ZERO)
    out = CancelShares(trips, greeter_shares)
    if not open_:
        return out, greeter_prepaid
    weights = {t.pk: t.line_total for t in open_}
    weight_sum = sum(weights.values(), ZERO)
    for trip in open_[:-1]:
        slice_ = pool * weights[trip.pk] / weight_sum if weight_sum else pool / len(open_)
        trips[trip.pk] = (own[trip.pk] + slice_).quantize(cents, rounding=ROUND_DOWN)
    last = open_[-1]
    split = sum((trips[t.pk] - own[t.pk] for t in open_[:-1]), ZERO)
    trips[last.pk] = max(own[last.pk] + pool - split, ZERO).quantize(cents)
    return out, greeter_prepaid


def _goes_wholly(lead) -> bool:
    """Whether cancelling every live trip cancels the order: not while a no-show, a late
    cancel or a greeter cancelled with its money kept sits on it (that money is chargeable,
    and stays)."""
    return not _earned_exits(lead) and not _kept_greeters(lead)


def _greeter_when(greeter) -> str:
    """`Tue, Sep 1, 2026 at 09:00` (with the zone's abbreviation when it is not
    TIME_ZONE), as a trip's row in the cancel dialog reads."""
    from apps.core.clock import staff_clock

    if greeter.service_date is None:
        return "No date yet"
    when = f"{greeter.service_date:%a, %b %-d, %Y}"
    if greeter.start_time is not None:
        clock = staff_clock(greeter.start_time)
        moment = greeter.service_passed_at
        if str(moment.tzinfo) != settings.TIME_ZONE:
            clock = f"{clock} {moment.tzname()}"
        when = f"{when} at {clock}"
    return when


def _service_passed(greeter, now=None) -> bool:
    passed_at = greeter.service_passed_at
    return passed_at is not None and passed_at <= (now or timezone.now())


def cancel_options(lead, user) -> list[dict]:
    """The Cancel & refund dialog's rows: each live trip, what its cancellation refunds,
    and whether this user may cancel it (a trip whose pickup has passed takes an Admin).
    Each live order-level greeter follows as its own row (``kind`` "greeter"), with its
    share: it is cancelled with the order's last live trip (`cancel_trips`), whether that
    cancels the order or leaves something chargeable on it, never on its own here. One
    whose service time has passed takes an Admin, as a trip does."""
    from apps.core.templatetags.time_filters import pickup_clock

    shares = cancel_shares(lead)
    now = timezone.now()
    rows = []
    live = _live_trips(lead)
    for trip in live:
        passed_at = trip.pickup_passed_at
        past = passed_at is not None and passed_at <= now
        when = f"{trip.pickup_date:%a, %b %-d, %Y}" if trip.pickup_date else "No date yet"
        if trip.pickup_time is not None:
            when = f"{when} at {pickup_clock(trip)}"
        rows.append(
            {
                "pk": trip.pk,
                "reference": trip.reference,
                "when": when,
                "amount": f"{shares.trips[trip.pk]:.2f}",
                "past": past,
                "allowed": not past or user.is_owner_admin,
            }
        )
    if live:
        for greeter in _live_greeters(lead):
            past = _service_passed(greeter, now)
            rows.append(
                {
                    "pk": greeter.pk,
                    "kind": "greeter",
                    "reference": greeter_reference(greeter),
                    "when": _greeter_when(greeter),
                    "amount": f"{shares.greeters[greeter.pk]:.2f}",
                    "past": past,
                    "allowed": not past or user.is_owner_admin,
                }
            )
    return rows


def greeter_cancel_options(lead, user) -> dict[int, dict]:
    """The Cancel greeter dialog's facts for each live order-level greeter, by greeter pk:
    its share (what a refund sends back, `cancel_shares`), what Keep keeps (``kept``: the
    money the order holds for it, its prepaid share), whether its service time has passed
    (read as a trip's pickup is), which choice the dialog starts on (``keep``: once the
    service time has passed) and whether this user may refund it or take it off the order
    (after the service time, an Admin, as cancelling a passed trip is)."""
    shares, prepaid = _cancel_shares(lead)
    now = timezone.now()
    out = {}
    for greeter in _live_greeters(lead):
        past = _service_passed(greeter, now)
        out[greeter.pk] = {
            "share": f"{shares.greeters.get(greeter.pk, ZERO):.2f}",
            "kept": f"{prepaid.get(greeter.pk, ZERO):.2f}",
            "past": past,
            "keep": past,
            "can_refund": not past or user.is_owner_admin,
        }
    return out


def cancel_order_greeter(lead, greeter, *, user, refund: bool, reason: str) -> Decimal:
    """Cancel one order-level greeter, saying why, and return what went back to the card.

    ``refund`` sends its share (`cancel_shares`) back through the same refund path a
    cancelled trip's goes through, from the order's own money only, as its own journal
    line ("Refund: Greeter Ana Diaz"); the greeter is then Reversed and leaves the order
    total. Without it the greeter is a late cancel: its money is kept and it stays in the
    total. Once its service time has passed, refunding it, or taking an unpaid one off
    the order, takes an Admin.

    The greeter's row is locked around the whole cancel, so a second press waits for the
    first and finds it cancelled: never a second refund. A refund Stripe refuses raises
    with the greeter left live; whatever did go back is on the books, as for a trip."""
    from apps.reservations.greeters import (
        ERR_ALREADY_CANCELLED,
        ERR_INVOICED_CANCEL,
        cancel_greeter,
        invoiced_on,
    )
    from apps.reservations.models import Greeter

    _live_order_only(lead)
    if greeter.lead_id != lead.pk or not greeter.is_order_level:
        raise PaymentError("That greeter isn't on this order.")
    reason = (reason or "").strip()
    if not reason:
        raise PaymentError("Give a reason.")
    plan = getattr(lead, "payment", None)
    back = ZERO
    failure = None
    with transaction.atomic():
        locked = Greeter.objects.select_for_update().get(pk=greeter.pk)
        if locked.cancelled_at is not None or (
            locked.revenue_status == Reservation.RevenueStatus.REVERSED
        ):
            raise PaymentError(ERR_ALREADY_CANCELLED)
        # On a billing-account invoice: its line stands until the invoice is voided.
        label = invoiced_on([locked])
        if label:
            raise PaymentError(ERR_INVOICED_CANCEL.format(label=label))
        share = cancel_shares(lead).greeters.get(locked.pk, ZERO) if refund and plan else ZERO
        if refund and not user.is_owner_admin and _service_passed(locked):
            # Refunding it or forgiving it: either way the order stops counting it.
            raise PaymentError(
                "Only an Admin can refund a greeter whose service time has passed."
                if share > ZERO
                else "Only an Admin can take a greeter off the order once its service time"
                " has passed. Keep it instead."
            )
        if share > ZERO:
            try:
                back = _refund_greeter(plan, locked, share)
            except stripe.error.StripeError as exc:
                # Leave the block normally so what did go back stays recorded; nothing
                # is cancelled.
                failure = exc
        if failure is None:
            cancel_greeter(
                locked,
                user=user,
                refund=back,
                whole=False,
                keep=not refund,
                reason=reason,
                already_locked=True,
            )
    if failure is not None:
        raise failure
    return back


def _refund_greeter(plan, greeter, share: Decimal) -> Decimal:
    """Send an order-level greeter's share back from the order's own money, as its own
    journal line ("Refund: Greeter Ana Diaz"), and return what went back."""
    label = greeter_reference(greeter).replace(" \u00b7 ", " ")
    return refund_payment(
        plan,
        share,
        note=f"{label} cancelled",
        memo=f"Refund: {label}",
        order_only=True,
        greeter=greeter,
    )


@dataclass
class CancelResult:
    cancelled: list
    refunded: Decimal
    order_cancelled: bool


def cancel_trips(lead, trips, *, user, reason: str, covid: bool = False) -> CancelResult:
    """Cancel the chosen trips of a booked order and refund each one's share (APC-127).

    Every live trip chosen, with no no-show or late cancel on the order, is today's
    whole-order cancellation: everything refundable comes back in one refund and the order
    is lost. Otherwise each trip's share (`cancel_shares`)
    is refunded against that trip, and the order stays booked with the rest. A trip whose
    pickup has passed takes an Admin. A refund Stripe refuses raises before anything is
    cancelled (what did refund is on the books), as the order console always has. Each
    trip records ``reason`` (required, checked before any money moves) and ``covid``.

    The order's own greeters go with its last live trip, so no booked order is left with
    greeters and no trip: with the order (each its part of the one refund), or, when
    something chargeable keeps the order booked, each refunded its own share as its own
    line (`_refund_greeter`). One whose service time has passed takes an Admin."""
    from apps.leads.models import Lead
    from apps.reservations.greeters import ERR_INVOICED_CANCEL, invoiced_on

    _live_order_only(lead)
    if lead.status != Lead.Status.BOOKED:
        raise PaymentError("Only booked orders can be cancelled.")
    if not (reason or "").strip():
        raise PaymentError("Give a reason.")
    live = _live_trips(lead)
    wanted = {t.pk for t in trips}
    if not wanted:
        raise PaymentError("Pick at least one trip to cancel.")
    chosen = [t for t in live if t.pk in wanted]
    if len(chosen) != len(wanted):
        raise PaymentError("That trip isn't on this order, or is already cancelled.")
    now = timezone.now()
    if not user.is_owner_admin and any(
        t.pickup_passed_at is not None and t.pickup_passed_at <= now for t in chosen
    ):
        raise PaymentError("Only an Admin can cancel a trip whose pickup has passed.")
    # A no-show, a late cancel or a greeter cancelled with its money kept, left on the
    # order, is chargeable: the order isn't wholly cancelled, and its money is not
    # refunded with the rest.
    last = len(chosen) == len(live)
    whole = last and _goes_wholly(lead)
    # The order's own greeters go with its last live trip, each with its own share;
    # cancelling only some trips leaves them be.
    greeters = _live_greeters(lead) if last else []
    if not user.is_owner_admin and any(_service_passed(g, now) for g in greeters):
        raise PaymentError("Only an Admin can cancel a greeter whose service time has passed.")
    # A greeter on a billing-account invoice keeps its line until the invoice is voided:
    # refused here, before any money moves.
    label = invoiced_on(greeters) if greeters else None
    if label:
        raise PaymentError(ERR_INVOICED_CANCEL.format(label=label))
    plan = getattr(lead, "payment", None)
    refunded = Decimal("0.00")
    # What went back for each trip (and greeter), kept on it so a restore can charge it
    # back.
    back: dict[int, Decimal] = {}
    greeter_back: dict[int, Decimal] = {}
    if plan is not None:
        shares = cancel_shares(lead)
        if whole:
            refunded = refund_payment(plan, refundable_total(plan))
            # One order-level refund: each trip's and greeter's part of it is its share,
            # never more between them than actually went back.
            left = refunded
            for trip in chosen:
                back[trip.pk] = min(shares.trips[trip.pk], left)
                left -= back[trip.pk]
            for greeter in greeters:
                greeter_back[greeter.pk] = min(shares.greeters[greeter.pk], left)
                left -= greeter_back[greeter.pk]
        else:
            for trip in chosen:
                if shares.trips[trip.pk] > Decimal("0.00"):
                    back[trip.pk] = refund_payment(plan, shares.trips[trip.pk], reservation=trip)
                    refunded += back[trip.pk]
    failure = None
    # The greeters' rows stay locked from their refunds until they are cancelled, as
    # `cancel_order_greeter` locks one: a greeter cancelled on its own meanwhile is
    # skipped, and one being cancelled on its own waits and then finds it cancelled, so
    # no greeter is ever refunded twice.
    with transaction.atomic():
        locked = _lock_live_greeters(greeters)
        if plan is not None and not whole:
            for greeter in locked:
                share = shares.greeters.get(greeter.pk, ZERO)
                if share <= ZERO:
                    continue
                try:
                    greeter_back[greeter.pk] = _refund_greeter(plan, greeter, share)
                except stripe.error.StripeError as exc:
                    # Leave the block normally so what did go back stays recorded;
                    # nothing is cancelled.
                    failure = exc
                    break
                refunded += greeter_back[greeter.pk]
        if failure is None:
            _cancel(
                lead,
                chosen,
                whole=whole,
                last=last,
                reason=reason,
                covid=covid,
                user=user,
                refunded=back,
                greeters=locked,
                greeter_refunds=greeter_back,
            )
    if failure is not None:
        raise failure
    return CancelResult(cancelled=chosen, refunded=refunded, order_cancelled=whole)


def _lock_live_greeters(greeters) -> list:
    """`greeters`, locked (`select_for_update`) and read afresh, less any cancelled or
    reversed since they were read, in their given order. The caller holds a transaction."""
    from apps.reservations.models import Greeter

    rows = {
        g.pk: g for g in Greeter.objects.select_for_update().filter(pk__in=[g.pk for g in greeters])
    }
    reversed_ = Reservation.RevenueStatus.REVERSED
    return [
        rows[g.pk]
        for g in greeters
        if g.pk in rows
        and rows[g.pk].cancelled_at is None
        and rows[g.pk].revenue_status != reversed_
    ]


# The lost reason of an order lost by cancelling its every trip: what tells Restore trip
# the order books again, rather than a lead someone marked lost.
WHOLE_CANCEL_REASON = "Cancelled"


def _cancel(
    lead,
    trips,
    *,
    whole: bool,
    reason: str,
    covid: bool = False,
    user=None,
    refunded: dict[int, Decimal] | None = None,
    greeters: list | None = None,
    greeter_refunds: dict[int, Decimal] | None = None,
    last: bool = False,
) -> None:
    """Cancel these trips once their money is back: status Cancelled (with the reason, who
    and when, through `record_cancellation`) and revenue reversed, any coverage let go,
    their queued messages withdrawn, `trip_cancelled` each.
    ``last`` (they are the order's last live trips) also cancels its live order-level
    greeters (``greeters``: the ones the caller checked and refunded, else the order's
    live ones read here; ``greeter_refunds`` is what went back for each, by pk), in the
    same transaction as the trips and stamped with the same moment, so Restore trip finds
    them.
    ``whole`` (the order goes with them) implies ``last``, and also loses the order,
    withdraws every queued message and emits `order_cancelled`, so the seeded Order
    cancelled message goes out.
    ``refunded`` is what went back for each trip (by pk), stamped on it with whether it
    was a share of the order's one refund (``whole``) or refunds against the trip.

    The events come last, after every write, because a message due now goes out on
    commit, which outside a transaction is right here."""
    from apps.dispatch import services as dispatch_services
    from apps.leads.models import Lead
    from apps.reservations.greeters import GreeterRefused, cancel_greeter
    from apps.reservations.models import Reservation
    from apps.reservations.services import record_cancellation

    pks = [t.pk for t in trips]
    # One moment for the trips and the greeters that go with them.
    now = timezone.now()
    with transaction.atomic():
        for trip in trips:
            # emit=False: the `trip_cancelled` events below are this function's, sent once
            # every write is done. The status write also reports the cancel to GNet.
            record_cancellation(
                trip,
                Reservation.TripStatus.CANCELLED,
                reason=reason,
                covid=covid,
                user=user,
                emit=False,
                at=now,
            )
            trip.revenue_status = Reservation.RevenueStatus.REVERSED
            trip.cancel_refund = (refunded or {}).get(trip.pk, ZERO)
            trip.cancel_refund_whole = whole and trip.cancel_refund > ZERO
            trip.save(
                update_fields=[
                    "revenue_status",
                    "cancel_refund",
                    "cancel_refund_whole",
                    "updated_at",
                ]
            )
        if whole or last:
            for greeter in _live_greeters(lead) if greeters is None else greeters:
                refund = (greeter_refunds or {}).get(greeter.pk, ZERO)
                try:
                    cancel_greeter(
                        greeter, user=user, refund=refund, whole=True, reason=reason, at=now
                    )
                except GreeterRefused:
                    # Cancelled on its own a moment ago: its own cancel stands.
                    continue
    # Cancelled trips drop off the dispatch board, so any affiliate offer still open on
    # them would be unreachable — pull it here while we still know the trip died.
    dispatch_services.release_trips(
        lead.reservations.all() if whole else lead.reservations.filter(pk__in=pks),
        note="Order cancelled" if whole else "Trip cancelled",
    )
    from . import holds

    if not holds.held_trips(lead):
        _release_cleaning_hold(lead)
    if whole:
        lead.status = Lead.Status.LOST
        lead.lost_reason = WHOLE_CANCEL_REASON
        lead.has_alert = False
        lead.save(update_fields=["status", "lost_reason", "has_alert", "updated_at"])
        _close_plan(lead)
        events.cancel(lead, triggers=events.EVERY)
    else:
        for trip in trips:
            events.cancel(lead, triggers=events.EVERY, reservation=trip)
    for trip in Reservation.objects.filter(pk__in=pks).select_related("lead"):
        events.emit("trip_cancelled", lead, trip)
    if whole:
        events.emit("order_cancelled", lead)


def _close_plan(lead) -> None:
    """A wholly cancelled order owes nothing: no balance stays scheduled for the cron to
    charge the card still on file (a reopened order books again through a new payment,
    which schedules it afresh). With every dollar back, no deposit stands paid either."""
    plan = getattr(lead, "payment", None)
    if plan is None:
        return
    fields = ["updated_at"]
    if plan.balance_status != PaymentPlan.BalanceStatus.NA:
        plan.balance_status = PaymentPlan.BalanceStatus.NA
        fields.append("balance_status")
    nothing_held = ledger.order_balances(lead)["collected"] <= ZERO
    if nothing_held and plan.deposit_status == PaymentPlan.DepositStatus.PAID:
        plan.deposit_status = PaymentPlan.DepositStatus.REQUESTED
        fields.append("deposit_status")
    if len(fields) > 1:
        plan.save(update_fields=fields)


def _release_cleaning_hold(lead) -> None:
    """Let the order's cleaning hold go (APC-95): nothing is left for it to cover. A release
    Stripe refuses is logged, never raised, so it can't undo a cancel whose money is already
    back; the hourly `cleaning-holds` sweep releases it on its next run."""
    from . import holds

    try:
        holds.release_hold(lead, reason="order cancelled")
    except PaymentError:
        logger.exception("cleaning hold: release for lead %s failed on cancel", lead.pk)


def cancel_booked_order(lead, *, reason: str = "Order cancelled", user=None) -> list:
    """Cancel a booked order once its money is back: every live trip and order-level
    greeter, no permission check (the console's whole-order path and the tests). An order
    whose only live lines are greeters is cancelled too. Returns the trips cancelled."""
    live = _live_trips(lead)
    if live or _live_greeters(lead):
        _cancel(lead, live, whole=True, reason=reason, user=user)
    return live


# --- restore a cancelled trip (the reverse of cancel & refund) ------------------------------


class TripNotCancelled(PaymentError):
    """The trip is not, or is no longer, plainly cancelled: there is nothing to restore."""


@dataclass(frozen=True)
class RestoreQuote:
    """What restoring a cancelled trip (and the greeters coming back with it) charges back.
    ``refunded`` went back to the customer when they were cancelled; ``amount`` is that,
    capped at what the restored trip, greeters and their order would owe (``order_owes``);
    ``kind`` is the charge that puts the money back where the refunds took it out.
    ``trip_amount`` is the trip's own part of ``amount``, and ``trip_owes`` what the order
    would owe with the trip alone restored (below zero when it holds more): with each
    greeter's refund and price, what the dialog needs to work out the amount for any
    greeters ticked (`restore_options`)."""

    refunded: Decimal
    amount: Decimal
    order_owes: Decimal
    kind: str
    can_charge: bool
    card: str
    trip_amount: Decimal = ZERO
    trip_owes: Decimal = ZERO


@dataclass
class RestoreResult:
    trip: Reservation
    charged: Decimal
    owed: Decimal
    order_rebooked: bool
    card: str = ""
    greeters: list = field(default_factory=list)


def _cancelled_whole(lead) -> bool:
    """Lost by cancelling its every trip (`_cancel`), not a lead someone marked lost."""
    return lead.status == lead.Status.LOST and lead.lost_reason == WHOLE_CANCEL_REASON


def _restorable(lead, trip, user) -> None:
    """Refuse, saying why, a trip this user may not restore. A trip that is simply not
    cancelled raises `TripNotCancelled` (the second of two presses finds it restored)."""
    from apps.dispatch.models import FarmInRequest
    from apps.dispatch.selectors import CANCELLED_STATUSES

    _live_order_only(lead)
    if not user.has_payments_access:
        raise PaymentError("Restoring a trip takes payments access.")
    if trip is None or trip.lead_id != lead.pk or trip.trip_status not in CANCELLED_STATUSES:
        raise TripNotCancelled("This trip is not cancelled.")
    if trip.trip_status != Reservation.TripStatus.CANCELLED:
        raise PaymentError(
            "A no-show or late cancel is chargeable and keeps its money: it can't be restored."
        )
    if lead.is_closed and not _cancelled_whole(lead):
        raise PaymentError(
            f"This order is {lead.get_status_display().lower()}, not cancelled. "
            "Reopen it first, then restore the trip."
        )
    if lead.status in (lead.Status.DRAFT, lead.Status.ENGAGED):
        raise PaymentError(
            "A trip can't be restored while the order is a draft or its deposit is on hold."
        )
    if trip.recognized_at is not None:
        # It ran and was earned before it was cancelled: its recognition is on the books
        # and its coverage is gone, and Unassigned would say neither.
        raise PaymentError(
            "This trip's revenue was already booked before it was cancelled, so it can't be"
            " restored. Add it as a new trip."
        )
    farm_in = (
        FarmInRequest.objects.filter(reservation_id=trip.pk).values_list("status", flat=True)
    ).first()
    if farm_in == FarmInRequest.Status.CANCELED:
        raise PaymentError(
            "The requester cancelled this trip on GNet. It can only come back as a new"
            " request from them."
        )
    if farm_in is not None:
        raise PaymentError(
            "GNet was told this trip is cancelled, and nothing takes that back. Ask the"
            " requester to send it again."
        )
    passed = trip.pickup_passed_at
    if not user.is_owner_admin and passed is not None and passed <= timezone.now():
        raise PaymentError("Only an Admin can restore a trip whose pickup has passed.")


def _saved_card(plan) -> bool:
    return plan is not None and bool(plan.stripe_payment_method_id and plan.stripe_customer_id)


def _greeters_cancelled_with(lead, trip) -> list:
    """The order's own greeters cancelled in the same step as `trip` (`_cancel` stamps them
    with the trip's moment), in pickup order: the ones Restore trip may bring back with it.
    A trip's own greeter is part of the trip and comes back with it, so it is never one."""
    from apps.reservations.models import Greeter

    from . import trip_money

    if trip.cancelled_at is None:
        return []
    rows = Greeter.objects.filter(
        lead=lead, reservation__isnull=True, cancelled_at=trip.cancelled_at
    )
    return sorted(rows, key=trip_money._when)


ERR_NOT_WITH_TRIP = "That greeter wasn't cancelled with this trip, so it can't come back with it."
# A greeter whose revenue was booked before its cancellation stays cancelled, as such a trip
# does (`_restorable`): its refund went to Refunds, and nothing would book it back.
ERR_REVENUE_BOOKED = "This greeter's revenue was already booked. Add the greeter again instead."


def _restoring_greeters(lead, trip, greeter_ids) -> list:
    """The greeters named in ``greeter_ids`` (pks), each one cancelled with `trip`; any
    other is refused, saying so, as is one whose revenue was booked before it was
    cancelled."""
    wanted = set(greeter_ids)
    if not wanted:
        return []
    found = [g for g in _greeters_cancelled_with(lead, trip) if g.pk in wanted]
    if len(found) != len(wanted):
        raise PaymentError(ERR_NOT_WITH_TRIP)
    if any(g.recognized_at is not None for g in found):
        raise PaymentError(ERR_REVENUE_BOOKED)
    return found


def restore_quote(lead, trip, greeters=()) -> RestoreQuote:
    """What restoring `trip` (with `greeters`, the order's own greeters cancelled with it)
    would charge back, for the dialog and for the charge itself.

    What was refunded at its cancellation is what `cancel_trips` stamped on it
    (`cancel_refund`): the refunds made against the trip, or its share of the one refund
    of a whole-order cancellation. It is capped at what the order would then owe in all, so
    money that has come in since is never charged a second time, and at the trip's own
    price, so a trip repriced down while cancelled never charges back more than it is now
    worth, even when a sibling's overtime leaves the order owing more. The order's own
    total is the cap, not the trip's share of it: money the order holds beyond the booked
    totals can sit against this trip's hole, and the refund is still owed.

    The charge-back goes in where the refund came out, which is what keeps the allocation
    as it was: refunds against the trip left its own money short, so a trip charge fills
    it; an order-level refund emptied the order's prepaid money, so order money (a
    balance charge) refills it. Only a booked (or wholly cancelled) card order with a
    saved card can be charged.

    Each greeter adds what its cancellation refunded (`cancel_refund`), capped likewise
    at its own price and at what the order would owe with it back, after the trip's own
    part. A greeter's refund always came out of the order's money, so once any of it is
    charged back the one charge is order money (a balance charge): the trip's part of it
    then fills the trip's hole from the order's money (`trip_money`), and the greeter's is
    never booked against the trip."""
    from . import receipts

    plan = getattr(lead, "payment", None)
    trip_refund = Decimal(trip.cancel_refund or 0)
    greeter_refund = sum((Decimal(g.cancel_refund or 0) for g in greeters), ZERO)
    refunded = trip_refund + greeter_refund
    kind = Charge.Kind.BALANCE if trip.cancel_refund_whole else Charge.Kind.TRIP
    amount = order_owes = trip_amount = trip_owes = ZERO
    if plan is not None and refunded > ZERO:
        total = Decimal(lead.quote_total)
        if trip.revenue_status == Reservation.RevenueStatus.REVERSED:
            total += trip.line_total  # `quote_total` leaves a reversed trip out
        paid = ledger.order_balances(lead)["collected"] + lead.paid_outside_amount
        trip_owes = total - paid
        trip_amount = max(min(trip_refund, trip_owes, trip.line_total), ZERO)
        # `quote_total` leaves a refunded greeter out too: each comes back at its price.
        prices = sum((g.total for g in greeters), ZERO)
        order_owes = max(trip_owes + prices, ZERO)
        greeter_amount = max(min(greeter_refund, order_owes - trip_amount, prices), ZERO)
        amount = trip_amount + greeter_amount
        if greeter_amount > ZERO:
            kind = Charge.Kind.BALANCE
    booked = lead.status == lead.Status.BOOKED or _cancelled_whole(lead)
    card = ""
    if _saved_card(plan):
        card = "the card on file"
        if plan.card_last4:
            card = f"{receipts.card_brand(plan.card_brand)} ending {plan.card_last4}"
    return RestoreQuote(
        refunded=refunded,
        amount=amount,
        order_owes=order_owes,
        kind=kind,
        can_charge=amount > ZERO and booked and not lead.on_account and _saved_card(plan),
        card=card,
        trip_amount=trip_amount,
        trip_owes=trip_owes,
    )


def _uncharged_note(lead, quote: RestoreQuote) -> str:
    """Why the dialog offers no card charge for money the cancellation refunded, and how
    it is collected instead. Blank when the card can be charged or nothing is owed."""
    if quote.can_charge or quote.amount <= ZERO:
        return ""
    if lead.on_account:
        return "This order is billed to an account, so it is invoiced, never charged."
    if lead.status in (lead.Status.NEW, lead.Status.QUOTED):
        return "This order is a quote again: nothing is charged until it books."
    return "No card is saved on this order: send the payment link to collect it."


def restore_options(lead, user, trips=None) -> dict[int, dict]:
    """The Restore trip button's facts for each cancelled trip this user may restore, by
    reservation pk: what its cancellation refunded (capped, `restore_quote`), whether the
    saved card can take it now (else why not, `note`), and whether restoring books a
    wholly cancelled order again. Empty for a user without payments access. ``trips``
    narrows it to those (the page's own, already loaded).

    ``greeters`` lists the order's own greeters cancelled with the trip, which the dialog
    offers ticked, except one whose revenue was booked (``blocked`` says why), which it
    offers unticked and disabled: ``amount`` and ``can_charge`` are for every other one of
    them coming back, and ``trip_amount``, ``trip_owes`` and each greeter's ``refund`` and
    ``total`` let the dialog work out the amount for the ones left ticked, as
    `restore_quote` does. Fewer
    ticked never charge more, so a card that can't take every one can't take fewer."""
    if not user.has_payments_access or lead.imported_history:
        return {}
    rows = {}
    for trip in lead.reservations.all() if trips is None else trips:
        if trip.trip_status != Reservation.TripStatus.CANCELLED:
            continue
        try:
            _restorable(lead, trip, user)
        except PaymentError:
            continue
        greeters = _greeters_cancelled_with(lead, trip)
        # One whose revenue was booked is listed, but never comes back or is charged for.
        quote = restore_quote(lead, trip, [g for g in greeters if g.recognized_at is None])
        rows[trip.pk] = {
            "reference": trip.reference,
            "amount": f"{quote.amount:.2f}",
            "can_charge": quote.can_charge,
            "card": quote.card if quote.can_charge else "",
            "note": _uncharged_note(lead, quote),
            "rebooks": lead.status == lead.Status.LOST,
            "trip_amount": f"{quote.trip_amount:.2f}",
            "trip_owes": f"{quote.trip_owes:.2f}",
            "greeters": [
                {
                    "pk": g.pk,
                    "reference": greeter_reference(g),
                    "when": _greeter_when(g),
                    "refund": f"{Decimal(g.cancel_refund or 0):.2f}",
                    "total": f"{g.total:.2f}",
                    "blocked": ERR_REVENUE_BOOKED if g.recognized_at is not None else "",
                }
                for g in greeters
            ],
        }
    return rows


def attach_restore(lead, reservations, user) -> None:
    """Hang `restore_json` on each of the page's trips: the Restore trip dialog's facts
    (`restore_options`) as a JSON string for the button's attribute, blank where there is
    no button. An order with no cancelled trip costs no query."""
    import json

    reservations = list(reservations)
    options = restore_options(lead, user, reservations)
    for trip in reservations:
        row = options.get(trip.pk)
        trip.restore_json = json.dumps(row) if row else ""


def restore_trip(
    lead, trip, *, user, charge: bool, greeter_ids: Collection[int] = ()
) -> RestoreResult:
    """Bring a cancelled trip back, and with ``charge`` take back what its cancellation
    refunded (`restore_quote`) from the saved card first.

    ``greeter_ids`` names order-level greeters cancelled in the same step as the trip
    (`_greeters_cancelled_with`); any other is refused before anything moves. They come
    back with it and follow its choice: their refunds are charged back in the same charge,
    or left owed with the trip's.

    The charge comes first, as `cancel_trips` refunds first: a decline, or Stripe not
    answering, raises `PaymentError` with nothing restored. Then the trip is restored
    (`_restore`), the payment is reconciled through `record_payment` like every other
    off-session charge, and the order's plan, tasks and messages follow
    (`_after_restore`). Without ``charge`` nothing is sent to Stripe: the money simply
    shows as owed again, for Charge card, a payment link or the balance run to collect.

    Two presses at once charge once (the second re-sends the first one's attempt under
    its idempotency key, chosen under the plan's row lock as `_balance_attempt` does)
    and restore once (`record_restoration` locks the trip; the loser gets
    `TripNotCancelled`). A charge that landed while the restore itself failed is
    recorded on the order, so pressing Restore again finds nothing left to charge."""
    from apps.leads.models import Lead

    lead = Lead.objects.get(pk=lead.pk)
    trip = lead.reservations.filter(pk=trip.pk).first()
    _restorable(lead, trip, user)
    greeters = _restoring_greeters(lead, trip, greeter_ids)
    plan = getattr(lead, "payment", None)
    quote = restore_quote(lead, trip, greeters)
    attempt = intent = None
    if charge:
        if not (lead.status == Lead.Status.BOOKED or _cancelled_whole(lead)):
            raise PaymentError(
                "Only a booked order's card is charged. Restore the trip without charging."
            )
        _card_order_only(lead)
        if quote.amount <= ZERO:
            raise PaymentError(
                "Nothing refunded for this trip is owed now, so there is nothing to charge."
            )
        if not _saved_card(plan):
            raise PaymentError("No card on file. Restore without charging and send a payment link.")
        attempt, intent = _charge_back(plan, trip, greeters)
    try:
        rebooked, resync = _restore(lead, trip, user=user, greeters=greeters)
    except TripNotCancelled:
        if intent is not None:
            # The other press restored it; the one charge they share is recorded either way.
            record_payment(plan, intent.id, kind=attempt.kind, intent=intent)
        raise
    except Exception as exc:
        if intent is None:
            raise
        logger.exception("restore: trip %s charged but not restored", trip.pk)
        record_payment(plan, intent.id, kind=attempt.kind, intent=intent)
        raise PaymentError(
            f"The card was charged ${attempt.amount:,.2f} but the trip could not be restored."
            " Press Restore again: the card is not charged twice."
        ) from exc
    charged = ZERO
    if intent is not None:
        charged = Decimal(record_payment(plan, intent.id, kind=attempt.kind, intent=intent).amount)
    owed_again = max(quote.amount - charged, ZERO)
    _after_restore(lead, trip, rebooked=rebooked, resync=resync, uncollected=owed_again)
    return RestoreResult(
        trip=trip,
        charged=charged,
        owed=owed_again,
        order_rebooked=rebooked,
        card=quote.card,
        greeters=greeters,
    )


def _charge_back(plan: PaymentPlan, trip, greeters=()) -> tuple[Charge, object]:
    """Charge the saved card off-session for what `trip`'s cancellation refunded (and that
    of the `greeters` coming back with it), and return (the attempt, Stripe's succeeded
    intent). Nothing is reconciled here: the caller restores the trip first, so
    `record_payment` reads the order as restored.

    The attempt is chosen under a lock on the plan (the `_balance_attempt` pattern), with
    the amount worked out again under it: a second press, or a retry after a timeout,
    finds the PENDING attempt and re-sends it under its own idempotency key, so Stripe
    replays the first answer instead of charging again. Other off-session charges still
    in flight count as collected. A decline marks the attempt FAILED and raises; it fails
    no balance and raises no alert, since nothing was restored and the person who pressed
    Restore is reading the reason."""
    from . import trip_money

    prefix = f"plan{plan.pk}-restore-res{trip.pk}-"
    with transaction.atomic():
        locked = PaymentPlan.objects.select_for_update().get(pk=plan.pk)
        trip = Reservation.objects.get(pk=trip.pk)
        if trip.trip_status != Reservation.TripStatus.CANCELLED:
            raise TripNotCancelled("This trip was just restored.")
        quote = restore_quote(
            locked.lead, trip, _restoring_greeters(locked.lead, trip, [g.pk for g in greeters])
        )
        in_flight = list(
            locked.charges.filter(
                kind__in=(Charge.Kind.BALANCE, Charge.Kind.TRIP, Charge.Kind.FINAL),
                status=Charge.Status.PENDING,
                stripe_client_secret="",
            ).order_by("pk")
        )
        attempt = next(
            (
                c
                for c in in_flight
                if c.idempotency_key.startswith(prefix)
                and c.kind == quote.kind
                and Decimal(c.amount) == quote.amount
            ),
            None,
        )
        others = sum((Decimal(c.amount) for c in in_flight if c is not attempt), ZERO)
        if quote.amount <= ZERO or quote.amount > quote.order_owes - others:
            if others:
                raise PaymentError(IN_FLIGHT)
            raise PaymentError(
                "Nothing refunded for this trip is owed now, so there is nothing to charge."
            )
        if not _saved_card(locked):
            raise PaymentError("No card on file. Restore without charging and send a payment link.")
        if attempt is None:
            is_trip = quote.kind == Charge.Kind.TRIP
            tries = locked.charges.filter(idempotency_key__startswith=prefix).count()
            attempt = locked.record_charge(
                kind=quote.kind,
                amount=quote.amount,
                reservation=trip if is_trip else None,
                note=(
                    f"Trip restored ({trip.reference})"
                    + (" with its greeters" if len(greeters) > 1 else "")
                    + (" with its greeter" if len(greeters) == 1 else "")
                )[:255],
                idempotency_key=f"{prefix}{tries + 1}",
                receipt_lines=trip_money.charge_lines(trip, quote.amount) if is_trip else [],
            )
    metadata = {
        "lead_id": str(plan.lead_id),
        "kind": Charge.Kind(attempt.kind).value,
        "charge_id": str(attempt.pk),
        # Tells the failed-payment webhook this is no balance failing (`_balance_failed`).
        "restore_trip": str(trip.pk),
    }
    if attempt.reservation_id:
        metadata["reservation_id"] = str(attempt.reservation_id)
    try:
        intent = _stripe().PaymentIntent.create(
            amount=_cents(attempt.amount),
            currency="usd",
            customer=locked.stripe_customer_id,
            payment_method=locked.stripe_payment_method_id,
            allowed_payment_method_types=["card"],
            off_session=True,
            confirm=True,
            metadata=metadata,
            idempotency_key=attempt.idempotency_key,
        )
    except (stripe.error.CardError, stripe.error.InvalidRequestError) as exc:
        # The card said no, or the saved card is gone: nothing moved, nothing is restored.
        reason = (getattr(exc, "user_message", None) or str(exc))[:255]
        attempt.status = Charge.Status.FAILED
        attempt.failure_reason = reason
        attempt.stripe_payment_intent_id = (
            declined_intent_id(exc) or attempt.stripe_payment_intent_id
        )
        attempt.save(
            update_fields=["status", "failure_reason", "stripe_payment_intent_id", "updated_at"]
        )
        raise PaymentError(f"{reason} The trip was not restored.") from exc
    except stripe.error.StripeError as exc:
        # No answer: the attempt stays PENDING, and the next press re-sends it under the
        # same key, so a charge Stripe did make is found rather than made twice.
        raise PaymentError(
            "Stripe didn't answer, so the trip was not restored. Try again: the card is"
            " never charged twice for one restore."
        ) from exc
    if attempt.stripe_payment_intent_id != intent.id:
        attempt.stripe_payment_intent_id = intent.id
        attempt.save(update_fields=["stripe_payment_intent_id", "updated_at"])
    if intent.status != "succeeded":
        # Left PENDING with its intent: `reconcile-payments` records it if it lands.
        raise PaymentError(
            f"The charge has not gone through ({intent.status}), so the trip was not restored."
        )
    return attempt, intent


def _restore(lead, trip, *, user, greeters=()) -> tuple[bool, bool]:
    """The restore itself, all or nothing: an order lost by cancelling every trip is
    Booked again, the trip returns to its not-yet-dispatched status with its cancel
    fields cleared (`record_restoration`, which raises for a trip no longer cancelled),
    its revenue is deferred again and its refund stamp spent. `_cancel` wrote no ledger
    entry of its own (the refund's entries are answered by the charge-back's capture),
    so there is none to undo. Each of `greeters` comes back too (`restore_greeter`),
    locked and checked still cancelled with the trip first: a greeter another trip's
    restore brought back a moment ago raises, so it never comes back, or is charged
    for, twice.

    When the cancellation was the whole order's, the plan's total is snapshotted afresh
    from the trips now live: the order books again as it stands, the way a reopened one
    does, so its deposit and balance are measured against what it is now worth.

    Returns (the order was rebooked, the plan's flags want syncing)."""
    from apps.leads.models import Lead
    from apps.reservations.greeters import restore_greeter
    from apps.reservations.models import Greeter
    from apps.reservations.services import record_restoration

    with transaction.atomic():
        cancelled_at = trip.cancelled_at
        rebooked = lead.status == Lead.Status.LOST
        if rebooked:
            lead.status = Lead.Status.BOOKED
            lead.lost_reason = ""
            lead.save(update_fields=["status", "lost_reason", "updated_at"])
        whole = trip.cancel_refund_whole
        try:
            record_restoration(trip, user=user)
        except ValueError as exc:
            raise TripNotCancelled("This trip was just restored.") from exc
        # After the trip's own lock: a second press of this restore is TripNotCancelled.
        locked = list(Greeter.objects.select_for_update().filter(pk__in=[g.pk for g in greeters]))
        if len(locked) != len(greeters) or any(
            g.cancelled_at is None or g.cancelled_at != cancelled_at for g in locked
        ):
            raise PaymentError(ERR_NOT_WITH_TRIP)
        trip.revenue_status = Reservation.RevenueStatus.DEFERRED
        trip.cancel_refund = ZERO
        trip.cancel_refund_whole = False
        trip.save(
            update_fields=["revenue_status", "cancel_refund", "cancel_refund_whole", "updated_at"]
        )
        for greeter in locked:
            restore_greeter(greeter)
        plan = getattr(lead, "payment", None)
        if plan is not None and (rebooked or whole):
            plan.snapshot_total()
    return rebooked, rebooked or whole


def _after_restore(lead, trip, *, rebooked: bool, resync: bool, uncollected: Decimal) -> None:
    """What follows a restored trip on its order, once any charge-back is on the books.

    The plan `_close_plan` closed is reopened by `sync_plan_from_collected`, from the
    money the order holds. A balance that stood paid, and whose money went back at the
    cancel without being charged back now, is scheduled again, so the balance run takes
    it on its date and not before (never for an order billed to an account). The trip's
    queued "cancelled" notices are withdrawn, its tasks apply again, and its messages
    and tasks are re-timed the way a newly added trip's are (`schedule_new_trips`)."""
    from apps.reservations import groups
    from apps.tasks import services as tasks

    from . import holds

    plan = getattr(lead, "payment", None)
    if plan is not None and lead.status == lead.Status.BOOKED:
        plan.refresh_from_db()
        if resync:
            sync_plan_from_collected(plan)
        if (
            uncollected > ZERO
            and not lead.on_account
            and plan.balance_status == PaymentPlan.BalanceStatus.PAID
            and remaining_balance(lead) > ZERO
        ):
            plan.balance_status = PaymentPlan.BalanceStatus.SCHEDULED
            plan.save(update_fields=["balance_status", "updated_at"])
    events.cancel(lead, triggers=["trip_cancelled"], reservation=trip)
    if rebooked:
        events.cancel(lead, triggers=["order_cancelled"])
    tasks.reopen_for_trips([trip], order_too=rebooked)
    groups.schedule_new_trips(lead)
    holds.after_restore(lead)


def expire_authorization(charge: Charge) -> Charge:
    """The issuer released a hold before APC confirmed the order (APC-26, Exception 1).

    Nobody is at fault and no money moved, so this is a *reversal of state, not of money*:
    no ledger entry, no refund. The order stops being engaged and becomes a live quote
    again, because the one thing the customer needs is a working way to book it a second
    time — with an explanation, which the deposit-hold-released message carries.
    """
    from apps.leads.models import Lead
    from apps.leads.services import compute_quote_expiry

    plan = charge.plan
    # The sweep's row was read before its Stripe round-trip, and `cancel_order` cancels the
    # intent *then* saves RELEASED — so a hold we released ourselves reads as `canceled` at
    # Stripe while this in-memory row still says AUTHORIZED. Re-read before believing it, or
    # the customer gets both "we cancelled your trip" and "your bank released the hold".
    charge.refresh_from_db()
    if charge.status != Charge.Status.AUTHORIZED:
        return charge

    charge.status = Charge.Status.EXPIRED
    charge.save(update_fields=["status", "updated_at"])
    # Only ever a downgrade from "we hold their money". A plan that is already PAID has a
    # separate captured deposit; a stale hold lapsing beside it must not reopen the ask.
    if plan.deposit_status != PaymentPlan.DepositStatus.PAID:
        plan.deposit_status = PaymentPlan.DepositStatus.REQUESTED
        plan.save(update_fields=["deposit_status", "updated_at"])

    lead = plan.lead
    lead.refresh_from_db()
    if lead.status == Lead.Status.ENGAGED:
        lead.status = Lead.Status.QUOTED
        # A quote that expired while we sat on it must not greet them with "expired" —
        # they did their part. Give it a fresh window to act in.
        lead.quote_expires_at = compute_quote_expiry(lead)
        lead.save(update_fields=["status", "quote_expires_at", "updated_at"])
        events.emit("deposit_hold_released", lead)

    Notification.notify(
        lead,
        Notification.Kind.AUTH_EXPIRED,
        title=f"Deposit hold released — {lead.quote_no}",
        detail=(
            f"${charge.amount:,.2f} was never captured and the bank has released it. "
            "The quote is live again and the customer has been asked to re-authorize."
        ),
    )
    return charge


def charge_saved_card(plan: PaymentPlan, amount) -> Charge:
    """Off-session charge of the card already on the plan. A second press while the first
    is still in flight re-sends that attempt (`_balance_attempt`), never a new charge."""
    _live_order_only(plan.lead)
    _card_order_only(plan.lead)
    amount = _owed_amount(plan, amount)
    if not plan.stripe_payment_method_id or not plan.stripe_customer_id:
        raise PaymentError("No card on file.")
    charge = _balance_attempt(plan, amount)
    try:
        intent = _stripe().PaymentIntent.create(
            amount=_cents(charge.amount),
            currency="usd",
            customer=plan.stripe_customer_id,
            payment_method=plan.stripe_payment_method_id,
            allowed_payment_method_types=["card"],
            off_session=True,
            confirm=True,
            metadata={
                "lead_id": str(plan.lead_id),
                # "balance", matching the Charge recorded above, and NOT the "admin" this
                # carried until 2026-09-19: `webhooks._SUCCESS_KINDS` has no entry for
                # that, so `payment_intent.succeeded` returned early and the safety net
                # skipped the event. Invisible while the inline reconcile below works,
                # and exactly the money nobody finds on the one occasion it doesn't.
                "kind": "balance",
                "charge_id": str(charge.pk),
            },
            idempotency_key=charge.idempotency_key,
        )
    except stripe.error.CardError as exc:
        return _record_failure(plan, charge, exc)
    charge.stripe_payment_intent_id = intent.id
    charge.save(update_fields=["stripe_payment_intent_id", "updated_at"])
    return record_payment(plan, intent.id)


# --- the historical final bill (APC-60) -------------------------------------------------
# Nothing creates a FINAL charge since APC-101 (trips are charged on their own); an intent
# still in flight at deploy time reconciles through `record_payment` → `_post_final`.


def _post_final(plan: PaymentPlan, charge: Charge, payment_intent_id: str) -> None:
    """Split a final bill: the balance part posts exactly as a balance payment does, and
    the overtime goes straight to Recognized Revenue — base and gratuity as two lines,
    the way trip gratuity is revenue too. The trip has run, so nothing is deferred."""
    overtime = Decimal(charge.overtime_amount)
    gratuity = Decimal(charge.overtime_gratuity)
    balance_part = Decimal(charge.amount) - overtime
    if balance_part > ZERO:
        ledger.post_capture(
            lead=plan.lead,
            amount=balance_part,
            kind=JournalEntry.Kind.BALANCE_CAPTURED,
            idempotency_key=f"capture-charge{charge.pk}",
            charge=charge,
            stripe_ref=payment_intent_id,
            memo="Balance captured (final bill)",
        )
    if overtime > ZERO:
        lines = [
            (Account.CASH, overtime, ZERO),
            (Account.RECOGNIZED_REVENUE, ZERO, overtime - gratuity),
        ]
        if gratuity > ZERO:
            lines.append((Account.RECOGNIZED_REVENUE, ZERO, gratuity))
        ledger.post_entry(
            lead=plan.lead,
            kind=JournalEntry.Kind.OVERTIME_CAPTURED,
            lines=lines,
            idempotency_key=f"overtime-charge{charge.pk}",
            charge=charge,
            source=JournalEntry.Source.STRIPE,
            stripe_ref=payment_intent_id,
            memo="Overtime (final bill)",
        )


def _close_overtime_invoiced(lead, *, reservation_id: int | None = None) -> None:
    """Overtime is collected: a trip's charge closes that trip's task (APC-101); a historical
    final bill closed every trip's."""
    from apps.tasks import services as tasks
    from apps.tasks.models import Task

    tasks_qs = Task.objects.filter(lead=lead, kind="overtime_invoiced", status__in=Task.UNRESOLVED)
    if reservation_id is not None:
        tasks_qs = tasks_qs.filter(reservation_id=reservation_id)
    for task in tasks_qs:
        try:
            tasks.complete(task)
        except tasks.TaskError:
            continue


def declined_intent_id(exc: Exception) -> str:
    """The PaymentIntent a confirm-time decline names (`error.payment_intent`), or "".

    Stored on the failed row so the `payment_intent.payment_failed` webhook for the same
    decline finds it and raises no second alert (PAY-14)."""
    intent = getattr(getattr(exc, "error", None), "payment_intent", None)
    if isinstance(intent, dict):
        return intent.get("id") or ""
    return getattr(intent, "id", None) or ""


STAFF_CHARGE_FAILURE = (
    "The saved card could not be charged. Replace the card or send a payment link."
)


def staff_reason(exc: Exception, generic: str = STAFF_CHARGE_FAILURE) -> str:
    """What staff read for a failed off-session charge: a card error keeps Stripe's decline
    message ("Your card was declined."); anything else (a missing payment method, a bad
    request) is Stripe's developer text, so staff get one plain sentence. The raw text stays
    on `Charge.failure_reason` for support."""
    if isinstance(exc, stripe.error.CardError):
        message = getattr(exc, "user_message", None)
        if message:
            return message[:255]
    return generic


def _record_failure(plan: PaymentPlan, charge: Charge, exc: Exception) -> Charge:
    reason = (getattr(exc, "user_message", None) or str(exc))[:255]
    staff = staff_reason(exc)
    charge.status = Charge.Status.FAILED
    charge.failure_reason = reason
    charge.stripe_payment_intent_id = declined_intent_id(exc) or charge.stripe_payment_intent_id
    charge.save(
        update_fields=["status", "failure_reason", "stripe_payment_intent_id", "updated_at"]
    )

    plan.balance_status = PaymentPlan.BalanceStatus.FAILED
    plan.fail_reason = staff
    plan.save(update_fields=["balance_status", "fail_reason", "updated_at"])

    lead = plan.lead
    lead.has_alert = True
    lead.save(update_fields=["has_alert", "updated_at"])
    Notification.notify(
        lead, Notification.Kind.BALANCE_FAILED, title="Balance charge failed", detail=staff
    )
    return charge


# --- the pay link --------------------------------------------------------------------


def send_terms_link(lead, *, base_url: str, sender_name: str) -> str:
    """APC-93 — send a staff or phone booking the link to accept the T&Cs (a Podium text
    preferred, else an email), recorded on the conversation. Returns the channel used.
    The wording is the "Terms link" message row's (CLIENT COPY PENDING, APC-27).
    """
    from apps.leads import services as lead_services

    _live_order_only(lead)
    if not outbound.enabled():
        raise PaymentError(outbound.OFF_MESSAGE)
    if lead.status != lead.Status.BOOKED:
        raise PaymentError("Only a booked order needs the terms link.")
    if lead.accepted_terms_at is not None:
        raise PaymentError("The customer has already accepted the terms.")
    _link_sendable(lead)
    link = lead_services.make_terms_page_url(lead, base_url=base_url)
    channel, _ = _send_link(lead, "send_terms_link", {"terms_link": link}, sender_name=sender_name)
    lead_services.extend_link(lead)  # the terms page opens on the same link
    return channel


def _link_sendable(lead) -> None:
    """The customer's link goes out again after it has expired only while the order still
    owes money (`leads.services.link_send_refusal`)."""
    from apps.leads import services as lead_services

    if refusal := lead_services.link_send_refusal(lead):
        raise PaymentError(refusal)


def _reach(key: str, lead):
    """Who a link goes to (the row's recipients on this order, APC-129) and the channel its
    first person gets it on: text when they have a mobile, email otherwise."""
    from apps.messaging import sender

    people = sender.resolve_for(key, lead)
    for person in people:
        if person.phone and "sms" in person.channels:
            return "sms", person, people
        if person.email and "email" in person.channels:
            return "email", person, people
    raise PaymentError("No phone or email on file for this contact.")


def _send_link(lead, key: str, values: dict, *, sender_name: str) -> tuple[str, list[str]]:
    """Send message row ``key`` (a link) to the people it lists; returns the channel the
    first of them got it on and what a text that failed first said (see
    `_send_to_customer`)."""
    from apps.messaging import sender

    channel, person, _ = _reach(key, lead)
    body = sender.podium_text(key, lead, person, channel, extra_ctx=values)
    return _send_to_customer(
        lead, key=key, body=body, values=values, channel=channel, sender_name=sender_name
    )


def _send_to_customer(lead, *, key, body, values, channel, sender_name) -> tuple[str, list[str]]:
    """The row ``key`` (which renders as ``body``) to each person the row lists, texted
    through Podium when they have a mobile and emailed through our own mail otherwise,
    recorded as outbound on the order contact's conversation. Returns the channel that
    reached them (the first person's) and the reasons of any text that failed.

    A text that fails is followed by an email to whoever on the row has one (the channel
    returned is then ``"email"``). A send that reaches nobody raises `PodiumAPIError` with
    the reasons, for the caller to report as the gateway failure it is."""
    from apps.integrations.podium import PodiumAPIError
    from apps.messaging import sender
    from apps.messaging import services as messaging_services
    from apps.messaging.models import Delivery, Message

    result = sender.send_now(key, lead, extra_ctx=values, text_first=True)
    errors = list(result.errors)
    if not result.sent and any(
        d.channel == "sms" and d.status == Delivery.Status.FAILED for d in result.deliveries
    ):
        # Texting failed: try the people on the row who have an email, in the same click.
        result = sender.send_now(key, lead, extra_ctx=values, channels={"email"})
        if result.sent:
            channel = "email"
        errors.extend(e for e in result.errors if e not in errors)
    if not result.sent:
        raise PodiumAPIError("; ".join(errors) or "The message was not sent.")
    # Only a text has a Podium message id; an email's is our own mail's.
    uid = next(
        (
            d.provider_id
            for d in result.deliveries
            if d.status == Delivery.Status.SENT and d.channel == "sms"
        ),
        "",
    )
    messaging_services.record_outbound(
        messaging_services.conversation_for(lead.contact),
        channel=Message.Channel.SMS if channel == "sms" else Message.Channel.EMAIL,
        body=body,
        podium_message_uid=uid,
        sender_name=sender_name,
    )
    return channel, errors


@dataclass(frozen=True)
class PayLinkResult:
    """A pay link that reached the customer: the channel it went on, the link itself (for
    the office to copy), and what a text that failed before the email said."""

    channel: str
    link: str
    errors: list[str]


class PayLinkNotSent(PaymentError):
    """The pay link reached nobody. Carries ``link`` so the office can still hand it over,
    ``errors`` (what each channel said) and ``texting_not_connected`` (no Podium credential
    is stored, so no text can go)."""

    def __init__(self, message: str, *, link: str, errors: list[str], texting_not_connected: bool):
        super().__init__(message)
        self.link = link
        self.errors = errors
        self.texting_not_connected = texting_not_connected


def send_pay_link(lead, *, base_url: str, sender_name: str) -> PayLinkResult:
    """Send the customer their pay-page link — a Podium text preferred, else an email (also
    when the text fails) — and record it on the conversation. Returns the channel used and
    the link. The page itself decides
    what's owed (deposit, balance or the final bill); the wording is the "Payment link"
    message row's.

    An order with no payment plan yet (a New order, spec 2026-12-04 §5.5) gets one first,
    so the pay page has a deposit to collect. Refused on a draft, a lost order and an order
    with no plan and nothing priced. The plan's `pay_link_sent_at` is committed before the
    link goes out (`_claim_pay_link`), so an order mid-send can't be discarded; a send that
    reaches nobody puts the stamp back as it was.

    A send that reaches nobody raises `PayLinkNotSent`, which carries the link; a contact
    with no way to reach them is a `PaymentError`.
    """
    from apps.integrations.models import PodiumCredential
    from apps.integrations.podium import PodiumAPIError

    _live_order_only(lead)
    _card_order_only(lead)
    from apps.leads import services as lead_services

    if not outbound.enabled():
        raise PaymentError(outbound.OFF_MESSAGE)
    _link_sendable(lead)
    plan, earlier = _claim_pay_link(lead)
    try:
        link = lead_services.make_pay_page_url(lead, base_url=base_url)
        trip = _open_trip_for(lead)
        what = f"trip {trip.reference}" if trip is not None else f"reservation {lead.quote_no}"
        values = {"pay_link": link, "payment_for": what}
        channel, errors = _send_link(lead, "send_pay_link", values, sender_name=sender_name)
    except PodiumAPIError as exc:
        # Raised only when nobody got the link. Anything else may come after a send that
        # went out, so the stamp stays and the order stays undiscardable.
        _unclaim_pay_link(lead, plan, earlier)
        raise PayLinkNotSent(
            str(exc),
            link=link,
            errors=[str(exc)],
            texting_not_connected=PodiumCredential.current() is None,
        ) from exc
    except PaymentError:
        _unclaim_pay_link(lead, plan, earlier)
        raise
    # Sent after the final trip, it keeps the customer's link working 31 more days.
    lead_services.extend_link(lead)
    return PayLinkResult(channel=channel, link=link, errors=errors)


def _claim_pay_link(lead) -> tuple[PaymentPlan, datetime | None]:
    """Under the order's row lock (the one `leads.services.discard` takes), refuse a draft,
    lost or on-account order, create the plan if there is none (else refresh its deposit
    basis while no money has moved, `_deposit_still_open`), and stamp `pay_link_sent_at`,
    all committed before the link is sent. Returns the plan and its stamp from before."""
    from apps.leads.models import Lead

    with transaction.atomic():
        locked = Lead.objects.select_for_update().filter(pk=lead.pk).first()
        if locked is None:
            raise PaymentError("This order no longer exists.")
        if locked.status == Lead.Status.DRAFT:
            raise PaymentError("Add a trip before sending a payment link.")
        if locked.is_closed:
            raise PaymentError("A closed order can't take a payment. Reopen it first.")
        _card_order_only(locked)  # again under the lock: a bill-to-account may just have won
        plan = PaymentPlan.objects.filter(lead=locked).first()
        if plan is None:
            if lead.quote_total <= ZERO:
                raise PaymentError("Add a priced trip before sending a payment link.")
            plan = ensure_plan(lead)
        elif _deposit_still_open(locked, plan):
            # The link-first flow sends no quote, so this is what refreshes the deposit
            # after a trip is added or repriced (as each quote re-send does).
            plan.snapshot_total()
        earlier = plan.pay_link_sent_at
        plan.pay_link_sent_at = timezone.now()
        plan.save(update_fields=["pay_link_sent_at", "updated_at"])
    return plan, earlier


def _deposit_still_open(lead, plan: PaymentPlan) -> bool:
    """Nothing settled the plan's total yet: the order isn't booked or engaged, no deposit
    is paid or held, nothing is on hold and the ledger has collected nothing."""
    from apps.leads.models import Lead

    return (
        lead.status in (Lead.Status.NEW, Lead.Status.QUOTED)
        and plan.deposit_status
        not in (PaymentPlan.DepositStatus.PAID, PaymentPlan.DepositStatus.AUTHORIZED)
        and not plan.charges.filter(status=Charge.Status.AUTHORIZED).exists()
        and ledger.order_balances(lead)["collected"] == ZERO
    )


def _unclaim_pay_link(lead, plan: PaymentPlan, earlier: datetime | None) -> None:
    """Put the stamp back after a send that reached nobody, under the order's lock, and
    only while it is still this send's own claim: another send may have stamped since."""
    from apps.leads.models import Lead

    with transaction.atomic():
        if not Lead.objects.select_for_update().filter(pk=lead.pk).exists():
            return
        stored = (
            PaymentPlan.objects.filter(pk=plan.pk)
            .values_list("pay_link_sent_at", flat=True)
            .first()
        )
        if stored != plan.pay_link_sent_at:
            return
        plan.pay_link_sent_at = earlier
        plan.save(update_fields=["pay_link_sent_at", "updated_at"])


def _open_trip_for(lead):
    """The trip an open pay link is for, when there is one (APC-101)."""
    plan = getattr(lead, "payment", None)
    if plan is None:
        return None
    link = (
        plan.charges.filter(kind=Charge.Kind.TRIP, status=Charge.Status.PENDING)
        .exclude(stripe_client_secret="")
        .select_related("reservation")
        .order_by("-pk")
        .first()
    )
    return link.reservation if link is not None else None
