import re
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from functools import cached_property
from typing import TYPE_CHECKING
from zoneinfo import ZoneInfo

from django.conf import settings
from django.core.validators import MaxValueValidator, MinValueValidator
from django.db import models
from django.db.models import CharField, Exists, F, OuterRef, Q, Value
from django.db.models.functions import Cast, Concat, Lower
from django.utils import dateformat, timezone

from apps.contacts.models import Contact
from apps.core.choices import Channel
from apps.core.fields import MoneyField
from apps.core.models import TimeStampedModel

if TYPE_CHECKING:
    from apps.dispatch.models import FarmInRequest


class ServiceType(TimeStampedModel):
    """What a trip is for — Airport Transfer, Wedding, Corporate, and so on.

    Replaced the free-text `Reservation.service`, where the same six jobs were spelled
    six different ways. Edited in Settings; the same catalog feeds the reservation editor
    and the public booking widget's occasion picker, so the two can't drift apart.

    Separate axis from `Reservation.trip_type` (transfer vs hourly), which is how a trip
    is *priced*: a wedding can be either.
    """

    name = models.CharField(max_length=120)
    active = models.BooleanField(default=True)
    sort_order = models.PositiveIntegerField(default=0)
    # Whether trips of this type get the cleaning hold (APC-95). Picked on the Tasks
    # settings screen; a trip with no service type is always held.
    cleaning_hold = models.BooleanField(
        "Gets a cleaning hold",
        default=True,
        help_text="Trips of this type in a vehicle with a cleaning fee get the card hold.",
    )

    class Meta:
        ordering = ["sort_order", "name"]
        constraints = [
            models.UniqueConstraint(
                Lower("name"),
                name="uniq_service_type_name_ci",
                violation_error_message="A service type with that name already exists.",
            )
        ]

    def __str__(self) -> str:
        return self.name


class VehicleType(TimeStampedModel):
    """A bookable class of vehicle (the client assigns types, not individual units)."""

    class OvertimeClass(models.TextChoices):
        """Which overtime grace a trip in this vehicle gets (client, 2026-10-19): buses,
        vans and stretches wait 5 minutes before an hour bills; sedans and SUVs 15."""

        LARGE = "large", "Bus / van / stretch"
        STANDARD = "standard", "Sedan / SUV"

    name = models.CharField(max_length=80, unique=True)
    capacity = models.PositiveIntegerField(default=1)
    active = models.BooleanField(default=True)
    # Whether this class is offered for group transport — the wedding recommender and
    # anything else sizing a shuttle pick from these. Capacity alone is the wrong test: a
    # stretch limo seats ten and is still not a shuttle. A switch rather than a name match
    # so renaming a vehicle in Settings never changes what it is used for.
    group_transport = models.BooleanField(default=True)
    image = models.ImageField(upload_to="vehicle-types/", blank=True)
    description = models.TextField(blank=True)
    sort_order = models.PositiveIntegerField(default=0)

    # rate card (snapshotted onto each reservation at save)
    rate = MoneyField(blank=True)  # per-hour rate for this vehicle (both trip types)
    hourly_min_hours = models.DecimalField(max_digits=5, decimal_places=2, default=0, blank=True)
    transfer_min_hours = models.DecimalField(max_digits=5, decimal_places=2, default=1, blank=True)
    # APC-142: hours getting to and from the job, charged at `rate` on their own price
    # lines. Cost, not service time: they never move a drop-off or the overtime clock.
    travel_hours = models.DecimalField(
        "Travel time (hours)",
        max_digits=5,
        decimal_places=2,
        default=0,
        blank=True,
        validators=[MinValueValidator(0), MaxValueValidator(24)],
    )
    garage_hours = models.DecimalField(
        "Garage time (hours)",
        max_digits=5,
        decimal_places=2,
        default=0,
        blank=True,
        validators=[MinValueValidator(0), MaxValueValidator(24)],
    )
    overtime_class = models.CharField(
        max_length=10,
        choices=OvertimeClass.choices,
        default=OvertimeClass.STANDARD,
        help_text="Which overtime grace applies: 5 minutes for buses, vans and stretches; "
        "15 for sedans and SUVs.",
    )
    # APC-95: one number per type, two uses. The trip editor's "+ Cleaning fee" pre-fills
    # it, and an order is held on its card for the highest one among its trips.
    cleaning_fee = MoneyField(
        "Cleaning fee",
        validators=[MinValueValidator(0)],
        help_text="Charged when the vehicle needs more than normal cleaning. Also the card "
        "hold placed before the trip. 0 = no fee and no hold.",
    )

    class Meta:
        ordering = ["sort_order", "name"]

    def __str__(self) -> str:
        return self.name


# Customer-facing quote/order reference: "APC-100068" for lead 68. Six digits from a
# 100000 base so the number reads as a real reference and transfers cleanly into
# LimoAnywhere / GNet, which is what the old four-digit "Q-1108" form did badly.
# Derived from the pk, never stored — change the base and every reference moves with it.
# `LeadQuerySet.search` rebuilds this same expression in SQL; keep them
# in step or searching by quote number silently stops matching.
QUOTE_PREFIX = "APC"
QUOTE_NUMBER_BASE = 100_000

# APC-146: what every quote, link, card and add-trip door says to an order imported as history.
HISTORY_CLOSED = "This order was imported from LimoAnywhere as history; it's closed."
# ...and what the customer's own pages (quote, pay, terms) say about the same order.
HISTORY_CLOSED_CUSTOMER = "This reservation is closed and paid in full. Nothing further is due."

# How long the customer's quote and pay link outlives the order's final trip, and how long
# a send of that link keeps it working (`Lead.link_expires_at`).
LINK_VALID_DAYS = 31


def archive_cutoff(today: date) -> date:
    """One year before `today`: an order last active before this date is archived. Feb 28
    stands in for a Feb 29 that the year before doesn't have."""
    try:
        return today.replace(year=today.year - 1)
    except ValueError:
        return today.replace(year=today.year - 1, day=28)


def _local_midnight(day: date) -> datetime:
    """The start of `day` on the business's own clock (`settings.TIME_ZONE`)."""
    return datetime.combine(day, time.min, tzinfo=timezone.get_default_timezone())


class LeadQuerySet(models.QuerySet):
    def real(self):
        """Everything except drafts: a draft is a staff-started booking with no trip yet."""
        return self.exclude(status=Lead.Status.DRAFT)

    def actionable(self):
        """Everything a job, queue, message or push may act on: not an order imported from
        LimoAnywhere as history (APC-146). History still counts wherever history shows."""
        return self.exclude(imported_history=True)

    def _archived(self, today: date | None) -> Q:
        """The archive rule, in one place: a closed order (`Lead.ARCHIVE_STATUSES`) whose
        last activity is more than a year before `today` (default: the business's date).
        Last activity is the later of the day it came in and its latest trip's pickup date;
        a trip with no date doesn't count. So: it came in before the cutoff and no trip of
        its own is on or after it. Plain column comparisons, no per-row date math."""
        cutoff = archive_cutoff(today or timezone.localdate())
        trips = self.model._meta.get_field("reservations").related_model.objects
        trip_since = trips.filter(lead=OuterRef("pk"), pickup_date__gte=cutoff)
        return Q(
            ~Exists(trip_since),
            status__in=Lead.ARCHIVE_STATUSES,
            created_at__lt=_local_midnight(cutoff),
        )

    def archived(self, today: date | None = None):
        """Old closed orders: off the pipeline, listed under the Leads list's Archived tab."""
        return self.filter(self._archived(today))

    def not_archived(self, today: date | None = None):
        """Everything `archived()` leaves out."""
        return self.exclude(self._archived(today))

    def came_in(self, start: date | None, end: date | None):
        """Leads that came in from `start` to `end`, both inclusive and either open-ended,
        as dates on the business's own clock."""
        leads = self
        if start:
            leads = leads.filter(created_at__gte=_local_midnight(start))
        if end:
            leads = leads.filter(created_at__lt=_local_midnight(end + timedelta(days=1)))
        return leads

    def search(self, query: str):
        """Leads matching what staff typed: the quote number (whole, bare or partial), the
        customer's name, company, email or phone (however it is punctuated), or a trip's
        service."""
        # `quote_no` is computed, not a column: rebuilt here in SQL, and it must mirror
        # `Lead.quote_no` exactly.
        ref = Concat(
            Value(f"{QUOTE_PREFIX}-"),
            Cast(QUOTE_NUMBER_BASE + F("id"), output_field=CharField()),
            output_field=CharField(),
        )
        match = (
            Q(quote_ref__icontains=query)
            | Q(contact__name__icontains=query)
            | Q(contact__company__name__icontains=query)
            | Q(contact__email__icontains=query)
            | Q(reservations__service_type__name__icontains=query)
        )
        digits = re.sub(r"\D", "", query)
        if len(digits) >= 4 and re.fullmatch(r"[\d\s()+.\-]+", query):
            match |= Q(contact__phone__icontains=digits)
        return self.annotate(quote_ref=ref).filter(match).distinct()

    def open(self):
        """Leads still in play (new or quoted)."""
        return self.filter(status__in=[Lead.Status.NEW, Lead.Status.QUOTED])

    def open_pipeline_value(self) -> Decimal:
        """What the New and Quoted orders add up to. Two queries however many there are:
        `quote_total` reads the prefetched trips and order-level greeters."""
        from apps.reservations.greeters import ORDER_GREETERS

        return pipeline_value(self.open().prefetch_related("reservations", ORDER_GREETERS))


def pipeline_value(leads) -> Decimal:
    """The sum of `quote_total` over `leads`; prefetch their `reservations` and
    `greeters.ORDER_GREETERS` first."""
    return sum((lead.quote_total for lead in leads), Decimal("0.00"))


class Lead(TimeStampedModel):
    """A lead = one quote/order with a sales pipeline status."""

    class Status(models.TextChoices):
        # A staff-started booking before its first trip is saved: it leaves no trace in
        # lists, dashboards or the customer's history until `services.leave_draft` runs.
        DRAFT = "draft", "Draft"
        NEW = "new", "New"
        QUOTED = "quoted", "Quoted"
        # The customer has authorized their deposit and is waiting on us (APC-26). Money
        # is on hold, nothing is captured, and the order is deliberately NOT dispatchable:
        # every `status=BOOKED` gate in the app — the dispatch board, the LA push, the
        # service-date touch-points, revenue — stays correctly shut until a human confirms.
        # Staff and the client know it as "Awaiting confirmation" (client, 2026-12-12): the
        # pipeline keeps it at the top of Booked until APC confirms or cancels.
        ENGAGED = "engaged", "Awaiting confirmation"
        BOOKED = "booked", "Booked"
        LOST = "lost", "Lost"
        # The same request came in twice; the other order carries on.
        DUPLICATE = "duplicate", "Duplicate"
        # Never booked, and every trip's pickup has passed (`services.expire_quotes`). Not
        # `quote_expired`, which is a live quote past its valid-until date.
        EXPIRED = "expired", "Expired"

    # Closed without a booking to run: nothing is paid, booked, quoted or sent until staff
    # reopen it. Ask `is_closed`, not `status == LOST`, unless the question is about Lost
    # alone (its reason, or an order cancelled after it booked).
    CLOSED_STATUSES = (Status.LOST, Status.DUPLICATE, Status.EXPIRED)

    # The statuses that archive once their last activity is over a year old (see
    # `LeadQuerySet.archived`). The client asked for Lost; Booked is included because the
    # LimoAnywhere history is mostly Booked. Narrow the rule here and nowhere else.
    ARCHIVE_STATUSES = (Status.BOOKED, *CLOSED_STATUSES)

    contact = models.ForeignKey("contacts.Contact", related_name="leads", on_delete=models.PROTECT)
    started_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        related_name="+",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
    )
    awaiting_billing_account = models.BooleanField(default=False)
    assigned_agent = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        related_name="assigned_leads",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
    )
    status = models.CharField(max_length=20, choices=Status.choices, default=Status.NEW)
    channel = models.CharField(max_length=20, choices=Channel.choices, default=Channel.WEBSITE)
    notes = models.TextField(blank=True)
    lost_reason = models.CharField(max_length=255, blank=True)
    # When staff last reopened it: pickups that passed before then don't expire it again
    # (`services.expire_quotes`), so there is time to put new dates on it.
    reopened_at = models.DateTimeField(null=True, blank=True)
    has_alert = models.BooleanField(default=False)
    quote_sent_at = models.DateTimeField(null=True, blank=True)
    # First time the public quote page was opened (not every view — see quote_view_count).
    quote_viewed_at = models.DateTimeField(null=True, blank=True)
    quote_expires_at = models.DateTimeField(null=True, blank=True)
    # A send of the quote or pay link after the final trip keeps the customer's link working
    # until then (`leads.services.extend_link`). Only ever lengthens `link_natural_expiry`.
    link_valid_until = models.DateTimeField(null=True, blank=True)
    billing_contact = models.ForeignKey(
        "contacts.Contact",
        related_name="billing_leads",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        help_text="Leave blank when the booking contact is also billed.",
    )
    # The raw public-form payload this lead arrived on, kept verbatim so the customer's
    # own signed resume link can rehydrate the form they filled in (spec 2026-08-30 §7.4).
    # Deliberately generic rather than a set of wedding columns: it is an inbound-request
    # archive, and `notes` stays the human-readable version an agent may freely edit.
    intake_payload = models.JSONField(default=dict, blank=True)
    # reserved — promo engine is a later feature
    promo_code = models.CharField(max_length=40, blank=True)
    quote_view_count = models.PositiveIntegerField(default=0)
    quote_last_viewed_at = models.DateTimeField(null=True, blank=True)
    # Returned by the customer on the T-7d wedding message (APC-18). Order-level: a wedding
    # is one order with several legs, and the day-of contact is entered once.
    wedding_name = models.CharField(max_length=200, blank=True)
    day_of_contact_name = models.CharField(max_length=200, blank=True)
    day_of_contact_phone = models.CharField(max_length=32, blank=True)
    # The customer ticked "I agree to the terms" on the pay page (APC-55) — the client's
    # contract. Stamped once by `services.accept_terms`, never overwritten. The version is
    # `services.terms_version()`: a hash of the rendered public/_terms.html.
    accepted_terms_at = models.DateTimeField(null=True, blank=True)
    accepted_terms_version = models.CharField(max_length=16, blank=True)
    # APC-94: on a wedding the billing contact acknowledged the cleaning fee and the
    # overtime rule on the 72-hour confirmation. Stamped once by `services.acknowledge_fees`;
    # the version is `services.fee_terms_version(lead)` (hash of the rendered block, which
    # carries the order's per-vehicle-type fees and the grace numbers from TaskConfig).
    fees_acknowledged_at = models.DateTimeField(null=True, blank=True)
    fees_acknowledged_ip = models.GenericIPAddressField(null=True, blank=True)
    fees_acknowledged_version = models.CharField(max_length=16, blank=True)
    # APC-105: the whole order is invoiced to this group instead of paid by card. Set and
    # cleared only through `billing.services.bill_to_account` / `bill_to_card`; every card
    # path (deposit, balance cron, reminder, pay page) skips an order that has one.
    billing_group = models.ForeignKey(
        "billing.AccountGroup",
        related_name="orders",
        null=True,
        blank=True,
        on_delete=models.PROTECT,
    )
    po_number = models.CharField(max_length=64, blank=True)
    # APC-146: an order the LimoAnywhere backfill created, and whether it came in as history
    # (every trip before the import day). History never acts: every job, queue, message and
    # push reads `Lead.objects.actionable()` or excludes `imported_history`.
    imported_run = models.ForeignKey(
        "imports.ImportRun",
        related_name="imported_orders",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
    )
    imported_history = models.BooleanField(default=False, db_index=True)
    # Money the customer paid outside the portal (in LimoAnywhere). Not a ledger entry and
    # never pushed to QuickBooks; every "what is still owed" subtracts it.
    paid_outside_amount = MoneyField()
    paid_outside_source = models.CharField(max_length=40, blank=True)
    paid_outside_at = models.DateTimeField(null=True, blank=True)
    # LimoAnywhere's own invoice number for an order it already invoiced, shown beside the
    # balance so staff collect against it instead of invoicing again.
    outside_invoice_number = models.CharField(max_length=64, blank=True)

    objects = LeadQuerySet.as_manager()

    @cached_property
    def farm_in(self) -> "FarmInRequest | None":
        """The GNet farm-in envelope for this lead, or None for an ordinary lead."""
        return self.farm_in_requests.order_by("pk").first()

    @property
    def is_closed(self) -> bool:
        """Lost, Duplicate or Expired (`CLOSED_STATUSES`)."""
        return self.status in self.CLOSED_STATUSES

    @property
    def on_account(self) -> bool:
        return self.billing_group_id is not None

    @property
    def billed_to_label(self) -> str:
        """E.g. "Ridgeline Partners — Accounts Payable · PO 4471"; blank for a card order."""
        group = self.billing_group
        if group is None:
            return ""
        label = f"{group.account.name} — {group.name}"
        return f"{label} · PO {self.po_number}" if self.po_number else label

    @property
    def quote_no(self) -> str:
        return f"{QUOTE_PREFIX}-{QUOTE_NUMBER_BASE + self.pk}" if self.pk else f"{QUOTE_PREFIX}-—"

    @property
    def order_greeter_total(self) -> Decimal:
        """What the order's own greeters (not a trip's) add up to. One that was cancelled
        with its money kept still counts; one refunded (revenue Reversed) no longer does.
        Reads a prefetched `greeters` (`greeters.ORDER_GREETERS`) without a query."""
        from apps.reservations.models import Reservation

        if "greeters" in getattr(self, "_prefetched_objects_cache", {}):
            rows = [g for g in self.greeters.all() if g.reservation_id is None]
        else:
            rows = self.greeters.filter(reservation__isnull=True)
        return sum(
            (g.total for g in rows if g.revenue_status != Reservation.RevenueStatus.REVERSED),
            Decimal("0.00"),
        )

    @property
    def quote_total(self) -> Decimal:
        """What the order adds up to: its trips plus its order-level greeters. A trip
        cancelled with its money refunded (revenue Reversed, APC-127) no longer counts,
        and neither does a refunded greeter."""
        trips = sum(
            (
                r.line_total
                for r in self.reservations.all()
                if r.revenue_status != r.RevenueStatus.REVERSED
            ),
            Decimal("0.00"),
        )
        return trips + self.order_greeter_total

    @property
    def reservation_count(self) -> int:
        return self.reservations.count()

    @property
    def quote_expired(self) -> bool:
        """Never true once they've authorized (APC-26) — they have paid and are waiting on
        us, so the quote must not lapse underneath them while we verify availability."""
        if self.status in (self.Status.ENGAGED, self.Status.BOOKED):
            return False
        return self.quote_expires_at is not None and self.quote_expires_at <= timezone.now()

    @property
    def link_natural_expiry(self) -> datetime | None:
        """When the customer's quote and pay link dies on its own: `LINK_VALID_DAYS` days
        after the end of the final trip's last day, in that trip's zone. The final trip is
        the latest dated trip that isn't cancelled (the latest dated one when all are).
        None while no trip has a date: nothing to count from, so no expiry."""
        dated = [r for r in self.reservations.all() if r.pickup_date is not None]
        ends = [r.last_day_ends_at for r in dated if not r.is_cancelled] or [
            r.last_day_ends_at for r in dated
        ]
        return max(ends) + timedelta(days=LINK_VALID_DAYS) if ends else None

    @property
    def link_expires_at(self) -> datetime | None:
        """When the public quote and pay pages stop opening for this order's link: the
        later of `link_natural_expiry` and `link_valid_until` (a send since). None while
        the order has no dated trip. Read in the final trip's zone either way. Not
        `quote_expires_at`, which only stops a quote being booked."""
        natural = self.link_natural_expiry
        if natural is None:
            return None
        if self.link_valid_until is None or self.link_valid_until <= natural:
            return natural
        return self.link_valid_until.astimezone(natural.tzinfo)

    @property
    def link_expired(self) -> bool:
        expires = self.link_expires_at
        return expires is not None and expires <= timezone.now()

    def _order_day(self, at) -> str:
        """`at` as a date in the order's own zone (its first trip's), e.g. `Sep 4, 2026`."""
        if not at:
            return ""
        first = self.reservations.order_by("pickup_date", "pickup_time", "pk").first()
        zone = (first.pickup_timezone if first else "") or settings.TIME_ZONE
        return dateformat.format(at.astimezone(ZoneInfo(zone)), "M j, Y")

    @property
    def terms_accepted_on(self) -> str:
        """The acceptance date in the order's own zone (its first trip's), e.g. `Sep 4, 2026`."""
        return self._order_day(self.accepted_terms_at)

    @property
    def fees_acknowledged_on(self) -> str:
        return self._order_day(self.fees_acknowledged_at)

    @property
    def is_farm_in(self) -> bool:
        """The booking contact's company is an affiliate account (APC-92)."""
        company = self.contact.company
        return bool(company and company.is_affiliate_account)

    @property
    def is_wedding(self) -> bool:
        """A wedding order: any trip the single wedding gate recognises (APC-94 reads this
        to decide whether the fee acknowledgment applies)."""
        from apps.reservations.services import is_wedding_trip

        return any(is_wedding_trip(r) for r in self.reservations.all())

    @property
    def effective_billing_contact(self) -> Contact:
        """Per-lead override, else company's billing contact, else the booking contact."""
        if self.billing_contact:
            return self.billing_contact
        company = self.contact.company
        if company and company.billing_contact:
            return company.billing_contact
        return self.contact

    def can_transition(self, to_status: str) -> bool:
        return to_status in ALLOWED_TRANSITIONS.get(self.status, set())

    @property
    def payment_chip(self) -> str:
        """Short payment-status label for pipeline/list cards (pipeline spec 2026-07-12 §1)."""
        if self.on_account:
            return "On account"  # invoiced, not a card plan (APC-105)
        plan = getattr(self, "payment", None)
        if plan is None:
            # An order imported from LimoAnywhere and paid there (APC-146).
            paid_outside = self.paid_outside_amount > 0 and not self.awaiting_billing_account
            return "Paid in LimoAnywhere" if paid_outside else ""
        deposit_paid = plan.deposit_status == plan.DepositStatus.PAID
        balance_paid = plan.balance_status == plan.BalanceStatus.PAID
        if plan.balance_status == plan.BalanceStatus.FAILED:
            return "Balance failed"
        if deposit_paid and balance_paid:
            return "Paid in full"
        if deposit_paid:
            return "Deposit paid"
        return ""

    def __str__(self) -> str:
        return f"{self.quote_no} · {self.contact.name}"


# Legal manual + system transitions (spec 2026-07-12 §0). Server-authoritative.
# NOTE: BOOKED: set() here is deliberate for the manual `can_transition` gate — the Orders
# console's cancel+refund flow (`order_cancel_refund` in apps/payments/views.py) performs
# BOOKED→LOST directly as a system path (with refund handling) and does NOT consult
# `can_transition`. Don't "fix" this table to allow it; that would let the plain
# lead-mark-lost path bypass the refund flow.
# NEW → BOOKED is the phone-booking path (spec 2026-08-29): no quote email, no payment.
ALLOWED_TRANSITIONS: dict[str, set[str]] = {
    Lead.Status.DRAFT: {Lead.Status.NEW},
    Lead.Status.NEW: {
        Lead.Status.QUOTED,
        Lead.Status.LOST,
        Lead.Status.BOOKED,
        Lead.Status.ENGAGED,
        Lead.Status.DUPLICATE,
        Lead.Status.EXPIRED,
    },
    Lead.Status.QUOTED: {
        Lead.Status.ENGAGED,
        Lead.Status.LOST,
        Lead.Status.BOOKED,
        Lead.Status.DUPLICATE,
        Lead.Status.EXPIRED,
    },
    # Confirm captures and books; Cancel releases the hold and loses it. Nothing else.
    Lead.Status.ENGAGED: {Lead.Status.BOOKED, Lead.Status.LOST},
    Lead.Status.LOST: {Lead.Status.NEW},
    Lead.Status.DUPLICATE: {Lead.Status.NEW},
    Lead.Status.EXPIRED: {Lead.Status.NEW},
    Lead.Status.BOOKED: set(),
}
# NEW/QUOTED -> BOOKED stays legal on purpose: the staff "Book now" path (direct bookings,
# 2026-08-29) never involves a customer authorization and shouldn't grow a confirm step.


class CustomerFeedback(TimeStampedModel):
    """What the customer told us after the order ran (APC-63), from the rating form on the
    public trip page. One per order; submitting again edits it. A rating of 2 or less opens
    a Customer Service follow-up task."""

    LOW_RATING = 2

    lead = models.OneToOneField(Lead, related_name="feedback", on_delete=models.CASCADE)
    rating = models.PositiveSmallIntegerField()
    comment = models.TextField(blank=True)
    submitted_at = models.DateTimeField()

    class Meta(TimeStampedModel.Meta):
        verbose_name_plural = "customer feedback"
        constraints = [
            models.CheckConstraint(
                condition=models.Q(rating__gte=1, rating__lte=5),
                name="customer_feedback_rating_1_to_5",
            )
        ]

    def __str__(self) -> str:
        return f"{self.lead.quote_no} · {self.rating}/5"

    @property
    def is_low(self) -> bool:
        return self.rating <= self.LOW_RATING


class LeadContact(TimeStampedModel):
    """A person who matters on an order, in a role (APC-64) — a wedding has a couple, a
    planner, a day-of coordinator, … not one customer plus a free-text day-of contact.

    One row per (lead, contact, role); the same person can hold several roles. Writes go
    through `apps.leads.contact_roles`, which keeps the day-of coordinator and the old
    `Lead.day_of_contact_*` columns in step for the transition release.
    """

    class Role(models.TextChoices):
        COUPLE = "couple", "Couple"
        LEAD_PLANNER = "lead_planner", "Lead planner"
        DAY_OF_COORDINATOR = "day_of_coordinator", "Day-of coordinator"
        ASSISTANT_COORDINATOR = "assistant_coordinator", "Assistant coordinator"
        EMERGENCY = "emergency", "Emergency contact"
        TRANSPORTATION = "transportation", "Transportation contact"

    lead = models.ForeignKey(Lead, related_name="people", on_delete=models.CASCADE)
    contact = models.ForeignKey(Contact, related_name="order_roles", on_delete=models.CASCADE)
    role = models.CharField(max_length=32, choices=Role.choices)

    class Meta(TimeStampedModel.Meta):
        ordering = ["created_at", "pk"]
        constraints = [
            models.UniqueConstraint(
                fields=["lead", "contact", "role"], name="one_role_per_lead_contact"
            )
        ]

    def __str__(self) -> str:
        return f"{self.contact} · {self.get_role_display()}"
