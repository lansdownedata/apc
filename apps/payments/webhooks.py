"""Stripe webhook processing — reconcile deposit + balance outcomes."""

import logging
from datetime import timedelta

from django.db import IntegrityError, transaction
from django.db.models import Q
from django.utils import timezone

from apps.notifications.models import Notification

from . import services
from .models import Charge, PaymentPlan, StripeEvent

logger = logging.getLogger(__name__)


_SUCCESS_KINDS = {
    "deposit": Charge.Kind.DEPOSIT,
    "balance": Charge.Kind.BALANCE,
    "final": Charge.Kind.FINAL,
    "trip": Charge.Kind.TRIP,
    # A cleaning-hold capture whose books never finished inline (APC-95): booked once if
    # our capture already tagged it with its trip, else only marked captured
    # (`holds.record_captured`).
    "hold": Charge.Kind.HOLD,
}


# How long a delivery owns an event it is handling. Past this, a retry may take it over:
# the earlier one is gone (a request is cut off long before, by the 30 s router timeout).
EVENT_LEASE = timedelta(minutes=2)


class EventInFlight(Exception):
    """Another delivery of this event is being handled right now; Stripe should retry."""


def handle_delivery(event) -> None:
    """One webhook delivery, handled once (APC-126).

    Stripe retries an event until it sees a 200, and retries can overlap, so the unique
    `StripeEvent.event_id` is the gate. The delivery that inserts the row handles the event
    and marks it processed; a later delivery of a processed event is acknowledged without
    reaching the handler. One whose handling never finished (the handler raised, so Stripe
    saw a 500 and retries) is handled again by the next delivery to claim it — unless the
    claim is younger than `EVENT_LEASE`, when that delivery may still be running:
    `EventInFlight` sends Stripe away to come back later, rather than acknowledging an
    event that may yet fail. A payload with no id (a hand-built one in a test) is handled
    but not recorded.
    """
    event_id = event.get("id")
    if not event_id:
        process_stripe_event(event)
        return
    logged = _claim(event)
    if logged is None:
        return
    process_stripe_event(event)
    logged.mark_processed()


def _claim(event) -> StripeEvent | None:
    """This delivery's hold on the event: its new log row, or the existing unprocessed one
    re-stamped. None when the event is already processed."""
    try:
        with transaction.atomic():
            return StripeEvent.objects.create(
                event_id=event["id"], event_type=event["type"], payload=dict(event)
            )
    except IntegrityError:
        pass
    with transaction.atomic():
        logged = StripeEvent.objects.select_for_update().get(event_id=event["id"])
        if logged.processed:
            return None
        if logged.updated_at > timezone.now() - EVENT_LEASE:
            raise EventInFlight(event["id"])
        logged.save(update_fields=["updated_at"])  # the claim's time, for the next retry
    return logged


def process_stripe_event(event) -> None:
    etype = event["type"]
    obj = event["data"]["object"]
    if etype == "payment_intent.succeeded":
        _payment_succeeded(obj)
    elif etype == "payment_intent.amount_capturable_updated":
        # APC-26: under manual capture `succeeded` fires at *capture*, days later — this
        # is the only event that says the customer paid at checkout. Both endpoints
        # (dev + prod) must subscribe to it, or engaged orders never appear.
        _payment_authorized(obj)
    elif etype == "payment_intent.payment_failed":
        _balance_failed(obj)
    elif etype == "payment_intent.canceled":
        # APC-95: only a cleaning hold reads this. Both endpoints (dev + prod) must
        # subscribe to it, or a hold the bank drops stays AUTHORIZED until the sweep.
        _hold_canceled(obj)


def _payment_authorized(intent) -> None:
    """A deposit hold was placed — record it and engage the order. No money has moved."""
    if (intent.get("metadata") or {}).get("kind") != Charge.Kind.DEPOSIT:
        return
    plan = _plan_from_metadata(intent)
    if plan is None:
        return
    try:
        services.record_authorization(plan, intent["id"])
    except services.PaymentError:
        logger.exception("authorization webhook could not reconcile %s", intent.get("id"))


def _plan_from_metadata(obj):
    lead_id = (obj.get("metadata") or {}).get("lead_id")
    if not lead_id:
        return None
    return PaymentPlan.objects.filter(lead_id=lead_id).select_related("lead").first()


def _payment_succeeded(intent) -> None:
    """The single success entry point. Branches on `metadata.kind`; plan flags are left to
    `record_payment` → `sync_plan_from_collected`, which already covers the deposit case."""
    kind = _SUCCESS_KINDS.get((intent.get("metadata") or {}).get("kind"))
    if kind is None:
        return
    plan = _plan_from_metadata(intent)
    if plan is None:
        return

    # `charge_balance` / `charge_saved_card` / `charge_trip` confirm off-session and settle
    # inline, but their success event still arrives here. A cheap exit for the common
    # case; the one that raced them is settled under `record_payment`'s row lock.
    if plan.charges.filter(
        stripe_payment_intent_id=intent["id"], status=Charge.Status.SUCCEEDED
    ).exists():
        return

    try:
        if kind == Charge.Kind.HOLD:
            from . import holds

            holds.record_captured(plan, intent)
        else:
            services.record_payment(plan, intent["id"], kind=kind)
    except Exception:
        logger.exception("Payment reconcile failed for intent %s", intent.get("id"))


def _hold_canceled(intent) -> None:
    """The issuer (or Stripe) let a cleaning hold go before we captured it: EXPIRED, so a
    cleaning fee found later is charged the normal way. `holds.mark_expired` leaves a hold
    we released or captured ourselves as it is (our own cancel fires this event too)."""
    if (intent.get("metadata") or {}).get("kind") != Charge.Kind.HOLD:
        return
    pi_id = intent.get("id")
    if not pi_id:
        return
    from . import holds

    hold = Charge.objects.filter(kind=Charge.Kind.HOLD, stripe_payment_intent_id=pi_id).first()
    if hold is None:
        return
    with transaction.atomic():
        # The plan first, as `release_hold` and `capture_hold` take it: a release still
        # inside its Stripe call finishes before this reads the row, so RELEASED holds.
        PaymentPlan.objects.select_for_update().get(pk=hold.plan_id)
        holds.mark_expired(Charge.objects.select_for_update().get(pk=hold.pk))


def _balance_failed(intent) -> None:
    kind = (intent.get("metadata") or {}).get("kind")
    if kind == Charge.Kind.HOLD:
        # A declined cleaning hold is no balance failure: `holds.place_hold` already
        # recorded it FAILED, opened its task and notified, inline.
        return
    plan = _plan_from_metadata(intent)
    if plan is None:
        return
    pi_id = intent.get("id")
    went_through = (Charge.Status.SUCCEEDED, Charge.Status.AUTHORIZED)
    if (
        pi_id
        and plan.charges.filter(stripe_payment_intent_id=pi_id, status__in=went_through).exists()
    ):
        # An earlier attempt's failure arriving after the same intent succeeded or was
        # authorized (Stripe does not promise order): the money is real, nothing failed.
        return
    if (intent.get("metadata") or {}).get("restore_trip"):
        # A Restore trip charge-back the card refused (`services._charge_back`): whoever
        # pressed Restore was shown the reason and nothing was restored. No balance failed.
        _mark_failed(plan, pi_id, intent)
        return
    if kind == Charge.Kind.DEPOSIT or (kind == Charge.Kind.BALANCE and _on_page(plan, intent)):
        # PAY-03: a deposit attempt fails with the customer on the pay page, who sees the
        # error and tries again. Record the attempt; the balance, the lead's alert and the
        # staff bell are no business of it. The same goes for a balance paid on the pay
        # page or the staff Payment element: only an off-session charge (the 30-day run,
        # Retry balance, Charge card) fails the balance, so one typo on a page can't take
        # a scheduled balance off the run.
        _mark_failed(plan, pi_id, intent)
        return
    # A final bill or a trip charge is money on top of a booked balance that may well be
    # paid — its failure mustn't mark that balance failed.
    final = kind in (Charge.Kind.FINAL, Charge.Kind.TRIP)
    default = {
        Charge.Kind.FINAL: "Final bill charge failed",
        Charge.Kind.TRIP: "Trip charge failed",
    }.get(kind, "Balance charge failed")
    error = intent.get("last_payment_error") or {}
    reason = (error.get("message") or default)[:255]
    # Staff read Stripe's decline message only for a card error; any other text is
    # developer wording (see `services.staff_reason`).
    is_card_message = error.get("type") == "card_error" and error.get("message")
    staff = reason if is_card_message else services.STAFF_CHARGE_FAILURE

    plan.fail_reason = staff
    fields = ["fail_reason", "updated_at"]
    if not final:
        plan.balance_status = PaymentPlan.BalanceStatus.FAILED
        fields.append("balance_status")
    plan.save(update_fields=fields)

    plan.lead.has_alert = True
    plan.lead.save(update_fields=["has_alert", "updated_at"])

    already_failed = (
        bool(pi_id)
        and plan.charges.filter(
            stripe_payment_intent_id=pi_id, status=Charge.Status.FAILED
        ).exists()
    )
    _mark_failed(plan, pi_id, intent, reason=reason)
    if not already_failed:
        # An inline off-session decline already raised this alert; the webhook that follows
        # it is the same decline, not a second one.
        Notification.notify(
            plan.lead, Notification.Kind.BALANCE_FAILED, title=default, detail=staff
        )


def _on_page(plan, intent) -> bool:
    """The intent is an on-session one, confirmed on a page by whoever is looking at it:
    its row carries the client secret `services.open_intent_for` hands the page. An
    off-session charge's row never has one."""
    match = Q()
    if intent.get("id"):
        match |= Q(stripe_payment_intent_id=intent["id"])
    charge_id = str((intent.get("metadata") or {}).get("charge_id") or "")
    if charge_id.isdigit():
        match |= Q(pk=int(charge_id))
    if not match:
        return False
    return plan.charges.filter(match).exclude(stripe_client_secret="").exists()


def _mark_failed(plan, pi_id, intent, *, reason: str = "") -> None:
    """Mark the plan's rows for this intent failed: only a PENDING attempt can fail. One
    that succeeded, is held or was released or let lapse is past failing."""
    if not pi_id:
        return
    reason = (reason or (intent.get("last_payment_error") or {}).get("message") or "")[:255]
    for charge in plan.charges.filter(stripe_payment_intent_id=pi_id, status=Charge.Status.PENDING):
        charge.status = Charge.Status.FAILED
        charge.failure_reason = reason
        charge.save(update_fields=["status", "failure_reason", "updated_at"])
