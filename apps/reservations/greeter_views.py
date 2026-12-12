"""Order-level greeter endpoints: add, change and remove one greeter on a whole order
(spec 2026-12-11, "Money: order-level" and "Staff screens"). JSON in, JSON out; the sentence
for a refusal comes back as `{"error": ...}` with a 400."""

from __future__ import annotations

import json
from datetime import datetime
from decimal import Decimal
from zoneinfo import ZoneInfo

from django.contrib.auth.decorators import login_required
from django.http import HttpRequest, JsonResponse
from django.shortcuts import get_object_or_404
from django.views.decorators.http import require_POST

from apps.core.clock import staff_clock
from apps.leads.models import Lead

from .drafts import DraftError
from .greeters import GreeterRefused, add_order_greeter, remove_greeter, update_greeter
from .models import Greeter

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
    """The greeter as the order page draws it. Prices only for payments access."""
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
    if user.has_payments_access:
        out |= {
            "amount": str(greeter.amount),
            "rate": str(greeter.rate),
            "hours": str(greeter.hours),
            "total": str(greeter.total),
        }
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
    greeter = get_object_or_404(Greeter.objects.select_related("lead"), pk=pk)
    try:
        data = _body(request)
        if not request.user.has_payments_access:
            # The form never showed them the price, so it cannot change it.
            data |= {
                "pricing": greeter.pricing,
                "amount": greeter.amount,
                "rate": greeter.rate,
                "hours": greeter.hours,
            }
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
    greeter = get_object_or_404(Greeter.objects.select_related("lead"), pk=pk)
    payload = _payload(greeter, request.user)
    try:
        remove_greeter(greeter, user=request.user)
    except GreeterRefused as exc:
        return _refused(str(exc))
    return JsonResponse({"ok": True, "greeter": payload, "owing": None})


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


def order_greeter_context(lead: Lead, user) -> dict:
    """What `reservations/_order_greeters.html` reads, for the order page and the quote
    workspace: the order-level greeters (soonest first), whether one can be added, and the
    JSON the add / edit modal works from."""
    from apps.dispatch.selectors import CANCELLED_STATUSES
    from apps.leads.services import has_live_trip

    rows = list(
        Greeter.objects.filter(lead=lead, reservation__isnull=True).order_by(
            "service_date", "start_time", "pk"
        )
    )
    can_add = (
        not lead.imported_history
        and lead.farm_in is None
        and lead.status not in (Lead.Status.LOST, Lead.Status.DRAFT)
        and has_live_trip(lead)
    )
    first = (
        lead.reservations.exclude(trip_status__in=CANCELLED_STATUSES)
        .order_by("pickup_date", "pickup_time", "pk")
        .first()
    )
    zone = first.pickup_timezone if first else ""
    items = []
    for greeter in rows:
        item = _payload(greeter, user)
        item |= {
            "when": _when_label(greeter),
            "assigned": greeter.is_assigned,
            "name": greeter.person_name or greeter.email or greeter.mobile,
            "cancelled": bool(greeter.cancelled_at),
            "reversed": greeter.revenue_status == "reversed",
            "editable": not greeter.cancelled_at and greeter.revenue_status != "reversed",
        }
        if user.has_payments_access and greeter.pricing == Greeter.Pricing.HOURLY:
            item["detail"] = f"{greeter.hours.normalize():f} h \u00d7 ${greeter.rate}"
        items.append(item)
    defaults = {
        "serviceDate": first.pickup_date.isoformat() if first and first.pickup_date else "",
        "startTime": first.pickup_time.strftime("%H:%M") if first and first.pickup_time else "",
    }
    return {
        "order_greeters": items,
        "greeter_can_add": can_add,
        "greeter_zone": zone,
        "greeter_defaults_json": json.dumps(defaults),
        "greeter_items_json": items,
    }
