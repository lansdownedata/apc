"""A trip's greeters: the editor posts the full list and this makes it the saved one."""

from __future__ import annotations

from datetime import date, datetime, time
from decimal import Decimal

from django.db import transaction
from django.db.models import Prefetch
from django.utils import timezone

from .models import Greeter, Reservation

# What a list that reads `Lead.quote_total` per row prefetches: only the order's own
# greeters (a trip's ride its trip's total). One query for the page, not one per row.
ORDER_GREETERS = Prefetch("greeters", queryset=Greeter.objects.filter(reservation__isnull=True))

ERR_NO_TRIP = "Add a trip before adding a greeter to the order."
ERR_HISTORY = "Greeters can't be added to an imported history order."
ERR_FARM_IN = "Greeters can't be added to a GNet farm-in order."
ERR_CANCEL_INSTEAD = "Cancel this greeter instead."
ERR_CANCELLED = "A cancelled greeter can't be changed."
ERR_ALREADY_CANCELLED = "This greeter is already cancelled."
ERR_TRIP_LEVEL = "A trip's greeters are changed in the trip editor."
ERR_HAS_BILL = "A greeter with a vendor bill can't be removed."


class GreeterRefused(ValueError):
    """The change is not allowed; the message is a sentence for the person who asked."""


@transaction.atomic
def replace_trip_greeters(trip: Reservation, rows: list[dict], *, user=None) -> list[Greeter]:
    """Make `rows` the trip's greeters. Each row (see `drafts._greeters`): optional `id`,
    `pricing`, `amount`, `rate`, `hours`, `first_name`, `last_name`, `email`, `mobile`,
    `notes`. A row with the id of one of this trip's greeters updates it (so `created_by` /
    `created_at` keep saying who first added it), a row without one is new, and a greeter
    left out is removed. Refreshes the trip's stored `extras_total` once."""
    existing = {g.pk: g for g in Greeter.objects.filter(reservation=trip)}
    posted = {row["id"] for row in rows if row.get("id") is not None}
    leaving = [pk for pk in existing if pk not in posted]
    if leaving and Greeter.objects.filter(pk__in=leaving, payable__isnull=False).exists():
        from .drafts import DraftError

        raise DraftError(ERR_HAS_BILL)
    kept: list[Greeter] = []
    for row in rows:
        greeter = existing.pop(row["id"], None) if row.get("id") is not None else None
        if greeter is None:
            greeter = Greeter(reservation=trip, lead_id=trip.lead_id, created_by=user)
        for field in (
            "pricing",
            "amount",
            "rate",
            "hours",
            "first_name",
            "last_name",
            "email",
            "mobile",
            "notes",
        ):
            setattr(greeter, field, row[field])
        greeter.save(skip_refresh=True)
        kept.append(greeter)
    for gone in existing.values():
        gone.delete()
    trip.refresh_extras_total()
    return kept


def _row(data: dict) -> dict:
    """One greeter's validated figures and person: the editor's own rules (`drafts._greeters`),
    so an order-level greeter can never hold what a trip's could not. Raises `DraftError`."""
    from .drafts import _greeters

    return _greeters([data])[0]


def _when(data: dict) -> dict:
    """The order-level form's `serviceDate` ("2026-08-03") and `startTime` ("07:45"), when
    posted: only the keys present come back, so an edit that omits them leaves them alone.
    Raises `DraftError` for a garbled value."""
    from .drafts import DraftError

    out: dict = {}
    if data.get("serviceDate") not in (None, ""):
        try:
            out["service_date"] = date.fromisoformat(str(data["serviceDate"]))
        except ValueError as exc:
            raise DraftError("the greeter's date isn't valid") from exc
    if data.get("startTime") not in (None, ""):
        try:
            out["start_time"] = time.fromisoformat(str(data["startTime"]))
        except ValueError as exc:
            raise DraftError("the greeter's start time isn't valid") from exc
    return out


def _refresh_deposit_basis(lead) -> None:
    from apps.leads.services import refresh_deposit_basis

    refresh_deposit_basis(lead.pk)


@transaction.atomic
def add_order_greeter(lead, data: dict, *, user=None) -> Greeter:
    """Add a greeter to the whole order. `data` is one editor row (`pricing`, `amount`,
    `rate`, `hours`, `firstName`, `lastName`, `email`, `mobile`, `notes`). It meets at the
    first live trip's date, time and zone, which staff can then change. Refused on an order
    with no live trip, an imported history order or a GNet farm-in order."""
    from apps.dispatch.selectors import CANCELLED_STATUSES
    from apps.leads.services import has_live_trip

    if lead.imported_history:
        raise GreeterRefused(ERR_HISTORY)
    if lead.farm_in is not None:
        raise GreeterRefused(ERR_FARM_IN)
    if not has_live_trip(lead):
        raise GreeterRefused(ERR_NO_TRIP)
    first = (
        lead.reservations.exclude(trip_status__in=CANCELLED_STATUSES)
        .order_by("pickup_date", "pickup_time", "pk")
        .first()
    )
    row = _row(data)
    row.pop("id")
    when = {"service_date": first.pickup_date, "start_time": first.pickup_time} | _when(data)
    greeter = Greeter(lead=lead, created_by=user, timezone=first.pickup_timezone, **when, **row)
    greeter.save()
    _refresh_deposit_basis(lead)
    return greeter


@transaction.atomic
def update_greeter(greeter: Greeter, data: dict, *, user=None) -> Greeter:
    """Change an order-level greeter's price, person, date and start time from one form row.
    Its zone stays the one it was given. Refused once it is cancelled or reversed, and on a
    history or GNet farm-in order, as adding is."""
    from apps.reservations.models import Reservation

    if not greeter.is_order_level:
        raise GreeterRefused(ERR_TRIP_LEVEL)
    if greeter.cancelled_at or greeter.revenue_status == Reservation.RevenueStatus.REVERSED:
        raise GreeterRefused(ERR_CANCELLED)
    if greeter.lead.imported_history:
        raise GreeterRefused(ERR_HISTORY)
    if greeter.lead.farm_in is not None:
        raise GreeterRefused(ERR_FARM_IN)
    row = _row(data) | _when(data)
    row.pop("id")
    for field, value in row.items():
        setattr(greeter, field, value)
    greeter.save()
    _refresh_deposit_basis(greeter.lead)
    return greeter


@transaction.atomic
def remove_greeter(greeter: Greeter, *, user=None) -> None:
    """Take an order-level greeter off an order that has not booked and holds no money. An
    Engaged order has its deposit authorized against the plan, and a cancelled one may still
    hold kept cash, so those, like a booked order, cancel it instead
    (`payments.services.cancel_order_greeter`)."""
    from apps.leads.models import Lead

    from .groups import order_took_money

    if not greeter.is_order_level:
        raise GreeterRefused(ERR_TRIP_LEVEL)
    lead = greeter.lead
    if lead.status in (Lead.Status.ENGAGED, Lead.Status.BOOKED) or order_took_money(lead):
        raise GreeterRefused(ERR_CANCEL_INSTEAD)
    if Greeter.objects.filter(pk=greeter.pk, payable__isnull=False).exists():
        raise GreeterRefused(ERR_HAS_BILL)
    greeter.delete()
    _refresh_deposit_basis(lead)


@transaction.atomic
def cancel_greeter(
    greeter: Greeter,
    *,
    user,
    refund: Decimal,
    whole: bool,
    keep: bool = False,
    reason: str = "",
    already_locked: bool = False,
    at: datetime | None = None,
) -> Greeter:
    """Stamp an order-level greeter cancelled once its money is settled: who, when, why
    and what went back to the card (`cancel_refund`). Refunded, or cancelled with the whole
    order or its last live trip (``whole``), it is Reversed and leaves the order total;
    kept (``keep``, a late cancel) its revenue status stands and it stays in the total.
    Moves no money: the caller has refunded first (`payments.services`). The row is locked
    and a greeter already cancelled is refused, unless ``already_locked``: the caller holds
    the lock on `greeter` and has checked it (`payments.services.cancel_order_greeter`).
    ``at`` is the moment to record (now by default): cancelled with trips, it is theirs, so
    restoring one of them finds it (`payments.services.restore_trip`)."""
    from .models import Reservation

    if not greeter.is_order_level:
        raise GreeterRefused(ERR_TRIP_LEVEL)
    if whole and keep:
        raise ValueError("A greeter cancelled with its order keeps no money.")
    locked = greeter
    if not already_locked:
        locked = Greeter.objects.select_for_update().get(pk=greeter.pk)
        reversed_ = locked.revenue_status == Reservation.RevenueStatus.REVERSED
        if locked.cancelled_at is not None or reversed_:
            raise GreeterRefused(ERR_ALREADY_CANCELLED)
    locked.cancelled_at = at or timezone.now()
    locked.cancelled_by = user
    locked.cancel_reason = (reason or "").strip()[:255]
    locked.cancel_refund = Decimal(refund)
    fields = ["cancelled_at", "cancelled_by", "cancel_reason", "cancel_refund", "updated_at"]
    if not keep:
        locked.revenue_status = Reservation.RevenueStatus.REVERSED
        fields.append("revenue_status")
    locked.save(update_fields=fields)
    for field in ("cancelled_at", "cancelled_by_id", "cancel_reason", "cancel_refund"):
        setattr(greeter, field, getattr(locked, field))
    greeter.revenue_status = locked.revenue_status
    _refresh_deposit_basis(locked.lead)
    return locked


def restore_greeter(greeter: Greeter) -> Greeter:
    """Bring back an order-level greeter cancelled with a trip that is being restored: the
    reverse of `cancel_greeter`. Its revenue is Deferred again, the cancel fields are cleared
    and it counts in the order total again. Moves no money: the caller has charged back
    first, or leaves its refund owed (`payments.services.restore_trip`). The caller holds
    the lock on `greeter` and has checked it was cancelled with that trip, and refuses one
    whose revenue was booked before its cancel (`payments.services._restoring_greeters`)."""
    from .models import Reservation

    greeter.revenue_status = Reservation.RevenueStatus.DEFERRED
    greeter.cancelled_at = None
    greeter.cancelled_by = None
    greeter.cancel_reason = ""
    greeter.cancel_refund = Decimal("0.00")
    greeter.save(
        update_fields=[
            "revenue_status",
            "cancelled_at",
            "cancelled_by",
            "cancel_reason",
            "cancel_refund",
            "updated_at",
        ]
    )
    _refresh_deposit_basis(greeter.lead)
    return greeter
