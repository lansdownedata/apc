"""The cleaning hold (APC-95, spec 2026-10-27 §2, §4).

One manual-capture card authorization per held order, stored as a `Charge` of kind HOLD on
the order's plan: placed off-session for the highest cleaning fee among the order's held
trips, captured once for a trip that needed cleaning, released when no held trip is left to
need it. A hold is never money: placing, releasing or expiring it posts nothing to the books
and leaves the plan's deposit and balance alone. Only a capture moves money, and it posts
exactly like a trip charge (`services.record_payment`).

A card problem never raises out of here: a missing card or a decline opens one
`cleaning_hold_failed` task, notifies staff and is not retried. The trip runs regardless.
"""

from __future__ import annotations

import logging
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import TYPE_CHECKING
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import stripe
from django.conf import settings
from django.db import transaction
from django.db.models import Exists, OuterRef, Prefetch, Q
from django.utils import timezone

from apps.audit.explicit import record_update
from apps.notifications.models import Notification

from . import services, trip_money
from .models import Charge, PaymentPlan

if TYPE_CHECKING:
    from apps.leads.models import Lead

logger = logging.getLogger(__name__)

TASK_KIND = "cleaning_hold_failed"
UNBOOKED_TASK_KIND = "cleaning_hold_unbooked"
# A FAILED row's note says which failure it was: the card said no, or the hold could never
# be made (an intent Stripe would not leave awaiting capture, a key conflict, no answer).
DECLINED_NOTE = "Cleaning hold declined"
HOLD_STAFF_FAILURE = "The saved card could not be used for the hold. Replace the card."
UNPLACEABLE_NOTE = "Cleaning hold could not be placed"


class HoldLapsed(services.PaymentError):
    """The bank let the hold go before we captured it: nothing was taken, so the fee is
    collected the normal way."""


class HoldUsed(services.PaymentError):
    """No AUTHORIZED hold to capture by the time the row was locked (another trip on the
    order captured it first, or it was released): nothing was taken by this call, so the
    fee is collected the normal way."""


# --- which orders are held ------------------------------------------------------------------


# A held trip: its vehicle type carries a cleaning fee and its service type gets holds
# (Settings -> Tasks -> Cleaning hold). A trip with no service type is held.
HELD = Q(vehicle__cleaning_fee__gt=0) & (
    Q(service_type__isnull=True) | Q(service_type__cleaning_hold=True)
)


def is_held(trip) -> bool:
    """`HELD` for a trip already in memory (reads its vehicle and service type)."""
    return bool(
        trip.vehicle_id
        and trip.vehicle.cleaning_fee > 0
        and (trip.service_type_id is None or trip.service_type.cleaning_hold)
    )


def held_trips(lead) -> list:
    """The order's non-cancelled held trips (`HELD`), in pickup order."""
    from apps.dispatch.selectors import CANCELLED_STATUSES

    return list(
        lead.reservations.exclude(trip_status__in=CANCELLED_STATUSES)
        .filter(HELD)
        .select_related("vehicle")
        .order_by("pickup_date", "pickup_time", "pk")
    )


def eligible(lead, *, has_held_trip: bool | None = None) -> bool:
    """Booked, a card order (not farmed in, not billed to an account, not LimoAnywhere
    history: APC-146), with a held trip.
    `has_held_trip`, when a caller already knows it (an annotation), spares the read."""
    from apps.leads.models import Lead

    # The free checks first, then one read for the trips; the company only for a held one.
    return (
        lead.status == Lead.Status.BOOKED
        and not lead.on_account
        and not lead.imported_history
        and (bool(held_trips(lead)) if has_held_trip is None else has_held_trip)
        and not lead.is_farm_in
    )


def hold_amount(lead) -> Decimal:
    """The highest cleaning fee among the held trips (not the sum): one hold covers one
    capture."""
    return max((Decimal(t.vehicle.cleaning_fee) for t in held_trips(lead)), default=Decimal("0"))


# --- the row ---------------------------------------------------------------------------------


def _holds(lead):
    plan = PaymentPlan.objects.filter(lead=lead).first()
    if plan is None:
        return Charge.objects.none()
    return plan.charges.filter(kind=Charge.Kind.HOLD).order_by("-pk")


def current_hold(lead) -> Charge | None:
    """The order's hold in any state but FAILED (a decline is no hold), or None."""
    return _holds(lead).exclude(status=Charge.Status.FAILED).first()


def any_hold(lead) -> Charge | None:
    """The order's latest HOLD row in any state, FAILED included."""
    return _holds(lead).first()


# --- placing ---------------------------------------------------------------------------------


def place_hold(lead, *, now=None) -> Charge | None:
    """Place the order's one cleaning hold on the card on file. Returns the hold row, or
    None for an order that was never held or has no card (the task opens once).

    Idempotent. An order that already has a hold gets that row back in any settled state,
    even after its held trips were cancelled, and a decline (FAILED) is never retried. A
    row still PENDING is finished instead: with no intent id (Stripe was unreachable) the
    create is re-sent under the same idempotency key, which Stripe replays; with one (we
    stopped between Stripe's reply and the save) the intent is read back. A Stripe outage
    never raises out of here, so the cron carries on with the next order."""
    now = now or timezone.now()
    if not eligible(lead):
        return any_hold(lead)
    services.ensure_plan(lead)
    with transaction.atomic():
        plan = PaymentPlan.objects.select_for_update().get(lead=lead)
        charge = plan.charges.filter(kind=Charge.Kind.HOLD).order_by("-pk").first()
        if charge is not None and charge.status != Charge.Status.PENDING:
            return charge
        has_card = bool(plan.stripe_payment_method_id and plan.stripe_customer_id)
        if charge is None and has_card:
            charge = plan.record_charge(
                kind=Charge.Kind.HOLD, amount=hold_amount(lead), note="Cleaning hold"
            )
    if charge is None:
        _hold_failed(lead, "Cleaning hold not placed: no card on file", "No card on file")
        return None

    try:
        if charge.stripe_payment_intent_id:
            intent = services._stripe().PaymentIntent.retrieve(
                charge.stripe_payment_intent_id, expand=["latest_charge"]
            )
        else:
            intent = _create_intent(plan, charge)
    except (
        stripe.error.CardError,
        stripe.error.InvalidRequestError,
        stripe.error.IdempotencyError,
    ) as exc:
        if _in_flight(exc):
            # An overlapping run's create under the same key is still at Stripe: its
            # answer settles the row, or the next run reads it back.
            logger.warning("cleaning hold: charge %s create still in flight", charge.pk)
            return charge
        if isinstance(exc, stripe.error.IdempotencyError):
            # The key was reused for a different request: the re-send can never finish.
            logger.error("cleaning hold: idempotency conflict for charge %s: %s", charge.pk, exc)
            return _unplaceable(lead, charge, "idempotency conflict")
        # The card said no, or the saved card is gone: a decline, recorded and not retried.
        reason = (getattr(exc, "user_message", None) or str(exc))[:255]
        staff = services.staff_reason(exc, HOLD_STAFF_FAILURE)
        return _fail(
            lead, charge, reason, f"{DECLINED_NOTE}: {staff}", note=DECLINED_NOTE, staff=staff
        )
    except stripe.error.StripeError:
        logger.exception("cleaning hold: Stripe unreachable for charge %s", charge.pk)
        return charge

    # Every write from here on is conditional on the row still being PENDING: an
    # overlapping run (a cron retry on timeout) may have settled it while Stripe answered.
    if charge.stripe_payment_intent_id != intent.id:
        if not _while_pending(charge, stripe_payment_intent_id=intent.id):
            return _reread(charge)
        charge.stripe_payment_intent_id = intent.id
    state = getattr(intent, "status", "")
    if state in ("canceled", "succeeded"):
        # Not a hold any more, and nothing this job can turn back into one.
        logger.error("cleaning hold: charge %s intent %s is %s", charge.pk, intent.id, state)
        return _unplaceable(lead, charge, state)
    if state != "requires_capture":
        logger.warning(
            "cleaning hold: charge %s intent %s is %s, not awaiting capture",
            charge.pk,
            intent.id,
            getattr(intent, "status", ""),
        )
        return charge
    expires = _capture_before(intent) or now + timedelta(days=services.AUTH_HOLD_DAYS)
    if not _while_pending(
        charge, status=Charge.Status.AUTHORIZED, authorized_at=now, capture_expires_at=expires
    ):
        return _reread(charge)
    charge.refresh_from_db()
    services._snapshot_plan_card(plan, charge)
    return charge


def _while_pending(charge: Charge, **fields) -> bool:
    """Write `fields` only if the row is still PENDING; whether it was."""
    updated = Charge.objects.filter(pk=charge.pk, status=Charge.Status.PENDING).update(
        updated_at=timezone.now(), **fields
    )
    if updated:
        record_update(charge, **fields)
    return bool(updated)


def _reread(charge: Charge) -> Charge:
    """Another run settled the row first: its answer stands."""
    charge.refresh_from_db()
    logger.info("cleaning hold: charge %s already settled as %s", charge.pk, charge.status)
    return charge


def _in_flight(exc: stripe.error.StripeError) -> bool:
    """Stripe refused the create because a request under the same idempotency key is still
    running (409, `idempotency_key_in_use`): transient, not a decline or a conflict."""
    body = getattr(exc, "json_body", None) or {}
    error = body.get("error") if isinstance(body, dict) else None
    code = getattr(exc, "code", None) or (error or {}).get("code")
    return getattr(exc, "http_status", None) == 409 or code == "idempotency_key_in_use"


def _fail(lead, charge: Charge, reason: str, title: str, *, note: str, staff: str = "") -> Charge:
    """Record the hold FAILED (the cron stops trying it) and tell staff, once. `note` is
    `DECLINED_NOTE` or `UNPLACEABLE_NOTE`, so the money card can tell the two apart. Only a
    row still PENDING: one an overlapping run already authorized is left as it is. `reason` is
    the raw text kept on the row; `staff` (default `reason`) is what staff are shown."""
    if not _while_pending(
        charge, status=Charge.Status.FAILED, failure_reason=reason[:255], note=note
    ):
        return _reread(charge)
    charge.refresh_from_db()
    _hold_failed(lead, title, (staff or reason)[:255])
    return charge


def _unplaceable(lead, charge: Charge, state: str) -> Charge:
    return _fail(lead, charge, state, f"{UNPLACEABLE_NOTE}: {state}", note=UNPLACEABLE_NOTE)


def _create_intent(plan: PaymentPlan, charge: Charge):
    """The off-session, manual-capture authorization for `charge`, under its own
    idempotency key (a re-send replays Stripe's first answer)."""
    return services._stripe().PaymentIntent.create(
        amount=services._cents(charge.amount),
        currency="usd",
        customer=plan.stripe_customer_id,
        payment_method=plan.stripe_payment_method_id,
        allowed_payment_method_types=["card"],
        off_session=True,
        confirm=True,
        capture_method="manual",
        # The charge carries the issuer's real capture deadline.
        expand=["latest_charge"],
        metadata={
            "lead_id": str(plan.lead_id),
            "kind": Charge.Kind.HOLD.value,
            "charge_id": str(charge.pk),
        },
        idempotency_key=charge.idempotency_key,
    )


def _field(obj, name):
    """Stripe objects read both ways; a plain dict only by key."""
    if isinstance(obj, dict):
        return obj.get(name)
    return getattr(obj, name, None)


def _capture_before(intent) -> datetime | None:
    """The issuer's capture deadline, from the expanded charge's card details, when Stripe
    gave one (epoch seconds)."""
    charge = _field(intent, "latest_charge")
    details = _field(charge, "payment_method_details") if charge is not None else None
    card = _field(details, "card") if details is not None else None
    stamp = _field(card, "capture_before") if card is not None else None
    if isinstance(stamp, int) and not isinstance(stamp, bool):
        return datetime.fromtimestamp(stamp, tz=UTC)
    return None


def _hold_failed(lead, title: str, reason: str) -> None:
    """The hold could not be placed: one task for Customer Service (its note is `title`),
    a staff notification titled as the task with `reason` as its detail, and the order's
    alert. Once per order."""
    from apps.tasks import services as tasks
    from apps.tasks.models import Task

    if Task.objects.filter(lead=lead, kind=TASK_KIND).exists():
        return
    task = tasks.open_request_task(lead, TASK_KIND)
    task.note = title
    task.save(update_fields=["note", "updated_at"])
    Notification.notify(
        lead,
        Notification.Kind.HOLD_FAILED,
        title=Notification.Kind.HOLD_FAILED.label,
        detail=reason,
    )
    lead.has_alert = True
    lead.save(update_fields=["has_alert", "updated_at"])


# --- capturing, releasing, expiry ------------------------------------------------------------


def capture_hold(trip, amount) -> tuple[Charge, bool]:
    """Take the cleaning fee for `trip` out of the hold: `min(amount, hold)` is captured
    (Stripe lets the rest go), the row is tagged with the trip and posted like a trip charge.
    One capture per hold: a hold already captured (or none, or one captured for another
    trip) raises `HoldUsed`; one let go (EXPIRED, RELEASED, or released by the bank under
    us, then marked EXPIRED) raises `HoldLapsed`. Both are `PaymentError`s that took
    nothing: charge the card instead.

    Returns the charge and whether this call took the money for the trip: it captured, or
    adopted a capture Stripe reported with no trip. False when an earlier call for this
    same trip had already captured and tagged it (a double submit), which only finishes
    the books, so the caller records the capture once."""
    lead = trip.lead
    intent = None
    with transaction.atomic():
        plan = PaymentPlan.objects.select_for_update().get(lead=lead)
        # The row itself, held across Stripe's capture and our save: a `succeeded` webhook
        # for this intent locks the same row, so it waits and then sees the trip (APC-126).
        hold = (
            plan.charges.select_for_update()
            .filter(kind=Charge.Kind.HOLD)
            .exclude(status=Charge.Status.FAILED)
            .order_by("-pk")
            .first()
        )
        if hold is None or hold.status in (Charge.Status.SUCCEEDED, Charge.Status.PENDING):
            raise HoldUsed("No cleaning hold to capture.")
        if hold.status != Charge.Status.AUTHORIZED:
            # EXPIRED or RELEASED between our read and the lock: let go, nothing taken.
            raise HoldLapsed("The cleaning hold was let go; charge the card instead.")
        captured_now = True
        if hold.captured_at is None:
            take = min(Decimal(amount), Decimal(hold.amount)).quantize(Decimal("0.01"))
            if take <= services.ZERO:
                raise services.PaymentError("Nothing to capture from the cleaning hold.")
            intent, recovered = _capture(hold, take)
            expired = intent is None
            if recovered and not expired:
                # Our reply was lost: what Stripe took is the fact, not what we asked for.
                take = (Decimal(intent.amount_received) / 100).quantize(Decimal("0.01"))
            if not expired:
                hold.captured_at = timezone.now()
                _tag(hold, trip, take)
        else:
            # Captured at Stripe, books not finished: by a call of ours that stopped before
            # them, or seen by the webhook with no trip to book it against. This trip
            # adopts it, for what Stripe took.
            expired = False
            if hold.reservation_id not in (None, trip.pk):
                # Another trip's capture committed its tag and let go of the locks before
                # its books: that money is that trip's, not ours.
                raise HoldUsed("The cleaning hold was taken for another trip.")
            if hold.reservation_id is None:
                _tag(hold, trip, Decimal(hold.amount))
            else:
                captured_now = False
    if expired:
        mark_expired(hold)
        raise HoldLapsed("The bank released the cleaning hold; charge the card instead.")
    # The one reconcile every money path shares: SUCCEEDED and the ledger entry, once.
    charge = services.record_payment(
        plan, hold.stripe_payment_intent_id, kind=Charge.Kind.TRIP, intent=intent
    )
    if charge.status == Charge.Status.SUCCEEDED:
        _close_unbooked(lead)
    return charge, captured_now


def _close_unbooked(lead) -> None:
    """The hold is on a trip's books now: the sweep's "captured but not booked" task, if it
    opened one, has nothing left to do and closes itself (HOLD-12)."""
    from apps.tasks.models import Task

    now = timezone.now()
    for task in Task.objects.filter(lead=lead, kind=UNBOOKED_TASK_KIND, status__in=Task.UNRESOLVED):
        task.status = Task.Status.DONE
        task.completed_at = now
        task.completed_by = None
        task.save(update_fields=["status", "completed_at", "completed_by", "updated_at"])


def _tag(hold: Charge, trip, amount: Decimal) -> None:
    """The captured hold is this trip's cleaning fee, for `amount`."""
    hold.reservation = trip
    hold.amount = amount
    hold.note = "Cleaning fee from the hold"
    hold.receipt_lines = trip_money.charge_lines(trip, amount, lines=[("Cleaning fee", amount)])
    hold.save(
        update_fields=[
            "reservation",
            "amount",
            "captured_at",
            "note",
            "receipt_lines",
            "updated_at",
        ]
    )


def record_captured(plan: PaymentPlan, intent) -> Charge | None:
    """`payment_intent.succeeded` for a hold. A capture our own call already tagged with its
    trip is booked here (the same `record_payment`, once). One with no trip yet (our reply
    was lost, or someone captured it at Stripe) is only marked captured, for what Stripe
    took: it stays AUTHORIZED and unbooked until `capture_hold` adopts it for a trip, so
    nothing books money against no trip or for more than was taken."""
    pi_id = intent["id"]
    with transaction.atomic():
        hold = (
            plan.charges.select_for_update()
            .filter(kind=Charge.Kind.HOLD, stripe_payment_intent_id=pi_id)
            .first()
        )
        if hold is None or hold.status != Charge.Status.AUTHORIZED:
            return hold
        if hold.reservation_id is None:
            if hold.captured_at is None:
                received = intent.get("amount_received") or 0
                hold.captured_at = timezone.now()
                if received:
                    hold.amount = (Decimal(received) / 100).quantize(Decimal("0.01"))
                hold.save(update_fields=["captured_at", "amount", "updated_at"])
            return hold
    return services.record_payment(plan, pi_id, kind=Charge.Kind.HOLD)


def _capture(hold: Charge, take: Decimal) -> tuple[object | None, bool]:
    """Capture `take` from the hold: (intent, whether it was read back). A lost reply is
    resolved by reading the intent: captured → that intent; released by the bank → None;
    anything else → `PaymentError`."""
    try:
        intent = services._stripe().PaymentIntent.capture(
            hold.stripe_payment_intent_id,
            amount_to_capture=services._cents(take),
            idempotency_key=f"{hold.idempotency_key}-capture",
        )
        return intent, False
    except stripe.error.StripeError as exc:
        try:
            intent = services._stripe().PaymentIntent.retrieve(hold.stripe_payment_intent_id)
        except stripe.error.StripeError:
            intent = None
        status = getattr(intent, "status", "") if intent is not None else ""
        if status == "succeeded":
            return intent, True
        if status == "canceled":
            return None, True
        raise services.PaymentError(
            f"The cleaning hold could not be captured: {getattr(exc, 'user_message', None) or exc}"
        ) from exc


def release_hold(lead, *, reason: str = "") -> Charge | None:
    """Let an AUTHORIZED hold go (Stripe cancel). Any other state is returned untouched, so
    calling it twice cancels once. None when the order has no hold."""
    with transaction.atomic():
        plan = PaymentPlan.objects.select_for_update().filter(lead=lead).first()
        if plan is None:
            return None
        hold = current_hold(lead)
        if hold is None or hold.status != Charge.Status.AUTHORIZED or hold.captured_at:
            return hold
        try:
            services._stripe().PaymentIntent.cancel(hold.stripe_payment_intent_id)
        except stripe.error.StripeError as exc:
            if _stripe_status(hold) != "canceled":
                raise services.PaymentError(
                    "Stripe couldn't release the cleaning hold. Try again."
                ) from exc
            # The bank let it go before we did: that is an expiry, not our release.
            hold.status = Charge.Status.EXPIRED
            hold.save(update_fields=["status", "updated_at"])
            return hold
        hold.status = Charge.Status.RELEASED
        fields = ["status", "updated_at"]
        if reason:
            hold.note = reason[:255]
            fields.append("note")
        hold.save(update_fields=fields)
    return hold


RELEASED_BY_CANCEL = "Cleaning hold was released when the trip was cancelled"


def after_restore(lead) -> None:
    """A cancelled trip is back on the order (Restore trip). An order with no hold yet
    needs nothing here: the hourly job places one when its moment comes, restored trip
    included. An order holds one hold, ever, so a hold the cancellation let go is not
    placed a second time: Customer Service is told instead (the hold task and its alert,
    once per order), so a cleaning fee is not found uncovered after the trip."""
    if not eligible(lead):
        return
    hold = current_hold(lead)
    if hold is None or hold.status != Charge.Status.RELEASED or hold.captured_at:
        return
    _hold_failed(
        lead,
        RELEASED_BY_CANCEL,
        "The trip was restored, and the order's one cleaning hold is not placed again.",
    )


def release_if_done(lead) -> Charge | None:
    """After a trip is processed (spec §4 "Releasing"): let an AUTHORIZED, uncaptured hold go
    once no held trip on the order is left unprocessed. A hold captured, released or expired
    is left alone. Never raises: a release Stripe refuses is logged, and the hourly sweep
    lets the hold go later."""
    from apps.reservations.models import TripReview

    hold = current_hold(lead)
    if hold is None or hold.status != Charge.Status.AUTHORIZED or hold.captured_at:
        return hold
    trips = held_trips(lead)
    done = set(
        TripReview.objects.filter(reservation__in=trips, processed_at__isnull=False).values_list(
            "reservation_id", flat=True
        )
    )
    if any(trip.pk not in done for trip in trips):
        return hold
    try:
        return release_hold(lead, reason="all held trips processed")
    except services.PaymentError:
        logger.exception("cleaning hold: release after processing failed for lead %s", lead.pk)
        return hold


def _stripe_status(hold: Charge) -> str:
    """The intent's status at Stripe, or "" when Stripe can't be reached either."""
    try:
        intent = services._stripe().PaymentIntent.retrieve(hold.stripe_payment_intent_id)
    except stripe.error.StripeError:
        return ""
    return getattr(intent, "status", "") or ""


def mark_expired(charge: Charge) -> Charge:
    """The issuer dropped the hold first: AUTHORIZED becomes EXPIRED; anything else (one we
    released or captured ourselves) is left as it is. Re-read first, like
    `services.expire_authorization`."""
    charge.refresh_from_db()
    if charge.status == Charge.Status.AUTHORIZED and charge.captured_at is None:
        charge.status = Charge.Status.EXPIRED
        charge.save(update_fields=["status", "updated_at"])
    return charge


# --- the hourly job (`cleaning-holds`) -------------------------------------------------------


def _zone(trip) -> ZoneInfo:
    """The trip's own zone (blank or unknown: the business zone)."""
    try:
        return ZoneInfo(trip.pickup_timezone or settings.TIME_ZONE)
    except (ZoneInfoNotFoundError, ValueError):
        return ZoneInfo(settings.TIME_ZONE)


def _today(trip, now: datetime) -> date:
    """`now`'s date where the trip is."""
    return now.astimezone(_zone(trip)).date()


def _live_held(lead) -> list:
    """`held_trips` read from the lead's prefetched reservations (no query), in any order."""
    from apps.dispatch.selectors import CANCELLED_STATUSES

    return [
        t for t in lead.reservations.all() if t.trip_status not in CANCELLED_STATUSES and is_held(t)
    ]


def _dated(trips: list) -> list:
    """The trips with a pickup day, in pickup order: the job's clock reads their days."""
    dated = [t for t in trips if t.pickup_date is not None]
    return sorted(dated, key=lambda t: (t.pickup_date, t.pickup_time or datetime.min.time(), t.pk))


def _over(trips: list, now: datetime, release_days: int) -> bool:
    """More than `release_days` days have passed since the last held trip's day, in its
    zone: nothing is left for a hold to cover."""
    last = trips[-1]
    return last.pickup_date + timedelta(days=release_days) < _today(last, now)


def _all_processed(trips: list) -> bool:
    """Every one of these held trips has been through Trip Processing (each trip's review
    comes with the prefetch)."""
    return bool(trips) and all(
        getattr(getattr(t, "review", None), "processed_at", None) is not None for t in trips
    )


def _with_trips(queryset, prefix: str = ""):
    from apps.reservations.models import Reservation

    return queryset.prefetch_related(
        Prefetch(
            f"{prefix}reservations",
            queryset=Reservation.objects.select_related("vehicle", "service_type", "review"),
        )
    )


def _candidates(now: datetime, lead_hours: int = 0):
    """Booked card orders with a live held trip that may be today somewhere (or within
    `lead_hours` of now) and none that is behind us everywhere, and no HOLD row yet (in any
    state). One row per order."""
    from apps.dispatch.selectors import CANCELLED_STATUSES
    from apps.leads.models import Lead
    from apps.reservations.models import Reservation

    # Local dates sit within a day of UTC's, in every zone.
    latest = (now + timedelta(days=1, hours=lead_hours)).date()
    earliest = (now - timedelta(days=1)).date()
    held = Reservation.objects.filter(HELD, lead=OuterRef("pk")).exclude(
        trip_status__in=CANCELLED_STATUSES
    )
    # No join here multiplies rows; `distinct()` guards against a MySQL semi-join plan
    # that was once seen returning an order per matching trip.
    return _with_trips(
        Lead.objects.filter(status=Lead.Status.BOOKED, billing_group__isnull=True)
        .exclude(imported_history=True)
        .filter(Exists(held.filter(pickup_date__lte=latest)))
        .exclude(Exists(held.filter(pickup_date__lt=earliest)))
        .exclude(Exists(Charge.objects.filter(plan__lead=OuterRef("pk"), kind=Charge.Kind.HOLD)))
        .select_related("contact__company")
        .order_by("pk")
        .distinct()
    )


def _placement_moment(first, config) -> datetime:
    """When the order's hold is due: `hold_place_time` on the first held trip's day in its
    own zone, or `hold_lead_hours` before its pickup, whichever comes first (Moe,
    2026-11-10), so a 2:15 AM pickup is held the evening before rather than after it has
    run. A trip with no pickup time has only the hold time. The hours are real hours
    (counted in UTC), not wall-clock ones across a DST change."""
    moment = datetime.combine(first.pickup_date, config.hold_place_time, _zone(first))
    if first.pickup_time is None:
        return moment
    early = first.pickup_at.astimezone(UTC) - timedelta(hours=config.hold_lead_hours)
    return min(moment, early)


def due_for_placement(now: datetime) -> list[Lead]:
    """The `_candidates` whose placement moment (`_placement_moment`) has come. An order
    whose first held trip's day is already behind us in its zone (switched on mid-order, at
    go-live) is never held, while one booked after its moment still is, on the next run.
    Farmed-in orders, and orders whose every held trip is already processed, are skipped.

    The database narrows by date across every zone at once; the exact rule is checked per
    order in Python. A fixed handful of queries."""
    from apps.tasks.models import TaskConfig

    config = TaskConfig.load()
    due = []
    for lead in _candidates(now, config.hold_lead_hours):
        live = _live_held(lead)
        trips = _dated(live)
        if not trips or lead.is_farm_in or _all_processed(live):
            continue
        first = trips[0]
        if first.pickup_date < _today(first, now):
            continue
        if now >= _placement_moment(first, config):
            due.append(lead)
    return due


def sweep(now: datetime) -> int:
    """Settle every hold still open (PENDING or AUTHORIZED), whatever the switch: a hold
    placed while it was on is never left behind by turning it off. Returns how many changed
    or were flagged. One order's failure is logged and the sweep carries on."""
    from apps.tasks.models import TaskConfig

    config = TaskConfig.load()
    rows = _with_trips(
        Charge.objects.filter(
            kind=Charge.Kind.HOLD, status__in=(Charge.Status.PENDING, Charge.Status.AUTHORIZED)
        )
        .select_related("plan__lead__contact__company")
        .order_by("pk"),
        prefix="plan__lead__",
    )
    swept = 0
    for hold in rows:
        try:
            swept += _sweep_one(hold, now, config)
        except Exception:
            logger.exception("cleaning hold: sweep failed for charge %s", hold.pk)
    return swept


def _sweep_one(hold: Charge, now: datetime, config) -> int:
    from apps.leads.models import Lead

    lead = hold.plan.lead
    live = _live_held(lead)
    # A hold serves nothing once the order is lost, billed to an account, farmed in, or
    # has no held trip left: `eligible`, from the prefetched trips.
    needed = (
        lead.status == Lead.Status.BOOKED
        and not lead.on_account
        and not lead.is_farm_in
        and bool(live)
    )
    if hold.status == Charge.Status.PENDING:
        return _settle_pending(lead, hold, now, needed=needed, enabled=config.hold_enabled)
    if hold.captured_at is not None:
        # Money moved at Stripe: never released or expired. If no trip took it up, the
        # books are missing it, and a person books it.
        return _flag_unbooked(lead) if hold.reservation_id is None else 0
    if hold.capture_expires_at is not None and hold.capture_expires_at < now:
        return int(mark_expired(hold).status != Charge.Status.AUTHORIZED)
    trips = _dated(live)
    if not needed:
        reason = "order cancelled" if lead.status != Lead.Status.BOOKED else "no held trip left"
    elif _all_processed(live):
        # Processing releases it after the last clean trip; this catches any it missed.
        reason = "all held trips processed"
    elif trips and _over(trips, now, config.hold_release_days):
        reason = "unused after the last held trip"
    else:
        return 0
    # RELEASED, or EXPIRED when the bank had let it go first: either way, settled.
    return int(release_hold(lead, reason=reason).status != Charge.Status.AUTHORIZED)


def _settle_pending(lead, hold: Charge, now: datetime, *, needed: bool, enabled: bool) -> int:
    """A hold Stripe has not finished answering for. With nothing left to hold for, or with
    holds switched off, it is let go quietly (`_drop_pending`); otherwise `place_hold`
    re-sends or reads it back, and one still unanswered after the card-hold window is given
    up as FAILED."""
    if not needed:
        return _drop_pending(hold, note="no held trip left")
    if not enabled:
        return _drop_pending(hold, note="holds switched off")
    place_hold(lead, now=now)
    hold.refresh_from_db()
    if hold.status != Charge.Status.PENDING:
        return 1
    if hold.created_at < now - timedelta(days=services.AUTH_HOLD_DAYS):
        _unplaceable(lead, hold, "no answer from Stripe")
        return 1
    return 0


def _drop_pending(hold: Charge, *, note: str) -> int:
    """RELEASED, with no task or alert: the order no longer gets a hold. An intent Stripe
    created is cancelled first. Under the plan lock and only while the row is still
    PENDING, since overlapping runs (a cron retry on timeout) may have settled it."""
    with transaction.atomic():
        PaymentPlan.objects.select_for_update().get(pk=hold.plan_id)
        hold.refresh_from_db()
        if hold.status != Charge.Status.PENDING:
            return 0
        if hold.stripe_payment_intent_id:
            try:
                services._stripe().PaymentIntent.cancel(hold.stripe_payment_intent_id)
            except stripe.error.StripeError:
                if _stripe_status(hold) != "canceled":
                    logger.exception("cleaning hold: could not cancel pending charge %s", hold.pk)
                    return 0
        hold.status = Charge.Status.RELEASED
        hold.note = note
        hold.save(update_fields=["status", "note", "updated_at"])
    return 1


def _flag_unbooked(lead) -> int:
    """One open Accounting task (and a notification) for a captured hold no trip took up;
    none while one is still open."""
    from apps.tasks import services as tasks
    from apps.tasks.models import Task

    if Task.objects.filter(lead=lead, kind=UNBOOKED_TASK_KIND, status=Task.Status.OPEN).exists():
        return 0
    title = "Cleaning hold captured but not booked to a trip"
    task = tasks.open_request_task(lead, UNBOOKED_TASK_KIND)
    task.note = title
    task.save(update_fields=["note", "updated_at"])
    Notification.notify(
        lead,
        Notification.Kind.HOLD_UNBOOKED,
        title=title,
        detail="Process the trip with its cleaning fee to book it.",
    )
    lead.has_alert = True
    lead.save(update_fields=["has_alert", "updated_at"])
    return 1


def run_cron(now: datetime | None = None) -> int:
    """The hourly `cleaning-holds` job: the sweep, then placement. The sweep always runs;
    `hold_enabled` gates placement only. Each order on its own: one failure is logged,
    never stops the run. Returns holds swept plus placements Stripe settled this run:
    placed (AUTHORIZED) or declined (FAILED, with its task). One still waiting on Stripe
    (PENDING) and an order with no card (no row, only the task) are not counted."""
    from apps.tasks.models import TaskConfig

    now = now or timezone.now()
    # Sweep first, so a hold this run leaves PENDING waits for the next run's retry.
    processed = sweep(now)
    if not TaskConfig.load().hold_enabled:
        return processed
    for lead in due_for_placement(now):
        try:
            hold = place_hold(lead, now=now)
        except Exception:
            logger.exception("cleaning hold: placement failed for lead %s", lead.pk)
            continue
        if hold is not None and hold.status in (Charge.Status.AUTHORIZED, Charge.Status.FAILED):
            processed += 1
    return processed
