"""Reservation editor endpoints — JSON-draft save, duplicate, delete, flight verify."""

from __future__ import annotations

import json
import logging
from datetime import date, time

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.db import transaction
from django.db.models import Prefetch
from django.http import HttpResponse, HttpResponseBadRequest, JsonResponse
from django.shortcuts import get_object_or_404, redirect
from django.urls import reverse
from django.utils.http import url_has_allowed_host_and_scheme
from django.views.decorators.http import require_POST

from apps.addresses.models import Airline, Airport
from apps.dispatch import services as dispatch_services
from apps.integrations.aviationstack import AviationstackError
from apps.leads.models import HISTORY_CLOSED, Lead
from apps.leads.services import leave_draft
from apps.notifications.models import Notification

from . import editor, flights
from .drafts import FLIGHT_RE, TAIL_RE, DraftError, after_trip_saved, save_reservation_from_draft
from .flights import FlightLookupError
from .groups import (
    DUPLICATE_MAX,
    FARM_IN_TRIP_REFUSAL,
    PAID_ORDER_TRIP_REFUSAL,
    apply_to_group,
    clone_reservation,
    copy_to_dates,
    delete_group,
    group_size,
    has_farm_in,
    order_took_money,
    schedule_new_trips,
    set_group_size,
)
from .models import PILL_POSITIONS, FlightDirection, Reservation, Stop
from .routing import create_return_trip, reverse_route

log = logging.getLogger(__name__)

# Spec §9 — the toast copy for each provider failure. Anything unlisted reads as unreachable.
PROVIDER_MESSAGES = {
    "not_configured": "Flight verification isn't configured — add AVIATIONSTACK_API_KEY.",
    "invalid_key": "Flight service rejected our API key.",
    "plan": "Your aviationstack plan doesn't include this lookup.",
    "rate_limited": "Flight service is busy — please try again in a moment.",
    "quota": "Monthly flight lookups are used up.",
}
UNREACHABLE = "Couldn't reach the flight service — try again."


def _alert_la_stale(reservation: Reservation) -> None:
    """The trip was already pushed to LA — flag that LA needs a manual update."""
    if not reservation.la_reservation_id:
        return
    Notification.notify(
        reservation.lead,
        Notification.Kind.LA_CHANGED,
        title="Update LimoAnywhere",
        detail=f"Trip #{reservation.pk} changed after LA sync — edit it in LimoAnywhere.",
    )


@login_required
def reservation_draft(request, pk: int):
    """One trip as the editor's draft, for a screen that cannot carry every trip's.

    The quote and the order page serialize their lead's trips into the page, because they
    hold one lead's worth. The dispatch board holds a whole week across every customer, so
    it fetches the one trip being opened instead. `leadId` rides along because the save
    posts against a lead, and the board's rows each belong to a different one.
    """
    trip = get_object_or_404(
        Reservation.objects.select_related("lead__contact").prefetch_related(
            "named_passengers",
            Prefetch(
                "stops",
                queryset=Stop.objects.select_related(
                    "airport", "airline", "flight", "flight__airport", "flight__airline"
                ).order_by("sequence"),
            ),
        ),
        pk=pk,
    )
    return JsonResponse(
        {
            "leadId": trip.lead_id,
            "bookingContactName": trip.lead.contact.name,
            # The linked set's size, so "apply to all N" means the same here as it does
            # on the quote — the editor cannot count members it was never handed.
            "draft": editor.reservation_draft(trip, quantity=group_size(trip)),
        }
    )


@login_required
@require_POST
def reservation_save(request) -> HttpResponse:
    try:
        payload = json.loads(request.body)
    except (ValueError, TypeError):
        return HttpResponseBadRequest("invalid JSON")
    if not isinstance(payload, dict):
        return HttpResponseBadRequest("invalid payload")
    lead = get_object_or_404(Lead, pk=payload.get("lead_id"))
    instance = None
    rid = payload.get("id")
    if rid not in (None, "") and str(rid).isdigit():
        instance = lead.reservations.filter(pk=rid).first()
    editing_existing = instance is not None
    if lead.imported_history:
        # Closed as paid in LimoAnywhere (APC-146): its trips can be corrected, never added to.
        quantity = _quantity(payload)
        if instance is None or (quantity is not None and quantity > group_size(instance)):
            return HttpResponseBadRequest(HISTORY_CLOSED)
    from . import processing
    from .groups import _members

    if instance is not None:
        # A processed trip is locked (APC-102): its price is the money that was settled.
        locked = processing.lock_message(instance)
        if locked:
            return HttpResponseBadRequest(locked)
        if payload.get("applyToGroup") and instance.group_key is not None:
            siblings = _members(instance.group_key).exclude(pk=instance.pk)
            if processing.any_processed(siblings):
                return HttpResponseBadRequest(
                    "A trip in this set is processed; edit the trips one at a time."
                )
        quantity = _quantity(payload)
        if quantity is not None and quantity < group_size(instance) and order_took_money(lead):
            # Checked before the save: refused after it, the edit would half-apply.
            return HttpResponseBadRequest(PAID_ORDER_TRIP_REFUSAL)
    try:
        saved = save_reservation_from_draft(lead, payload, instance=instance, user=request.user)
    except DraftError as exc:
        return HttpResponseBadRequest(str(exc))
    leave_draft(lead)
    if editing_existing:
        _alert_la_stale(instance)
    # "Apply to all in group" first, so the copies a bigger quantity is about to make are
    # cloned from a reservation that already agrees with its siblings.
    if payload.get("applyToGroup"):
        for sibling in apply_to_group(saved):
            _alert_la_stale(sibling)
    quantity = _quantity(payload)
    if quantity is not None:
        set_group_size(saved, quantity)
    return redirect("lead_detail", pk=lead.pk)


def _quantity(payload: dict) -> int | None:
    """The editor's vehicle quantity, or None to leave the set exactly as it is.

    Absent-or-unparseable deliberately means "don't touch the size" rather than 1: a
    payload from a surface with no quantity control — an older client, the wedding
    builder — would otherwise silently collapse a set of four coaches down to one.
    """
    value = payload.get("quantity")
    if isinstance(value, bool) or not isinstance(value, int | str):
        return None
    try:
        n = int(value)
    except (TypeError, ValueError):
        return None
    return n if n >= 1 else None


def _duplicate_count(request) -> int:
    """How many copies to make: 1..DUPLICATE_MAX, and 1 for anything unparseable."""
    try:
        n = int(request.POST.get("count", 1))
    except (TypeError, ValueError):
        return 1
    return max(1, min(n, DUPLICATE_MAX))


def _back_to(request, lead_id: int) -> HttpResponse:
    """Where a trip action returns the agent.

    Growing an order is offered on the order page as well as the quote (see
    `components/trip_line.html`), and landing back on the quote is landing on the screen
    ops was trying not to be on. `next` says where they were; it arrives in a POST body,
    so it is an open redirect until it is checked against this host.
    """
    target = request.POST.get("next", "")
    if target and url_has_allowed_host_and_scheme(
        target, allowed_hosts={request.get_host()}, require_https=request.is_secure()
    ):
        return redirect(target)
    return redirect("lead_detail", pk=lead_id)


@login_required
@require_POST
def reservation_duplicate(request, pk) -> HttpResponse:
    res = get_object_or_404(Reservation.objects.select_related("lead"), pk=pk)
    if res.lead.imported_history:
        messages.error(request, HISTORY_CLOSED)
        return _back_to(request, res.lead_id)
    stops = list(res.stops.order_by("sequence"))
    last = res.lead.reservations.order_by("-sort_order").first()
    next_order = (last.sort_order + 1) if last else 0
    with transaction.atomic():
        for offset in range(_duplicate_count(request)):
            # No `group_key`: a duplicate is an independent trip. Linking a set is what
            # the editor's quantity field does (APC-14).
            clone_reservation(res, next_order + offset, stops=stops)
        schedule_new_trips(res.lead)
    return _back_to(request, res.lead_id)


@login_required
@require_POST
def reservation_reverse(request, pk) -> HttpResponse:
    """Flip a saved itinerary end-for-end (APC-16) — pickup ↔ drop-off, no clone.

    A linked set (APC-14) reverses as a whole so its members stay identical trips.
    """
    res = get_object_or_404(Reservation.objects.select_related("lead"), pk=pk)
    if res.lead.imported_history:
        messages.error(request, HISTORY_CLOSED)
        return redirect("lead_detail", pk=res.lead_id)
    from . import processing
    from .services import sheet_signature

    members = (
        [res]
        if res.group_key is None
        else list(Reservation.objects.filter(group_key=res.group_key))
    )
    if processing.any_processed(members):
        messages.error(request, "A processed trip's route can't be changed. Unlock it first.")
        return redirect("lead_detail", pk=res.lead_id)
    lead = res.lead
    prev_sheet = sheet_signature(res) if lead.status == lead.Status.BOOKED else None
    with transaction.atomic():
        reverse_route(res, propagate=True)
        # The siblings went through `apply_to_group`'s own; this is the trip itself.
        after_trip_saved(
            lead,
            res,
            is_new=False,
            prev_sheet=prev_sheet,
            prev_pickup=(res.pickup_date, res.pickup_time),
        )
    _alert_la_stale(res)
    if res.group_key is not None:
        for sibling in res.lead.reservations.exclude(pk=res.pk).filter(group_key=res.group_key):
            _alert_la_stale(sibling)
    return redirect("lead_detail", pk=res.lead_id)


@login_required
@require_POST
def reservation_return(request, pk) -> HttpResponse:
    """Create the reversed return trip for an outbound reservation (APC-15).

    Lands back on the quote workspace with the editor open on the new trip, its schedule
    blank, so the dispatcher enters only the return date and pickup time.
    """
    res = get_object_or_404(Reservation.objects.select_related("lead"), pk=pk)
    if res.lead.imported_history:
        messages.error(request, HISTORY_CLOSED)
        return redirect("lead_detail", pk=res.lead_id)
    ret = create_return_trip(res)
    url = reverse("lead_detail", args=[res.lead_id])
    return redirect(f"{url}?edit={ret.pk}")


@login_required
@require_POST
def reservation_copy_dates(request) -> HttpResponse:
    """Copy one reservation onto each selected service date (APC-17).

    `dates` is a repeated POST field of ISO dates from the workspace's multi-date picker;
    unparseable entries are dropped, and an empty result is a 400.
    """
    res = get_object_or_404(
        Reservation.objects.select_related("lead"), pk=_pk(request.POST.get("reservation"))
    )
    if res.lead.imported_history:
        messages.error(request, HISTORY_CLOSED)
        return _back_to(request, res.lead_id)
    dates: list[date] = []
    for raw in request.POST.getlist("dates"):
        try:
            dates.append(date.fromisoformat(raw))
        except (ValueError, TypeError):
            continue
    if not dates:
        return HttpResponseBadRequest("no valid dates")
    copy_to_dates(res, dates)
    return _back_to(request, res.lead_id)


@login_required
@require_POST
def reservation_group_delete(request, pk) -> HttpResponse:
    """Remove a whole linked set (APC-14) — the quote workspace shows one as one line.

    `reservation_delete`'s single-trip door still exists for a member removed from inside
    an expanded set; this is the line-level one.
    """
    res = get_object_or_404(Reservation, pk=pk)
    lead_id = res.lead_id
    _alert_la_stale(res)
    try:
        delete_group(res)
    except DraftError as exc:  # a member has charges or refunds on it (APC-101)
        messages.error(request, str(exc))
    return redirect("lead_detail", pk=lead_id)


@login_required
@require_POST
def reservation_delete(request, pk) -> HttpResponse:
    res = get_object_or_404(Reservation, pk=pk)
    lead_id = res.lead_id
    from . import processing

    if processing.lock_message(res):
        messages.error(request, "This trip is processed and can't be removed.")
        return redirect("lead_detail", pk=lead_id)
    if has_farm_in([res]):
        messages.error(request, FARM_IN_TRIP_REFUSAL)
        return redirect("lead_detail", pk=lead_id)
    if res.charges.exists():
        # Money moved for this trip (APC-101): its row is the audit trail. Cancel, don't delete.
        messages.error(
            request,
            "This trip has charges or refunds on it and can't be removed. Cancel it instead.",
        )
        return redirect("lead_detail", pk=lead_id)
    if order_took_money(res.lead):
        messages.error(request, PAID_ORDER_TRIP_REFUSAL)
        return redirect("lead_detail", pk=lead_id)
    _alert_la_stale(res)
    # The trip is about to stop existing — pull any affiliate offer first, so coverage is
    # released through the one door instead of vanishing with the CASCADE.
    dispatch_services.release_trips([res], note="Trip removed")
    lead = res.lead
    res.delete()
    # The balance due date may have run from this trip: its payment reminder follows.
    schedule_new_trips(lead)
    return redirect("lead_detail", pk=lead_id)


def _bad(message: str, code: str) -> JsonResponse:
    return JsonResponse({"error": message, "code": code}, status=400)


def _pk(value) -> int | None:
    try:
        return int(value) if value not in (None, "") else None
    except (TypeError, ValueError):
        return None


@login_required
@require_POST
def flight_verify(request) -> JsonResponse:
    """Check one flight against aviationstack (through the cache) and return its pill.

    Serves the editor (values from an unsaved draft) and the drawer (values from a saved
    stop) alike. The editor's payload carries no `stop` id — its stop→flight link is
    derived on the next save (`flights.link_flights`), never written here, because the
    draft it verifies may have no saved Stop at all. The drawer's payload does carry
    `stop` (`Stop.flight_verify_payload`) since it has no editor save path back — when
    present, `flights.link_stop` links that one stop, guarded against a stale drawer.

    `flights.verify` looks the other way once when the stop's direction is not found; the
    optional `position` ("pickup" / "dropoff", else a middle stop) only words the pill's
    warning about that, and `recheck` marks the editor's one automatic re-verify after a
    pill came back with `recheck_after`.
    """
    try:
        payload = json.loads(request.body)
    except (ValueError, TypeError):
        return _bad("invalid JSON", "bad_request")
    if not isinstance(payload, dict):
        return _bad("invalid payload", "bad_request")
    airport = Airport.objects.filter(pk=_pk(payload.get("airport"))).first()
    if airport is None:
        return _bad("Choose an airport from the list.", "airport")
    airline = Airline.objects.filter(pk=_pk(payload.get("airline"))).first()
    if airline is None:
        return _bad("Choose the airline first.", "airline")
    flight_number = str(payload.get("flight") or "").strip()
    # A tail number's shape (TAIL_RE) only applies to the Private carrier — checked here
    # so a real one reaches `flights.lookup` below, whose own `private_flight` refusal is
    # the actual, clearer reason ("private flights aren't in any airline's schedule"), not
    # a misleading "digits only" one.
    pattern = TAIL_RE if airline.is_private else FLIGHT_RE
    if not pattern.match(flight_number.upper() if airline.is_private else flight_number):
        message = (
            "Enter the tail number (e.g. N561FX)."
            if airline.is_private
            else "Enter the flight number (digits only)."
        )
        return _bad(message, "flight")
    direction = str(payload.get("direction") or "")
    if direction not in FlightDirection.values:
        return _bad("Choose Arriving or Departing to verify.", "direction")
    try:
        flight_date = date.fromisoformat(str(payload.get("date") or ""))
    except ValueError:
        return _bad("Set the trip date first.", "date")
    try:
        preferred = time.fromisoformat(str(payload.get("time") or ""))
    except ValueError:
        preferred = None
    try:
        result = flights.verify(
            airline=airline,
            flight_number=flight_number,
            airport=airport,
            direction=direction,
            flight_date=flight_date,
            preferred_time=preferred,
            recheck=payload.get("recheck") is True,
        )
    except FlightLookupError as exc:
        return _bad(exc.message, exc.code)
    except AviationstackError as exc:
        log.warning("aviationstack %s: %s", exc.code, exc.message)
        return JsonResponse(
            {"error": PROVIDER_MESSAGES.get(exc.code, UNREACHABLE), "code": exc.code},
            status=503,
        )
    stop_id = _pk(payload.get("stop"))
    if stop_id is not None:
        flights.link_stop(stop_id, result.flight)
    position = str(payload.get("position") or "")
    return JsonResponse(result.pill(position=position if position in PILL_POSITIONS else ""))
