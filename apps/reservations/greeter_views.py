"""Order-level greeter endpoints: add, change, remove and cancel one greeter on a whole order
(spec 2026-12-11, "Money: order-level" and "Staff screens"). JSON in, JSON out; the sentence
for a refusal comes back as `{"error": ...}` with a 400."""

from __future__ import annotations

import json
from datetime import datetime
from decimal import Decimal
from zoneinfo import ZoneInfo

import stripe
from django.contrib.auth.decorators import login_required
from django.http import HttpRequest, JsonResponse
from django.shortcuts import get_object_or_404
from django.urls import reverse
from django.views.decorators.http import require_POST

from apps.accounts.permissions import payment_access_required
from apps.core.clock import staff_clock
from apps.leads.models import Lead
from apps.payments.models import AffiliatePayable

from .drafts import DraftError
from .greeters import (
    ERR_CANCEL_INSTEAD,
    GreeterRefused,
    add_order_greeter,
    bill_of,
    remove_greeter,
    update_greeter,
)
from .models import Greeter, Reservation

ZERO = Decimal("0")


def _owing(lead: Lead, user) -> str | None:
    """What the order owes now, for the pay-link prompt: only once the balance has been
    charged (a scheduled balance run collects a new greeter with everything else) and only
    off a billing account (that order is invoiced). None for anyone without payments access."""
    from apps.payments.models import PaymentPlan
    from apps.payments.services import remaining_balance

    plan = PaymentPlan.objects.filter(lead=lead).first()
    if (
        not user.has_payments_access
        or plan is None
        or plan.balance_status != PaymentPlan.BalanceStatus.PAID
        or lead.on_account
    ):
        return None
    left = remaining_balance(lead)
    return str(left) if left > ZERO else None


def _payload(greeter: Greeter, user) -> dict:
    """The greeter as the order page draws it. Its price is quote pricing, like a trip's rate:
    every staff user who can edit the order sees it."""
    out = {
        "id": greeter.pk,
        "pricing": greeter.pricing,
        "firstName": greeter.first_name,
        "lastName": greeter.last_name,
        "email": greeter.email,
        "mobile": greeter.mobile,
        "notes": greeter.notes,
        "serviceDate": greeter.service_date.isoformat() if greeter.service_date else "",
        "startTime": greeter.start_time.strftime("%H:%M") if greeter.start_time else "",
        "timezone": greeter.timezone,
    }
    out |= {
        "amount": str(greeter.amount),
        "rate": str(greeter.rate),
        "hours": str(greeter.hours),
        "total": str(greeter.total),
    }
    # Who is paid and how much: cost, shown to every staff user as the trip's vendor pay
    # is. `billed` fixes the vendor, `payLocked` the pay (`greeters.pay_refusal`).
    bill = bill_of(greeter)
    out |= {
        "vendor": greeter.vendor_id or "",
        "vendorName": greeter.vendor.name if greeter.vendor_id else "",
        "payAmount": str(greeter.pay_amount),
        "margin": str(greeter.margin),
        "billed": bill is not None,
        "payLocked": bill is not None and bill.status != AffiliatePayable.Status.DRAFT,
    }
    return out


def greeter_bills(greeters, *, qbo_connected: bool | None = None) -> list[dict]:
    """The vendor bills of `greeters` (read with `vendor` and `payable` joined), as
    components/greeter_bill.html draws each: the shared payable panel and its actions, with
    its own invoice form ids and Paid-by select. Greeters without a bill are skipped."""
    return bill_entries(
        [(greeter, bill) for greeter in greeters if (bill := bill_of(greeter)) is not None],
        qbo_connected=qbo_connected,
    )


def bill_entries(pairs, *, qbo_connected: bool | None = None) -> list[dict]:
    """One components/greeter_bill.html entry per (greeter, its bill). The QuickBooks
    connection is read once for the lot, not once per bill."""
    from apps.integrations import qbo
    from apps.payments import payables
    from apps.payments.forms import PayableInvoiceForm

    if pairs and qbo_connected is None:
        qbo_connected = qbo.is_connected()
    out = []
    for greeter, bill in pairs:
        bill.greeter = greeter
        out.append(
            {
                "greeter": greeter,
                "payable": bill,
                "label": f"Greeter: {greeter.person_name or 'unassigned'}",
                "state": payables.payable_json(bill, qbo_connected=qbo_connected),
                "invoice_form": PayableInvoiceForm(instance=bill, auto_id=f"gbill{bill.pk}_%s"),
                "method_id": f"gbill-{bill.pk}-method",
            }
        )
    return out


def _body(request: HttpRequest) -> dict:
    try:
        data = json.loads(request.body or b"{}")
    except ValueError as exc:
        raise DraftError("invalid request") from exc
    if not isinstance(data, dict):
        raise DraftError("invalid request")
    return data


def _refused(message: str) -> JsonResponse:
    return JsonResponse({"ok": False, "error": message}, status=400)


@login_required
@require_POST
def order_greeter_add(request: HttpRequest, lead_id: int) -> JsonResponse:
    lead = get_object_or_404(Lead.objects.real(), pk=lead_id)
    try:
        greeter = add_order_greeter(lead, _body(request), user=request.user)
    except (GreeterRefused, DraftError) as exc:
        return _refused(str(exc))
    lead = Lead.objects.get(pk=lead.pk)
    return JsonResponse(
        {
            "ok": True,
            "greeter": _payload(greeter, request.user),
            "owing": _owing(lead, request.user),
        }
    )


@login_required
@require_POST
def order_greeter_update(request: HttpRequest, pk: int) -> JsonResponse:
    greeter = get_object_or_404(
        Greeter.objects.select_related("lead").filter(lead__in=Lead.objects.real()), pk=pk
    )
    try:
        data = _body(request)
        greeter = update_greeter(greeter, data, user=request.user)
    except (GreeterRefused, DraftError) as exc:
        return _refused(str(exc))
    lead = Lead.objects.get(pk=greeter.lead_id)
    return JsonResponse(
        {
            "ok": True,
            "greeter": _payload(greeter, request.user),
            "owing": _owing(lead, request.user),
        }
    )


@login_required
@require_POST
def order_greeter_remove(request: HttpRequest, pk: int) -> JsonResponse:
    greeter = get_object_or_404(
        Greeter.objects.select_related("lead").filter(lead__in=Lead.objects.real()), pk=pk
    )
    payload = _payload(greeter, request.user)
    try:
        remove_greeter(greeter, user=request.user)
    except GreeterRefused as exc:
        message = str(exc)
        if message == ERR_CANCEL_INSTEAD and not request.user.has_payments_access:
            # Cancelling is a money action: say who can, as the money card does.
            message = f"{message} Cancelling it needs payments access."
        return _refused(message)
    return JsonResponse({"ok": True, "greeter": payload, "owing": None})


@login_required
@payment_access_required
@require_POST
def order_greeter_cancel(request: HttpRequest, lead_id: int, pk: int) -> JsonResponse:
    """Cancel one order-level greeter: ``refund`` sends its share back to the card, else
    its money is kept (a late cancel); ``reason`` is required
    (`payments.services.cancel_order_greeter`). Answers as add and edit do."""
    from apps.payments import services as payment_services

    lead = get_object_or_404(Lead.objects.real(), pk=lead_id)
    greeter = get_object_or_404(Greeter, lead=lead, reservation__isnull=True, pk=pk)
    try:
        data = _body(request)
        payment_services.cancel_order_greeter(
            lead,
            greeter,
            user=request.user,
            refund=data.get("refund") in (True, "1", 1, "true", "on"),
            reason=str(data.get("reason") or ""),
        )
    except (payment_services.PaymentError, DraftError) as exc:
        return _refused(str(exc))
    except stripe.error.StripeError as exc:
        return _refused(
            f"Stripe refused the refund, so the greeter was not cancelled: "
            f"{exc.user_message or exc}"
        )
    greeter.refresh_from_db()
    lead = Lead.objects.get(pk=lead.pk)
    return JsonResponse(
        {
            "ok": True,
            "greeter": _payload(greeter, request.user),
            "owing": _owing(lead, request.user),
        }
    )


def _when_label(greeter: Greeter) -> str:
    """`Tue Sep 1 · 09:00 EDT`: its date and time on the 24-hour staff clock, in the zone
    it was stored with (never the viewer's)."""
    if not greeter.service_date:
        return ""
    label = f"{greeter.service_date:%a %b} {greeter.service_date.day}"
    if greeter.start_time is None:
        return label
    zone = ""
    if greeter.timezone:
        try:
            moment = datetime.combine(
                greeter.service_date, greeter.start_time, tzinfo=ZoneInfo(greeter.timezone)
            )
            zone = f" {moment.tzname()}"
        except (KeyError, ValueError):
            zone = ""
    return f"{label} \u00b7 {staff_clock(greeter.start_time)}{zone}"


def _cancel_note(greeter: Greeter, kept: dict[int, Decimal]) -> str:
    """`Refunded $80.00` / `Kept $50.00` for a cancelled greeter (payments access only):
    what its cancellation sent back, or the money the order holds for it as a late cancel
    (``kept``, its prepaid share by greeter pk). Blank when that is nothing: the row
    already says Cancelled."""
    if greeter.revenue_status == Reservation.RevenueStatus.REVERSED:
        amount, said = Decimal(greeter.cancel_refund or 0), "Refunded"
    elif greeter.cancelled_at:
        amount, said = kept.get(greeter.pk, ZERO), "Kept"
    else:
        return ""
    return f"{said} ${amount:,.2f}" if amount > ZERO else ""


def order_greeter_context(lead: Lead, user) -> dict:
    """What `reservations/_order_greeters.html` reads, for the order page and the quote
    workspace: the order-level greeters (soonest first), whether one can be added, and the
    JSON the add / edit modal works from."""
    from apps.dispatch.selectors import CANCELLED_STATUSES
    from apps.leads.services import has_live_trip
    from apps.payments import services as payment_services

    from .groups import order_took_money

    rows = list(
        Greeter.objects.filter(lead=lead, reservation__isnull=True)
        .select_related("vendor", "payable")
        .order_by("service_date", "start_time", "pk")
    )
    can_add = (
        not lead.imported_history
        and lead.farm_in is None
        and lead.status != Lead.Status.DRAFT
        and not lead.is_closed
        and has_live_trip(lead)
    )
    live = list(
        lead.reservations.exclude(trip_status__in=CANCELLED_STATUSES).order_by(
            "pickup_date", "pickup_time", "pk"
        )
    )
    first = live[0] if live else None
    # What a new greeter's zone follows as staff pick its day (`greeters._zone_for`): the
    # first live trip that day, else the order's first.
    zones: dict[str, str] = {}
    for trip in live:
        if trip.pickup_date:
            zones.setdefault(trip.pickup_date.isoformat(), trip.pickup_timezone)
    # Once money has moved, or the order holds or has taken a deposit, a greeter is
    # cancelled, never removed: kept or refunded by the trip cancel rule.
    must_cancel = bool(rows) and (
        lead.status in (Lead.Status.ENGAGED, Lead.Status.BOOKED) or order_took_money(lead)
    )
    payments = user.has_payments_access
    cancel_options = {}
    if must_cancel and payments and not lead.imported_history:
        cancel_options = payment_services.greeter_cancel_options(lead, user)
    reversed_ = Reservation.RevenueStatus.REVERSED
    kept: dict[int, Decimal] = {}
    if payments and any(g.cancelled_at and g.revenue_status != reversed_ for g in rows):
        from apps.payments import trip_money

        kept = trip_money.greeter_allocation(lead)
    bills = {entry["greeter"].pk: entry for entry in greeter_bills(rows)}
    items = []
    for greeter in rows:
        item = _payload(greeter, user)
        item |= {
            "when": _when_label(greeter),
            "assigned": greeter.is_assigned,
            "name": greeter.person_name or greeter.email or greeter.mobile,
            "cancelled": bool(greeter.cancelled_at),
            "reversed": greeter.revenue_status == reversed_,
            "editable": not greeter.cancelled_at and greeter.revenue_status != reversed_,
            "mustCancel": must_cancel,
            "cancelNote": _cancel_note(greeter, kept) if payments else "",
            # Pay and what we keep: shown while the greeter is live or cancelled and kept,
            # never once its revenue is reversed (nothing is kept then).
            "showMargin": greeter.revenue_status != reversed_
            and bool(greeter.vendor_id or greeter.pay_amount),
            "marginNegative": greeter.margin < ZERO,
            "marginDisplay": f"{'-' if greeter.margin < ZERO else ''}${abs(greeter.margin):,.2f}",
        }
        if greeter.pk in cancel_options:
            item["cancel"] = {
                "url": reverse("order_greeter_cancel", args=[lead.pk, greeter.pk]),
                **cancel_options[greeter.pk],
            }
        if greeter.pricing == Greeter.Pricing.HOURLY:
            item["detail"] = f"{greeter.hours.normalize():f} h \u00d7 ${greeter.rate}"
        items.append(item)
    defaults = {
        "serviceDate": first.pickup_date.isoformat() if first and first.pickup_date else "",
        "startTime": first.pickup_time.strftime("%H:%M") if first and first.pickup_time else "",
        "timezone": first.pickup_timezone if first else "",
        "zones": zones,
    }
    return {
        "order_greeters": items,
        # Each greeter with its vendor bill, if it has one, drawn inside its row (Task 12).
        "order_greeter_rows": [{"g": item, "bill": bills.get(item["id"])} for item in items],
        "payable_methods": AffiliatePayable.Method.choices,
        "greeter_can_add": can_add,
        "greeter_defaults_json": json.dumps(defaults),
        "greeter_items_json": items,
    }
