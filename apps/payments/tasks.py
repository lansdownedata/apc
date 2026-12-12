import logging
from datetime import timedelta
from zoneinfo import ZoneInfo

from django.conf import settings
from django.db.models import F, Q
from django.utils import timezone

from apps.reservations.models import EARNED_TERMINAL_STATUSES, Greeter, Reservation

from . import ledger, reports, services
from .models import Charge, PaymentPlan

logger = logging.getLogger(__name__)

# The zone whose date is furthest ahead (UTC+14): no greeter's own "today" is later.
_FURTHEST_AHEAD_ZONE = ZoneInfo("Pacific/Kiritimati")

# Old enough never to race the customer's own `complete` POST or a just-in-time webhook.
RECONCILE_MIN_AGE = timedelta(minutes=10)
# Cron endpoints are synchronous HTTP behind Heroku's 30 s router timeout — a backlog drains
# across runs rather than timing out on one.
RECONCILE_BATCH = 50


def sweep_authorization_holds(now=None) -> int:
    """Resolve deposit holds that are running out or already gone (APC-26, Exception 1).

    **Stripe is the fact; `capture_expires_at` is only a prediction.** The issuer sets the
    real window and debit is often shorter than credit, so a hold Stripe still reports as
    `requires_capture` is left alone even past our estimate — expiring it ourselves would
    throw away money we could still take. Our clock earns its keep by warning staff early
    enough to act.

    Returns how many holds were resolved or newly warned about.
    """
    now = now or timezone.now()
    open_holds = (
        Charge.objects.filter(kind=Charge.Kind.DEPOSIT, status=Charge.Status.AUTHORIZED)
        .exclude(stripe_payment_intent_id="")
        .select_related("plan__lead")
        # nulls_last explicitly: a bare ASC puts NULLs first on MySQL (local + test) and
        # last on Postgres (prod), so a backlog of deadline-less holds would eat the whole
        # batch on one engine and never be reached on the other. Soonest deadline first.
        .order_by(F("capture_expires_at").asc(nulls_last=True))[:RECONCILE_BATCH]
    )
    handled = 0
    for charge in open_holds:
        try:
            intent = services._stripe().PaymentIntent.retrieve(charge.stripe_payment_intent_id)
            if intent.status == "requires_capture":
                if _warn_if_expiring(charge, now):
                    handled += 1
            elif intent.status == "canceled":
                # `canceled` is what an auto-released authorization becomes — the only
                # status that means the money went back.
                services.expire_authorization(charge)
                handled += 1
            elif intent.status == "succeeded":
                # Captured somewhere we didn't hear about (the Stripe dashboard, or a
                # `confirm_order` whose local save lost the race after the capture went
                # through). Money HAS moved — booking it is right; expiring it would post
                # no ledger entry and tell the customer "no money was taken".
                services.record_payment(
                    charge.plan, charge.stripe_payment_intent_id, kind=charge.kind
                )
                handled += 1
            else:
                # requires_payment_method / processing / anything else: not capturable and
                # not released either. Leave it for a human rather than guessing.
                logger.warning(
                    "auth sweep: charge %s intent %s in unexpected state %s",
                    charge.pk,
                    charge.stripe_payment_intent_id,
                    intent.status,
                )
        except Exception:  # noqa: BLE001 - one bad row must not kill the run
            logger.exception("auth sweep: charge %s failed", charge.pk)
    return handled


def _warn_if_expiring(charge: Charge, now) -> bool:
    """One nudge per hold as its deadline closes in. Returns True if a warning was raised.

    Deduped on the notification itself rather than a flag on the charge: the tray row IS
    the record that staff were told, so there is nothing to keep in sync. Scoped to *this*
    hold by `authorized_at` — a customer who lapses and re-authorizes gets a second hold,
    and staff have to be nudged about it too.
    """
    from apps.notifications.models import Notification

    expires = charge.capture_expires_at
    if expires is None:
        return False
    hours_left = (expires - now).total_seconds() / 3600
    if hours_left > reports.AUTH_WARN_HOURS:
        return False
    lead = charge.plan.lead
    told = Notification.objects.filter(lead=lead, kind=Notification.Kind.AUTH_EXPIRING)
    if charge.authorized_at is not None:
        told = told.filter(created_at__gte=charge.authorized_at)
    if told.exists():
        return False
    Notification.notify(
        lead,
        Notification.Kind.AUTH_EXPIRING,
        title=f"Deposit hold expiring — {lead.quote_no}",
        detail=(
            f"${charge.amount:,.2f} held; the bank releases it "
            f"{'shortly' if hours_left <= 0 else f'in about {hours_left:.0f}h'}. "
            "Confirm or cancel the order before then."
        ),
    )
    return True


def reconcile_payments() -> int:
    """The hourly money sweep — the `reconcile-payments` cron's whole job.

    Two passes that answer the same question ("did something happen at Stripe that we
    never heard about?"): finish payments whose webhook went missing, then resolve holds
    that have lapsed. Deliberately one cron rather than two, because an unregistered
    cron-job.org entry is a feature that silently never runs.
    """
    return reconcile_open_charges() + sweep_authorization_holds() + retry_receipts()


RECEIPT_RETRY_AFTER = timedelta(minutes=10)
RECEIPT_RETRY_UNTIL = timedelta(days=7)
RECEIPT_BATCH = 20


def retry_receipts(now=None) -> int:
    """Send the trip receipts that failed to go out (APC-103): due between 10 minutes and 7
    days ago, newest first, a small batch per run. Receipts closed unsent while outgoing
    messages were off are never picked up. Nothing to do while they are off. Returns how
    many went out."""
    from apps.core import outbound

    from . import receipts

    if not outbound.enabled():
        return 0
    now = now or timezone.now()
    due = (
        Charge.objects.filter(
            receipt_due_at__isnull=False,
            receipt_sent_at__isnull=True,
            receipt_skipped_at__isnull=True,
            receipt_parent__isnull=True,
            status=Charge.Status.SUCCEEDED,
            receipt_due_at__lte=now - RECEIPT_RETRY_AFTER,
            receipt_due_at__gte=now - RECEIPT_RETRY_UNTIL,
        )
        # Never-tried first, then the longest since a try; newest money first among equals.
        .order_by(F("receipt_attempted_at").asc(nulls_first=True), "-receipt_due_at")
        .values_list("pk", flat=True)[:RECEIPT_BATCH]
    )
    return sum(1 for pk in list(due) if receipts.send_receipt(pk))


def charge_due_balances() -> int:
    """Charge every scheduled balance whose due date (30 days before pickup) has arrived.

    `balance_due_now` is computed from the lead's reservations, so we filter the
    SQL-able part (scheduled, card on file) and check the date in Python. A plan with no
    saved card — a directly booked order, or one whose link was never paid — is skipped
    rather than failed: there is nothing to charge, and the daily unpaid-deposit report is
    the nudge for those (spec 2026-08-29 §6). Only a booked order is charged: a cancelled
    one (Lost), or one reopened from it, keeps its card but owes no balance until it books
    again.
    """
    from apps.leads.models import Lead

    count = 0
    scheduled = (
        PaymentPlan.objects.filter(
            balance_status=PaymentPlan.BalanceStatus.SCHEDULED, lead__status=Lead.Status.BOOKED
        )
        .exclude(stripe_payment_method_id="")
        .exclude(lead__billing_group__isnull=False)  # invoiced, never charged (APC-105)
        .exclude(lead__imported_history=True)  # closed in LimoAnywhere (APC-146)
        .select_related("lead")
        .prefetch_related("lead__reservations", "charges")
    )
    for plan in scheduled:
        try:
            if not plan.balance_due_now:
                continue
            services.charge_balance(plan)
        except services.PaymentError as exc:
            # Nothing owed any more (trips were charged on their own, or credited):
            # settled, not failed. The flags were just synced; nothing to retry.
            logger.info("balance for plan %s skipped: %s", plan.pk, exc)
            continue
        except Exception:
            # One order's failure (an error Stripe raised that charge_balance doesn't
            # record, or a due date that can't be read, e.g. a bad stored zone) must
            # never leave every order after it uncharged.
            logger.exception("balance charge failed for plan %s", plan.pk)
            continue
        count += 1
    return count


def recognize_due_revenue() -> int:
    """Recognize each earned, past-pickup, still-deferred trip's revenue (spec §5), then
    each order-level greeter's whose date has passed (`_recognize_due_greeters`), and make
    those greeters' payables (`_ensure_greeter_payables`). Returns how many were recognised."""
    today = timezone.localdate()
    due = Reservation.objects.filter(
        pickup_date__lt=today,
        trip_status__in=EARNED_TERMINAL_STATUSES,
        revenue_status=Reservation.RevenueStatus.DEFERRED,
    )
    # A LimoAnywhere history order is closed there (APC-146); a live imported trip
    # recognizes only what the portal is owed (`ledger.recognize_reservation`).
    due = due.exclude(lead__imported_history=True).select_related("lead")
    count = 0
    for reservation in due:
        ledger.recognize_reservation(reservation)
        count += 1
    count += _recognize_due_greeters()
    _ensure_greeter_payables()
    return count


def _recognize_due_greeters() -> int:
    """Recognize each booked order's own greeter whose service date has passed in its own
    zone (spec 2026-12-11, "Revenue recognition"): on date alone, since a greeter has no
    status. One cancelled with its money kept still recognises; one refunded is Reversed
    and never does. A LimoAnywhere history order is closed there (APC-146), as for trips.
    A trip-level greeter is recognised inside its trip."""
    from apps.leads.models import Lead

    due = (
        Greeter.objects.filter(
            reservation__isnull=True,
            service_date__lt=timezone.localdate(timezone=_FURTHEST_AHEAD_ZONE),
            revenue_status=Reservation.RevenueStatus.DEFERRED,
            lead__status=Lead.Status.BOOKED,
        )
        .exclude(lead__imported_history=True)
        .select_related("lead")
    )
    count = 0
    for greeter in due:
        if greeter.service_date < timezone.localdate(timezone=greeter.zone):
            ledger.recognize_greeter(greeter)
            count += 1
    return count


def _ensure_greeter_payables() -> None:
    """Make the payable of each booked order's own greeter whose date has passed, in the
    same pass that recognises its revenue (spec 2026-12-11, "Greeter pay"), whether or not
    recognition posted anything: a free greeter or one paid outside still has a vendor to
    pay. Also any processed trip's greeter whose payable processing failed to make.
    `payables.ensure_greeter_payables` decides each greeter; this only finds the orders,
    and one failing never stops the rest."""
    from apps.leads.models import Lead

    from . import payables

    order_due = Q(
        reservation__isnull=True,
        service_date__lt=timezone.localdate(timezone=_FURTHEST_AHEAD_ZONE),
    )
    trip_processed = Q(reservation__isnull=False, reservation__review__processed_at__isnull=False)
    lead_ids = (
        Greeter.objects.filter(
            order_due | trip_processed,
            vendor__isnull=False,
            pay_amount__gt=0,
            payable__isnull=True,
            lead__status=Lead.Status.BOOKED,
        )
        .exclude(revenue_status=Reservation.RevenueStatus.REVERSED)
        .exclude(reservation__trip_status=Reservation.TripStatus.CANCELLED)
        .exclude(lead__imported_history=True)
        .values_list("lead_id", flat=True)
        .distinct()
    )
    for lead in Lead.objects.filter(pk__in=list(lead_ids)).order_by("pk"):
        try:
            payables.ensure_greeter_payables(lead)
        except Exception:  # noqa: BLE001 - one bad order must not stop the run
            logger.exception("greeter payables for order %s failed", lead.pk)


def reconcile_open_charges(now=None) -> int:
    """Catch payments the webhook never delivered. Returns the count reconciled.

    `payment_intent.succeeded` is the only webhook success path (spec 2026-08-30 §7); when it
    goes missing — a dyno restarting mid-deploy, Stripe exhausting retries, a 500 in the
    handler, a customer closing the tab before the `complete` POST — this sweep finishes the
    job. Bounded and age-gated so it never races the normal path.
    """
    cutoff = (now or timezone.now()) - RECONCILE_MIN_AGE
    open_charges = (
        Charge.objects.filter(
            status=Charge.Status.PENDING,
            kind__in=(
                Charge.Kind.DEPOSIT,
                Charge.Kind.BALANCE,
                Charge.Kind.FINAL,
                Charge.Kind.TRIP,
            ),
            updated_at__lt=cutoff,
        )
        .exclude(stripe_payment_intent_id="")
        .select_related("plan__lead")
        .order_by("updated_at")[:RECONCILE_BATCH]
    )
    reconciled = 0
    for charge in open_charges:
        try:
            intent = services._stripe().PaymentIntent.retrieve(charge.stripe_payment_intent_id)
            if intent.status == "succeeded":
                services.record_payment(
                    charge.plan, charge.stripe_payment_intent_id, kind=charge.kind
                )
                reconciled += 1
            elif intent.status == "requires_capture":
                # A deposit hold whose `amount_capturable_updated` webhook never landed
                # (APC-26). Without this the customer has paid, the money is on hold, and
                # the order never reaches the confirmation queue — the exact failure this
                # sweep exists to catch, in its new shape.
                services.record_authorization(charge.plan, charge.stripe_payment_intent_id)
                reconciled += 1
            elif intent.status == "canceled":
                charge.status = Charge.Status.FAILED
                charge.save(update_fields=["status", "updated_at"])
            # any other status: still in flight — leave it PENDING for open_intent_for to reuse
        except Exception:  # noqa: BLE001 - one bad row must not kill the run
            logger.exception("reconcile-payments: charge %s failed", charge.pk)
    return reconciled


def send_unpaid_deposit_report(today=None) -> int:
    """Email the office every booked order with an unpaid deposit and a trip inside the
    balance window, through the "Unpaid deposits report" message row (its wording, its staff
    emails, its switch). Nothing goes out on an empty day. Returns the number of orders
    listed."""
    from apps.messaging import rendering, sender

    rows = reports.unpaid_deposit_rows(today=today)
    if not rows:
        return 0
    window = settings.BALANCE_CHARGE_DAYS_BEFORE
    count = len(rows)
    today = today or timezone.localdate()
    context = {
        "rows": rows,
        "today": today,
        "window_days": window,
        "company_name": settings.COMPANY_NAME,
    }
    sender.send_report(
        "deposit_report",
        "deposit_report",
        context,
        {
            "report_date": rendering.format_date(today, "l, F j, Y"),
            "orders": rendering.counted(count, "order"),
            "booked_orders": rendering.counted(count, "booked order"),
            "window_days": str(window),
        },
    )
    return count
