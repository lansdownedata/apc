"""Affiliate payables (APC-61) — what we owe an affiliate for a farmed-out trip, and a
greeter's vendor for a greeter (spec 2026-12-11, "Greeter pay").

Record only: nothing here moves money. The lifecycle is

- **draft**: created when the order enters review (`ensure_payables`, from the task
  engine). `expected_amount` = the agreed payout + the affiliate's overtime, and follows
  the trip review (`refresh_for_trip`) until approval. A greeter's is created when its job
  is done (`ensure_greeter_payables`), and its `expected_amount` follows its pay.
- **approved**: needs an invoice amount on file, and a note when it differs from what we
  expected. Accrues the *invoice* amount — D Vendor Cost / C Vendor Payable — and freezes
  `expected_amount`.
- **paid**: how and when it went out. Clears the accrual — D Vendor Payable / C Affiliate
  disbursements. Never Cash: an order's "Collected" is its Cash balance, and an affiliate
  payment isn't the customer's money going back out (Moe, 2026-09-27).

Approve and pay are gated on payments access here as well as in the views. The task
engine closes `affiliate_payable_approved` / `affiliate_paid` off the status (see
`tasks.definitions`); `tasks.sync` after each step makes that immediate.
"""

from __future__ import annotations

from datetime import date, time
from decimal import Decimal

from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from apps.core.choices import Account

from . import ledger, qbo_bills
from .models import AffiliatePayable, JournalEntry

ZERO = Decimal("0.00")
OPEN_STAGES = ("invoice_missing", "awaiting_approval", "approved")


class PayableError(Exception):
    """Something the payable can't accept; the message is shown to the user."""


def _confirmed_farm_outs(lead):
    from apps.dispatch.models import Assignment

    return (
        Assignment.objects.filter(
            reservation__lead=lead,
            status=Assignment.Status.CONFIRMED,
            vendor__isnull=False,
        )
        .exclude(reservation__trip_status__in=_cancelled_statuses())
        .select_related("reservation", "vendor")
    )


def _cancelled_statuses() -> list[str]:
    from apps.reservations.models import TRIP_PHASE_BY_STATUS

    return [status for status, phase in TRIP_PHASE_BY_STATUS.items() if phase == "Cancelled"]


def expected_for(assignment, review=None, *, config=None) -> Decimal:
    """Payout + the affiliate's overtime off the trip review (the override if one is set).
    With no review yet it's the payout alone."""
    from apps.reservations import reviews

    if review is None:
        review = getattr(assignment.reservation, "review", None)
    if review is None:
        return Decimal(assignment.payout or 0)
    return reviews.figures(review, assignment, config=config).expected_affiliate_amount


def ensure_payables(lead) -> list[AffiliatePayable]:
    """One payable per confirmed farmed-out trip on an order in review. Idempotent; returns
    the rows it created."""
    from apps.tasks.models import TaskConfig

    have = set(
        AffiliatePayable.objects.filter(assignment__reservation__lead=lead).values_list(
            "assignment_id", flat=True
        )
    )
    missing = [a for a in _confirmed_farm_outs(lead) if a.pk not in have]
    if not missing:
        return []
    config = TaskConfig.load()
    created = []
    for a in missing:
        payable, made = AffiliatePayable.objects.get_or_create(
            assignment=a, defaults={"expected_amount": expected_for(a, config=config)}
        )
        if made:
            created.append(payable)
    return created


def _greeters_due_pay(lead):
    """The order's greeters whose job is done and who have a vendor, pay and no payable yet:
    a trip-level one once its trip is processed, whoever covered it (not a plain
    cancellation: nobody went out); an order-level one the day after its date in its own
    zone. A refunded greeter (Reversed) never; a kept late cancel only while its pay is left
    in place. Only a booked order's, and never a LimoAnywhere history order's (APC-146)."""
    from apps.leads.models import Lead
    from apps.reservations.models import Greeter, Reservation

    if lead.status != Lead.Status.BOOKED or lead.imported_history:
        return []
    rows = (
        Greeter.objects.filter(
            Q(reservation__isnull=False, reservation__review__processed_at__isnull=False)
            | Q(reservation__isnull=True, service_date__isnull=False),
            lead=lead,
            vendor__isnull=False,
            pay_amount__gt=0,
            payable__isnull=True,
        )
        .exclude(revenue_status=Reservation.RevenueStatus.REVERSED)
        .exclude(reservation__trip_status=Reservation.TripStatus.CANCELLED)
        .order_by("pk")
    )
    return [
        g
        for g in rows
        if g.reservation_id is not None or g.service_date < timezone.localdate(timezone=g.zone)
    ]


def ensure_greeter_payables(lead) -> list[AffiliatePayable]:
    """One payable per greeter whose job is done (`_greeters_due_pay`), its pay expected.
    Idempotent (one per greeter); returns the rows it created. Its own trigger: the farm-out
    ones (`ensure_payables`, `ensure_payable`) act only on a confirmed assignment."""
    created = []
    for greeter in _greeters_due_pay(lead):
        payable, made = AffiliatePayable.objects.get_or_create(
            greeter=greeter, defaults={"expected_amount": Decimal(greeter.pay_amount)}
        )
        if made:
            created.append(payable)
    return created


def ensure_payable(trip) -> AffiliatePayable | None:
    """The trip's payable, made if missing (Trip Processing, APC-102): the active confirmed
    vendor assignment of a trip that ran or carries a charge — Done, No Show, Late Cancel
    (the affiliate went out). None for an in-house trip, an uncovered one, or one the
    affiliate gave back (Sent back: no confirmed assignment, so nobody to pay)."""
    from apps.dispatch.models import Assignment
    from apps.reservations.models import Reservation

    s = Reservation.TripStatus
    if trip.trip_status == s.CANCELLED:  # COVID-19 is Cancelled with a flag
        return None
    assignment = (
        Assignment.objects.filter(
            reservation=trip, status=Assignment.Status.CONFIRMED, vendor__isnull=False
        )
        .select_related("reservation", "vendor")
        .first()
    )
    if assignment is None:
        return None
    existing = AffiliatePayable.objects.filter(assignment=assignment).first()
    if existing is not None:
        return existing
    payable, _ = AffiliatePayable.objects.get_or_create(
        assignment=assignment, defaults={"expected_amount": expected_for(assignment)}
    )
    return payable


def refresh_for_trip(trip) -> AffiliatePayable | None:
    """Re-read a draft payable's expected amount after its trip review changed."""
    payable = (
        AffiliatePayable.objects.filter(
            assignment__reservation=trip, status=AffiliatePayable.Status.DRAFT
        )
        .select_related("assignment__reservation", "assignment__vendor")
        .first()
    )
    if payable is None:
        return None
    _refresh_expected(payable)
    return payable


def refresh_for_greeter(greeter) -> AffiliatePayable | None:
    """Re-read a greeter's draft payable's expected amount after its pay changed."""
    payable = (
        AffiliatePayable.objects.filter(greeter=greeter, status=AffiliatePayable.Status.DRAFT)
        .select_related("greeter")
        .first()
    )
    if payable is None:
        return None
    _refresh_expected(payable)
    return payable


def _expected(payable: AffiliatePayable, *, config=None) -> Decimal:
    """What we expect to pay: a greeter's pay, or the farm-out's payout and overtime."""
    if payable.greeter_id:
        return Decimal(payable.greeter.pay_amount or 0)
    return expected_for(payable.assignment, config=config)


def _refresh_expected(payable: AffiliatePayable) -> None:
    """A draft's expected amount, read again (it stays as it was once approved)."""
    if payable.status != AffiliatePayable.Status.DRAFT:
        return
    expected = _expected(payable)
    if expected != payable.expected_amount:
        payable.expected_amount = expected
        payable.save(update_fields=["expected_amount", "updated_at"])


def _gate(user) -> None:
    if not getattr(user, "has_payments_access", False):
        raise PayableError("Only someone with payments access can do that.")


def _locked(payable: AffiliatePayable) -> AffiliatePayable:
    return AffiliatePayable.objects.select_for_update().get(pk=payable.pk)


def record_invoice(
    payable: AffiliatePayable, *, user, number: str, amount: Decimal | None, file=None
) -> AffiliatePayable:
    """What the affiliate billed. Editable until the payable is approved."""
    _gate(user)
    if amount is not None and Decimal(amount) < 0:
        raise PayableError("The invoice amount can't be negative.")
    with transaction.atomic():
        payable = _locked(payable)
        if payable.status != AffiliatePayable.Status.DRAFT:
            raise PayableError("This payable is already approved; its invoice is locked.")
        payable.invoice_number = (number or "").strip()[:64]
        payable.invoice_amount = amount
        if file is not None:
            payable.invoice_file = file
        if payable.invoice_received_at is None and (amount is not None or file is not None):
            payable.invoice_received_at = timezone.now()
        payable.save()
    if payable.greeter_id:
        _refresh_expected(payable)
    else:
        refresh_for_trip(payable.trip)
    payable.refresh_from_db()
    return payable


def approve(payable: AffiliatePayable, *, user, note: str = "") -> AffiliatePayable:
    """Freeze the expected amount and accrue the invoice amount."""
    from apps.tasks import services as tasks

    _gate(user)
    with transaction.atomic():
        payable = _locked(payable)
        if payable.status != AffiliatePayable.Status.DRAFT:
            raise PayableError("This payable is already approved.")
        if payable.invoice_amount is None:
            raise PayableError("Enter the vendor's invoice amount before approving.")
        payable.expected_amount = _expected(payable)
        note = (note or "").strip()
        if payable.variance and not note:
            raise PayableError(
                "The invoice differs from what we expected. Add a note saying why before approving."
            )
        payable.status = AffiliatePayable.Status.APPROVED
        payable.approval_note = note[:255]
        payable.approved_by = user
        payable.approved_at = timezone.now()
        payable.save()
        amount = Decimal(payable.invoice_amount)
        lead = payable.lead
        if amount > ZERO:
            ledger.post_entry(
                lead=lead,
                reservation=payable.trip,
                greeter=payable.greeter,
                kind=JournalEntry.Kind.PAYABLE_ACCRUED,
                lines=[
                    (Account.VENDOR_COST, amount, ZERO),
                    (Account.VENDOR_PAYABLE, ZERO, amount),
                ],
                idempotency_key=f"payable{payable.pk}-accrue",
                source=JournalEntry.Source.MANUAL,
                created_by=user,
                memo=f"{payable.vendor.name} invoice {payable.invoice_number}".strip(),
            )
    tasks.sync(lead)
    return payable


def mark_paid(
    payable: AffiliatePayable, *, user, method: str, reference: str = ""
) -> AffiliatePayable:
    """Record that the affiliate was paid (outside the system) and clear the accrual."""
    from apps.tasks import services as tasks

    _gate(user)
    if method not in AffiliatePayable.Method.values:
        raise PayableError("Pick how the affiliate was paid.")
    with transaction.atomic():
        payable = _locked(payable)
        if payable.status == AffiliatePayable.Status.PAID:
            raise PayableError("This payable is already marked paid.")
        if payable.status != AffiliatePayable.Status.APPROVED:
            raise PayableError("Approve the payable before marking it paid.")
        payable.status = AffiliatePayable.Status.PAID
        payable.paid_at = timezone.now()
        payable.paid_method = method
        payable.paid_reference = (reference or "").strip()[:120]
        payable.save()
        amount = Decimal(payable.invoice_amount or 0)
        lead = payable.lead
        if amount > ZERO:
            ledger.post_entry(
                lead=lead,
                reservation=payable.trip,
                greeter=payable.greeter,
                kind=JournalEntry.Kind.PAYABLE_PAID,
                lines=[
                    (Account.VENDOR_PAYABLE, amount, ZERO),
                    (Account.AFFILIATE_DISBURSEMENTS, ZERO, amount),
                ],
                idempotency_key=f"payable{payable.pk}-paid",
                source=JournalEntry.Source.MANUAL,
                created_by=user,
                memo=(
                    f"Paid by {payable.get_paid_method_display()} {payable.paid_reference}"
                ).strip(),
            )
    tasks.sync(lead)
    return payable


# --- reads -----------------------------------------------------------------------


def service_day(payable: AffiliatePayable) -> tuple[date, time]:
    """When the job was: the trip's pickup, or an order-level greeter's own date and start.
    Unknown sorts last."""
    trip = payable.trip
    if trip is not None:
        day, at = trip.pickup_date, trip.pickup_time
    else:
        day, at = payable.greeter.service_date, payable.greeter.start_time
    return (day or date.max, at or time.min)


def vendor_payables(vendor, stage: str = "") -> list[AffiliatePayable]:
    """A vendor's open payables — invoice missing, awaiting approval, or approved and
    unpaid — farm-outs and greeters alike, optionally one stage only. Oldest job first.
    APC-69 reuses this."""
    rows = (
        AffiliatePayable.objects.filter(Q(assignment__vendor=vendor) | Q(greeter__vendor=vendor))
        .exclude(status=AffiliatePayable.Status.PAID)
        .select_related(
            "assignment__reservation__lead__contact",
            "assignment__vendor",
            "greeter__reservation",
            "greeter__lead__contact",
            "greeter__vendor",
        )
    )
    wanted = (stage,) if stage in OPEN_STAGES else OPEN_STAGES
    return sorted((p for p in rows if p.stage in wanted), key=lambda p: (service_day(p), p.pk))


def payable_json(payable: AffiliatePayable, *, qbo_connected: bool | None = None) -> dict:
    def money(value):
        return None if value is None else f"{Decimal(value):.2f}"

    return {
        "id": payable.pk,
        "stage": payable.stage,
        "stage_label": payable.stage_label,
        "expected": money(payable.expected_amount),
        "invoice_number": payable.invoice_number,
        "invoice_amount": money(payable.invoice_amount),
        "invoice_file": payable.invoice_file.url if payable.invoice_file else "",
        "variance": money(payable.variance),
        "approval_note": payable.approval_note,
        "paid_method": payable.get_paid_method_display() if payable.paid_method else "",
        "paid_reference": payable.paid_reference,
        "qbo": qbo_bills.sync_state(payable, connected=qbo_connected),  # APC-74
    }
