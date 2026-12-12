"""Internal reports (staff email) — read-only queries over orders and plans."""

from __future__ import annotations

import json
from datetime import date, datetime, time, timedelta
from decimal import Decimal

from django.conf import settings
from django.db.models import Count, Exists, Min, OuterRef, Prefetch, Q
from django.urls import reverse
from django.utils import dateformat, timezone

from apps.core.clock import staff_clock, staff_datetime
from apps.leads.models import Lead
from apps.reports.format import money
from apps.reports.ranges import DateRange
from apps.reports.registry import Card, Column, Row
from apps.reports.snapshots import balance_series
from apps.reservations.greeters import ORDER_GREETERS
from apps.reservations.models import Greeter, Reservation

from . import ledger, receipts
from .models import Charge, PaymentPlan, SavedCard

# Urgency tiers for the hold countdown (APC-26). Display-only for now — step 3 moves them
# onto the settings singleton alongside the auth-expiry alert thresholds, so the numbers
# staff see and the numbers that page someone can't drift apart.
AUTH_WARN_HOURS = 48
AUTH_CRITICAL_HOURS = 12


def order_balances_with_remaining(lead: Lead) -> dict:
    """The order's ledger balances plus what the customer still owes.

    The money card reads both, and it is rendered by the quote workspace and the order
    page — so this lives here rather than being a private helper in one of their views.
    """
    from . import services

    balances = ledger.order_balances(lead)
    balances["remaining"] = services.remaining_balance(lead)
    return balances


PAID_OUTSIDE_LABEL = "Paid in LimoAnywhere"


def money_context(lead: Lead, user) -> dict:
    """What payments/_money_card.html and the Payment panel read about one order's money:
    the totals, the journal, the charges, the customer's saved cards and the Cancel & refund
    dialog's trips. Shared by the quote workspace and the order page.

    Only for a user with payments access. Anyone else gets the same keys empty, so the
    partials (which also gate on `user.has_payments_access`) have nothing to show even if a
    gate is ever dropped."""
    if not user.has_payments_access:
        return {
            "balances": None,
            "ledger_entries": [],
            "charges": [],
            "profile_cards": [],
            "cancel_options_json": "[]",
            "scheduled_balance": None,
        }
    from . import services

    plan = getattr(lead, "payment", None)
    return {
        "balances": order_balances_with_remaining(lead),
        # The BALANCE figure: what the balance run will collect while it is still to run
        # (an order greeter added since booking included), what the plan froze once paid.
        "scheduled_balance": (
            None
            if plan is None
            else plan.balance_amount
            if plan.balance_status == PaymentPlan.BalanceStatus.PAID
            else services.scheduled_balance(plan)
        ),
        "ledger_entries": lead.journal_entries.prefetch_related("lines").order_by(
            "posted_at", "id"
        ),
        "charges": list(plan.charges.all()) if plan else [],
        "profile_cards": profile_cards(lead),
        # The Cancel & refund dialog's trips (APC-127; PAY-16: without it the button parsed
        # "" and never opened), as a JSON string for the attribute.
        "cancel_options_json": json.dumps(services.cancel_options(lead, user)),
        # Whether ticking every trip cancels the order, for the dialog's wording.
        "cancel_goes_wholly": services._goes_wholly(lead),
    }


def payment_summary(lead: Lead) -> dict:
    """The order's Payment button label and its state (spec 2026-12-04 §5.5), first match
    wins: billed to an account, then what the plan says was paid, then a card on this
    order's plan (a card saved only on the customer's profile does not count), then a pay
    link sent, then the waiting-on-account flag. `payment_state` is "set", "waiting" (the
    flag) or "unset"."""
    if lead.on_account:
        return {"payment_label": f"On account · {lead.billing_group}", "payment_state": "set"}
    plan = getattr(lead, "payment", None)
    label = ""
    if plan is not None:
        if plan.balance_status == PaymentPlan.BalanceStatus.PAID:
            label = "Card · paid"
        elif plan.deposit_status == PaymentPlan.DepositStatus.PAID:
            label = "Card · deposit paid"
        elif plan.card_last4:
            label = "Card on file"
        elif plan.pay_link_sent_at and ledger.order_balances(lead)["collected"] == 0:
            label = "Card · link sent"
    if label:
        return {"payment_label": label, "payment_state": "set"}
    if lead.paid_outside_amount > 0 and not lead.awaiting_billing_account:
        return {"payment_label": PAID_OUTSIDE_LABEL, "payment_state": "set"}
    if lead.awaiting_billing_account:
        return {"payment_label": "Waiting on billing account", "payment_state": "waiting"}
    return {"payment_label": "Payment not set", "payment_state": "unset"}


def profile_cards(lead: Lead) -> list:
    """Cards saved on the customer's profile that the Payment modal offers for this order
    (spec 2026-12-04 §5.5): unexpired ones, and only while the order charges the contact's
    own Stripe customer. An order from before the vault has a customer of its own, and
    Stripe can't move a card between customers."""
    customer = lead.contact.stripe_customer_id
    plan = getattr(lead, "payment", None)
    if not customer or (plan is not None and plan.stripe_customer_id not in ("", customer)):
        return []
    return [card for card in SavedCard.objects.filter(contact=lead.contact) if not card.expired]


def hold_tier(hours_left: float | None) -> str:
    """ "" / warning / critical — the same vocabulary as a DispatchException tier, so the
    board and the orders console mean the same thing by an amber row. A hold with no
    recorded deadline has no urgency to report."""
    if hours_left is None:
        return ""
    if hours_left <= AUTH_CRITICAL_HOURS:
        return "critical"
    if hours_left <= AUTH_WARN_HOURS:
        return "warning"
    return ""


def _held_deposit(charges) -> Charge | None:
    """The authorized-but-uncaptured deposit among an already-loaded set of charges.

    Iterates rather than filters so a prefetched `plan.charges.all()` stays a single query.
    """
    return next(
        (
            c
            for c in charges
            if c.kind == Charge.Kind.DEPOSIT and c.status == Charge.Status.AUTHORIZED
        ),
        None,
    )


def _hours_left(expires, now) -> float | None:
    return (expires - now).total_seconds() / 3600 if expires else None


def awaiting_confirmation_rows(now=None) -> list[dict]:
    """Engaged orders — deposit authorized, waiting on APC to confirm or cancel (APC-26).

    Sorted by hold expiry ascending: the thing about to lapse is the thing to do next.
    An order whose deadline has already passed sorts first and reads critical — the sweep
    in step 3 is what actually resolves it, but staff should see it before then.
    """
    now = now or timezone.now()
    leads = (
        Lead.objects.filter(status=Lead.Status.ENGAGED)
        # `trip_count`, not the `reservation_count` property — that property is a COUNT
        # per row, and this list is rendered on the dashboard and the orders console.
        .annotate(earliest=Min("reservations__pickup_date"), trip_count=Count("reservations"))
        .select_related("contact", "payment")
        .prefetch_related("payment__charges")
    )
    rows = []
    for lead in leads:
        plan = getattr(lead, "payment", None)
        if plan is None:
            continue
        charge = _held_deposit(plan.charges.all())
        if charge is None:
            continue
        expires = charge.capture_expires_at
        hours_left = _hours_left(expires, now)
        rows.append(
            {
                "lead": lead,
                "plan": plan,
                "charge": charge,
                "quote_no": lead.quote_no,
                "customer": lead.contact.name,
                "trips": lead.trip_count,
                "earliest_pickup": lead.earliest,
                "held": charge.amount,
                "authorized_at": charge.authorized_at,
                "expires_at": expires,
                "hours_left": hours_left,
                "tier": hold_tier(hours_left),
            }
        )
    # None-expiry rows (shouldn't happen, but a missing deadline is not urgent) sort last.
    rows.sort(key=lambda r: (r["hours_left"] is None, r["hours_left"]))
    return rows


def awaiting_confirmation_summary(rows=None, now=None) -> dict:
    """Count + money on hold + the soonest deadline, for the console banner and the
    dashboard tile.

    Pass `rows` when the caller already has them (the orders console renders the queue and
    the banner off one pass) — otherwise this loads them itself for the dashboard.
    """
    if rows is None:
        rows = awaiting_confirmation_rows(now=now)
    soonest = rows[0]["hours_left"] if rows else None
    return {
        "count": len(rows),
        "held": sum((r["held"] for r in rows), Decimal("0.00")),
        "soonest_hours": soonest,
        "tier": hold_tier(soonest),
    }


def authorized_hold(lead, now=None) -> dict:
    """The held deposit on one engaged order, flattened for the quote workspace (APC-26).

    Blank keys rather than a nested None so the template can read them flat; every value is
    empty for the overwhelmingly common case of an order that isn't engaged.
    """
    blank = {
        "authorized_held": None,
        "authorized_at": None,
        "authorized_expires_at": None,
        "authorized_tier": "",
        "authorized_lapsed": False,
    }
    if lead.status != Lead.Status.ENGAGED:
        return blank
    plan = getattr(lead, "payment", None)
    if plan is None:
        return blank
    charge = _held_deposit(plan.charges.all())
    if charge is None:
        return blank
    hours_left = _hours_left(charge.capture_expires_at, now or timezone.now())
    return {
        "authorized_held": charge.amount,
        "authorized_at": charge.authorized_at,
        "authorized_expires_at": charge.capture_expires_at,
        "authorized_tier": hold_tier(hours_left),
        "authorized_lapsed": hours_left is not None and hours_left <= 0,
    }


def cleaning_hold(lead) -> dict:
    """The order's cleaning hold on the money card (APC-95, spec §5), flattened like
    `authorized_hold`: the amount, the card, when it was placed (in the first held trip's
    zone, with its abbreviation) and what became of it. `hold_state` is one of "placed",
    "pending", "released", "captured", "expired", "declined" (the card said no) and
    "not placed" (no card on file, or a hold Stripe would not make); `hold_detail` is the
    sentence after the dash. Every value is blank for an order with no hold.

    `hold_eligible` says whether the order is held at all, so the card can show the fee
    acknowledgment the held order's confirmation asks for."""
    from . import holds

    blank = {
        "hold_amount": None,
        "hold_card": "",
        "hold_placed_at": "",
        "hold_tz_label": "",
        "hold_state": "",
        "hold_detail": "",
    }
    eligible = holds.eligible(lead)
    hold = holds.any_hold(lead)
    if hold is None:
        if not eligible or not _hold_task_open(lead):
            return {**blank, "hold_eligible": eligible}
        # No card on file: no row was made, only the task.
        return {
            **blank,
            "hold_amount": holds.hold_amount(lead),
            "hold_state": "not placed",
            "hold_detail": "could not be placed: no card on file",
            "hold_eligible": eligible,
        }
    state, detail = _hold_outcome(hold)
    placed, tz_label = "", ""
    if hold.authorized_at is not None:
        placed, tz_label = _in_trip_zone(hold.authorized_at, _first_trip(lead))
    return {
        # A captured row carries what was taken; the line then leads with the capture.
        "hold_amount": None if state == "captured" else hold.amount,
        "hold_card": _card_label(hold),
        "hold_placed_at": placed,
        "hold_tz_label": tz_label,
        "hold_state": state,
        "hold_detail": detail,
        "hold_eligible": eligible,
    }


def _hold_task_open(lead) -> bool:
    from apps.tasks.models import Task

    from . import holds

    return Task.objects.filter(lead=lead, kind=holds.TASK_KIND, status__in=Task.UNRESOLVED).exists()


def _hold_outcome(hold: Charge) -> tuple[str, str]:
    from . import holds

    S = Charge.Status
    if hold.status == S.PENDING:
        return "pending", "waiting on Stripe"
    if hold.status == S.AUTHORIZED and hold.captured_at is None:
        return "placed", ""
    if hold.status == S.AUTHORIZED:
        return "captured", f"captured ${hold.amount:,.2f}, not yet booked to a trip"
    if hold.status == S.SUCCEEDED:
        trip = f" for trip {hold.reservation.reference}" if hold.reservation_id else ""
        return "captured", f"captured ${hold.amount:,.2f}{trip}"
    if hold.status == S.RELEASED:
        why = hold.note if hold.note and hold.note != "Cleaning hold" else ""
        return "released", f"released: {why}" if why else "released"
    if hold.status == S.EXPIRED:
        return "expired", "expired at the bank"
    reason = hold.failure_reason or "unknown reason"
    if hold.note == holds.DECLINED_NOTE:
        return "declined", f"declined: {reason}"
    return "not placed", f"could not be placed: {reason}"


def _first_trip(lead):
    """The trip whose zone the hold's times read in: the first held trip, else the
    order's first trip (its held trips may all be cancelled by now)."""
    from . import holds

    held = holds.held_trips(lead)
    if held:
        return held[0]
    return lead.reservations.order_by("pickup_date", "pickup_time", "pk").first()


def _in_trip_zone(moment, trip) -> tuple[str, str]:
    """`("Nov 8, 03:02", "PST")`: `moment` on the trip's staff clock, and that zone's
    abbreviation at that moment. No trip, or a blank or unknown zone, is TIME_ZONE."""
    from zoneinfo import ZoneInfo

    from . import holds

    zone = holds._zone(trip) if trip is not None else ZoneInfo(settings.TIME_ZONE)
    local = moment.astimezone(zone)
    return staff_datetime(local), local.tzname() or ""


def _card_label(hold: Charge) -> str:
    """The card the hold sits on: the row's own snapshot, else the plan's card."""
    brand, last4 = hold.card_brand, hold.card_last4
    if not last4:
        brand, last4 = hold.plan.card_brand, hold.plan.card_last4
    return receipts.card_label(brand, last4)


def unpaid_deposit_leads(today: date | None = None, rng: DateRange | None = None):
    """Booked orders whose deposit isn't paid and whose earliest pickup of a trip that
    isn't cancelled is inside the balance window (`today + BALANCE_CHARGE_DAYS_BEFORE`),
    annotated with `earliest`. With `rng` (the Unpaid deposits report) the window is
    replaced by the range, with the range's own overdue rule.
    A booked lead with no plan at all counts as unpaid; one billed to an account owes no
    deposit (APC-105) and never counts, nor does a farm-in order booked for an affiliate
    account (APC-92, PAY-12). The deposit report lists these;
    the exception dashboard (APC-69) counts them."""
    today = today or timezone.localdate()
    unpaid = ~Q(payment__deposit_status=PaymentPlan.DepositStatus.PAID)
    leads = (
        Lead.objects.filter(status=Lead.Status.BOOKED, billing_group__isnull=True)
        .exclude(contact__company__is_affiliate_account=True)
        # A LimoAnywhere order took no deposit; one still owed money waits on an account.
        .exclude(imported_run__isnull=False, awaiting_billing_account=False)
        .filter(Q(payment__isnull=True) | unpaid)
    )
    # Judged on the earliest trip that isn't cancelled, like the balance due date.
    live = ~Q(reservations__trip_status=Reservation.TripStatus.CANCELLED)
    if rng is None:
        cutoff = today + timedelta(days=settings.BALANCE_CHARGE_DAYS_BEFORE)
        return leads.annotate(earliest=Min("reservations__pickup_date", filter=live)).filter(
            earliest__isnull=False, earliest__lte=cutoff
        )
    in_range = Q(earliest__gte=rng.start, earliest__lte=rng.end)
    if rng.include_overdue:
        in_range |= Q(earliest__lt=today)
    return leads.annotate(earliest=Min("reservations__pickup_date", filter=live)).filter(
        in_range, earliest__isnull=False
    )


def unpaid_deposit_rows(today: date | None = None) -> list[dict]:
    """`unpaid_deposit_leads` as report rows, soonest/overdue first.

    `collected` comes from the ledger, not the plan flags, so a partial card charge shows
    what actually arrived.
    """
    today = today or timezone.localdate()
    base = settings.PUBLIC_BASE_URL.rstrip("/")
    leads = (
        unpaid_deposit_leads(today)
        .select_related("contact", "payment")
        .prefetch_related("reservations", ORDER_GREETERS)
        .order_by("earliest", "pk")
    )
    rows = []
    for lead in leads:
        plan = getattr(lead, "payment", None)
        rows.append(
            {
                "lead": lead,
                "quote_no": lead.quote_no,
                "customer": lead.contact.name,
                "email": lead.contact.email or "",
                "phone": lead.contact.phone or "",
                "trips": lead.reservations.count(),
                "earliest_pickup": lead.earliest,
                "days_out": (lead.earliest - today).days,
                "overdue_days": max(0, (today - lead.earliest).days),
                "total": plan.quote_total if plan and plan.quote_total else lead.quote_total,
                "collected": ledger.order_balances(lead)["collected"],
                "url": f"{base}{reverse('lead_detail', args=[lead.pk])}",
                "awaiting_account": lead.awaiting_billing_account,
            }
        )
    return rows


# --- Unpaid balances report (spec 2026-12-02 §8.1) ---

BALANCE_COLUMNS = (
    Column("order", "Order", visible=True),
    Column("pickup", "Pickup", visible=True),
    Column("owed", "Owed", visible=True),
    Column("status", "Status", visible=True),
    Column("contact", "Contact"),
    Column("email", "Email"),
    Column("phone", "Phone"),
    Column("card", "Card"),
    Column("tried_at", "Charge tried"),
    Column("reason", "Reason"),
    Column("due_date", "Balance due"),
    Column("order_total", "Order total"),
    Column("collected", "Collected"),
)

# The statuses in the order they are tried; a row's `status` sort key is its place here,
# so sorting by status puts the most urgent first.
_NEW_CARD, _DECLINED, _MISSED, _NO_CARD, _GREETER_UNPAID, _NO_CARD_YET, _TODAY, _LATER = range(8)

# A paid balance whose order then gained a greeter nothing has collected (spec 2026-12-11,
# Collection): nothing charges a card on its own after the balance, so staff send the link.
GREETER_UNPAID = "Greeter unpaid · send pay link"


def _newest_failed_balance(plan: PaymentPlan) -> Charge | None:
    """The plan's newest failed balance attempt: from the report's prefetch when there is
    one, else one query."""
    charges = getattr(plan, "failed_balance_charges", None)
    if charges is None:
        charges = plan.charges.filter(
            kind=Charge.Kind.BALANCE, status=Charge.Status.FAILED
        ).order_by("-updated_at", "-pk")[:1]
    return next(iter(charges), None)


def _balance_rank(plan: PaymentPlan, today: date) -> int:
    """Which status applies, first match wins (spec §8.1). The due date is the charge
    run's own rule (`balance_due_date`: earliest pickup of a trip that isn't cancelled, less
    the window), against the `today` passed in rather than the server's date."""
    Bal = PaymentPlan.BalanceStatus
    if plan.balance_status == Bal.FAILED:
        failed = _newest_failed_balance(plan)
        changed = plan.card_changed_at
        # When the charge was tried: `updated_at` also moves on unrelated re-saves.
        tried = (failed.attempted_at or failed.updated_at) if failed is not None else None
        if tried is not None and changed is not None and changed > tried:
            return _NEW_CARD
        return _DECLINED
    due = plan.balance_due_date
    scheduled = plan.balance_status == Bal.SCHEDULED
    if not plan.stripe_payment_method_id:
        return _NO_CARD if due is not None and due <= today else _NO_CARD_YET
    if scheduled and due is not None and due < today:
        return _MISSED
    if scheduled and due == today:
        return _TODAY
    return _LATER


def day_label(day: date | None) -> str:
    return dateformat.format(day, "M j") if day else ""


def balance_status(plan: PaymentPlan, today: date) -> tuple[str, str, bool]:
    """(status text, tone, needs action) for an open balance. Tone is danger, warn or
    quiet; the four danger statuses are the ones that need action."""
    rank = _balance_rank(plan, today)
    due = day_label(plan.balance_due_date)
    if rank == _NO_CARD_YET:
        return (f"No card yet, due {due}" if due else "No card yet"), "warn", False
    if rank == _LATER:
        return (f"Charges {due}" if due else "Scheduled"), "quiet", False
    return {
        _NEW_CARD: ("New card, not retried", "danger", True),
        _DECLINED: ("Declined", "danger", True),
        _MISSED: ("Charge missed", "danger", True),
        _NO_CARD: ("No card on file", "danger", True),
        _TODAY: ("Charging today", "quiet", False),
    }[rank]


def _open_balance_leads():
    """Booked card orders with the deposit paid and the balance still open, or paid while
    an order-level greeter that isn't Reversed may still be owed (`_greeters_owed` decides):
    the same card-order exclusions as `unpaid_deposit_leads` (not billed to an account, not
    an affiliate's farm-in). Joined and prefetched so a row costs no query."""
    Bal = PaymentPlan.BalanceStatus
    failed = Charge.objects.filter(kind=Charge.Kind.BALANCE, status=Charge.Status.FAILED)
    live_greeter = Greeter.objects.filter(lead=OuterRef("pk"), reservation__isnull=True).exclude(
        revenue_status=Reservation.RevenueStatus.REVERSED
    )
    return (
        Lead.objects.filter(
            Q(payment__balance_status__in=(Bal.SCHEDULED, Bal.FAILED))
            | Q(payment__balance_status=Bal.PAID) & Exists(live_greeter),
            status=Lead.Status.BOOKED,
            billing_group__isnull=True,
            payment__deposit_status=PaymentPlan.DepositStatus.PAID,
        )
        .exclude(contact__company__is_affiliate_account=True)
        .exclude(imported_history=True)
        .select_related("contact__company", "payment")
        .prefetch_related(
            "reservations",
            ORDER_GREETERS,
            "payment__charges",  # the balance date floors at the first succeeded deposit
            Prefetch(
                "payment__charges",
                queryset=failed.order_by("-updated_at", "-pk"),
                to_attr="failed_balance_charges",
            ),
        )
    )


def earliest_live_trip(lead: Lead):
    """The order's first trip that isn't cancelled (a late cancel or no-show is still
    billable), from the prefetch. None when every dated trip is cancelled."""
    live = [
        r
        for r in lead.reservations.all()
        if r.pickup_date and r.trip_status != r.TripStatus.CANCELLED
    ]
    return min(live, key=lambda r: (r.pickup_date, r.pickup_at, r.pk), default=None)


def when_cell(day: date | None, at: time | None, zone_label: str) -> str:
    """ "Dec 2, 07:30 EST": a day and a local time on the staff clock, with its zone; the day
    alone with no time."""
    clock = f"{staff_clock(at)} {zone_label}".strip() if at else ""
    return f"{day_label(day)}, {clock}" if clock else day_label(day)


def pickup_cell(trip) -> str:
    """The pickup on the trip's own staff clock, with its zone (`when_cell`)."""
    return when_cell(trip.pickup_date, trip.pickup_time, trip.pickup_tz_label)


def _saved_card(plan: PaymentPlan) -> str:
    """ "Visa ••4417"; the brand alone, or "Saved card", when Stripe gave no last four;
    "None saved" only when there is no payment method at all."""
    if not plan.stripe_payment_method_id:
        return "None saved"
    if plan.card_last4:
        return receipts.card_label(plan.card_brand, plan.card_last4)
    return receipts.card_brand(plan.card_brand) if plan.card_brand else "Saved card"


def customer_name(lead: Lead) -> str:
    company = lead.contact.company
    return company.name if company else lead.contact.name


def _greeters_owed(leads: list[Lead]) -> dict[int, Decimal]:
    """{lead pk: what its order-level greeters that aren't Reversed are owed beyond the
    prepaid money allocated to them}, for many orders in one allocation pass (four queries
    however many orders). Reads the leads' prefetched `ORDER_GREETERS`."""
    from . import trip_money

    if not leads:
        return {}
    shares = trip_money.greeter_allocations(leads)
    reversed_ = Reservation.RevenueStatus.REVERSED
    return {
        lead.pk: sum(
            (
                max(g.total - shares[lead.pk].get(g.pk, Decimal("0")), Decimal("0"))
                for g in lead.greeters.all()
                if g.reservation_id is None and g.revenue_status != reversed_
            ),
            Decimal("0"),
        )
        for lead in leads
    }


def _balance_row(
    lead: Lead, trip, owed: Decimal, collected: Decimal, today: date, *, greeter: bool = False
) -> Row:
    """One report row. ``greeter``: the balance is paid and the order owes for a greeter
    added since (`GREETER_UNPAID`), which only a pay link collects."""
    from apps.core.templatetags.phone_filters import phone_display
    from apps.core.templatetags.time_filters import trip_clock_tz

    plan = lead.payment
    if greeter:
        rank = _GREETER_UNPAID
        status, tone, problem = GREETER_UNPAID, "danger", True
    else:
        rank = _balance_rank(plan, today)
        status, tone, problem = balance_status(plan, today)
    tried, reason = "", ""
    if plan.balance_status == PaymentPlan.BalanceStatus.FAILED:
        failed = _newest_failed_balance(plan)
        # The balance row's own reason: the payment_failed webhook also writes
        # `plan.fail_reason` for trip and final-bill declines.
        reason = failed.failure_reason if failed is not None else plan.fail_reason
        if failed is not None:
            tried = trip_clock_tz(failed.attempted_at or failed.updated_at, trip)
    due = plan.balance_due_date
    total = lead.quote_total
    return Row(
        id=str(lead.pk),
        cells={
            "order": f"{lead.quote_no} · {customer_name(lead)}",
            "pickup": pickup_cell(trip),
            "owed": f"{money(owed, cents=True)} of {money(total, cents=True)}",
            "status": status,
            "contact": lead.contact.name,
            "email": lead.contact.email or "",
            "phone": phone_display(lead.contact.phone),
            "card": _saved_card(plan),
            "tried_at": tried,
            "reason": reason,
            "due_date": dateformat.format(due, "M j, Y") if due else "",
            "order_total": money(total, cents=True),
            "collected": money(collected, cents=True),
            # Dashboard card only (card_columns): not a column, so never on the page or export.
            "amount": money(owed),
            "pickup_day": day_label(trip.pickup_date),
        },
        sort={"order": lead.pk, "pickup": trip.pickup_at, "owed": owed, "status": rank},
        tags=frozenset({"problem" if problem else "ok"}),
        problem=problem,
        tone=tone,
        status=status,
        pickup_date=trip.pickup_date,
        overdue=trip.pickup_date < today,
        url=reverse("order_detail", args=[lead.pk]),
    )


def default_order(row: Row) -> tuple:
    """Overdue first, then problems, then the soonest pickup."""
    return (
        not row.overdue,
        not row.problem,
        row.pickup_date,
        row.sort["pickup"],
        row.sort["order"],
    )


def balance_rows(rng: DateRange, now: datetime) -> list[Row]:
    """One row per open card-order balance whose earliest live trip is in `rng`, in the
    default order. `today` is `now` on the business calendar."""
    from . import services

    today = timezone.localdate(now)
    leads = list(_open_balance_leads())
    collected = ledger.collected_by_lead([lead.pk for lead in leads])
    owed_by = services.remaining_balances(leads, collected)
    paid = [lead for lead in leads if lead.payment.balance_status == PaymentPlan.BalanceStatus.PAID]
    # A paid balance is listed only for what its greeters are owed: whatever else it owes
    # is a trip's, and processing collects that.
    greeters_owed = _greeters_owed(paid)
    rows = []
    for lead in leads:
        trip = earliest_live_trip(lead)
        if trip is None or not rng.contains(trip.pickup_date, today):
            continue
        owed = owed_by[lead.pk]
        if lead.pk in greeters_owed:
            owed = min(owed, greeters_owed[lead.pk])
        if owed <= 0:
            continue
        rows.append(
            _balance_row(
                lead, trip, owed, collected[lead.pk], today, greeter=lead.pk in greeters_owed
            )
        )
    rows.sort(key=default_order)
    return rows


def count_orders(n: int, noun: str = "order") -> str:
    return f"{n} {noun}" if n == 1 else f"{n} {noun}s"


def balance_card(rows: list[Row], rng: DateRange, now: datetime) -> Card:
    """The dashboard card: total owed, what needs action, and the most urgent order."""
    ordered = sorted(rows, key=default_order)
    problems = [r for r in ordered if r.problem]
    first = ordered[0] if ordered else None
    owed = sum((r.sort["owed"] for r in ordered), Decimal("0"))
    needs_action = sum((r.sort["owed"] for r in problems), Decimal("0"))
    today = timezone.localdate(now)
    series = balance_series(rng, today)
    live = {"day": today, "owed": owed, "needs_action": needs_action, "has_data": True}
    days = [{**d, "label": day_label(d["day"])} for d in series]
    days.append({**live, "label": "Today"})
    return Card(
        big=money(owed),
        big_label=f"owed on {count_orders(len(ordered), 'card order')}",
        stat_value=money(needs_action),
        stat_text=f"needs action, on {count_orders(len(problems))}",
        tone="danger" if problems else "ok",
        next=(
            f"{first.cells['order']} · {day_label(first.pickup_date)} · {first.status}"
            if first
            else ""
        ),
        visual={"kind": "days", "days": days, "max": max(d["owed"] for d in days)},
        rows=ordered[:3],
    )


# --- Unpaid deposits report (spec 2026-12-02 §8.2) ---

DEPOSIT_COLUMNS = (
    Column("order", "Order", visible=True),
    Column("pickup", "Pickup", visible=True),
    Column("deposit_due", "Deposit due", visible=True),
    Column("days_out", "Days out", visible=True),
    Column("email", "Email"),
    Column("phone", "Phone"),
    Column("link_sent", "Pay link last sent"),
    Column("quote_sent", "Quote sent"),
    Column("order_total", "Order total"),
    Column("collected", "Collected"),
)

# A pickup closer than this is a problem whether or not the customer was asked.
DEPOSIT_URGENT_DAYS = 14
DEPOSIT_SOON_DAYS = 21


def _days_out_text(days: int) -> str:
    if days == 0:
        return "Today"
    if days < 0:
        n = -days
        return f"{n} day ago" if n == 1 else f"{n} days ago"
    return "1 day" if days == 1 else f"{days} days"


def _deposit_due(lead: Lead) -> tuple[Decimal, Decimal]:
    """(deposit owed, order total). The plan's own rule when there is a plan with a frozen
    total; otherwise the live total at the default deposit percentage."""
    plan = getattr(lead, "payment", None)
    total = Decimal(lead.quote_total)
    if plan is not None and plan.quote_total:
        return plan.deposit_amount, total
    pct = plan.deposit_pct if plan is not None else settings.STRIPE_DEPOSIT_PCT
    return (total * Decimal(pct) / Decimal(100)).quantize(Decimal("0.01")), total


def _deposit_row(lead: Lead, trip, collected: Decimal, today: date) -> Row:
    from apps.core.templatetags.phone_filters import phone_display

    plan = getattr(lead, "payment", None)
    pay_link = plan.pay_link_sent_at if plan is not None else None
    link_sent = bool(lead.quote_sent_at or pay_link)
    days = (trip.pickup_date - today).days
    urgent = days < DEPOSIT_URGENT_DAYS
    problem = urgent or not link_sent
    due, total = _deposit_due(lead)
    status = "Link sent" if link_sent else "No link yet"

    def when(moment) -> str:
        return dateformat.format(timezone.localtime(moment), "M j, Y") if moment else ""

    return Row(
        id=str(lead.pk),
        cells={
            "order": f"{lead.quote_no} · {customer_name(lead)}",
            "pickup": pickup_cell(trip),
            "deposit_due": f"{money(due, cents=True)} of {money(total, cents=True)}",
            "days_out": _days_out_text(days),
            "email": lead.contact.email or "",
            "phone": phone_display(lead.contact.phone),
            "link_sent": when(pay_link),
            "quote_sent": when(lead.quote_sent_at),
            "order_total": money(total, cents=True),
            "collected": money(collected, cents=True),
            # Dashboard card only (card_columns): not a column, so never on the page or export.
            "amount": money(due),
            "pickup_day": day_label(trip.pickup_date),
        },
        sort={"order": lead.pk, "pickup": trip.pickup_at, "deposit_due": due, "days_out": days},
        tags=frozenset({"problem" if problem else "ok"}),
        problem=problem,
        tone="danger" if urgent else ("warn" if not link_sent else "quiet"),
        status=status,
        pickup_date=trip.pickup_date,
        overdue=days < 0,
        url=reverse("order_detail", args=[lead.pk]),
    )


def deposit_rows(rng: DateRange, now: datetime) -> list[Row]:
    """One row per booked order with no deposit paid whose earliest live trip is in `rng`,
    in the default order. `today` is `now` on the business calendar."""
    today = timezone.localdate(now)
    leads = list(
        unpaid_deposit_leads(today, rng)
        .select_related("contact__company", "payment")
        .prefetch_related("reservations", ORDER_GREETERS)
    )
    collected = ledger.collected_by_lead([lead.pk for lead in leads])
    rows = []
    for lead in leads:
        trip = earliest_live_trip(lead)
        if trip is None or not rng.contains(trip.pickup_date, today):
            continue
        rows.append(_deposit_row(lead, trip, collected[lead.pk], today))
    rows.sort(key=default_order)
    return rows


def deposit_card(rows: list[Row], rng: DateRange, now: datetime) -> Card:
    """The dashboard card: deposits outstanding, who has not been asked, and when the
    outstanding money is due to fall."""
    ordered = sorted(rows, key=default_order)
    no_link = [r for r in ordered if r.status == "No link yet"]

    def total(group: list[Row]) -> str:
        return money(sum((r.sort["deposit_due"] for r in group), Decimal("0")))

    urgent = [r for r in ordered if r.sort["days_out"] < DEPOSIT_URGENT_DAYS]
    middle = [r for r in ordered if DEPOSIT_URGENT_DAYS <= r.sort["days_out"] <= DEPOSIT_SOON_DAYS]
    later = [r for r in ordered if r.sort["days_out"] > DEPOSIT_SOON_DAYS]
    first = ordered[0] if ordered else None
    return Card(
        big=total(ordered),
        big_label=f"outstanding on {count_orders(len(ordered), 'booked order')}",
        stat_value=str(len(no_link)),
        stat_text=(
            "hasn't been sent a pay link" if len(no_link) == 1 else "haven't been sent a pay link"
        ),
        tone="warn" if no_link else "ok",
        next=(
            f"{first.cells['order']} · {day_label(first.pickup_date)} · {first.status}"
            if first
            else ""
        ),
        visual={
            "kind": "buckets",
            "buckets": [
                {"label": "Overdue or under 14 days", "value": total(urgent), "tone": "danger"},
                {"label": "14 to 21 days", "value": total(middle), "tone": "warn"},
                {"label": "Over 21 days", "value": total(later), "tone": "quiet"},
            ],
        },
        rows=ordered[:3],
    )
