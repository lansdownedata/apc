"""A trip's greeters: the editor posts the full list and this makes it the saved one."""

from __future__ import annotations

from datetime import date, datetime, time
from decimal import Decimal
from zoneinfo import ZoneInfo

from django.conf import settings
from django.db import transaction
from django.db.models import Prefetch
from django.utils import timezone

from .models import Greeter, Reservation

# What a list that reads `Lead.quote_total` per row prefetches: only the order's own
# greeters (a trip's ride its trip's total). One query for the page, not one per row.
ORDER_GREETERS = Prefetch("greeters", queryset=Greeter.objects.filter(reservation__isnull=True))
# What the trip editor reads per greeter (who is paid, whether it is billed): an order page's
# trips prefetch their greeters with both, so the drafts cost no query per row.
TRIP_GREETERS = Prefetch(
    "reservations__greeters", queryset=Greeter.objects.select_related("vendor", "payable")
)

ERR_NO_TRIP = "Add a trip before adding a greeter to the order."
ERR_HISTORY = "Greeters can't be added to an imported history order."
ERR_FARM_IN = "Greeters can't be added to a GNet farm-in order."
ERR_CANCEL_INSTEAD = "Cancel this greeter instead."
ERR_CANCELLED = "A cancelled greeter can't be changed."
ERR_ALREADY_CANCELLED = "This greeter is already cancelled."
ERR_TRIP_LEVEL = "A trip's greeters are changed in the trip editor."
ERR_HAS_BILL = "A greeter with a vendor bill can't be removed."
ERR_BILLED_VENDOR = "{who} is on a vendor bill, so who it's paid to can't change."
ERR_APPROVED_PAY = "{who}'s vendor bill is approved, so its pay can't change."
ERR_INVOICED_PAY = "{who}'s vendor invoice is in, so its pay can't be 0."
ERR_NO_PAYEE = "Pick who {whom} is paid to, or set the pay to 0."
# On a billing-account invoice (spec 2026-12-11): the line is frozen, as a trip's is.
ERR_INVOICED_CHANGE = "On {label}. Void and replace it to change the price."
ERR_INVOICED_CANCEL = "On {label}. Void it first."

# What a greeter is paid: set from a form row only when the row carries it.
PAY_FIELDS = ("vendor_id", "pay_amount")


def shown_to_customer(greeters) -> list[Greeter]:
    """The greeters a customer or planner page lists, soonest first: priced above $0 (a
    free one is staff-only) and not refunded. A late cancel whose money was kept still
    counts in the order's total, so it stays, and the page says it was cancelled."""
    reversed_ = Reservation.RevenueStatus.REVERSED
    rows = [g for g in greeters if g.total > 0 and g.revenue_status != reversed_]
    return sorted(rows, key=lambda g: (g.service_date or date.max, g.start_time or time.min, g.pk))


def order_greeters_shown(lead) -> list[Greeter]:
    """`shown_to_customer` over the order's own greeters. Reads a prefetched `greeters`
    (`ORDER_GREETERS`, or every greeter on the order) without a query."""
    return shown_to_customer(g for g in lead.greeters.all() if g.reservation_id is None)


def person_of(greeter: Greeter) -> dict | None:
    """`{"name", "cell": {"tel", "display"} | None}` for a page that may name the greeter,
    or None while neither a name nor a mobile is set, and always None once it is cancelled:
    a greeter who isn't coming is never the customer's contact. The caller decides whether
    the page may: a booked order only, and on the planner portal a trip's greeter waits for
    its trip to be Dispatched, as the driver does."""
    from apps.core.phone import to_e164
    from apps.core.templatetags.phone_filters import phone_display

    if greeter.cancelled_at is not None:
        return None
    tel = to_e164(greeter.mobile) or ""
    if not greeter.person_name and not tel:
        return None
    cell = {"tel": tel, "display": phone_display(tel)} if tel else None
    return {"name": greeter.person_name, "cell": cell}


def info_of(greeter: Greeter) -> str:
    """`Ana Diaz · (202) 555-0142`, the greeter as a message names them (`{greeter_info}`);
    blank while there is no person to name, and once the greeter is cancelled."""
    person = person_of(greeter)
    if person is None:
        return ""
    cell = person["cell"]["display"] if person["cell"] else ""
    return f"{person['name']} · {cell}" if person["name"] and cell else person["name"] or cell


def _told(greeter: Greeter) -> tuple[str, str]:
    """Who the customer would be told about: the name and mobile a change is judged on."""
    return (greeter.person_name, greeter.mobile)


def _service_date(greeter: Greeter) -> date | None:
    """The day it meets: its own, or its trip's pickup day for a trip-level greeter."""
    if greeter.reservation_id is not None:
        return greeter.reservation.pickup_date
    return greeter.service_date


def announce(greeter: Greeter, before: tuple[str, str] | None) -> None:
    """Tell the customer who their greeter is, when ``greeter`` has just been saved with a
    person that differs from ``before`` (what `_told` read ahead of the change, None for a
    new greeter). Only a booked order's live greeter, never an imported history or GNet
    farm-in order's, and never one whose day has passed in its zone. Saving the same name
    and mobile again, or editing notes, price, pay, date or time, tells no one. The message
    is queued with the save and goes out once it commits (`events.emit`)."""
    from apps.leads.models import Lead
    from apps.messaging import events

    lead = greeter.lead
    if lead.status != Lead.Status.BOOKED or lead.imported_history or lead.farm_in is not None:
        return
    info = info_of(greeter)
    if not info or _told(greeter) == (before or ("", "")):
        return
    day = _service_date(greeter)
    zone = greeter.zone
    if greeter.reservation_id is not None:
        zone = ZoneInfo(greeter.reservation.pickup_timezone or settings.TIME_ZONE)
    if day is None or day < timezone.now().astimezone(zone).date():
        return
    events.emit(
        "greeter_assigned", lead, values={"greeter_info": info, "greeter_id": str(greeter.pk)}
    )


class GreeterRefused(ValueError):
    """The change is not allowed; the message is a sentence for the person who asked."""


def bill_of(greeter: Greeter):
    """The greeter's vendor bill (`AffiliatePayable`), or None. Reads a select_related one."""
    from apps.payments.models import AffiliatePayable

    if greeter.pk is None:
        return None
    try:
        return greeter.payable
    except AffiliatePayable.DoesNotExist:
        return None


def pay_refusal(greeter: Greeter, row: dict, *, who: str) -> str | None:
    """Why `row` can't change who `greeter` is paid or how much, or None. Once it has a
    vendor bill its vendor is fixed (a bill always has a vendor); once that bill is
    approved its pay is fixed too, as an approved farm-out payable's expected amount is, and
    once the vendor's invoice is in its pay can't drop to 0 (a draft bill with no invoice is
    removed instead: `_settle_bill`). The bill's row is locked for the caller's transaction,
    as approving it locks it, so an approval can't land between this check and the save."""
    from apps.payments.models import AffiliatePayable

    payable = bill_of(greeter)
    if payable is None:
        return None
    payable = AffiliatePayable.objects.select_for_update().get(pk=payable.pk)
    if "vendor_id" in row and row["vendor_id"] != greeter.vendor_id:
        return ERR_BILLED_VENDOR.format(who=who)
    if (
        "pay_amount" in row
        and payable.status != AffiliatePayable.Status.DRAFT
        and Decimal(row["pay_amount"]) != Decimal(greeter.pay_amount or 0)
    ):
        return ERR_APPROVED_PAY.format(who=who)
    if "pay_amount" in row and Decimal(row["pay_amount"]) == 0 and _invoiced(payable):
        return ERR_INVOICED_PAY.format(who=who)
    return None


def _invoiced(payable) -> bool:
    return bool(
        payable.invoice_amount is not None or payable.invoice_number or payable.invoice_file
    )


def payee_refusal(greeter: Greeter, *, who: str) -> str | None:
    """Why `greeter`, as it is about to be saved, can't be: pay above 0 with nobody to pay,
    whether the vendor came with this change or was already saved."""
    if Decimal(greeter.pay_amount or 0) > 0 and greeter.vendor_id is None:
        return ERR_NO_PAYEE.format(whom=who[0].lower() + who[1:])
    return None


def _settle_bill(greeter: Greeter) -> None:
    """A draft bill follows the greeter's pay: its expected amount moves with it, and at 0
    the bill (no invoice yet, `pay_refusal` saw to that) is removed, so no $0 bill lingers.
    The greeter's next job-done pass makes a new one if pay comes back. A refunded greeter
    (Reversed) is owed no pay either (spec: a cancelled greeter gets no payable), so its
    draft bill goes the same way while no vendor invoice is in."""
    from apps.payments import payables
    from apps.payments.models import AffiliatePayable

    bill = bill_of(greeter)
    if bill is None or bill.status != AffiliatePayable.Status.DRAFT:
        return
    reversed_ = greeter.revenue_status == Reservation.RevenueStatus.REVERSED
    if (reversed_ or Decimal(greeter.pay_amount or 0) == 0) and not _invoiced(bill):
        bill.delete()
        greeter._state.fields_cache.pop("payable", None)
        return
    payables.refresh_for_greeter(greeter)


@transaction.atomic
def replace_trip_greeters(trip: Reservation, rows: list[dict], *, user=None) -> list[Greeter]:
    """Make `rows` the trip's greeters. Each row (see `drafts._greeters`): optional `id`,
    `pricing`, `amount`, `rate`, `hours`, `first_name`, `last_name`, `email`, `mobile`,
    `notes`, and when posted `vendor_id` / `pay_amount`. A row with the id of one of this
    trip's greeters updates it (so `created_by` / `created_at` keep saying who first added
    it), a row without one is new, and a greeter left out is removed. A billed greeter keeps
    its vendor, and its pay once the bill is approved (`pay_refusal`). Refreshes the trip's
    stored `extras_total` once."""
    from .drafts import DraftError

    # Locked, so two saves of the same trip tell the customer once (`announce`).
    existing = {
        g.pk: g
        for g in Greeter.objects.filter(reservation=trip)
        .select_related("payable")
        .select_for_update(of=("self",))
    }
    known = {_told(g) for g in existing.values()}
    posted = {row["id"] for row in rows if row.get("id") is not None}
    leaving = [pk for pk in existing if pk not in posted]
    if leaving and any(bill_of(existing[pk]) is not None for pk in leaving):
        raise DraftError(ERR_HAS_BILL)
    kept: list[Greeter] = []
    told: dict[int, tuple[str, str] | None] = {}
    for number, row in enumerate(rows, start=1):
        greeter = existing.pop(row["id"], None) if row.get("id") is not None else None
        before = _told(greeter) if greeter is not None else None
        new = greeter is None
        if greeter is None:
            greeter = Greeter(reservation=trip, lead_id=trip.lead_id, created_by=user)
        refused = pay_refusal(greeter, row, who=f"Greeter {number}")
        if refused:
            raise DraftError(refused)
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
        for field in PAY_FIELDS:
            if field in row:
                setattr(greeter, field, row[field])
        refused = payee_refusal(greeter, who=f"Greeter {number}")
        if refused:
            raise DraftError(refused)
        if new and _told(greeter) in known:
            before = _told(greeter)  # the same person removed and re-added: not news
        greeter.save(skip_refresh=True)
        _settle_bill(greeter)
        kept.append(greeter)
        told[greeter.pk] = before
    for gone in existing.values():
        gone.delete()
    trip.refresh_extras_total()
    for greeter in kept:
        announce(greeter, told[greeter.pk])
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


def _zone_for(trips: list[Reservation], day: date | None) -> str:
    """The zone an order-level greeter meeting on ``day`` is stored in: the first live trip
    that day (a DCA to LAX order's LA leg is Pacific), else the order's first live trip.
    ``trips`` are the order's live trips by pickup."""
    same_day = next((t for t in trips if day is not None and t.pickup_date == day), None)
    return (same_day or trips[0]).pickup_timezone


@transaction.atomic
def add_order_greeter(lead, data: dict, *, user=None) -> Greeter:
    """Add a greeter to the whole order. `data` is one editor row (`pricing`, `amount`,
    `rate`, `hours`, `firstName`, `lastName`, `email`, `mobile`, `notes`, and who it is paid:
    `vendor`, `payAmount`). It meets at the first live trip's date and time unless staff
    pick others, in the zone of the live trip on its day (`_zone_for`). Refused on an order
    with no live trip, an imported history order or a GNet farm-in order. The order's row
    is locked first, as a last-trip cancel locks it, so a greeter never lands on an order
    whose last trip has just been cancelled."""
    from apps.dispatch.selectors import CANCELLED_STATUSES
    from apps.leads.models import Lead
    from apps.leads.services import has_live_trip

    Lead.objects.select_for_update(of=("self",)).filter(pk=lead.pk).first()
    if lead.imported_history:
        raise GreeterRefused(ERR_HISTORY)
    if lead.farm_in is not None:
        raise GreeterRefused(ERR_FARM_IN)
    if not has_live_trip(lead):
        raise GreeterRefused(ERR_NO_TRIP)
    trips = list(
        lead.reservations.exclude(trip_status__in=CANCELLED_STATUSES).order_by(
            "pickup_date", "pickup_time", "pk"
        )
    )
    first = trips[0]
    row = _row(data)
    row.pop("id")
    when = {"service_date": first.pickup_date, "start_time": first.pickup_time} | _when(data)
    zone = _zone_for(trips, when["service_date"])
    greeter = Greeter(lead=lead, created_by=user, timezone=zone, **when, **row)
    refused = payee_refusal(greeter, who="This greeter")
    if refused:
        raise GreeterRefused(refused)
    greeter.save()
    _refresh_deposit_basis(lead)
    announce(greeter, None)
    return greeter


def invoiced_on(greeters) -> str | None:
    """The label of the invoice the first of `greeters` that is on one is on, else None."""
    from apps.billing.models import InvoiceLine

    line = (
        InvoiceLine.objects.filter(greeter__in=list(greeters))
        .select_related("invoice")
        .order_by("pk")
        .first()
    )
    return line.invoice.label if line else None


def _rebills(greeter: Greeter, row: dict) -> bool:
    """Whether `row` changes what an invoice bills for `greeter`: its pricing, the figures of
    that pricing (amount; or rate and hours), its service date or its start time."""
    figures = ("amount",) if row["pricing"] == Greeter.Pricing.FIXED else ("rate", "hours")
    billed = ("pricing", *figures, "service_date", "start_time")
    return any(f in row and row[f] != getattr(greeter, f) for f in billed)


@transaction.atomic
def update_greeter(greeter: Greeter, data: dict, *, user=None) -> Greeter:
    """Change an order-level greeter's price, person, pay, date and start time from one form
    row, and return it as saved. Its zone stays the one it was given. Once it has a vendor
    bill its vendor is fixed, and its pay too once that bill is approved; a draft bill
    follows the new pay. Refused once it is cancelled or reversed, read on its locked row so
    a cancel that landed after ``greeter`` was read is seen, and on a history or GNet farm-in
    order, as adding is. While it is on a billing-account invoice, what the invoice billed
    (its price, date and start time) is refused until that invoice is voided; its person,
    notes, vendor and pay stay editable, and a save that posts the billed figures unchanged
    passes. Repriced once its revenue is recognised, the books are trued up to the new
    price in the same transaction (`payments.ledger.true_up_greeter`)."""
    from apps.reservations.models import Reservation

    if not greeter.is_order_level:
        raise GreeterRefused(ERR_TRIP_LEVEL)
    # Every check and the save read the locked row: a stale copy never makes an old change
    # look new, and never writes back a cancel or a recognition it did not see.
    locked = (
        Greeter.objects.select_for_update(of=("self",))
        .select_related("lead", "payable")
        .get(pk=greeter.pk)
    )
    if locked.cancelled_at or locked.revenue_status == Reservation.RevenueStatus.REVERSED:
        raise GreeterRefused(ERR_CANCELLED)
    if locked.lead.imported_history:
        raise GreeterRefused(ERR_HISTORY)
    if locked.lead.farm_in is not None:
        raise GreeterRefused(ERR_FARM_IN)
    row = _row(data) | _when(data)
    row.pop("id")
    rebills = _rebills(locked, row)
    if rebills:
        label = invoiced_on([locked])
        if label:
            raise GreeterRefused(ERR_INVOICED_CHANGE.format(label=label))
    refused = pay_refusal(locked, row, who="This greeter")
    if refused:
        raise GreeterRefused(refused)
    before = _told(locked)
    for field, value in row.items():
        setattr(locked, field, value)
    refused = payee_refusal(locked, who="This greeter")
    if refused:
        raise GreeterRefused(refused)
    locked.save()
    if rebills and locked.revenue_status == Reservation.RevenueStatus.RECOGNIZED:
        # Its revenue is already booked: the books follow the new price in this same
        # transaction, so a raise is revenue owed and a cut gives it back.
        from apps.payments import ledger

        ledger.true_up_greeter(locked)
    _settle_bill(locked)
    _refresh_deposit_basis(locked.lead)
    announce(locked, before)
    return locked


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
    if not keep:
        _settle_bill(locked)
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
