"""Quote-send orchestration: create the deposit plan + link and deliver it.

External-API calls (Stripe, Podium) are composed here per the services.py rule;
the view stays thin.
"""

from __future__ import annotations

import hashlib
import logging
from dataclasses import dataclass, field
from datetime import datetime, time, timedelta
from decimal import Decimal
from functools import lru_cache
from typing import TYPE_CHECKING
from zoneinfo import ZoneInfo

from django.conf import settings
from django.core import signing
from django.db import transaction
from django.db.models import Q
from django.template.defaultfilters import date as date_filter
from django.template.loader import render_to_string
from django.urls import reverse
from django.utils import timezone

from apps.accounts.models import User
from apps.audit.explicit import record_update
from apps.core import outbound
from apps.integrations import podium
from apps.messaging import events, rendering, sender
from apps.messaging.models import Delivery
from apps.payments.models import PaymentPlan

from .models import HISTORY_CLOSED, LINK_VALID_DAYS

logger = logging.getLogger(__name__)

if TYPE_CHECKING:
    from collections.abc import Iterable

    from apps.contacts.models import Contact
    from apps.reservations.models import Reservation

    from .models import CustomerFeedback, Lead, VehicleType

_DEPOSIT_SALT = "quote-deposit"


def agent_options() -> list[tuple[int, str]]:
    """`(pk, display name)` for every user, for the assign-to pickers."""
    return [
        (u.pk, u.get_full_name() or u.username)
        for u in User.objects.order_by("first_name", "username")
    ]


def service_type_options(lead: Lead | None = None) -> list[tuple[int, str]]:
    """`(pk, name)` for the reservation editor's Service picker.

    Active catalog entries, plus any retired one this lead's trips already use. Without
    that second half, opening a legacy trip whose type has since been deactivated would
    show an empty picker — and Tom Select only displays values that are registered
    options — so saving would silently blank the service the trip had.
    """
    from .models import ServiceType

    active = ServiceType.objects.filter(active=True)
    if lead is not None:
        in_use = ServiceType.objects.filter(reservation__lead=lead)
        active = ServiceType.objects.filter(pk__in=active.union(in_use).values("pk"))
    return list(active.values_list("pk", "name"))


def make_deposit_token(lead: Lead) -> str:
    """An opaque, signed token encoding the lead id for the public deposit pages."""
    return signing.dumps({"lead": lead.pk}, salt=_DEPOSIT_SALT)


def read_deposit_token(token: str) -> Lead:
    """Return the Lead for a signed token. Raises BadSignature if forged/tampered."""
    from .models import Lead

    data = signing.loads(token, salt=_DEPOSIT_SALT)
    return Lead.objects.get(pk=data["lead"])


def compute_quote_expiry(lead: Lead) -> datetime:
    """Client rule: 14 days before first pickup; late lead => the pickup itself;
    no pickup date => 14 days from now."""
    days = settings.QUOTE_EXPIRY_DAYS_BEFORE_PICKUP
    first = _first_dated_trip(lead)
    if first is None:
        return timezone.now() + timedelta(days=days)
    pickup = first.pickup_at
    cutoff = pickup - timedelta(days=days)
    return cutoff if cutoff > timezone.now() else pickup


def _first_dated_trip(lead: Lead):
    return (
        lead.reservations.filter(pickup_date__isnull=False)
        .order_by("pickup_date", "pickup_time")
        .first()
    )


def quote_valid_through(lead: Lead) -> str:
    """When the quote stops being good, as the customer reads it: the expiry in the first
    trip's own zone with its abbreviation ("December 16, 2026 at 9:00 AM EST"), as the
    quote page shows it. A date alone read "valid through December 16" for a quote gone at
    that morning's pickup time. An expiry at midnight names the day before it instead."""
    expires = lead.quote_expires_at
    if not expires:
        return ""
    first = _first_dated_trip(lead)
    local = expires.astimezone(
        ZoneInfo((first.pickup_timezone if first else "") or settings.TIME_ZONE)
    )
    if local.time() == time(0, 0):
        return date_filter(local - timedelta(days=1), "F j, Y")
    return f"{date_filter(local, 'F j, Y')} at {date_filter(local, 'g:i A')} {local.tzname()}"


class ReissueQuoteError(ValueError):
    """The lead has no quote to reissue (never quoted, or already booked/lost)."""


def reissue_quote(lead: Lead) -> datetime:
    """Bring an expired quote back to life (APC-25) — a distinct action from Send / Resend.

    The staff member has re-checked availability and pricing; this gives the quote a fresh
    expiry window (`compute_quote_expiry`), clears the viewed flag, and restarts the
    quote-nurture touch-points. It does **not** re-deliver the link — the customer's signed
    quote-page URL is unchanged and works again the moment the expiry moves; "Send quote"
    stays the way to email/text them. Returns the new expiry.
    """
    if lead.status != lead.Status.QUOTED:
        raise ReissueQuoteError("Only a sent, not-yet-booked quote can be reissued.")
    lead.quote_expires_at = compute_quote_expiry(lead)
    lead.quote_viewed_at = None
    lead.save(update_fields=["quote_expires_at", "quote_viewed_at", "updated_at"])
    events.emit("quote_sent", lead)
    return lead.quote_expires_at


# What the customer reads on a link that has outlived its order (`Lead.link_expired`): the
# expired page, and the pay page's own error line for a tab left open past the expiry.
LINK_EXPIRED = "This link has expired. Please contact our office and we'll send you a new one."
# What staff read when they try to send the link of an order with nothing left to pay.
LINK_NOTHING_OWED = (
    "This order is paid in full and its customer link has expired, so there is nothing to send."
)
# A booked order is paid for with its payment link; the quote page is for the order before that.
BOOKED_SEND_QUOTE = "This order is booked. Send the payment link instead."


def link_owes(lead: Lead) -> bool:
    """Whether the order still owes money: what makes its expired link worth sending again."""
    from apps.payments import services as payment_services

    return payment_services.remaining_balance(lead) > 0


def link_send_refusal(lead: Lead) -> str:
    """Why the customer's quote, pay or terms link can't be sent, "" when it can: once the
    link has expired it goes out again only while the order still owes money."""
    if lead.link_expired and not link_owes(lead):
        return LINK_NOTHING_OWED
    return ""


def _link_extension(lead: Lead) -> datetime | None:
    """What a send now moves `link_valid_until` to: `LINK_VALID_DAYS` days from now, when
    that outlives the link's own expiry. None when it adds nothing (the final trip's own
    days run longer, or the order has no dated trip and so no expiry at all)."""
    expires = lead.link_expires_at
    until = timezone.now() + timedelta(days=LINK_VALID_DAYS)
    return until if expires is not None and until > expires else None


def extend_link(lead: Lead) -> None:
    """A send of the quote or pay link keeps the customer's link working for
    `LINK_VALID_DAYS` more days. The signed token is unchanged: the link already in the
    customer's inbox is the one that works again."""
    until = _link_extension(lead)
    if until is None:
        return
    lead.link_valid_until = until
    lead.save(update_fields=["link_valid_until", "updated_at"])


def extend_link_while_owed(lead: Lead) -> None:
    """`extend_link` for a message nobody clicked: an automated send that hands the customer
    their quote or pay link keeps it working only while the order still owes money, so a
    message asking for money never carries a dead link and a thank-you revives nothing."""
    if lead.imported_history or _link_extension(lead) is None or not link_owes(lead):
        return
    extend_link(lead)


@dataclass(frozen=True)
class LinkStatus:
    """What staff are told about the customer's link beside the buttons that send it."""

    expired: bool
    can_resend: bool
    line: str

    @property
    def nothing_to_send(self) -> bool:
        """Expired with nothing owed: the screens drop their send buttons."""
        return self.expired and not self.can_resend


def link_status(lead: Lead, *, remaining: Decimal | None = None) -> LinkStatus:
    """The one line staff read about the customer's link: that it has expired and when, or
    how long a send since keeps it working; "" while the original link is simply live.
    Dates are the final trip's own. `can_resend` is false only for an expired link on an
    order that owes nothing. An order imported as history never had a link: no line, and
    its screens already offer no send. `remaining` is what the order still owes, from a
    caller that has already read it (the screens' money card), to save reading it twice."""
    expires = lead.link_expires_at
    if expires is None:
        return LinkStatus(expired=False, can_resend=True, line="")
    day = date_filter(expires, "M j, Y")
    if expires <= timezone.now():
        if lead.imported_history:
            return LinkStatus(expired=True, can_resend=False, line="")
        owes = link_owes(lead) if remaining is None else remaining > 0
        return LinkStatus(expired=True, can_resend=owes, line=f"Customer link expired {day}")
    extended = expires != lead.link_natural_expiry
    line = f"Customer link valid until {day}" if extended else ""
    return LinkStatus(expired=False, can_resend=True, line=line)


def make_quote_page_url(lead: Lead, *, base_url: str) -> str:
    return f"{base_url}{reverse('quote_page', args=[make_deposit_token(lead)])}"


def make_pay_page_url(lead: Lead, *, base_url: str) -> str:
    return f"{base_url}{reverse('quote_pay', args=[make_deposit_token(lead)])}"


def make_terms_page_url(lead: Lead, *, base_url: str) -> str:
    """The terms-acceptance page for an order that never reaches the pay page (APC-93)."""
    return f"{base_url}{reverse('quote_terms', args=[make_deposit_token(lead)])}"


@dataclass
class SendQuoteResult:
    ok: bool
    http_status: int = 200
    error: str = ""
    link: str = ""
    status: str = ""
    delivery: dict = field(default_factory=dict)

    def as_dict(self) -> dict:
        return {
            "ok": self.ok,
            "error": self.error,
            "link": self.link,
            "status": self.status,
            "delivery": self.delivery,
        }


def _quote_values(lead: Lead, plan: PaymentPlan, link: str) -> dict[str, str]:
    """What the Send-quote message rows fill from this send (`fields._GROUPS["Quote"]`)."""
    return {
        "contact_name": lead.contact.name,
        "quote_total": f"${plan.quote_total:,.2f}",
        "deposit_pct": f"{plan.deposit_pct}",
        "deposit_amount": f"${plan.deposit_amount:,.2f}",
        "quote_valid_through": quote_valid_through(lead),
        "quote_link": link,
    }


def _quote_email_context(lead: Lead, plan: PaymentPlan, link: str) -> dict:
    """Template context for the quote summary (templates/email/blocks/quote_summary.*)."""
    return {
        "contact_name": lead.contact.name,
        "quote_no": lead.quote_no,
        "quote_total": f"{plan.quote_total:,.2f}",
        "deposit_pct": plan.deposit_pct,
        "deposit_amount": f"{plan.deposit_amount:,.2f}",
        "on_account": lead.on_account,  # APC-105: no deposit line
    }


def send_quote(lead: Lead, *, base_url: str, channels: set[str] | None = None) -> SendQuoteResult:
    """Create/refresh the deposit plan, transition the lead, stamp the send/expiry, and
    deliver the public quote-page link on the selected channels.

    ``channels`` is any non-empty subset of {"email", "sms"}; ``None`` (the default) means
    both. The wording is the Send-quote message row's (``messaging.sender.send_now``): the
    branded email by our own mail, the short text by Podium. Delivery is per-channel
    best-effort — the NEW->QUOTED transition, the
    quote_sent_at/quote_expires_at stamps, the quote_viewed_at reset, the PaymentPlan
    snapshot, and touch-point scheduling all commit even if every channel fails to send, so a
    missing Podium scope or a broken mail relay degrades gracefully. The Stripe deposit
    Checkout itself happens later, on the quote page.
    """
    selected = channels or {"email", "sms"}

    # 1. preconditions — nothing is written on failure
    if lead.status == lead.Status.DRAFT:
        return SendQuoteResult(
            ok=False,
            http_status=400,
            error="Add a trip before sending the quote.",
        )
    if lead.imported_history:
        return SendQuoteResult(ok=False, http_status=400, error=HISTORY_CLOSED)
    if not outbound.enabled():
        return SendQuoteResult(ok=False, http_status=409, error=outbound.OFF_MESSAGE)
    if lead.is_closed:
        return SendQuoteResult(
            ok=False,
            http_status=400,
            error=f"This quote is already {lead.get_status_display().lower()}.",
        )
    if lead.status == lead.Status.BOOKED:
        # A booked order asks for money with its payment link, never with quote wording.
        return SendQuoteResult(ok=False, http_status=400, error=BOOKED_SEND_QUOTE)
    if lead.quote_total <= 0:
        return SendQuoteResult(
            ok=False,
            http_status=400,
            error="Add at least one reservation before sending the quote.",
        )
    if refusal := link_send_refusal(lead):
        return SendQuoteResult(ok=False, http_status=400, error=refusal)
    if not has_live_trip(lead):
        return SendQuoteResult(ok=False, http_status=400, error=NO_LIVE_TRIP)
    # Who the Send-quote row reaches on this order (APC-129); each chosen channel needs
    # someone with an address on it.
    key = "send_quote_on_account" if lead.on_account else "send_quote"
    people = sender.resolve_for(key, lead)
    if "email" in selected and not any(p.email and "email" in p.channels for p in people):
        return SendQuoteResult(
            ok=False,
            http_status=400,
            error="Add a customer email before sending the quote by email.",
        )
    if "sms" in selected and not any(p.phone and "sms" in p.channels for p in people):
        return SendQuoteResult(
            ok=False,
            http_status=400,
            error="Add a customer phone number before sending the quote by text.",
        )

    # 2. plan + frozen total
    plan, _ = PaymentPlan.objects.get_or_create(lead=lead)
    plan.snapshot_total()

    # 3. quote-page link (no Stripe call here — that happens at book-time)
    link = make_quote_page_url(lead, base_url=base_url)

    # 4. transition NEW -> QUOTED (idempotent; a QUOTED re-send stays QUOTED)
    if lead.status == lead.Status.NEW:
        lead.status = lead.Status.QUOTED
        lead.save(update_fields=["status", "updated_at"])

    # 5. stamp the send + expiry, reset the viewed flag, and (re)schedule touch-points.
    # Already-booked unpaid resends skip the quote-nurture program — those TPs assume Quoted.
    lead.quote_sent_at = timezone.now()
    lead.quote_expires_at = compute_quote_expiry(lead)
    lead.quote_viewed_at = None
    fields = ["quote_sent_at", "quote_expires_at", "quote_viewed_at", "updated_at"]
    # A quote sent after the final trip keeps the customer's link working (`extend_link`).
    if until := _link_extension(lead):
        lead.link_valid_until = until
        fields.append("link_valid_until")
    lead.save(update_fields=fields)
    if lead.status != lead.Status.BOOKED:
        events.emit("quote_sent", lead)

    # 6. deliver on each selected channel through the Send-quote message row (an order
    # billed to an account has its own wording) to the people it lists — best-effort,
    # never rolls back the transition
    try:
        summary = _quote_email_context(lead, plan, link)
        sent = sender.send_now(
            key,
            lead,
            extra_ctx=_quote_values(lead, plan, link),
            blocks={
                "quote_summary": rendering.block("quote_summary", summary),
                "button": rendering.button("View your quote & reserve", link),
            },
            channels=selected,
            logo=True,
            preheader=rendering.preheader("quote_sent", summary),
        )
    except Exception as exc:  # noqa: BLE001 — delivery must never break the send
        logger.exception("quote %s: building its message failed", lead.pk)
        sent = sender.SendResult(sent=False, deliveries=[], errors=[str(exc)])
    delivery: dict = {}
    for channel in ("email", "sms"):
        if channel not in selected:
            continue
        mine = [d for d in sent.deliveries if d.channel == channel]
        ok = any(d.status == Delivery.Status.SENT for d in mine)
        error = None
        if not ok:
            error = next((d.reason for d in mine if d.reason), "") or "; ".join(sent.errors)
        address = next((d.address for d in mine if d.status == Delivery.Status.SENT), "") or next(
            (p.phone if channel == "sms" else p.email for p in people), ""
        )
        # Staff read this in a toast: a Podium refusal reads as a sentence (CON-14).
        delivery[channel] = {
            "sent": ok,
            "recipient": address,
            "error": podium.describe_error(error) if error else None,
        }

    return SendQuoteResult(
        ok=True, http_status=200, link=link, status=lead.status, delivery=delivery
    )


@lru_cache(maxsize=1)
def terms_version() -> str:
    """A stable id for the T&C text a customer accepts (APC-55): the first 8 hex chars of
    the SHA-256 of the rendered `public/_terms.html`. Editing the terms is a new version
    automatically — nobody has to remember to bump a constant. Cached per process; a
    deploy is the only way the file changes."""
    text = render_to_string("public/_terms.html")
    return hashlib.sha256(text.encode()).hexdigest()[:8]


def accept_terms(lead: Lead) -> bool:
    """Stamp the customer's acceptance the first time; never overwrite it. Returns whether
    this call stamped. Conditional UPDATE so two racing requests can't both stamp."""
    stamp = {"accepted_terms_at": timezone.now(), "accepted_terms_version": terms_version()}
    stamped = type(lead).objects.filter(pk=lead.pk, accepted_terms_at__isnull=True).update(**stamp)
    if stamped:
        record_update(lead, **stamp)
        lead.refresh_from_db(fields=["accepted_terms_at", "accepted_terms_version"])
    return bool(stamped)


def fee_terms_context(lead: Lead, config=None) -> dict:
    """What `public/_fee_terms.html` renders from: the cleaning fee of each vehicle type on
    the order's live trips (APC-95), the one hold they make (the highest of them), and the
    overtime rule table (APC-91) from TaskConfig, so the block never drifts from Settings.

    `fees` is `[(type name, fee), ...]`, highest first, one entry per type, types with no
    fee left out. `hold` is `Decimal("0")` when no trip is in a held vehicle; `hold_on` is
    whether a hold will be placed: the Tasks screen's "Place cleaning holds" switch, on an
    order that is held at all (`holds.eligible`: not billed to an account, not farmed in).
    """
    from apps.dispatch.selectors import CANCELLED_STATUSES
    from apps.payments import holds
    from apps.tasks.models import TaskConfig

    config = config or TaskConfig.load()
    rows = (
        lead.reservations.filter(vehicle__cleaning_fee__gt=0)
        .exclude(trip_status__in=CANCELLED_STATUSES)
        .order_by("-vehicle__cleaning_fee", "vehicle__name")
        .values_list("vehicle__name", "vehicle__cleaning_fee")
        .distinct()
    )
    fees = [(name, Decimal(fee)) for name, fee in rows]
    # The hold is the highest fee among the trips that are held (a service type can be
    # switched off for holds); with none held, the top fee, which `hold_on` then hides.
    hold = holds.hold_amount(lead) or (fees[0][1] if fees else Decimal("0"))
    # The hold is mentioned only while one will be placed: a customer is never told about a
    # hold the switch, or the way the order is paid, keeps from happening.
    hold_on = bool(config.hold_enabled) and holds.eligible(lead)
    return {"fees": fees, "hold": hold, "hold_on": hold_on, "config": config}


def fee_terms_html(lead: Lead, config=None) -> str:
    return render_to_string("public/_fee_terms.html", fee_terms_context(lead, config))


def fee_terms_version(lead: Lead, config=None) -> str:
    """Like `terms_version()` for the fee block (APC-94): the first 8 hex chars of the
    SHA-256 of the rendered text. Not cached: the per-type fees and the grace numbers are
    settings, and the order's vehicles change, so either is a new version."""
    return hashlib.sha256(fee_terms_html(lead, config).encode()).hexdigest()[:8]


def acknowledge_fees(lead: Lead, *, ip: str) -> bool:
    """Stamp the billing contact's acknowledgment of the cleaning fee and overtime rule the
    first time; never overwrite it. Returns whether this call stamped."""
    stamp = {
        "fees_acknowledged_at": timezone.now(),
        "fees_acknowledged_ip": ip or None,
        "fees_acknowledged_version": fee_terms_version(lead),
    }
    stamped = (
        type(lead).objects.filter(pk=lead.pk, fees_acknowledged_at__isnull=True).update(**stamp)
    )
    if stamped:
        record_update(lead, **stamp)
        lead.refresh_from_db(
            fields=["fees_acknowledged_at", "fees_acknowledged_ip", "fees_acknowledged_version"]
        )
    return bool(stamped)


# What `Reservation.line_total` (and so `Lead.quote_total`) reads; `revenue_status` because a
# trip refunded on cancel (Reversed) drops out of the total.
PRICE_FIELDS = frozenset(
    {
        "rate",
        "hours",
        "min_hours",
        "trip_type",
        "travel_hours",
        "garage_hours",
        "discount_pct",
        "discount_flat",
        "gratuity_pct",
        "gratuity_flat",
        "overtime_hours",
        "extras_total",
        "revenue_status",
    }
)


def refresh_deposit_basis(lead_id: int) -> None:
    """Keep an open deposit plan's `quote_total` snapshot on the order's live total.

    The deposit is a share of that snapshot. Send quote and a pay-link send take it, but a
    trip edited, added or removed afterwards left the deposit worked out from the old total.
    Until money moves (`payments.services._deposit_still_open`: New or Quoted, nothing paid,
    held or collected) the snapshot follows every trip change; after that it is what the
    customer agreed to and stays. Called from the `Reservation` signals in `signals.py`."""
    from apps.payments.services import _deposit_still_open

    from .models import Lead

    plan = (
        PaymentPlan.objects.select_related("lead")
        .filter(lead_id=lead_id, lead__status__in=[Lead.Status.NEW, Lead.Status.QUOTED])
        .first()
    )
    if plan is None or not _deposit_still_open(plan.lead, plan):
        return
    total = plan.lead.quote_total
    if total != plan.quote_total:
        plan.quote_total = total
        plan.save(update_fields=["quote_total", "updated_at"])


class LeadStateError(Exception):
    """A lead cannot make the status change asked of it; the message says why."""


STALE_DRAFT_AFTER = timedelta(hours=24)
CHANGE_CUSTOMER_REFUSED = "The customer on this order can no longer be changed."


NO_LIVE_TRIP = "Every trip on this order is cancelled. Add a trip first."


def has_live_trip(lead: Lead) -> bool:
    """Whether any trip on the order is still to run: reopening a cancelled order (Lost ->
    New) leaves its trips cancelled, and booking or quoting only those would sell nothing."""
    from apps.dispatch.selectors import CANCELLED_STATUSES

    return lead.reservations.exclude(trip_status__in=CANCELLED_STATUSES).exists()


def can_discard(lead: Lead) -> bool:
    """True while nobody has acted on the order: a Draft, or a staff-started New order, with
    no quote, pay link or touch-point sent, no charge or journal entry, no billing group and
    no GNet request. (A terms link only goes to a Booked order, which is already excluded.)"""
    from apps.messaging.models import TouchPoint

    staff_new = lead.status == lead.Status.NEW and lead.started_by_id
    if lead.status != lead.Status.DRAFT and not staff_new:
        return False
    if lead.quote_sent_at or lead.billing_group_id:
        return False
    if lead.farm_in_requests.exists() or lead.journal_entries.exists():
        return False
    if (
        lead.planner_requests.exists()
        or lead.reservations.filter(customer_requests__isnull=False).exists()
    ):
        return False
    plan = PaymentPlan.objects.filter(lead=lead).first()
    if plan and (plan.pay_link_sent_at or plan.charges.exists()):
        return False
    touched = [TouchPoint.Status.SENT, TouchPoint.Status.FAILED]
    # A SCHEDULED row whose `updated_at` is ahead of now is leased: a send is in flight.
    in_flight = Q(status=TouchPoint.Status.SCHEDULED, updated_at__gt=timezone.now())
    return not (
        lead.touchpoints.filter(Q(status__in=touched) | in_flight).exists()
        or Delivery.objects.filter(touchpoint__lead=lead, status=Delivery.Status.SENT).exists()
    )


def completion(
    lead: Lead, reservations: Iterable[Reservation], payment_state: str
) -> dict[str, str]:
    """The order page's three indicators, each "done", "open" or "warn". Reads only what the
    page already loaded: the trips' prefetched stops (never `Reservation.pickup`/`dropoff`,
    which re-query per trip) and the contact on the lead. Payment warns only once there is a
    trip: before that the page has no Payment button to act on."""
    contact = lead.contact
    trips = list(reservations)
    if payment_state == "set":
        payment = "done"
    else:
        payment = "warn" if trips else "open"
    return {
        "customer": "done" if contact.phone or contact.email else "open",
        "trips": "done" if trips and all(_trip_complete(r) for r in trips) else "open",
        "payment": payment,
    }


def _trip_complete(reservation: Reservation) -> bool:
    """A trip has its date, time, vehicle, and an address at both ends (first and last stop)."""
    stops = sorted(reservation.stops.all(), key=lambda stop: stop.sequence)
    return bool(
        reservation.pickup_date
        and reservation.pickup_time
        and reservation.vehicle_id
        and len(stops) >= 2
        and stops[0].address.strip()
        and stops[-1].address.strip()
    )


def discard(lead: Lead) -> None:
    """Delete an untouched order and its trips, withdrawing its queued sends. The contact
    stays. Re-checks `can_discard` on the locked row; refuses with `LeadStateError`."""
    with transaction.atomic():
        locked = type(lead).objects.select_for_update().get(pk=lead.pk)
        if not can_discard(locked):
            raise LeadStateError("This order can no longer be discarded.")
        events.cancel(locked, triggers=events.EVERY)
        locked.delete()


def change_customer(lead: Lead, contact: Contact) -> Lead:
    """Point an untouched order at another customer. Trips, prices and people stay.

    Same rule as `discard` (`can_discard`, re-checked on the locked row). Queued sends were
    scheduled for the old customer, so they are withdrawn; if one was a `lead_created` send
    the new customer gets the lead program afresh. A People row that held the old customer
    as the couple follows to the new one. The new customer's profile is not edited.

    The old customer's payment setup does not follow: the payment plan goes (the guard means
    it has no charge and no link sent, but it may hold their Stripe customer and a card saved
    with "Use for this order") and so does the waiting-on-billing-account flag."""
    from apps.messaging.models import MessageTemplate, TouchPoint

    from .models import LeadContact

    with transaction.atomic():
        locked = type(lead).objects.select_for_update().get(pk=lead.pk)
        if not can_discard(locked):
            raise LeadStateError(CHANGE_CUSTOMER_REFUSED)
        if locked.contact_id == contact.pk:
            return locked
        plan = PaymentPlan.objects.filter(lead=locked).first()
        if plan is not None:
            plan.delete()
        old_id = locked.contact_id
        welcome_keys = MessageTemplate.objects.filter(trigger="lead_created")
        had_welcome = TouchPoint.objects.filter(
            Q(message__in=welcome_keys)
            | Q(message__isnull=True, kind__in=welcome_keys.values("key")),
            lead=locked,
            status=TouchPoint.Status.SCHEDULED,
        ).exists()
        events.cancel(locked, triggers=events.EVERY)
        locked.contact = contact
        locked.awaiting_billing_account = False
        locked.save(update_fields=["contact", "awaiting_billing_account", "updated_at"])
        follows = LeadContact.objects.filter(
            lead=locked, contact_id=old_id, role=LeadContact.Role.COUPLE
        ).first()
        if (
            follows
            and not LeadContact.objects.filter(
                lead=locked, contact=contact, role=follows.role
            ).exists()
        ):
            follows.contact = contact
            follows.save(update_fields=["contact", "updated_at"])
        if had_welcome:
            events.emit("lead_created", locked)
    lead.contact = contact
    lead.awaiting_billing_account = False
    return locked


def discard_stale_drafts(now: datetime | None = None) -> int:
    """Delete empty drafts untouched for `STALE_DRAFT_AFTER`; returns how many. One delete per
    row so the audit log records each."""
    from .models import Lead

    cutoff = (now or timezone.now()) - STALE_DRAFT_AFTER
    stale = Lead.objects.filter(
        status=Lead.Status.DRAFT, updated_at__lt=cutoff, reservations__isnull=True
    )
    count = 0
    for pk in list(stale.values_list("pk", flat=True)):
        try:
            discard(Lead.objects.get(pk=pk))
        except (LeadStateError, Lead.DoesNotExist):
            continue
        except Exception:
            logger.exception("discarding stale draft %s failed", pk)
            continue
        count += 1
    return count


def leave_draft(lead: Lead) -> bool:
    """Move a Draft to New once its first trip or wedding details are saved.

    Returns True only when this call changed the status. Emits nothing: `lead_created`
    deliberately never fires for a staff-started booking.
    """
    with transaction.atomic():
        locked = type(lead).objects.select_for_update().get(pk=lead.pk)
        if locked.status != lead.Status.DRAFT:
            lead.status = locked.status
            return False
        locked.status = lead.Status.NEW
        locked.save(update_fields=["status", "updated_at"])
    lead.status = lead.Status.NEW
    return True


def mark_lost(lead: Lead, reason: str) -> Lead:
    """Mark a new or quoted lead Lost and withdraw every queued send of the order.

    A blank `reason` records "Marked lost". Booked and already-lost leads refuse with
    `LeadStateError`: a booked order is cancelled from the Orders console instead.
    """
    if not lead.can_transition(lead.Status.LOST):
        raise LeadStateError(
            "Booked orders are cancelled from the Orders console."
            if lead.status == lead.Status.BOOKED
            else "Discard a draft instead."
            if lead.status == lead.Status.DRAFT
            else f"Already marked {lead.get_status_display().lower()}."
        )
    lead.status = lead.Status.LOST
    lead.lost_reason = (reason or "").strip() or "Marked lost"
    lead.save(update_fields=["status", "lost_reason", "updated_at"])
    events.cancel(lead, triggers=events.EVERY)
    return lead


def mark_duplicate(lead: Lead) -> Lead:
    """Close a new or quoted lead that repeats another, and withdraw its queued sends."""
    if not lead.can_transition(lead.Status.DUPLICATE):
        raise LeadStateError("Only a new or quoted lead can be marked duplicate.")
    lead.status = lead.Status.DUPLICATE
    lead.save(update_fields=["status", "updated_at"])
    events.cancel(lead, triggers=events.EVERY)
    return lead


def reopen(lead: Lead) -> Lead:
    """Bring a closed lead back to New. Not `can_transition(NEW)`: a Draft may move to New
    too, but only by gaining a trip."""
    if not lead.is_closed:
        raise LeadStateError("Only a lost, duplicate or expired lead can be reopened.")
    lead.status = lead.Status.NEW
    lead.lost_reason = ""
    lead.reopened_at = timezone.now()
    lead.save(update_fields=["status", "lost_reason", "reopened_at", "updated_at"])
    return lead


def _every_pickup_passed(lead: Lead, now: datetime) -> bool:
    """Whether each trip still on the order has had its pickup (`pickup_passed_at`: its own
    zone, and a trip with no time passes when its day ends), the last of them since the lead
    was last reopened. A trip with no date hasn't; an order with no live trip says no."""
    passed = [r.pickup_passed_at for r in lead.reservations.all() if not r.is_cancelled]
    if not passed or None in passed:
        return False
    last = max(passed)
    return last <= now and (lead.reopened_at is None or last > lead.reopened_at)


def expire_quotes(now: datetime | None = None) -> int:
    """The `expire-quotes` cron job: close as Expired every new or quoted lead whose trips'
    pickups have all passed. Returns how many. An order that took money, or a GNet request
    still waiting for an answer, is left for staff."""
    from apps.dispatch.models import FarmInRequest
    from apps.reservations.groups import order_took_money

    from .models import Lead

    now = now or timezone.now()
    waiting = FarmInRequest.objects.filter(status=FarmInRequest.Status.PENDING)
    candidates = (
        Lead.objects.actionable()
        .open()
        .exclude(farm_in_requests__in=waiting)
        .prefetch_related("reservations")
    )
    due = [lead.pk for lead in candidates if _every_pickup_passed(lead, now)]
    count = 0
    for pk in due:
        try:
            with transaction.atomic():
                # Read again under the lock: a booking or new dates may just have landed.
                lead = Lead.objects.select_for_update().get(pk=pk)
                if not lead.can_transition(Lead.Status.EXPIRED) or order_took_money(lead):
                    continue
                if not _every_pickup_passed(lead, now):
                    continue
                lead.status = Lead.Status.EXPIRED
                lead.save(update_fields=["status", "updated_at"])
                events.cancel(lead, triggers=events.EVERY)
        except Exception:
            logger.exception("expiring lead %s failed", pk)
            continue
        count += 1
    return count


class BookLeadError(Exception):
    """Raised when a lead cannot be converted to Booked (e.g. it is Lost)."""


def _release_pending_trips(lead: Lead) -> None:
    """Booking moves every Pending (or blank) trip to Unassigned; other statuses stay."""
    from apps.reservations.models import Reservation, TripStatusEvent
    from apps.reservations.services import set_trip_status

    for trip in lead.reservations.filter(trip_status__in=[Reservation.TripStatus.PENDING, ""]):
        set_trip_status(
            trip, Reservation.TripStatus.UNASSIGNED, source=TripStatusEvent.Source.SYSTEM
        )


def book_lead(lead: Lead) -> Lead:
    """Convert a new or quoted lead to Booked without recording a payment.

    Same side-effects as the Stripe deposit webhook minus the charge: status,
    pending touch-points, a PaymentPlan snapshot if missing, and a best-effort
    LimoAnywhere / Zapier push. Idempotent when already Booked. Lost leads refuse.
    A lead with no trips is refused by the manual endpoint; the deposit webhook and
    staff card charge book regardless, since money has arrived.
    """
    from apps.integrations import la_sync
    from apps.tasks import services as tasks

    if lead.is_closed:
        raise BookLeadError(f"{lead.get_status_display()} leads cannot be booked.")

    already_booked = lead.status == lead.Status.BOOKED
    if not already_booked:
        lead.status = lead.Status.BOOKED
        lead.save(update_fields=["status", "updated_at"])
        events.cancel(lead)
    # Freeze each trip's total as booked (spec 2026-10-25 §4.4). Blanks only, so the
    # balance payment re-entering here never re-freezes an edited trip.
    from apps.reservations import pricing

    pricing.freeze_booked_totals(lead)

    plan, created = PaymentPlan.objects.get_or_create(lead=lead)
    if created or plan.quote_total == 0:
        plan.snapshot_total()
    if not already_booked:
        # After the totals are frozen and the plan exists: a confirmation already due goes
        # out on commit, which outside a transaction is right here.
        events.schedule_dates(lead)

    _release_pending_trips(lead)

    tasks.sync(lead)
    if already_booked:
        return lead

    try:
        la_sync.push_lead_bookings(lead)
    except Exception:
        logger.exception("LimoAnywhere push failed for lead %s", lead.pk)
    return lead


def group_fleet() -> list[VehicleType]:
    """The active vehicles offered for group transport, smallest first.

    The single source of what counts as a shuttle: a point of interest's "largest vehicle
    that fits" picker and its default ceiling both read this list. Nothing here is
    hardcoded — rename a vehicle, change its capacity or untick "group transport" in
    Settings and both follow on the next page load, with no deploy.
    """
    from .models import VehicleType

    return list(
        VehicleType.objects.filter(active=True, group_transport=True).order_by(
            "capacity", "sort_order"
        )
    )


def largest_group_capacity(fleet: list[VehicleType] | None = None) -> int | None:
    """Seats on our biggest shuttle — the ceiling a run splits across when a POI sets no
    smaller limit of its own. None when the catalog holds no group vehicle at all."""
    fleet = group_fleet() if fleet is None else fleet
    return fleet[-1].capacity if fleet else None


# --- customer feedback (APC-63) ---------------------------------------------------------


class FeedbackError(Exception):
    """The feedback form can't accept what was sent; the message is shown to the customer."""


def order_finished(lead: Lead) -> bool:
    """Every live trip on the order has run — APC-58's rule (Done, or past its end plus
    the post-trip grace; cancelled trips count as finished)."""
    from apps.tasks import post_trip
    from apps.tasks.models import TaskConfig

    grace = timedelta(hours=TaskConfig.load().post_trip_grace_hours)
    trips = list(lead.reservations.all())
    return post_trip.order_finished_at(trips, now=timezone.now(), grace=grace) is not None


def record_feedback(lead: Lead, *, rating, comment: str = "") -> CustomerFeedback:
    """Store (or edit) the order's feedback, then let the task engine react — a low rating
    opens a Customer Service follow-up."""
    from apps.tasks import services as tasks

    from .models import CustomerFeedback

    try:
        value = int(rating)
    except (TypeError, ValueError):
        value = 0
    if not 1 <= value <= 5:
        raise FeedbackError("Pick a rating from 1 to 5.")
    feedback, _ = CustomerFeedback.objects.update_or_create(
        lead=lead,
        defaults={
            "rating": value,
            "comment": (comment or "").strip()[:2000],
            "submitted_at": timezone.now(),
        },
    )
    tasks.sync(lead)
    return feedback


def feedback_context(lead: Lead) -> dict:
    """What `leads/_customer_feedback.html` reads: the feedback, and when it was sent in
    the order's first-trip zone with its abbreviation (never the viewer's). One query."""
    from zoneinfo import ZoneInfo

    from apps.tasks.models import format_local

    from .models import CustomerFeedback

    feedback = CustomerFeedback.objects.filter(lead=lead).first()
    if feedback is None:
        return {"feedback": None, "feedback_sent_display": ""}
    first = lead.reservations.order_by("pickup_date", "pickup_time", "pk").first()
    zone = ZoneInfo((first and first.pickup_timezone) or settings.TIME_ZONE)
    return {
        "feedback": feedback,
        "feedback_sent_display": format_local(feedback.submitted_at.astimezone(zone)),
    }
