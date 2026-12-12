"""Money per trip (APC-101, spec 2026-10-25 §4.4).

Charges still hang off the order's `PaymentPlan`, but each finished trip is settled on its
own: what the order *prepaid* (deposit, balance, a historical final bill) is allocated to
its trips in pickup order, each taking up to the total frozen when the order booked
(`Reservation.booked_total`), then whatever is left tops trips up to their live total (a
balance collected after a trip was added or repriced paid for it: base prices first, then
holes left by refunds against a trip, then overtime), and the trip's own TRIP
charges and refunds sit on top. The difference between the trip's live `line_total` and
that allocation is what processing charges (> 0) or refunds (< 0). An order-level greeter
claims its own share of the prepaid money beside the trips, like a trip with no vehicle
(`greeter_allocations`).

The booked-total pass is deterministic whatever order trips are processed in: it reads
frozen booked totals, never the processing sequence, and a processed trip keeps the share
it was settled against.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Collection, Iterable
from dataclasses import dataclass
from datetime import date, time
from decimal import Decimal

import stripe
from django.db import transaction
from django.db.models import Q, Sum

from apps.notifications.models import Notification
from apps.reservations.models import Greeter, TripExtra, TripReview

from . import ledger, services
from .models import Charge, PaymentPlan

ZERO = Decimal("0.00")
_CENTS = Decimal("0.01")

# Order-level money: collected on the order as a whole, belonging to no trip.
PREPAID_KINDS = (Charge.Kind.DEPOSIT, Charge.Kind.BALANCE, Charge.Kind.FINAL)


@dataclass(frozen=True)
class TripMoney:
    line_total: Decimal
    prepaid: Decimal
    charged: Decimal
    refunded: Decimal

    @property
    def allocated(self) -> Decimal:
        """What the customer has already paid for this trip."""
        return (self.prepaid + self.charged - self.refunded).quantize(_CENTS)

    @property
    def difference(self) -> Decimal:
        """> 0: to charge now. < 0: to refund. 0: nothing owed."""
        return (self.line_total - self.allocated).quantize(_CENTS)


PAID_OUTSIDE = "Paid in LimoAnywhere: refund it there."


def _sum(qs) -> Decimal:
    return Decimal(qs.aggregate(s=Sum("amount"))["s"] or 0).quantize(_CENTS)


def _money(lead_ids: Collection[int]) -> tuple[dict[int, Decimal], dict[int, Decimal]]:
    """Succeeded money on many orders in one query: ({lead pk: prepaid pool}, {reservation
    pk: the trip's own charges less its own refunds}). The pool is `order_prepaid`; an order
    or a trip with no money is absent."""
    rows = (
        Charge.objects.filter(plan__lead_id__in=lead_ids, status=Charge.Status.SUCCEEDED)
        .filter(
            Q(kind__in=PREPAID_KINDS)
            | Q(kind=Charge.Kind.REFUND)
            | Q(kind__in=services.TRIP_MONEY_KINDS, reservation__isnull=False)
        )
        .values("plan__lead_id", "kind", "reservation_id")
        .annotate(total=Sum("amount"))
        .order_by()
    )
    pools: defaultdict[int, Decimal] = defaultdict(Decimal)
    own: defaultdict[int, Decimal] = defaultdict(Decimal)
    for row in rows:
        amount = Decimal(row["total"]).quantize(_CENTS)
        if row["kind"] in PREPAID_KINDS:
            pools[row["plan__lead_id"]] += amount
        elif row["kind"] != Charge.Kind.REFUND:
            own[row["reservation_id"]] += amount
        elif row["reservation_id"] is None:
            pools[row["plan__lead_id"]] -= amount
        else:
            own[row["reservation_id"]] -= amount
    return {pk: max(amount, ZERO) for pk, amount in pools.items()}, dict(own)


def _prepaid(lead_ids: Collection[int]) -> dict[int, Decimal]:
    """`order_prepaid` for many orders in one query; an order with no money is absent."""
    return _money(lead_ids)[0]


def order_prepaid(lead) -> Decimal:
    """Cash collected on the order that belongs to no trip: succeeded deposit, balance and
    historical final-bill charges, less refunds made at order level (no trip)."""
    return _prepaid([lead.pk]).get(lead.pk, ZERO)


def _base(trip) -> Decimal:
    """The trip's live total without its overtime and the gratuity on it: `line_total` adds
    `overtime_amount` and `gratuity` (which carries `overtime_gratuity`) to the base."""
    return trip.line_total - trip.overtime_amount - trip.overtime_gratuity


def _claim(claimant) -> tuple[int, int]:
    """A claimant's key in the shares: trips and greeters do not share a pk space."""
    return (1 if isinstance(claimant, Greeter) else 0, claimant.pk)


def _when(claimant) -> tuple[date, time, int, int]:
    """Pickup order for trips and order-level greeters together: by date then time (a
    greeter's `service_date` and `start_time`), undated last, a trip before a greeter at
    the same moment, then pk."""
    if isinstance(claimant, Greeter):
        day, at = claimant.service_date, claimant.start_time
    else:
        day, at = claimant.pickup_date, claimant.pickup_time
    return (day or date.max, at or time.max, *_claim(claimant))


def _top_up(
    pool: Decimal, claimants: list, shares: dict[tuple[int, int], Decimal], room
) -> Decimal:
    """Give each claimant, in order, up to ``room(claimant)`` less its share so far from
    ``pool``; returns what is left."""
    for claimant in claimants:
        if pool <= ZERO:
            break
        key = _claim(claimant)
        take = min(pool, room(claimant) - shares[key])
        if take > ZERO:
            shares[key] = (shares[key] + take).quantize(_CENTS)
            pool -= take
    return pool


def _allocate(
    leads: Iterable, as_live: Collection[int]
) -> tuple[dict[int, dict[int, Decimal]], dict[int, dict[int, Decimal]]]:
    """The prepaid rule for many orders at once, in four queries however many orders there
    are: ({lead pk: {reservation pk: share}}, {lead pk: {order-level greeter pk: share}}).

    An order-level greeter claims like a trip with no vehicle, for money only (spec
    2026-12-11, Prepaid allocation): ordered with the trips by `_when`, it takes up to its
    `booked_total` in the booked pass (its LimoAnywhere money first) and tops up to its full
    `total` in the base-price round; it never joins the refund-hole or overtime rounds, so
    money collected for it never pays a trip's overtime. One cancelled with its money kept
    stays in the order total, so it claims like a late-cancelled trip does: booked share and
    base-price top-up both. A refunded one (revenue Reversed) takes nothing from the pool."""
    from apps.reservations.models import Reservation

    lead_ids = {lead.pk for lead in leads}
    if not lead_ids:
        return {}, {}
    nothing = (Reservation.TripStatus.CANCELLED,)  # COVID-19 is Cancelled with a flag
    pools, own_money = _money(lead_ids)
    # A processed trip keeps the share it was settled against (APC-102, Moe 2026-10-25): a
    # sibling cancelled or added later moves the other trips' shares, never a settled one.
    frozen = dict(
        TripReview.objects.filter(
            reservation__lead_id__in=lead_ids,
            processed_at__isnull=False,
            prepaid_share__isnull=False,
        ).values_list("reservation_id", "prepaid_share")
    )
    by_lead: dict[int, list] = {pk: [] for pk in lead_ids}
    for trip in Reservation.objects.filter(lead_id__in=lead_ids):
        by_lead[trip.lead_id].append(trip)
    # A trip's own greeter is inside its `line_total`; only the order's own greeters claim.
    greeters_by_lead: dict[int, list] = {pk: [] for pk in lead_ids}
    for greeter in Greeter.objects.filter(lead_id__in=lead_ids, reservation__isnull=True):
        greeters_by_lead[greeter.lead_id].append(greeter)
    reversed_ = Reservation.RevenueStatus.REVERSED

    trip_out: dict[int, dict[int, Decimal]] = {}
    greeter_out: dict[int, dict[int, Decimal]] = {}
    for lead_id, trips in by_lead.items():
        greeters = greeters_by_lead[lead_id]
        # An undated trip (a quote still being built) sorts last; it has no booked total.
        claimants = sorted(trips + greeters, key=_when)
        pool = pools.get(lead_id, ZERO)
        # A refund against a trip sits on that trip (`own_money`), where a live trip's
        # total reads it as a hole to fill. A plainly cancelled trip takes nothing from the
        # pool, so what was refunded against it has left the order and must leave the pool
        # too, or it pays a sibling's overtime. A settled trip's frozen share already took
        # its money out; a trip read as live (a restore) still owes its refund itself.
        pool = max(
            pool
            - sum(
                (
                    max(-own_money.get(t.pk, ZERO), ZERO)
                    for t in trips
                    if t.trip_status in nothing and t.pk not in as_live and t.pk not in frozen
                ),
                ZERO,
            ),
            ZERO,
        )
        shares: dict[tuple[int, int], Decimal] = {}
        # Money paid in LimoAnywhere (APC-146) is its trip's or greeter's share first,
        # never pooled. Settled trips are honoured in pickup order, never the editor's.
        for trip in claimants:
            if not isinstance(trip, Greeter) and trip.pk in frozen:
                own = min(Decimal(trip.paid_outside_amount or 0), Decimal(frozen[trip.pk]))
                take = min(pool, Decimal(frozen[trip.pk]) - own)
                shares[_claim(trip)] = (own + take).quantize(_CENTS)
                pool -= take
        for claimant in claimants:
            key = _claim(claimant)
            if key in shares:
                continue
            booked = Decimal(claimant.booked_total or 0)
            # Money paid in LimoAnywhere stays on its trip or greeter, even a cancelled
            # one: it goes back through LimoAnywhere, never to a sibling.
            own = min(Decimal(claimant.paid_outside_amount or 0), booked)
            if isinstance(claimant, Greeter):
                cancelled = claimant.revenue_status == reversed_
            else:
                cancelled = claimant.trip_status in nothing and claimant.pk not in as_live
            if cancelled:
                shares[key] = own.quantize(_CENTS)
                continue
            take = min(pool, booked - own)
            shares[key] = (own + take).quantize(_CENTS)
            pool -= take
        # What is left was collected against the live total (a balance paid after a trip
        # was added or repriced): it tops each unsettled, uncancelled trip up to what it
        # still owes, so processing never charges that trip a second time. Three rounds,
        # each in pickup order, so a short pool leaves the gap on the trip that made it:
        # every base price (and the total of each order-level greeter still in the order
        # total, a kept late cancel too) first; then the holes refunds made against a trip
        # (a trip restored without charging back its refund owes that itself); overtime
        # last, owed by the trip that ran over, never covered with money collected for a
        # later trip or for a greeter.
        live = [
            c
            for c in claimants
            if (
                c.revenue_status != reversed_
                if isinstance(c, Greeter)
                else c.pk not in frozen and (c.trip_status not in nothing or c.pk in as_live)
            )
        ]
        live_trips = [c for c in live if not isinstance(c, Greeter)]
        pool = _top_up(
            pool,
            live,
            shares,
            lambda c: (
                c.total
                if isinstance(c, Greeter)
                else _base(c) - max(own_money.get(c.pk, ZERO), ZERO)
            ),
        )
        pool = _top_up(pool, live_trips, shares, lambda t: _base(t) - own_money.get(t.pk, ZERO))
        _top_up(pool, live_trips, shares, lambda t: t.line_total - own_money.get(t.pk, ZERO))
        trip_out[lead_id] = {t.pk: shares[_claim(t)] for t in trips}
        greeter_out[lead_id] = {g.pk: shares[_claim(g)] for g in greeters}
    return trip_out, greeter_out


def allocations(leads: Iterable, *, as_live: Collection[int] = ()) -> dict[int, dict[int, Decimal]]:
    """`allocation` for many orders at once: {lead pk: {reservation pk: prepaid share}}, in
    four queries however many orders there are (a customer's whole history in one export).
    The rule lives in `_allocate`; `allocation` is this for one order. A cancelled trip named
    in ``as_live`` is allocated as if it were live again (what restoring it would owe). The
    order-level greeters' shares are `greeter_allocations`."""
    return _allocate(leads, as_live)[0]


def greeter_allocations(
    leads: Iterable, *, as_live: Collection[int] = ()
) -> dict[int, dict[int, Decimal]]:
    """{lead pk: {order-level greeter pk: prepaid share}}, by the same rule and in the same
    four queries as `allocations` (``as_live`` likewise names cancelled trips read as live).
    A trip's own greeter is part of its trip's share."""
    return _allocate(leads, as_live)[1]


def allocations_with_greeters(
    leads: Iterable, *, as_live: Collection[int] = ()
) -> tuple[dict[int, dict[int, Decimal]], dict[int, dict[int, Decimal]]]:
    """(`allocations`, `greeter_allocations`) in one pass: four queries, not eight, for a
    caller that needs both sides."""
    return _allocate(leads, as_live)


def allocation(lead, *, as_live: Collection[int] = ()) -> dict[int, Decimal]:
    """The prepaid share of each trip, by reservation pk: trips (and the order's own
    greeters) in pickup order, each taking up to its `booked_total` (0 when it was added
    after booking or never frozen), then what is left filling the live trips in three
    rounds, each in pickup order: base prices (and greeter totals), then the holes refunds
    made against a trip, then overtime (`_allocate`). A plain cancellation takes nothing:
    its money is the next trip's, less whatever was refunded against it, which has left the
    order. A no-show, a late cancel or a trip the affiliate dropped keeps its share: that is
    exactly the money processing settles (spec §4.1)."""
    return allocations([lead], as_live=as_live)[lead.pk]


def greeter_allocation(lead, *, as_live: Collection[int] = ()) -> dict[int, Decimal]:
    """The prepaid share of each of the order's own greeters, by greeter pk
    (`greeter_allocations` for one order)."""
    return greeter_allocations([lead], as_live=as_live)[lead.pk]


def money_for(trip, *, restored: bool = False) -> TripMoney:
    """The trip's live total against everything already paid for it: its own trip charges
    and a cleaning hold captured for it (APC-95) count alike. ``restored`` reads a
    cancelled trip as if it were live again: what it would owe once restored."""
    own = Charge.objects.filter(reservation=trip, status=Charge.Status.SUCCEEDED)
    return TripMoney(
        line_total=trip.line_total,
        prepaid=allocation(trip.lead, as_live=(trip.pk,) if restored else ()).get(trip.pk, ZERO),
        charged=_sum(own.filter(kind__in=services.TRIP_MONEY_KINDS)),
        refunded=_sum(own.filter(kind=Charge.Kind.REFUND)),
    )


# --- the two money actions ---------------------------------------------------------------


def _positive(amount) -> Decimal:
    amount = Decimal(amount)
    if not amount.is_finite():
        raise services.PaymentError("Enter a valid amount.")
    amount = amount.quantize(_CENTS)
    if amount <= ZERO:
        raise services.PaymentError("The amount has to be above zero.")
    return amount


def charge_lines(trip, amount, *, lines=None) -> list[list[str]]:
    """What a trip charge is for, as the receipt lists it (APC-103): `lines` when the
    caller knows them (an added charge), else the trip's own price lines, then what was
    already paid — so the lines always add up to `amount`."""
    amount = Decimal(amount).quantize(_CENTS)
    if lines is not None:
        return [[label, f"{Decimal(value):.2f}"] for label, value in lines]
    out = [[line.label, f"{line.amount:.2f}"] for line in trip.price_lines()]
    if not out:
        out = [["Trip total", f"{trip.line_total:.2f}"]]
    paid = (Decimal(trip.line_total) - amount).quantize(_CENTS)
    if paid:
        out.append(["Already paid", f"{-paid:.2f}"])
    return out


def charge_trip(trip, amount, *, note: str = "", lines=None) -> Charge:
    """Charge `amount` for this trip to the card on file, off-session.

    Under a lock on the plan, so a double-click makes one Charge; a retry that finds a
    PENDING off-session attempt for this trip and amount re-sends it under the same Stripe
    idempotency key (Stripe replays the first result). A decline records a FAILED charge and
    alerts — the booked balance's own status is left alone — and raises `PaymentError`.
    Success reconciles through `record_payment`, like the pay link does."""
    services._card_order_only(trip.lead)
    amount = _positive(amount)
    with transaction.atomic():
        plan = PaymentPlan.objects.select_for_update().get(lead=trip.lead)
        if not plan.stripe_payment_method_id or not plan.stripe_customer_id:
            raise services.PaymentError("No card on file. Send a payment link instead.")
        open_links = list(
            plan.charges.filter(
                kind=Charge.Kind.TRIP, reservation=trip, status=Charge.Status.PENDING
            ).exclude(stripe_client_secret="")
        )
        trip.refresh_from_db()
        reusable = plan.charges.filter(
            kind=Charge.Kind.TRIP,
            reservation=trip,
            status=Charge.Status.PENDING,
            amount=amount,
            stripe_client_secret="",
        ).first()
        # Off-session charges still in flight count as collected: a timeout, then an edit
        # and a retry for a new amount, must not charge the trip twice (APC-102).
        in_flight = _sum(
            plan.charges.filter(
                kind=Charge.Kind.TRIP,
                reservation=trip,
                status=Charge.Status.PENDING,
                stripe_client_secret="",
            ).exclude(pk=getattr(reusable, "pk", None))
        )
        if amount > money_for(trip).difference - in_flight:
            # A second press, or another agent, already collected it (APC-102).
            raise services.PaymentError("Already charged: the trip owes less than that now.")
        receipt_lines = charge_lines(trip, amount, lines=lines)
        charge = reusable
        if charge is not None and (
            charge.receipt_lines != receipt_lines or charge.note != note[:255]
        ):
            charge.receipt_lines, charge.note = receipt_lines, note[:255]
            charge.save(update_fields=["receipt_lines", "note", "updated_at"])
        charge = charge or plan.record_charge(
            kind=Charge.Kind.TRIP,
            amount=amount,
            reservation=trip,
            note=note[:255],
            idempotency_key=_trip_key(plan, trip),
            receipt_lines=receipt_lines,
        )
    # A pay link already sent for this trip must not stay confirmable once the card is
    # charged here — that would collect the trip twice. Cancelled at Stripe, failed here;
    # and if the customer beat us to it, that payment stands and this charge does not.
    for link in open_links:
        if _cancel_intent(plan, link):
            raise services.PaymentError(
                "The customer just paid this trip by the link; nothing more to charge."
            )
    try:
        intent = services._stripe().PaymentIntent.create(
            amount=services._cents(amount),
            currency="usd",
            customer=plan.stripe_customer_id,
            payment_method=plan.stripe_payment_method_id,
            allowed_payment_method_types=["card"],
            off_session=True,
            confirm=True,
            metadata={
                "lead_id": str(plan.lead_id),
                "kind": Charge.Kind.TRIP.value,
                "charge_id": str(charge.pk),
                "reservation_id": str(trip.pk),
            },
            idempotency_key=charge.idempotency_key,
        )
    except (stripe.error.CardError, stripe.error.InvalidRequestError) as exc:
        _record_trip_failure(plan, charge, exc)
        raise services.PaymentError(charge.failure_reason) from exc
    charge.stripe_payment_intent_id = intent.id
    charge.save(update_fields=["stripe_payment_intent_id", "updated_at"])
    return services.record_payment(plan, intent.id, kind=Charge.Kind.TRIP)


def _trip_key(plan: PaymentPlan, trip) -> str:
    """`plan{pk}-trip-res{pk}-{attempt}` (spec §4.4): attempts count per trip."""
    attempt = plan.charges.filter(kind=Charge.Kind.TRIP, reservation=trip).count() + 1
    return f"plan{plan.pk}-trip-res{trip.pk}-{attempt}"


def _cancel_intent(plan: PaymentPlan, charge: Charge) -> bool:
    """Cancel an open pay-link intent. Returns True when it turned out to be paid already —
    the customer confirmed between the page load and the click — in which case that
    payment is recorded and the caller must not collect again."""
    try:
        services._stripe().PaymentIntent.cancel(charge.stripe_payment_intent_id)
    except stripe.error.StripeError:
        intent = services._stripe().PaymentIntent.retrieve(charge.stripe_payment_intent_id)
        if getattr(intent, "status", "") == "succeeded":
            services.record_payment(plan, charge.stripe_payment_intent_id, kind=Charge.Kind.TRIP)
            return True
        # Otherwise it is gone or dead at Stripe already: nothing to reuse either way.
    charge.status = Charge.Status.FAILED
    charge.failure_reason = "Superseded"
    charge.save(update_fields=["status", "failure_reason", "updated_at"])
    return False


def open_trip_intent(trip, amount, *, note: str = "", lines=None) -> tuple[Charge, str]:
    """The pay-link side: an on-session intent for this trip that the customer's pay page
    confirms. Reused while open."""
    services._card_order_only(trip.lead)
    amount = _positive(amount)
    plan = services.ensure_plan(trip.lead)
    # A link for another amount (the price moved since) must not stay confirmable in an
    # old tab beside the new one.
    stale = (
        plan.charges.filter(kind=Charge.Kind.TRIP, reservation=trip, status=Charge.Status.PENDING)
        .exclude(stripe_client_secret="")
        .exclude(amount=amount)
    )
    for link in stale:
        if _cancel_intent(plan, link):
            raise services.PaymentError("The customer just paid this trip by the link.")
    return services.open_intent_for(
        plan,
        kind=Charge.Kind.TRIP,
        amount=amount,
        reservation=trip,
        note=note[:255],
        receipt_lines=charge_lines(trip, amount, lines=lines),
    )


def _record_trip_failure(plan: PaymentPlan, charge: Charge, exc: Exception) -> Charge:
    reason = (getattr(exc, "user_message", None) or str(exc))[:255]
    staff = services.staff_reason(exc)
    charge.status = Charge.Status.FAILED
    charge.failure_reason = reason
    charge.stripe_payment_intent_id = (
        services.declined_intent_id(exc) or charge.stripe_payment_intent_id
    )
    charge.save(
        update_fields=["status", "failure_reason", "stripe_payment_intent_id", "updated_at"]
    )
    plan.fail_reason = staff
    plan.save(update_fields=["fail_reason", "updated_at"])
    lead = plan.lead
    lead.has_alert = True
    lead.save(update_fields=["has_alert", "updated_at"])
    Notification.notify(
        lead, Notification.Kind.BALANCE_FAILED, title="Trip charge failed", detail=staff
    )
    return charge


def refund_trip(
    trip, amount, *, reason: str, user=None, method: str = "card", reference: str = ""
) -> Decimal:
    """Return `amount` to the customer for this trip, for any reason (Moe 2026-10-25).

    `method` "card" refunds through Stripe: this trip's charges first, then the order's
    prepaid money newest first. Any other method (check, ACH, Zelle, other) records money
    paid back outside Stripe, posted to the books the same way. Every REFUND row carries
    the trip, the reason and how it went back, and the trip gets a credit line for the same
    amount so `line_total` keeps telling the truth — afterwards the trip owes nothing more
    and nothing less (spec §4.7)."""
    services._live_order_only(trip.lead)
    method = (method or "card").strip()
    if method not in Charge.RefundMethod.values:
        raise services.PaymentError("How was it paid back? Card, check, ACH, Zelle or other.")
    amount = _positive(amount)
    reason = (reason or "").strip()
    if not reason:
        raise services.PaymentError("Say why the customer is refunded.")
    if getattr(trip.lead, "payment", None) is None and trip.lead.paid_outside_amount > 0:
        raise services.PaymentError(PAID_OUTSIDE)
    money = money_for(trip)
    if amount > money.allocated:
        raise services.PaymentError(
            f"Only ${money.allocated:,.2f} was paid for this trip; refund at most that."
        )
    plan = trip.lead.payment
    if method == Charge.RefundMethod.CARD:
        refundable = services.refundable_total(plan, trip=trip)
        if amount > refundable:
            raise services.PaymentError(
                f"Only ${refundable:,.2f} can go back to the card. Record the rest as a"
                " check, ACH or Zelle refund."
            )
        mine: list[Charge] = []
        services.refund_payment(
            plan, amount, reservation=trip, note=reason, user=user, receipt=True, recorded=mine
        )
        # Only what this call recorded: the loser of a double-click refunds (and credits)
        # nothing a second time.
        refunded = sum((Decimal(row.amount) for row in mine), ZERO)
    else:
        refunded = services.record_manual_refund(
            plan,
            amount,
            reservation=trip,
            method=method,
            reference=reference,
            note=reason,
            user=user,
            receipt=True,
        )
    # The price may already say this money is owed back (a credit line or a lower rate
    # made `difference` negative): that part needs no second credit. Anything refunded
    # beyond it is a courtesy the price must show, so the trip owes nothing more or less.
    already_owed_back = max(ZERO, -money.difference)
    credit = refunded - min(refunded, already_owed_back)
    if credit > ZERO:
        TripExtra.objects.create(
            reservation=trip,
            kind=TripExtra.Kind.CREDIT,
            label=f"Refund: {reason}"[:80],
            amount=credit,
            created_by=user,
        )
    # A refund of earned money: the books follow the trip. After the credit line, so the
    # true-up reads the price the refund left; before it, the refunded money would be
    # booked back as revenue.
    ledger.true_up_recognition(trip)
    return refunded
