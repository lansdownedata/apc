"""The customer's receipt for money moved on a finished trip (APC-103, spec 2026-10-25 §4.5).

One email per trip charge that succeeds and per trip refund, to the order's billing contact.
A row is a receipt only when `Charge.receipt_due_at` is set — processing sets it at the
moment the money moves — and it has no `receipt_parent` (a refund split over several
Stripe charges is one receipt, carried by its first row).

`send_receipt` is the only sender: claimed under a row lock, sent once through the
"Receipt" message row (`messaging.sender.send_now`), never raising. The money paths
call `queue` (after commit); `tasks.retry_receipts` picks up anything that failed to go.
A receipt that falls due while `OUTBOUND_ENABLED` is off is closed unsent
(`receipt_skipped_at`) and never sent later: receipts go out as they are made, with no
backlog when outgoing messages are switched on (Moe 2026-10-26).

The copy is DRAFT until the client signs it off
(docs/touchpoints/2026-10-25-APC-103-receipt-wording-for-client.md).
"""

from __future__ import annotations

import logging
from datetime import timedelta
from decimal import Decimal
from zoneinfo import ZoneInfo

from django.conf import settings
from django.db import transaction
from django.template import engines
from django.utils import timezone

from apps.core import outbound

from .models import Charge

logger = logging.getLogger(__name__)

ZERO = Decimal("0.00")
# How long a claimed receipt counts as being sent by the call that claimed it.
SENDING = timedelta(minutes=5)


def is_receipt(charge: Charge) -> bool:
    """A row that carries a receipt: marked by processing, the head of its refund, and the
    money actually moved."""
    return (
        charge.receipt_due_at is not None
        and charge.receipt_parent_id is None
        and charge.reservation_id is not None
        and charge.status == Charge.Status.SUCCEEDED
        and charge.kind in (Charge.Kind.TRIP, Charge.Kind.HOLD, Charge.Kind.REFUND)
    )


def queue(charge: Charge) -> None:
    """Send `charge`'s receipt once the surrounding transaction commits (at once outside
    one)."""
    pk = charge.pk
    transaction.on_commit(lambda: send_receipt(pk))


def _zone(trip) -> ZoneInfo:
    return ZoneInfo(trip.pickup_timezone or settings.TIME_ZONE)


def _route(trip) -> str:
    stops = list(trip.stops.order_by("sequence"))

    def short(stop) -> str:
        return stop.name or (stop.address or "").split(",")[0]

    if not stops:
        return ""
    return f"{short(stops[0])} → {short(stops[-1])}" if len(stops) > 1 else short(stops[0])


def _money(value: Decimal) -> str:
    """ "$1,234.00" / "−$80.00" (a true minus sign)."""
    return f"−${-value:,.2f}" if value < 0 else f"${value:,.2f}"


# Stripe's `card.brand` values, as the customer knows the card.
_CARD_BRANDS = {
    "amex": "American Express",
    "american express": "American Express",
    "cartes_bancaires": "Cartes Bancaires",
    "diners": "Diners Club",
    "diners club": "Diners Club",
    "discover": "Discover",
    "eftpos_au": "Eftpos Australia",
    "jcb": "JCB",
    "mastercard": "Mastercard",
    "unionpay": "UnionPay",
    "visa": "Visa",
}


def card_brand(brand: str) -> str:
    """A card brand as its holder knows it ("amex" -> "American Express"). One Stripe adds
    later reads as its words ("some_brand" -> "Some Brand"); none, or Stripe's "unknown",
    as "Card". The one rule wherever a card is named, to customers and to staff."""
    key = (brand or "").strip().lower()
    name = _CARD_BRANDS.get(key)
    if name is None:
        name = "" if key == "unknown" else key.replace("_", " ").title()
    return name or "Card"


def card_label(brand: str, last4: str) -> str:
    """ "Visa ••4242"; blank without a last four."""
    return f"{card_brand(brand)} ••{last4}" if last4 else ""


def _card(row: Charge) -> str:
    return card_label(row.card_brand, row.card_last4)


def _explanation(charge: Charge) -> str:
    """Which sentence explains the money (the template words it). A difference charge on a
    trip whose price never rose above its booked total is the unpaid rest of that price
    (a balance that was never collected), not a change. Read at send time: the trip is
    locked once processed, so its total holds still."""
    if charge.kind == Charge.Kind.REFUND:
        method = charge.refund_method or Charge.RefundMethod.CARD
        return "refund_card" if method == Charge.RefundMethod.CARD else "refund_other"
    labels = [label for label, _amount in charge.receipt_lines]
    if charge.note:
        return "added"
    if any(label.startswith(("Overtime", "Wait time")) for label in labels):
        return "overtime"
    trip = charge.reservation
    if trip.booked_total is not None and trip.line_total <= trip.booked_total:
        return "balance"
    return "change"


def receipt_context(charge: Charge) -> dict:
    """Everything the receipt shows. Customer-facing only: prices and money, never vendor
    pay, affiliate cost or margin."""
    trip = charge.reservation
    lead = trip.lead
    contact = lead.effective_billing_contact
    parts = list(charge.receipt_parts.all()) if charge.kind == Charge.Kind.REFUND else []
    amount = (Decimal(charge.amount) + sum((Decimal(p.amount) for p in parts), ZERO)).quantize(
        Decimal("0.01")
    )
    is_refund = charge.kind == Charge.Kind.REFUND
    if is_refund:
        lines = [[f"Refund: {charge.note}" if charge.note else "Refund", f"{amount:.2f}"]]
    else:
        lines = [list(line) for line in charge.receipt_lines] or [["Trip charge", f"{amount:.2f}"]]
    cards = []
    for row in [charge, *parts]:
        card = _card(row)
        if card and card not in cards:
            cards.append(card)
    due = charge.receipt_due_at or charge.created_at
    hours = Decimal(trip.billed_hours or 0)
    kind = (
        f"Hourly, {hours.normalize():f} hrs"
        if trip.trip_type == trip.TripType.HOURLY
        else "Transfer"
    )
    return {
        "number": charge.receipt_number,
        "is_refund": is_refund,
        "paid_by_link": not is_refund and bool(charge.stripe_client_secret),
        "amount": f"{amount:,.2f}",
        "cards": cards,
        "method_label": (
            charge.get_refund_method_display()
            if is_refund and charge.refund_method not in ("", Charge.RefundMethod.CARD)
            else ""
        ),
        "reference": charge.reference if is_refund else "",
        "when": due.astimezone(_zone(trip)).strftime("%b %-d, %Y"),
        "trip_ref": trip.reference,
        "trip_kind": kind,
        "trip_date": trip.pickup_date.strftime("%A, %B %-d") if trip.pickup_date else "",
        "trip_date_short": trip.pickup_date.strftime("%a %b %-d") if trip.pickup_date else "",
        "route": _route(trip),
        "lines": [(label, _money(Decimal(value))) for label, value in lines],
        "explanation": _explanation(charge),
        "added_for": charge.note,
        "first_name": (contact.name or lead.contact.name or "").strip().split(" ")[0],
        "company_name": settings.COMPANY_NAME,
        "company_phone": settings.COMPANY_PHONE,
        "company_email": settings.COMPANY_EMAIL,
    }


def recipient(charge: Charge) -> str:
    """The first email the "Receipt" row reaches on this order: the billing contact's, else
    the booking contact's (the row's built-in rule, APC-129)."""
    from apps.messaging import sender

    trip = charge.reservation
    people = sender.resolve_for("payment_receipt", trip.lead, trip)
    return next((p.email for p in people if p.email and "email" in p.channels), "")


def subject(context: dict) -> str:
    what = "refund" if context["is_refund"] else "receipt"
    return f"Your {context['company_name']} {what} {context['number']}"


def _sentence(name: str, context: dict) -> str:
    """One of the receipt's own sentences (the partials `trip_receipt.*` include too), as
    plain text: the sender escapes the HTML part itself."""
    plain = engines["django"].from_string(
        "{% autoescape off %}{% include name %}{% endautoescape %}"
    )
    return plain.render({**context, "name": f"email/{name}.txt"}).strip()


def message_values(context: dict) -> dict[str, str]:
    """What the "Receipt" message row fills from this receipt (`fields._GROUPS["Receipt"]`).
    Not the greeting: the sender greets each person it reaches by their own name, so a
    booking contact standing in for a billing contact with no email reads their own."""
    return {
        "receipt_name": f"{'refund' if context['is_refund'] else 'receipt'} {context['number']}",
        "receipt_intro": _sentence("_trip_receipt_intro", context),
        "receipt_explanation": _sentence("_trip_receipt_explanation", context),
        "receipt_kind": "refund" if context["is_refund"] else "charge",
    }


def _in_flight(charge: Charge) -> bool:
    """Another call took this receipt moments ago and may be sending it now (the send runs
    after the row lock is let go); a try that failed is retried by `tasks.retry_receipts`."""
    tried = charge.receipt_attempted_at
    return tried is not None and tried > timezone.now() - SENDING


def send_receipt(charge_id: int) -> bool:
    """Send one receipt, once. True when it went out now. Never raises: a failure leaves it
    unsent for `tasks.retry_receipts`.

    The row is claimed under its lock (`receipt_attempted_at`), and the "Receipt" message row
    is sent after the lock is let go, so the trail of a message that went out is never rolled
    back."""
    from apps.messaging import rendering, sender
    from apps.messaging.models import Delivery

    try:
        with transaction.atomic():
            charge = (
                Charge.objects.select_for_update(of=("self",))  # reservation is nullable
                .select_related("reservation__lead__contact")
                .filter(pk=charge_id)
                .first()
            )
            if charge is None or not is_receipt(charge):
                return False
            if charge.receipt_sent_at is not None or charge.receipt_skipped_at is not None:
                return False
            if not outbound.enabled():
                logger.info("outbound off: receipt %s closed unsent", charge_id)
                charge.receipt_skipped_at = timezone.now()
                charge.save(update_fields=["receipt_skipped_at", "updated_at"])
                return False
            if _in_flight(charge):
                return False
            charge.receipt_attempted_at = timezone.now()
            charge.save(update_fields=["receipt_attempted_at", "updated_at"])
            if not recipient(charge):
                logger.warning("receipt %s not sent: no email on the order", charge_id)
                return False
            context = receipt_context(charge)
        trip = charge.reservation
        result = sender.send_now(
            "payment_receipt",
            trip.lead,
            trip,
            extra_ctx=message_values(context),
            blocks={"receipt_lines": rendering.block("receipt_lines", context)},
            preheader=rendering.preheader("trip_receipt", context),
        )
        if not result.sent:
            return False
        message_id = next(
            (d.provider_id for d in result.deliveries if d.status == Delivery.Status.SENT), ""
        )
        Charge.objects.filter(pk=charge_id, receipt_sent_at__isnull=True).update(
            receipt_sent_at=timezone.now(),
            receipt_message_id=message_id[:120],
            updated_at=timezone.now(),
        )
        return True
    except Exception:  # noqa: BLE001 - a receipt must never break the money path
        logger.exception("receipt for charge %s failed", charge_id)
        Charge.objects.filter(pk=charge_id, receipt_sent_at__isnull=True).update(
            receipt_attempted_at=timezone.now()
        )
        return False
