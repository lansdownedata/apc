import copy
import re
from datetime import UTC, date, datetime, time, timedelta
from decimal import ROUND_HALF_UP, ROUND_UP, Decimal
from typing import NamedTuple
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from django.conf import settings
from django.core.exceptions import ValidationError
from django.core.validators import MinValueValidator
from django.db import models
from django.utils import dateformat
from django.utils import timezone as dj_timezone
from django.utils.timesince import timesince

from apps.core.clock import staff_clock, staff_datetime
from apps.core.fields import MoneyField
from apps.core.models import TimeStampedModel

# Trip status -> dispatch phase, grouped for display. `is_cancelled`, the dispatch
# selectors' CANCELLED_STATUSES and the payables all derive from the "Cancelled" phase.
TRIP_PHASE_BY_STATUS = {
    "pending": "Created",
    "unassigned": "Created",
    "assigned": "Assigned",
    "dispatched": "Dispatched",
    "on_the_way": "En Route to Pickup",
    "arrived": "Waiting at Pickup",
    "customer_in_car": "Driving Passenger",
    "done": "Completing",
    "cancelled": "Cancelled",
    "late_cancel": "Cancelled",
    "no_show": "Cancelled",
}

# The LimoAnywhere values the 2026-11-10 status cleanup retired. Reservations were migrated
# off them (reservations 0035); old `TripStatusEvent` rows and audit entries keep the raw
# value, and History reads it from here.
RETIRED_STATUS_LABELS = {
    "farm_out_unassigned": "Farm-out Unassigned (retired)",
    "offered": "Offered (retired)",
    "offered_to_affiliate": "Offered to Affiliate (retired)",
    "affiliate_assigned": "Affiliate is Assigned (retired)",
    "dispatched_non_la": "Dispatched - Driver Assigned NON LA (retired)",
    "circling": "Circling (retired)",
    "cancelled_by_affiliate": "Cancelled by Affiliate (retired)",
    "covid_cancellation": "COVID-19 Cancellation (retired)",
}


def trip_status_label(value: str) -> str:
    """A stored trip status as it reads on screen: the live label, the retired one for a
    value the cleanup removed, or the value itself when it is neither."""
    try:
        return str(Reservation.TripStatus(value).label)
    except ValueError:
        return RETIRED_STATUS_LABELS.get(value, value)


# Days ahead that read live (/v1/timetable, 5-minute rechecks): the day of travel only.
# From tomorrow on, flightsFuture answers (re-probed 2026-12-05; it refused inside 7 days
# on 2026-08-29, which is why this used to be 7). See flights.lookup.
LIVE_PHASE_DAYS = 0


# One decimal place. NOT Decimal("0.10") — that has exponent -2 and quantizes to cents.
_DIME = Decimal("0.1")
_CENTS_EXP = Decimal("0.01")


def round_to_dime(amount: Decimal | None) -> Decimal:
    """Round a price up to the next dime (client, 2026-09-05).

    Up rather than nearest: rounding down would price *below* the target cost ratio. The
    most it ever adds is 9c. `ROUND_UP` is away-from-zero, which is ceiling for a price.

    Applied to the stored `rate`, never to a derived total — rounding a derived value is
    not idempotent, so it would be recomputed and re-rounded on every edit and drift.

    Re-quantized to cents so the result carries the two decimal places every other money
    value in the system does.
    """
    dimed = Decimal(amount or 0).quantize(_DIME, rounding=ROUND_UP)
    return dimed.quantize(_CENTS_EXP)


def today_at(tz_name: str) -> date:
    """Today's date in an airport's zone — a lookup at 11 PM Eastern for a Pacific airport
    must count days from the Pacific date. Blank zone → the project's local date."""
    if not tz_name:
        return dj_timezone.localdate()
    return dj_timezone.now().astimezone(ZoneInfo(tz_name)).date()


class PriceLine(NamedTuple):
    """One row of a customer-facing price breakdown (spec 2026-09-05 §4.2).

    `amount` is signed so the lines sum to `line_total`; templates render `abs_amount`
    behind a minus sign rather than stripping the "-" out of formatted text.
    """

    label: str
    amount: Decimal
    # The trip's greeter a "Greeter" line is for, so a page that may name the person can.
    greeter: "Greeter | None" = None

    @property
    def is_credit(self) -> bool:
        return self.amount < 0

    @property
    def abs_amount(self) -> Decimal:
        return abs(self.amount)


def _trim_pct(value: Decimal) -> str:
    """ "20.00" -> "20", "12.50" -> "12.5", for a rate shown to a customer.

    Not `.normalize()`, which turns Decimal("20.00") into "2E+1", and not `:n`, which is
    locale-dependent. The `"." in text` guard matters: a bare "20".rstrip("0") is "2".
    """
    text = format(Decimal(value or 0), "f")
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return text


class FlightDirection(models.TextChoices):
    """Which side of a flight matters at a stop's airport: a pickup meets an *arrival*,
    a drop-off catches a *departure*; a middle stop is whichever the user says."""

    ARRIVAL = "arrival", "Arriving"
    DEPARTURE = "departure", "Departing"


class Reservation(TimeStampedModel):
    """A priced trip line item on a quote; becomes one LimoAnywhere reservation on booking."""

    class TripType(models.TextChoices):
        TRANSFER = "transfer", "Transfer"
        HOURLY = "hourly", "Hourly"

    class TripStatus(models.TextChoices):
        """The statuses a trip moves through, in order (spec 2026-11-10). Coverage facts,
        the circling notice and the cancel reason live on their own fields, not here."""

        PENDING = "pending", "Pending"
        UNASSIGNED = "unassigned", "Unassigned"
        ASSIGNED = "assigned", "Assigned"
        DISPATCHED = "dispatched", "Dispatched"
        ON_THE_WAY = "on_the_way", "On The Way"
        ARRIVED = "arrived", "Arrived"
        CUSTOMER_IN_CAR = "customer_in_car", "Customer In Car"
        DONE = "done", "Done"
        # Exits
        CANCELLED = "cancelled", "Cancelled"
        LATE_CANCEL = "late_cancel", "Late Cancel"
        NO_SHOW = "no_show", "No Show"

    lead = models.ForeignKey("leads.Lead", related_name="reservations", on_delete=models.CASCADE)
    vehicle = models.ForeignKey(
        "leads.VehicleType", null=True, blank=True, on_delete=models.SET_NULL
    )
    trip_type = models.CharField(max_length=20, choices=TripType.choices, default=TripType.TRANSFER)
    # What the trip is for, from the Settings catalog. SET_NULL: retiring a service type
    # must never take a booked trip with it.
    service_type = models.ForeignKey(
        "leads.ServiceType", null=True, blank=True, on_delete=models.SET_NULL
    )
    pickup_date = models.DateField(null=True, blank=True)
    pickup_time = models.TimeField(null=True, blank=True)
    pickup_timezone = models.CharField(max_length=64, blank=True)
    passengers = models.PositiveIntegerField(default=1)

    # pricing: rate × (billed_hours + travel/garage hours) + gratuity; billed_hours is the
    # override, else the rate-card minimum
    rate = MoneyField()  # per-hour
    # override; 0 = none → min_hours bills
    hours = models.DecimalField(max_digits=5, decimal_places=2, default=0)
    min_hours = models.DecimalField(max_digits=5, decimal_places=2, default=0)
    # APC-142: the vehicle's travel and garage time, copied like the minimum and editable
    # per trip. Charged at `rate`; never part of `billed_hours`, so never a trip time.
    travel_hours = models.DecimalField("Travel time", max_digits=5, decimal_places=2, default=0)
    garage_hours = models.DecimalField("Garage time", max_digits=5, decimal_places=2, default=0)
    gratuity_pct = models.DecimalField(max_digits=5, decimal_places=2, default=0)
    gratuity_flat = MoneyField()  # optional override; used when > 0
    # Comes off the base before gratuity; flat wins over percent (spec 2026-09-05 §4.5).
    discount_pct = models.DecimalField(max_digits=5, decimal_places=2, default=0)
    discount_flat = MoneyField()
    # Billed overtime, in hours (APC-91: each started hour is a full hour). A line on the
    # trip itself (spec 2026-10-25 §3) so the order page, the receipt and the invoice line
    # all read one total. Kept in step with `TripReview.billable_overtime_minutes` by
    # `reservations.pricing`. On a transfer this is the wait time.
    overtime_hours = models.DecimalField(max_digits=5, decimal_places=2, default=0)
    # `line_total` frozen when the order books (`pricing.freeze_booked_totals`). Processing
    # allocates the order's prepaid money to trips up to this figure (spec §4.4), so later
    # price edits change what is owed, never what was already covered. Null = never booked.
    booked_total = models.DecimalField(max_digits=10, decimal_places=2, null=True, blank=True)
    # Σ of this trip's `TripExtra` rows, signed. Stored, not derived, so `line_total` stays
    # row math and no list view pays a query per trip; `TripExtra.save/delete` and
    # `pricing.replace_extras` keep it current.
    extras_total = models.DecimalField(max_digits=10, decimal_places=2, default=0)
    # What the trip costs now: `line_total`, stored by `save()` so SQL can add prices up
    # (lifetime value). Never set it by hand. `booked_total` is the price at booking.
    price = MoneyField()
    # Vendor pay (cost-based pricing, spec 2026-09-05; per-trip pay 2026-09-19). Internal
    # only — neither value may ever reach the customer or the affiliate.
    #
    # Two ways to pay a vendor, and no mode column — the same "flat wins" rule `discount`
    # and `gratuity` use: a flat `affiliate_cost` is what the vendor gets whenever one is
    # set; otherwise they get `cost_ratio_pct` of the sell price. The factor starts on the
    # Settings standard (see `save`) and any trip may change it.
    #
    # `cost_ratio_pct` is the affiliate's share of the SELL PRICE, not a margin:
    #     price = affiliate_cost / (cost_ratio_pct / 100)
    # 65% on a $1,000 cost quotes $1,538.50 and earns a 35% gross margin. Read as a margin,
    # `cost / (1 - 0.65)` gives $2,857 — 86% high, and plausible enough to ship. A LOWER
    # ratio is a HIGHER price. Never label this "margin" in a field, a form or a template.
    affiliate_cost = MoneyField()  # flat vendor pay; 0 = pay by the factor instead
    cost_ratio_pct = models.DecimalField(max_digits=5, decimal_places=2, default=0)
    # drop-off (enables end times + overnight trips)
    dropoff_date = models.DateField(null=True, blank=True)
    dropoff_time = models.TimeField(null=True, blank=True)
    # True when we worked the drop-off out (billed minimum vs. drive time) rather than an
    # agent typing it. An estimate is fine on our own screens and on the customer's
    # itinerary, and is deliberately NOT sent to an affiliate over GNet: a time in that
    # payload reads as a commitment the affiliate is being held to.
    dropoff_estimated = models.BooleanField(default=False)

    la_reservation_id = models.CharField(max_length=64, blank=True)
    la_confirmation = models.CharField("LA confirmation #", max_length=64, blank=True)
    # The customer's own tag for expensing (a client, cost centre or PO), set in the
    # customer portal. Theirs, not billing's: separate from `Lead.po_number`.
    customer_reference = models.CharField(max_length=120, blank=True)
    trip_status = models.CharField(
        max_length=32, choices=TripStatus.choices, blank=True, default=TripStatus.PENDING
    )
    sort_order = models.PositiveIntegerField(default=0)

    class CirclingSource(models.TextChoices):
        MANUAL = "manual", "Manual"
        DRIVER_LINK = "driver_link", "Driver link"
        LIMOANYWHERE = "limoanywhere", "LimoAnywhere"

    # The driver page's route line (cached) and the stops it was built for; a changed
    # signature means the cache is stale. Derived data, never audited.
    route_geometry = models.TextField(blank=True)
    route_signature = models.CharField(max_length=64, blank=True)
    # The driver reported the customer a no-show from their trip link.
    driver_no_show_at = models.DateTimeField(null=True, blank=True)
    driver_no_show_note = models.CharField(max_length=500, blank=True)

    # The trip needs an affiliate (farm-out) and has none yet.
    needs_farm_out = models.BooleanField(default=False)
    # Address search on this trip's stops covers the whole world, not just the US
    # (2026-12-03). Stops store no country, so the editor's box is saved here.
    international = models.BooleanField("International trip", default=False)
    # The driver reported circling at the pickup: when, how it was recorded, and by whom.
    circling_at = models.DateTimeField(null=True, blank=True)
    circling_source = models.CharField(max_length=20, choices=CirclingSource.choices, blank=True)
    circling_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        related_name="+",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
    )
    cancel_reason = models.CharField(max_length=255, blank=True)
    cancel_covid = models.BooleanField(default=False)
    cancelled_at = models.DateTimeField(null=True, blank=True)
    cancelled_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        related_name="+",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
    )
    # What went back to the customer for this trip when it was cancelled, stamped by
    # `payments.services.cancel_trips`: Restore trip charges it back. `cancel_refund_whole`
    # says it was this trip's share of one order-level refund (the whole order was
    # cancelled) rather than refunds made against the trip itself; the charge-back goes in
    # where the refund came out.
    cancel_refund = MoneyField()
    cancel_refund_whole = models.BooleanField(default=False)
    # The last time a cancelled trip was brought back (`services.record_restoration`).
    restored_at = models.DateTimeField(null=True, blank=True)
    restored_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        related_name="+",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
    )
    # Stamped when the customer acknowledges the T-72h trip confirmation on the public
    # trip-sheet page (APC-19). Null until they do.
    customer_confirmed_at = models.DateTimeField(null=True, blank=True)
    # Legacy lineage. The retired wedding builder (2026-08-30 → 2026-09-19) stamped each
    # trip it generated with its leg ("guests-in", "early-out", …). Nothing writes it any
    # more — the office builds wedding trips by hand — but trips generated before then
    # still carry it, and `is_wedding_trip` still reads it to recognise them.
    source_leg_id = models.CharField(max_length=40, blank=True, db_index=True)
    # Trips generated together as one order line — "56-Passenger Coach ×4" — share a key
    # (APC-14). Null is the normal state: a lone trip is not a set of one. Deliberately a
    # bare key rather than a ReservationGroup row, matching `source_leg_id`: the set has no
    # attributes of its own, only membership, and every member stays independently
    # editable, deletable and assignable. `apps.reservations.groups` owns every write.
    group_key = models.UUIDField(null=True, blank=True, db_index=True)

    class RevenueStatus(models.TextChoices):
        DEFERRED = "deferred", "Deferred"
        RECOGNIZED = "recognized", "Recognized"
        REVERSED = "reversed", "Reversed"

    revenue_status = models.CharField(
        max_length=20, choices=RevenueStatus.choices, default=RevenueStatus.DEFERRED
    )
    recognized_at = models.DateTimeField(null=True, blank=True)
    recognized_amount = MoneyField()
    # APC-146: the LimoAnywhere backfill run that created this trip. Its money was booked in
    # LimoAnywhere, so revenue recognition leaves it out; a trip added later is not marked.
    imported_run = models.ForeignKey(
        "imports.ImportRun",
        related_name="imported_trips",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
    )
    # What LimoAnywhere was paid for this trip before it came in (APC-146): the trip's own
    # prepaid money, ahead of any share of the order's deposit or balance.
    paid_outside_amount = MoneyField()

    class Meta:
        ordering = ["sort_order", "id"]

    # A distinct 600k range so a trip reference never collides with an order's "APC-100xxx"
    # (leads.QUOTE_NUMBER_BASE). Change it and every reference, and its inverse, moves.
    REFERENCE_BASE = 600_000

    @property
    def reference(self) -> str:
        """Readable per-trip id, derived from the pk (never stored) — "APC-600142"."""
        from apps.leads.models import QUOTE_PREFIX

        if not self.pk:
            return f"{QUOTE_PREFIX}-—"
        return f"{QUOTE_PREFIX}-{self.REFERENCE_BASE + self.pk}"

    @classmethod
    def pk_from_reference(cls, text: str) -> int | None:
        """`reference` read back: "APC-600412", "apc 600412" or a bare "600412" -> 412;
        anything else -> None. The one inverse every search uses. ASCII digits only, and at
        most 18 of them, so whatever is typed the pk fits a BIGINT."""
        from apps.leads.models import QUOTE_PREFIX

        match = re.fullmatch(
            rf"(?:{QUOTE_PREFIX}\s*-?\s*)?([0-9]{{1,18}})", text.strip(), re.IGNORECASE
        )
        if match is None:
            return None
        pk = int(match.group(1)) - cls.REFERENCE_BASE
        return pk if pk > 0 else None

    # --- pricing ---
    _CENTS = Decimal("0.01")
    # Every column `line_total` reads. A new one belongs here, or `price` goes stale.
    PRICE_INPUTS = frozenset(
        {
            "rate",
            "hours",
            "min_hours",
            "travel_hours",
            "garage_hours",
            "discount_pct",
            "discount_flat",
            "gratuity_pct",
            "gratuity_flat",
            "overtime_hours",
            "extras_total",
        }
    )

    @property
    def billed_hours(self) -> Decimal:
        """Override hours when the agent set any, else the vehicle's rate-card minimum.

        The override *replaces* the minimum — it may go below it (spec 2026-08-28).
        """
        override = Decimal(self.hours or 0)
        return override if override > 0 else Decimal(self.min_hours or 0)

    @property
    def min_applied(self) -> bool:
        """True when no override is set and the rate-card minimum is what's billed."""
        return Decimal(self.hours or 0) <= 0 < Decimal(self.min_hours or 0)

    @property
    def positioning_hours(self) -> Decimal:
        """Travel plus garage time (APC-142): charged hours that are not service time."""
        return Decimal(self.travel_hours or 0) + Decimal(self.garage_hours or 0)

    def _at_rate(self, hours) -> Decimal:
        return (Decimal(self.rate or 0) * Decimal(hours or 0)).quantize(self._CENTS)

    @property
    def service_amount(self) -> Decimal:
        """Rate x billed hours: the customer's "Base fare"."""
        return self._at_rate(self.billed_hours)

    @property
    def travel_amount(self) -> Decimal:
        return self._at_rate(self.travel_hours)

    @property
    def garage_amount(self) -> Decimal:
        return self._at_rate(self.garage_hours)

    @property
    def positioning_amount(self) -> Decimal:
        return self.travel_amount + self.garage_amount

    @property
    def subtotal(self) -> Decimal:
        """Base fare plus travel and garage time. The sum of three cent-rounded parts, so
        the price lines always add up to it. A percent discount, a percent gratuity and the
        factor vendor pay all read this, so all of them include travel and garage time."""
        return self.service_amount + self.positioning_amount

    @property
    def discount(self) -> Decimal:
        """Flat wins over percent when both are set — the `gratuity_flat` precedent."""
        flat = Decimal(self.discount_flat or 0)
        if flat > 0:
            return flat.quantize(self._CENTS)
        return (self.subtotal * Decimal(self.discount_pct or 0) / 100).quantize(self._CENTS)

    @property
    def discounted_base(self) -> Decimal:
        """The base fare the customer actually pays.

        Floored at zero: a discount bigger than the base must not produce a negative
        `line_total`, which would post a negative ledger entry.
        """
        return max(self.subtotal - self.discount, Decimal("0.00")).quantize(self._CENTS)

    @property
    def discounted_rate(self) -> Decimal:
        """The hourly rate the customer actually pays: `discounted_base` spread over the
        billed hours. Overtime bills at this rate, so a discount carries into it (client
        decision 2026-10-18); a flat discount is spread evenly over the hours.

        Only the service part of the base counts (APC-142): `discounted_base` also carries
        travel and garage time, so it is scaled by the service share of the subtotal first.
        Dividing the whole base by all the hours instead lets the cent-rounded travel lines
        push the overtime rate a cent above the rate itself. With no travel or garage time
        the share is exactly 1, so the rate is what it always was."""
        subtotal = self.subtotal
        if self.billed_hours <= 0 or subtotal <= 0:
            return Decimal("0.00")
        service_base = self.discounted_base * self.service_amount / subtotal
        return (service_base / self.billed_hours).quantize(self._CENTS)

    @property
    def overtime_amount(self) -> Decimal:
        """Overtime hours at the discounted rate — the discount carries into overtime
        (client decision 2026-10-18)."""
        return (Decimal(self.overtime_hours or 0) * self.discounted_rate).quantize(self._CENTS)

    @property
    def _gratuity_pct_applies(self) -> bool:
        return Decimal(self.gratuity_flat or 0) <= 0 < Decimal(self.gratuity_pct or 0)

    @property
    def overtime_gratuity(self) -> Decimal:
        """The share of `gratuity` that the overtime earned: the trip's percentage on the
        overtime amount. A flat gratuity wins over a percent and adds nothing (APC-60)."""
        if not self._gratuity_pct_applies:
            return Decimal("0.00")
        return (self.overtime_amount * Decimal(self.gratuity_pct) / 100).quantize(self._CENTS)

    @property
    def gratuity(self) -> Decimal:
        """Computed on the *discounted* base plus overtime — you don't tip on money the
        customer didn't pay (spec 2026-09-05 §4.5), and you do tip on the extra hour
        (APC-60). Extras (tolls, cleaning, credits) earn no gratuity."""
        flat = Decimal(self.gratuity_flat or 0)
        if flat > 0:
            return flat.quantize(self._CENTS)
        base = (self.discounted_base * Decimal(self.gratuity_pct or 0) / 100).quantize(self._CENTS)
        # Two cent-rounded parts, so `gratuity` always equals base + `overtime_gratuity`
        # and a receipt or ledger split never disagrees with the total by a cent.
        return base + self.overtime_gratuity

    def refresh_extras_total(self) -> Decimal:
        """Recompute the stored `extras_total` from the rows (extras and greeters) and save
        it. Returns the total."""
        total = sum((e.signed_amount for e in self.extras.all()), Decimal("0.00"))
        self.extras_total = (total + self.greeter_total).quantize(self._CENTS)
        self.save(update_fields=["extras_total", "updated_at"])
        return self.extras_total

    @property
    def greeter_total(self) -> Decimal:
        """The trip-level greeters' part of `extras_total`."""
        return sum((g.total for g in self.greeters.all()), Decimal("0.00")).quantize(self._CENTS)

    @property
    def greeter_pay(self) -> Decimal:
        """What this trip's greeters are paid: part of the trip's cost in what we keep, never
        part of `vendor_pay`."""
        return sum(
            (Decimal(g.pay_amount or 0) for g in self.greeters.all()), Decimal("0.00")
        ).quantize(self._CENTS)

    @property
    def line_total(self) -> Decimal:
        """What the customer pays for this trip. Floored at zero: a credit bigger than the
        trip must not post a negative ledger entry."""
        total = (
            self.discounted_base
            + self.overtime_amount
            + self.gratuity
            + Decimal(self.extras_total or 0)
        )
        return max(total, Decimal("0.00")).quantize(self._CENTS)

    # --- what the customer sees (spec 2026-09-05 §4) ---
    @property
    def has_extras(self) -> bool:
        """True when the price is more than a base fare — the client's rule for whether the
        customer copy itemises or shows a single total."""
        return (
            self.positioning_amount > 0
            or self.discount > 0
            or self.gratuity > 0
            or Decimal(self.overtime_hours or 0) > 0
            or Decimal(self.extras_total or 0) != 0
            # A greeter a credit exactly cancels leaves `extras_total` at zero but is still
            # a line the customer is charged and credited for.
            or self.greeter_total > 0
        )

    @property
    def overtime_label(self) -> str:
        """ "Overtime (2 hrs)" on an hourly trip, "Wait time (1 hr)" on a transfer."""
        hours = Decimal(self.overtime_hours or 0)
        what = "Wait time" if self.trip_type == self.TripType.TRANSFER else "Overtime"
        unit = "hr" if hours == 1 else "hrs"
        return f"{what} ({_trim_pct(hours)} {unit})"

    @staticmethod
    def _hours_label(what: str, hours) -> str:
        """ "Travel time (0.5 hrs)", "Garage time (1 hr)" - the `overtime_label` unit rule."""
        hours = Decimal(hours or 0)
        return f"{what} ({_trim_pct(hours)} {'hr' if hours == 1 else 'hrs'})"

    def price_lines(self) -> list["PriceLine"]:
        """The customer-facing composition, in reading order.

        Empty when the price is one flat number — the caller then shows `line_total` alone,
        labelled *Total*, and the word "Subtotal" never appears. Decided here rather than in
        each template so the quote page and the touch-point message can't disagree.

        The lines always sum to `line_total`; `test_the_lines_always_sum_to_the_line_total`
        is what stops a display drifting away from the money.
        """
        if not self.has_extras:
            return []
        lines = [PriceLine("Base fare", self.service_amount)]
        if self.travel_amount > 0:
            lines.append(
                PriceLine(self._hours_label("Travel time", self.travel_hours), self.travel_amount)
            )
        if self.garage_amount > 0:
            lines.append(
                PriceLine(self._hours_label("Garage time", self.garage_hours), self.garage_amount)
            )
        if self.discount > 0:
            lines.append(PriceLine("Discount", -self.discount))
        if Decimal(self.overtime_hours or 0) > 0:
            lines.append(PriceLine(self.overtime_label, self.overtime_amount))
        if self.gratuity > 0:
            pct = Decimal(self.gratuity_pct or 0)
            # Name the percentage so the customer can check it. A flat gratuity has no
            # percentage to name, and one set alongside a percent overrides it.
            flat = Decimal(self.gratuity_flat or 0)
            label = "Gratuity" if flat > 0 or pct <= 0 else f"Gratuity ({_trim_pct(pct)}%)"
            lines.append(PriceLine(label, self.gratuity))
        lines.extend(PriceLine(e.label, e.signed_amount) for e in self.extras.all())
        # Always the bare label (a price line never names the person), and always positive,
        # so the clipping below lands on a credit and never on the greeter. A $0 greeter is
        # staff-only.
        lines.extend(PriceLine("Greeter", g.total, g) for g in self.greeters.all() if g.total > 0)
        # `line_total` floors at zero; a credit bigger than the trip is shown clipped so the
        # lines still sum to the total the customer is actually asked for.
        overshoot = sum((line.amount for line in lines), Decimal("0.00")) - self.line_total
        if overshoot < 0:
            for i in range(len(lines) - 1, -1, -1):
                if lines[i].amount < 0:
                    lines[i] = PriceLine(lines[i].label, lines[i].amount - overshoot)
                    break
        return lines

    # --- vendor pay and what we keep ---
    VENDOR_PAY_FLAT = "flat"
    VENDOR_PAY_FACTOR = "factor"

    def save(self, *args, **kwargs) -> None:
        """Start every trip on the Settings standard factor.

        The one seam for it: the default used to be a browser pre-fill, so a trip made
        anywhere but the editor saved at zero and paid its vendor nothing on paper. Only a
        blank factor is filled — a trip keeps the standard it was created under when
        Settings later changes, the same way it keeps its rate-card snapshot.

        Also the one place `price` is worked out, so no save path can leave it behind.
        """
        if not self.cost_ratio_pct:
            self.cost_ratio_pct = PricingConfig.load().default_cost_ratio_pct
        update_fields = kwargs.get("update_fields")
        if update_fields is None:
            self.price = self.line_total
        elif written := self.PRICE_INPUTS.intersection(update_fields):
            self.price = self._price_once_saved(written)
            kwargs["update_fields"] = {*update_fields, "price"}
        super().save(*args, **kwargs)

    def _price_once_saved(self, written: frozenset[str]) -> Decimal:
        """The `line_total` the row will have after a save that writes only `written`. The
        other inputs come from the database: this copy of the trip may have been read before
        someone else changed the rate."""
        others = type(self).objects.filter(pk=self.pk).values(*self.PRICE_INPUTS - written)
        after = copy.copy(self)
        for name, value in (others.first() or {}).items():
            setattr(after, name, value)
        return after.line_total

    @property
    def vendor_pay_mode(self) -> str:
        flat = Decimal(self.affiliate_cost or 0) > 0
        return self.VENDOR_PAY_FLAT if flat else self.VENDOR_PAY_FACTOR

    @property
    def vendor_pay(self) -> Decimal:
        """What this trip pays its vendor: the flat rate, else their share of the price.

        The share is of `subtotal` — rate × (billed + travel/garage hours) — the "price" the factor
        has always related cost to (`target_price` solves the rate from it). So a discount
        comes out of our side, not the vendor's, and gratuity is a pass-through that pays
        nobody a share.
        """
        flat = Decimal(self.affiliate_cost or 0)
        if flat > 0:
            return flat.quantize(self._CENTS)
        ratio = Decimal(self.cost_ratio_pct or 0)
        return (self.subtotal * ratio / 100).quantize(self._CENTS)

    @property
    def target_price(self) -> Decimal:
        """The ideal sell price for a flat vendor cost — `cost / ratio`, raw.

        Dime rounding belongs to the solver, not here, so the calculator's preview and the
        applied rate come from one code path.
        """
        cost = Decimal(self.affiliate_cost or 0)
        ratio = Decimal(self.cost_ratio_pct or 0)
        if cost <= 0 or ratio <= 0:
            return Decimal("0.00")
        return (cost / (ratio / 100)).quantize(self._CENTS)

    @property
    def quoted_profit(self) -> Decimal:
        """What we keep, on the price actually quoted.

        Reads `discounted_base`, not `target_price` — after dime rounding and any later
        hand-edit of the rate, the real base is the truth. Excludes gratuity and extras.
        The trip's greeters are ours to sell: their price counts and their pay is a cost.
        An unpriced trip reports nothing rather than a full-cost loss; a genuinely
        under-priced one (base below a flat pay) still returns negative, which is the point.
        """
        base = self.discounted_base
        if base <= 0:
            return Decimal("0.00")
        greeters = self.greeter_total - self.greeter_pay
        return (base - self.vendor_pay + greeters).quantize(self._CENTS)

    @property
    def quoted_margin_pct(self) -> Decimal:
        """Gross margin on the quoted price — the honest headline, and read-only output.
        The INPUT is never called a margin; see `cost_ratio_pct`."""
        base = self.discounted_base
        if base <= 0:
            return Decimal("0.00")
        sold = base + self.greeter_total
        return (self.quoted_profit / sold * 100).quantize(self._CENTS)

    # --- routing ---
    @property
    def ordered_stops(self):
        # Joined so `flight_label` and the flight pill never cost a query in a route loop.
        return self.stops.select_related(
            "airline", "airport", "flight", "flight__airport", "flight__airline"
        ).order_by("sequence")

    @property
    def pickup(self):
        return self.ordered_stops.first()

    @property
    def dropoff(self):
        return self.ordered_stops.last()

    @property
    def is_multi_stop(self) -> bool:
        return self.stops.count() > 2

    @property
    def pickup_at(self) -> datetime | None:
        """Pickup as an aware datetime in the trip's own zone, or None without a date.

        Naive `pickup_date`/`pickup_time` stay naive on the row; this is the one
        place they become an instant. Blank `pickup_timezone` uses TIME_ZONE.
        """
        if self.pickup_date is None:
            return None
        zone = self.pickup_timezone or settings.TIME_ZONE
        clock = self.pickup_time or time(0, 0)
        return datetime.combine(self.pickup_date, clock, tzinfo=ZoneInfo(zone))

    @property
    def dropoff_day(self) -> date | None:
        """The local day the trip drops off: `dropoff_date` when set, else the pickup day,
        moved on a day when the drop-off clock (or pickup + billed hours, without one)
        crosses midnight. None without a pickup date.

        What a departing flight at the drop-off is looked up on: an 11 PM run to the
        airport flies the next morning.
        """
        if self.pickup_date is None:
            return None
        if self.dropoff_date is not None:
            return self.dropoff_date
        if self.pickup_time is None:
            return self.pickup_date
        if self.dropoff_time is not None:
            wrapped = self.dropoff_time < self.pickup_time
            return self.pickup_date + timedelta(days=1) if wrapped else self.pickup_date
        start = datetime.combine(self.pickup_date, self.pickup_time)
        return (start + timedelta(hours=float(self.billed_hours))).date()

    @property
    def last_day_ends_at(self) -> datetime | None:
        """Midnight after the trip's last local day (the drop-off date, else the pickup
        date) in the trip's zone, or None without a date.

        What an untimed trip is measured against: `pickup_at` reads a blank time as
        00:00 so the trip can be placed on its day, but it may run any time that day.
        """
        if self.pickup_date is None:
            return None
        zone = ZoneInfo(self.pickup_timezone or settings.TIME_ZONE)
        day = self.dropoff_date or self.pickup_date
        return datetime.combine(day + timedelta(days=1), time(0, 0), tzinfo=zone)

    @property
    def pickup_passed_at(self) -> datetime | None:
        """When the trip's pickup counts as passed: its pickup instant, or for a trip
        with no pickup time the end of its last day, since it may run any time that day."""
        return self.pickup_at if self.pickup_time is not None else self.last_day_ends_at

    @property
    def pickup_tz_abbrev(self) -> str:
        """Zone abbreviation for display, or "" when the trip is in TIME_ZONE."""
        zone = self.pickup_timezone or ""
        if not zone or zone == settings.TIME_ZONE:
            return ""
        clock = self.pickup_time or time(12, 0)
        day = self.pickup_date or dj_timezone.localdate()
        return datetime.combine(day, clock, tzinfo=ZoneInfo(zone)).tzname() or ""

    @property
    def pickup_tz_label(self) -> str:
        """Zone abbreviation for customer/affiliate text: unlike `pickup_tz_abbrev`, never
        blank in TIME_ZONE (they may sit in another zone). Blank pickup_timezone uses TIME_ZONE."""
        clock = self.pickup_time or time(12, 0)
        day = self.pickup_date or dj_timezone.localdate()
        try:
            tz = ZoneInfo(self.pickup_timezone or settings.TIME_ZONE)
        except (ZoneInfoNotFoundError, ValueError):
            tz = ZoneInfo(settings.TIME_ZONE)
        return datetime.combine(day, clock, tzinfo=tz).tzname() or ""

    def refresh_pickup_timezone(self) -> bool:
        """Re-resolve from the current pickup stop. No-op (no save) when unchanged."""
        from apps.reservations.timezones import resolve

        pickup = self.stops.select_related("airport").order_by("sequence").first()
        zone = resolve(pickup) if pickup is not None else ""
        if (self.pickup_timezone or "") == zone:
            return False
        self.pickup_timezone = zone
        self.save(update_fields=["pickup_timezone"])
        return True

    # --- flights ---
    _VERIFIED_STATES = frozenset({"verified", "on_time", "landed"})

    @property
    def flight_summary(self) -> dict | None:
        """The trip's one-glance flight roll-up (spec §4.4): the worst state across its
        airport stops, or None when no stop carries flight info. Iterates `stops.all()` so
        a prefetched board/card row costs nothing — never `ordered_stops` here, whose
        `.order_by()` builds a fresh queryset that ignores any prefetch."""
        states: list[str] = []
        mismatched = 0
        for stop in self.stops.all():
            if not stop.airport_id or not (stop.airline_id or stop.flight_number):
                continue
            if stop.flight_id is None:
                # A tail number has no scheduled flight to verify (LEAD-05), so it never
                # asks. Read only here: a private stop never has a Flight row, and the
                # board, workspace and order page all join the stop's airline.
                if stop.airline_id and stop.airline.is_private:
                    continue
                states.append("unverified")
                continue
            state = stop.flight.pill_state
            # A flight found only the other way round was still not found for this stop: it
            # rolls up with not-found (same chip, same row tint), but worded as to check.
            if state == "wrong_direction":
                mismatched += 1
            state = {"unavailable": "unverified", "wrong_direction": "not_found"}.get(state, state)
            states.append(state)
        if not states:
            return None
        n = len(states)
        plural = "s" if n > 1 else ""
        for bad, icon, chip, word in (
            ("cancelled", "ti-plane-off", "chip-danger", "cancelled"),
            ("delayed", "ti-clock-exclamation", "chip-warn", "delayed"),
            ("not_found", "ti-help-circle", "chip-warn", "not found"),
        ):
            count = states.count(bad)
            if count:
                if bad == "not_found" and mismatched:
                    # Found, just moving the wrong way here (fix wave C, M-4).
                    label = f"{count} flight{'s' if count > 1 else ''} to check"
                    return {"state": bad, "label": label, "icon": icon, "chip": chip}
                many = (
                    f"{count} flights"
                    if count > 1
                    else ("1 flight" if bad == "delayed" else "Flight")
                )
                return {"state": bad, "label": f"{many} {word}", "icon": icon, "chip": chip}
        verified = sum(1 for s in states if s in self._VERIFIED_STATES)
        if verified == n:
            return {
                "state": "verified",
                "label": f"Flight{plural} verified",
                "icon": "ti-circle-check",
                "chip": "chip-ok",
            }
        if verified:
            return {
                "state": "partial",
                "label": f"{verified} of {n} verified",
                "icon": "ti-plane",
                "chip": "chip-gold",
            }
        return {
            "state": "unverified",
            "label": f"Verify flight{plural}",
            "icon": "ti-plane",
            "chip": "chip-ring",
        }

    # --- dispatch status ---
    @property
    def trip_phase(self) -> str:
        return TRIP_PHASE_BY_STATUS.get(self.trip_status, "")

    @property
    def is_cancelled(self) -> bool:
        return self.trip_phase == "Cancelled"

    @property
    def circling_minutes(self) -> int | None:
        """Whole minutes the circling notice has been up, or None when it is not."""
        if self.circling_at is None:
            return None
        return max(int((dj_timezone.now() - self.circling_at).total_seconds() // 60), 0)

    @property
    def service_label(self) -> str:
        """What to call this trip in a list. Falls back to the trip type, which every
        reservation has — the catalog entry is optional and can be retired underneath one.
        """
        return self.service_type.name if self.service_type else self.get_trip_type_display()

    def __str__(self) -> str:
        return f"{self.get_trip_type_display()} · {self.service_label}"

    @property
    def passenger_summary(self) -> str:
        """One-line roll-up of the named passengers; reads the (prefetchable) relation."""
        named = list(self.named_passengers.all())
        if not named:
            return ""
        lead = next((p for p in named if p.is_lead), None)
        if lead is None:
            return f"{len(named)} named"
        # A lead has a mobile; without a name it is shown by it, as its messages label it.
        text = f"{lead.name or lead.mobile or 'Lead passenger'} · lead"
        others = len(named) - 1
        return f"{text}, +{others} named" if others else text

    @property
    def passenger_name_list(self) -> str:
        """Names only, comma-separated, for the customer-facing quote page (never mobiles)."""
        return ", ".join(p.name for p in self.named_passengers.all() if p.name)


class Passenger(TimeStampedModel):
    """A named rider on one trip. The lead (at most one, needs a mobile) is who messages go to."""

    reservation = models.ForeignKey(
        Reservation, related_name="named_passengers", on_delete=models.CASCADE
    )
    name = models.CharField(max_length=120, blank=True)
    mobile = models.CharField(max_length=16, blank=True)  # E.164
    is_lead = models.BooleanField(default=False)
    sort = models.PositiveSmallIntegerField(default=0)

    class Meta:
        ordering = ["sort", "pk"]

    def __str__(self) -> str:
        return self.name or self.mobile


class Stop(TimeStampedModel):
    class StopType(models.TextChoices):
        """What happens at a stop (APC-143). The first stop of a trip is always a Pickup and
        the last always a Drop-off (`drafts.parse_draft`); the ones between are any of the
        three."""

        PICKUP = "pickup", "Pickup"
        DROPOFF = "dropoff", "Drop-off"
        STOP = "stop", "Stop"

    reservation = models.ForeignKey(Reservation, related_name="stops", on_delete=models.CASCADE)
    sequence = models.PositiveIntegerField(default=0)
    stop_type = models.CharField(
        "type", max_length=8, choices=StopType.choices, default=StopType.STOP
    )
    address = models.CharField(max_length=255, blank=True)
    note = models.CharField(max_length=255, blank=True)
    name = models.CharField(max_length=160, blank=True)
    # Known limitation: scheduled_time has no date of its own — it's rendered against the
    # parent reservation's pickup_date, so an overnight charter shows every stop under the
    # same calendar date. Promote to DateTimeField if the client ever books multi-day trips.
    scheduled_time = models.TimeField(null=True, blank=True)
    latitude = models.DecimalField(max_digits=9, decimal_places=6, null=True, blank=True)
    longitude = models.DecimalField(max_digits=10, decimal_places=6, null=True, blank=True)
    # Flight info — meaningful only when the address was picked from the airport
    # directory (spec 2026-08-28). Airline is PROTECT: retire a carrier, never delete it.
    airport = models.ForeignKey(
        "addresses.Airport", null=True, blank=True, on_delete=models.SET_NULL, related_name="+"
    )
    airline = models.ForeignKey(
        "addresses.Airline", null=True, blank=True, on_delete=models.PROTECT, related_name="+"
    )
    flight_number = models.CharField(max_length=6, blank=True)  # digits only
    # Which side of the flight this stop cares about (spec 2026-08-29 §4.2). First stop →
    # arrival, last → departure (forced by the draft parser); a middle stop is the user's
    # choice or blank. Blank whenever there is no airport.
    FlightDirection = FlightDirection
    flight_direction = models.CharField(
        max_length=10, choices=FlightDirection.choices, blank=True, default=""
    )
    # The cached aviationstack answer for this stop — *derived* on every save from
    # (airline, number, trip date, airport, direction), never carried in the draft
    # (flights.link_flights). SET_NULL: the cache is disposable, the stop is not.
    flight = models.ForeignKey(
        "reservations.Flight",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="stops",
    )

    class Meta:
        ordering = ["sequence"]

    @property
    def flight_label(self) -> str:
        """Staff rendering, the same on every surface: "UA 123" · "United Airlines" ·
        "Flight 123" · "". For the seeded Private carrier, `flight_number` IS the tail
        number (e.g. "N561FX") — "{iata} {flight_number}" would double up the leading N
        ("N N561FX"), so just the tail number is shown (2026-08-29 §4)."""
        if self.airline_id and self.airline.is_private and self.flight_number:
            return self.flight_number
        if self.airline_id and self.flight_number:
            return f"{self.airline.iata} {self.flight_number}"
        if self.airline_id:
            return self.airline.name
        return f"Flight {self.flight_number}" if self.flight_number else ""

    @property
    def flight_label_long(self) -> str:
        """Customer rendering (quote page): the carrier's name instead of its code — except
        Private, which has no carrier name to show, only the tail number."""
        if self.airline_id and self.airline.is_private and self.flight_number:
            return self.flight_number
        if self.airline_id and self.flight_number:
            return f"{self.airline.name} {self.flight_number}"
        return self.flight_label

    @property
    def route_position(self) -> str:
        """What this stop is on its route: its type, "pickup", "dropoff" or "stop"
        (APC-143). It words a mismatched flight's warning (fix wave C, I-2)."""
        return self.stop_type

    @property
    def flight_pill(self) -> dict | None:
        """The linked cache row's pill (spec §7.1), or None when unverified."""
        return self.flight.pill(position=self.route_position) if self.flight_id else None

    @property
    def verify_available(self) -> bool:
        """True when this stop's airport has scheduled service and the flight isn't a
        Private tail number — gates the drawer's Verify/Refresh button (`flights.lookup`
        refuses either case, 2026-08-29 finding 2 and §3). `self.airport` / `self.airline`
        are joined by `Reservation.ordered_stops` / the dispatch prefetch, so this never
        costs its own query."""
        return bool(
            self.airport_id
            and self.airport.has_scheduled_service
            and not (self.airline_id and self.airline.is_private)
        )

    @property
    def flight_lookup_date(self) -> date | None:
        """The day this stop's flight is looked up on: the drop-off's day for a departure
        at the drop-off (`Reservation.dropoff_day`), else the trip's pickup date. The same
        rule as `flights.link_flights` and the editor's `verifyDate`."""
        res = self.reservation
        if (
            self.stop_type == self.StopType.DROPOFF
            and self.flight_direction == FlightDirection.DEPARTURE
        ):
            return res.dropoff_day
        return res.pickup_date

    @property
    def flight_verify_payload(self) -> dict:
        """The body `POST reservations/flights/verify/` expects for this saved stop — what the
        drawer's Refresh sends. `self.reservation` is cached by the stops prefetch.

        Carries `stop: self.pk` so the endpoint can link the verified flight back to this
        row — the drawer has no other save path to do it. The editor builds its own payload
        by hand in `verifyStop` (static/js/app.js) and must never send `stop`: it verifies
        an unsaved draft that may have no Stop row at all.
        """
        res = self.reservation
        when = self.scheduled_time or res.pickup_time
        day = self.flight_lookup_date
        return {
            "stop": self.pk,
            "airport": self.airport_id or "",
            "airline": self.airline_id or "",
            "flight": self.flight_number,
            "date": day.isoformat() if day else "",
            "direction": self.flight_direction,
            "time": when.strftime("%H:%M") if when else "",
            # So a Refresh words a mismatch by this stop's place, as the first draw did.
            "position": self.route_position,
        }

    def __str__(self) -> str:
        return self.name or self.address or f"Stop {self.sequence}"


_PILL_CHIP = {
    "verified": "chip-ok",
    "on_time": "chip-ok",
    "landed": "chip-ok",
    "delayed": "chip-warn",
    "not_found": "chip-warn",
    "wrong_direction": "chip-warn",
    "cancelled": "chip-danger",
    "unavailable": "chip-ring",
}
_PILL_ICON = {
    "delayed": "ti-clock-exclamation",
    "cancelled": "ti-plane-off",
    "not_found": "ti-help-circle",
    "wrong_direction": "ti-alert-triangle",
    "unavailable": "ti-plane",
}
# The stop types a pill's warning words by (feedback A7). A plain stop says the direction
# staff set on it.
PILL_POSITIONS = ("pickup", "dropoff")


def position_type(index: int, count: int) -> str:
    """The type a stop takes from its place alone: the first is the Pickup, the last the
    Drop-off, the rest are Stops. For writers that send untyped stops (the public widget,
    the customer request form, GNet farm-in) and for rows saved before types existed."""
    if index == 0:
        return Stop.StopType.PICKUP
    return Stop.StopType.DROPOFF if index == count - 1 else Stop.StopType.STOP


# A stop's flight side when nobody chose one: a pickup meets an arrival, a drop-off catches
# a departure, a plain stop has no side of its own.
STOP_DIRECTION_DEFAULT = {
    "pickup": FlightDirection.ARRIVAL,
    "dropoff": FlightDirection.DEPARTURE,
    "stop": "",
}


DELAY_THRESHOLD_MINUTES = 10  # at or under this a live flight still reads "On time"


class TripExtra(TimeStampedModel):
    """A flat line on a trip's price (spec 2026-10-25 §3): a cleaning fee, tolls, parking,
    a courtesy credit, or anything else the agent names. Stored positive; `signed_amount`
    is what `Reservation.line_total` adds. Overtime is not an extra — it is
    `Reservation.overtime_hours`, so there is one way to bill time, not two."""

    class Kind(models.TextChoices):
        CLEANING = "cleaning", "Cleaning fee"
        TOLLS = "tolls", "Tolls"
        PARKING = "parking", "Parking"
        CREDIT = "credit", "Credit"
        OTHER = "other", "Custom"  # the one kind the agent names; the others are fixed

        @classmethod
        def default_label(cls, kind: str) -> str:
            return str(cls(kind).label)

    reservation = models.ForeignKey(Reservation, related_name="extras", on_delete=models.CASCADE)
    kind = models.CharField(max_length=16, choices=Kind.choices, default=Kind.OTHER)
    label = models.CharField(max_length=80)
    # Positive by construction: a credit is a CREDIT row, never a negative amount.
    amount = models.DecimalField(
        max_digits=10, decimal_places=2, validators=[MinValueValidator(Decimal("0.01"))]
    )
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        related_name="+",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
    )

    class Meta:
        ordering = ("pk",)

    def __str__(self) -> str:
        return f"{self.label} ({self.signed_amount})"

    @property
    def signed_amount(self) -> Decimal:
        amount = Decimal(self.amount or 0)
        return -amount if self.kind == self.Kind.CREDIT else amount

    def save(self, *args, skip_refresh: bool = False, **kwargs) -> None:
        """Keeps `Reservation.extras_total` current. `skip_refresh` is for a writer that
        saves several rows and refreshes once (`pricing.replace_extras`)."""
        super().save(*args, **kwargs)
        if not skip_refresh:
            self.reservation.refresh_extras_total()

    def delete(self, *args, **kwargs):
        result = super().delete(*args, **kwargs)
        self.reservation.refresh_extras_total()
        return result


class Greeter(TimeStampedModel):
    """A priced, staffed greeter on a trip or on a whole order (spec 2026-12-11).

    `reservation` set = trip-level: it rides that trip's `extras_total` and so its
    `line_total`. Null = order-level: it is its own line on the order, with the booking,
    revenue and cancellation fields a trip carries, which are blank on a trip greeter
    (`greeter_order_fields_only_on_order`). A greeter never changes level."""

    class Pricing(models.TextChoices):
        FIXED = "fixed", "Fixed price"
        HOURLY = "hourly", "Hourly"

    lead = models.ForeignKey("leads.Lead", related_name="greeters", on_delete=models.CASCADE)
    reservation = models.ForeignKey(
        Reservation, related_name="greeters", null=True, blank=True, on_delete=models.CASCADE
    )
    pricing = models.CharField(max_length=10, choices=Pricing.choices, default=Pricing.FIXED)
    amount = MoneyField()
    rate = MoneyField()
    hours = models.DecimalField(max_digits=5, decimal_places=2, default=0)
    first_name = models.CharField(max_length=80, blank=True)
    last_name = models.CharField(max_length=80, blank=True)
    email = models.EmailField(blank=True)
    mobile = models.CharField(max_length=32, blank=True)  # E.164
    notes = models.CharField(max_length=255, blank=True)
    # Who is paid for the greeter and how much (an expense, like vendor pay on a farm-out):
    # with both set it gets a payable when its job is done (`payments.payables`).
    vendor = models.ForeignKey(
        "vendors.Vendor",
        related_name="greeters",
        null=True,
        blank=True,
        on_delete=models.PROTECT,
    )
    pay_amount = MoneyField()
    # Order-level only (blank on a trip greeter): when and where they meet, and the money
    # state a trip carries on its own row.
    service_date = models.DateField(null=True, blank=True)
    start_time = models.TimeField(null=True, blank=True)
    timezone = models.CharField(max_length=64, blank=True)
    booked_total = MoneyField()
    revenue_status = models.CharField(
        max_length=20,
        choices=Reservation.RevenueStatus.choices,
        default=Reservation.RevenueStatus.DEFERRED,
    )
    recognized_at = models.DateTimeField(null=True, blank=True)
    recognized_amount = MoneyField()
    cancelled_at = models.DateTimeField(null=True, blank=True)
    cancelled_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        related_name="+",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
    )
    cancel_refund = MoneyField()
    cancel_reason = models.CharField(max_length=255, blank=True)
    # Its share of money paid in LimoAnywhere before the order came in (APC-146).
    paid_outside_amount = MoneyField()
    imported_run = models.ForeignKey(
        "imports.ImportRun",
        related_name="imported_greeters",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
    )
    la_confirmation = models.CharField(max_length=64, blank=True)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        related_name="+",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
    )

    class Meta:
        ordering = ("pk",)
        constraints = [
            models.CheckConstraint(
                name="greeter_order_fields_only_on_order",
                condition=models.Q(reservation__isnull=True)
                | models.Q(
                    service_date__isnull=True,
                    start_time__isnull=True,
                    timezone="",
                    booked_total=0,
                    revenue_status="deferred",
                    cancelled_at__isnull=True,
                    cancel_refund=0,
                    cancel_reason="",
                    paid_outside_amount=0,
                    recognized_at__isnull=True,
                    recognized_amount=0,
                ),
            ),
        ]

    def __str__(self) -> str:
        return f"Greeter {self.person_name or '(unassigned)'} ({self.total})"

    @property
    def total(self) -> Decimal:
        """The one place a greeter's price is computed: no gratuity, no discount."""
        if self.pricing == self.Pricing.HOURLY:
            raw = Decimal(self.rate or 0) * Decimal(self.hours or 0)
        else:
            raw = Decimal(self.amount or 0)
        return raw.quantize(Reservation._CENTS, rounding=ROUND_HALF_UP)

    @property
    def margin(self) -> Decimal:
        """What we keep on it: its price less its pay."""
        return (self.total - Decimal(self.pay_amount or 0)).quantize(Reservation._CENTS)

    @property
    def is_order_level(self) -> bool:
        return self.reservation_id is None

    @property
    def zone(self) -> ZoneInfo:
        """The greeter's own zone. A zone that is not a real IANA name reads as TIME_ZONE."""
        try:
            return ZoneInfo(self.timezone or settings.TIME_ZONE)
        except (ZoneInfoNotFoundError, ValueError):
            return ZoneInfo(settings.TIME_ZONE)

    @property
    def service_passed_at(self) -> datetime | None:
        """When an order-level greeter's service counts as passed, read as a trip's pickup
        is (`Reservation.pickup_passed_at`): its start in its own zone, or with no start time
        the midnight after its day. None without a date."""
        if self.service_date is None:
            return None
        zone = self.zone
        if self.start_time is not None:
            return datetime.combine(self.service_date, self.start_time, tzinfo=zone)
        return datetime.combine(self.service_date + timedelta(days=1), time(0, 0), tzinfo=zone)

    @property
    def zone_label(self) -> str:
        """Its zone's abbreviation on its own day, for customer and planner text, where it
        is always named (`Reservation.pickup_tz_label`)."""
        day = self.service_date or dj_timezone.localdate()
        return datetime.combine(day, self.start_time or time(12, 0), tzinfo=self.zone).tzname()

    @property
    def customer_clock(self) -> str:
        """ "2:00 PM PDT", or blank with no start time."""
        if self.start_time is None:
            return ""
        return f"{dateformat.format(self.start_time, 'g:i A')} {self.zone_label}"

    @property
    def person_name(self) -> str:
        return f"{self.first_name} {self.last_name}".strip()

    @property
    def is_assigned(self) -> bool:
        return any((self.first_name, self.last_name, self.email, self.mobile))

    def clean(self) -> None:
        if self.reservation_id is not None and self.reservation.lead_id != self.lead_id:
            raise ValidationError({"reservation": "The trip must belong to the same order."})
        if self.pk:
            was_trip_level = (
                Greeter.objects.filter(pk=self.pk, reservation__isnull=False).only("pk").exists()
            )
            if was_trip_level != (self.reservation_id is not None):
                raise ValidationError("A greeter cannot move between a trip and the order.")

    def save(self, *args, skip_refresh: bool = False, **kwargs) -> None:
        """Keeps the trip's `extras_total` current. `skip_refresh` is for a writer that
        saves several rows and refreshes once."""
        super().save(*args, **kwargs)
        if self.reservation_id is not None and not skip_refresh:
            self.reservation.refresh_extras_total()

    def delete(self, *args, **kwargs):
        result = super().delete(*args, **kwargs)
        if self.reservation_id is not None:
            self.reservation.refresh_extras_total()
        return result


class Flight(TimeStampedModel):
    """One aviationstack answer, cached: this airline + number on this date, as seen from
    this airport in one direction (spec 2026-08-29 §4.3). Shared by every stop on that
    flight; `checked_at` + the phase decide when a click may hit the API again.

    All datetimes are UTC and describe the flight's movement *at `airport`* — the arrival
    for `direction=arrival`, the departure otherwise. They are rendered in
    `airport.timezone`, never the viewer's.

    A NOT_FOUND row may carry `raw["opposite_direction"]` = `{"flight_id", "at"}`: the
    same flight found moving the OTHER way at this airport on this date (feedback A6),
    written by `record_opposite` after `flights.verify` asked. The row itself stays
    NOT_FOUND with no times, so links, roll-ups and customer lines still read "not found";
    only `pill()` turns it into `wrong_direction`. The opposite answer lives in its own row
    under its own direction, so a stop set the right way round reads it from the cache.
    A refetch of this row writes `raw` afresh, which drops a stale note.
    """

    class Status(models.TextChoices):
        SCHEDULED = "scheduled", "Scheduled"
        ACTIVE = "active", "Active"
        LANDED = "landed", "Landed"
        CANCELLED = "cancelled", "Cancelled"
        DIVERTED = "diverted", "Diverted"
        INCIDENT = "incident", "Incident"
        NOT_FOUND = "not_found", "Not found"
        UNAVAILABLE = "unavailable", "Unavailable"

    class Source(models.TextChoices):
        FUTURE = "flightsFuture", "Future schedule"
        LIVE = "flights", "Live"

    airline = models.ForeignKey("addresses.Airline", on_delete=models.PROTECT, related_name="+")
    flight_number = models.CharField(max_length=6)  # digits, as on Stop
    flight_date = models.DateField()  # local date at `airport`
    airport = models.ForeignKey("addresses.Airport", on_delete=models.PROTECT, related_name="+")
    direction = models.CharField(max_length=10, choices=FlightDirection.choices)

    status = models.CharField(max_length=12, choices=Status.choices, default=Status.SCHEDULED)
    scheduled_at = models.DateTimeField(null=True, blank=True)
    estimated_at = models.DateTimeField(null=True, blank=True)
    actual_at = models.DateTimeField(null=True, blank=True)
    delay_minutes = models.PositiveIntegerField(null=True, blank=True)
    terminal = models.CharField(max_length=16, blank=True)
    gate = models.CharField(max_length=16, blank=True)
    other_airport_iata = models.CharField(max_length=4, blank=True)
    other_airport_name = models.CharField(max_length=120, blank=True)
    operated_by_iata = models.CharField(max_length=3, blank=True)
    operated_by_name = models.CharField(max_length=120, blank=True)

    source = models.CharField(max_length=14, choices=Source.choices, blank=True, default="")
    checked_at = models.DateTimeField()
    raw = models.JSONField(default=dict, blank=True)

    class Meta(TimeStampedModel.Meta):
        constraints = [
            models.UniqueConstraint(
                fields=["airline", "flight_number", "flight_date", "airport", "direction"],
                name="uniq_flight_lookup",
            )
        ]

    def __str__(self) -> str:
        return f"{self.code} · {self.airport.iata} {self.direction} · {self.flight_date}"

    # --- phase & windows ---
    @property
    def code(self) -> str:
        return f"{self.airline.iata} {self.flight_number}"

    @property
    def is_live_phase(self) -> bool:
        return self.flight_date <= today_at(self.airport.timezone) + timedelta(days=LIVE_PHASE_DAYS)

    @property
    def recheck_window(self) -> timedelta:
        """Future & found 24 h · future & not-found / unavailable 1 h · live 5 min. Evaluated
        against the phase *now*, so a future row that ages into the live window gets the
        5-minute rule on its own — that is the whole 'moves to the live table' transition."""
        if self.is_live_phase:
            return timedelta(minutes=5)
        if self.status in (self.Status.NOT_FOUND, self.Status.UNAVAILABLE):
            return timedelta(hours=1)
        return timedelta(hours=24)

    @property
    def refresh_allowed_at(self):
        return self.checked_at + self.recheck_window

    # --- times ---
    @property
    def best_at(self):
        return self.actual_at or self.estimated_at or self.scheduled_at

    @property
    def effective_delay(self) -> int:
        """Minutes late: aviationstack's `delay` when it sent one, else estimated − scheduled.
        Never negative — early is not a state anyone dispatches around."""
        if self.delay_minutes is not None:
            return self.delay_minutes
        if self.estimated_at and self.scheduled_at:
            return max(0, int((self.estimated_at - self.scheduled_at).total_seconds() // 60))
        return 0

    def local(self, dt):
        return dt.astimezone(ZoneInfo(self.airport.timezone)) if dt else None

    def _fmt(self, dt) -> str:
        return dateformat.format(self.local(dt), "g:i A") if dt else ""

    def _staff_time(self, dt) -> str:
        """`17:35 EDT`: the staff pill's clock, in the airport's zone."""
        if not dt:
            return ""
        local = self.local(dt)
        return f"{staff_clock(local)} {local.strftime('%Z')}"

    @property
    def time_local(self) -> str:
        return self._fmt(self.best_at)

    @property
    def scheduled_local(self) -> str:
        return self._fmt(self.scheduled_at)

    @property
    def tz_abbr(self) -> str:
        return self.local(self.best_at).strftime("%Z") if self.best_at else ""

    @property
    def other_airport_label(self) -> str:
        if self.other_airport_name and self.other_airport_iata:
            return f"{self.other_airport_name} ({self.other_airport_iata})"
        return self.other_airport_iata

    # --- the other direction (feedback A6) ---
    OPPOSITE_KEY = "opposite_direction"

    @property
    def opposite_note(self) -> dict | None:
        """`{"flight_id", "at"}` when this not-found row has been told the flight moves the
        other way here (`record_opposite`); None otherwise. Read from `raw`, never a query."""
        note = self.raw.get(self.OPPOSITE_KEY) if isinstance(self.raw, dict) else None
        if not isinstance(note, dict) or self.status != self.Status.NOT_FOUND:
            return None
        return note

    @property
    def opposite_at(self) -> datetime | None:
        try:
            return datetime.fromisoformat((self.opposite_note or {}).get("at") or "")
        except (TypeError, ValueError):
            return None

    def record_opposite(self, other: "Flight | None") -> None:
        """Note on this not-found row whether `other` (the same flight, other direction)
        was found. Saves only when the note changes; never touches status or times."""
        raw = dict(self.raw) if isinstance(self.raw, dict) else {}
        if other is not None and other.status not in (
            self.Status.NOT_FOUND,
            self.Status.UNAVAILABLE,
        ):
            at = other.best_at.isoformat() if other.best_at else ""
            raw[self.OPPOSITE_KEY] = {"flight_id": other.pk, "at": at}
        else:
            raw.pop(self.OPPOSITE_KEY, None)
        if raw != self.raw:
            self.raw = raw
            self.save(update_fields=["raw", "updated_at"])

    # --- the pill ---
    @property
    def pill_state(self) -> str:
        s = self.status
        if s in (self.Status.CANCELLED, self.Status.DIVERTED, self.Status.INCIDENT):
            return "cancelled"
        if s == self.Status.NOT_FOUND:
            return "wrong_direction" if self.opposite_note else "not_found"
        if s == self.Status.UNAVAILABLE:
            return "unavailable"
        if s == self.Status.LANDED or self.actual_at:
            return "landed"
        if self.source != self.Source.LIVE:
            return "verified"  # a schedule snapshot carries no live status
        return "delayed" if self.effective_delay > DELAY_THRESHOLD_MINUTES else "on_time"

    def _wrong_direction_copy(self, position: str) -> tuple[str, str]:
        """Label and warning for a flight found only moving the other way at this airport:
        `UA 918 · Departs IAD 17:35 EDT`, and why that doesn't fit the stop."""
        code, iata = self.code, self.airport.iata
        when = self._staff_time(self.opposite_at)
        lands = self.direction != FlightDirection.ARRIVAL  # the flight does the opposite
        label = f"{code} · {'Lands' if lands else 'Departs'} {iata} {when}".strip()
        movement = f"{code} lands at {iata}" if lands else f"{code} departs from {iata}"
        # A pickup or drop-off is worded by its type only while it looks for its type's
        # side; a middle row staff flipped says the direction it is set to.
        if position == "pickup" and self.direction == FlightDirection.ARRIVAL:
            stop = "This stop is a pickup, which expects an arriving flight."
        elif position == "dropoff" and self.direction == FlightDirection.DEPARTURE:
            stop = "This stop is a drop-off, which expects a departing flight."
        else:
            stop = f"This stop is set to {FlightDirection(self.direction).label}."
        return label, f"{movement}{f' at {when}' if when else ''}. {stop}"

    def pill(self, position: str = "", recheck_after: int | None = None) -> dict:
        """Everything a surface needs to draw this flight (spec §7.1) — the template include
        and the verify endpoint both emit exactly this, so the copy lives here once.

        Staff-only, so every time in it reads the 24-hour staff clock (`17:35 EDT`), its
        `time_local` / `scheduled_local` keys included; the model properties of those names
        stay the 12-hour values affiliate sheets read. `position` is the
        stop's place on the route ("pickup", "dropoff", else a middle stop) and only words
        the `warning`, the line the editor shows under a flight that doesn't fit its stop.
        `recheck_after` (seconds, from `flights.verify`) means the look the other way is
        still to come: a not-found pill then says so and carries it for the editor."""
        arriving = self.direction == FlightDirection.ARRIVAL
        state = self.pill_state
        code = self.code
        abbr = self.tz_abbr
        # "" when a found flight has no parseable time (scheduled/estimated/actual all
        # blank — a malformed provider time). Every branch below must drop the trailing
        # " · "/" " it would otherwise leave rather than fall through to a bare double
        # space, e.g. "UA 123 ·  " instead of just "UA 123".
        time_word = self._staff_time(self.best_at)
        clock = staff_clock(self.local(self.best_at)) if self.best_at else ""
        sched_clock = staff_clock(self.local(self.scheduled_at)) if self.scheduled_at else ""
        compact_abbr = abbr
        warning = warning_final = ""
        other = self.other_airport_label
        verb = "Arrives" if arriving else "Departs"
        prep = "from" if arriving else "to"
        side = f"{prep} {other}" if other else ""
        terminal = f"Terminal {self.terminal}" if self.terminal else ""
        gate = f"Gate {self.gate}" if self.gate else ""
        # timesince()'s own `now=None` default calls raw datetime.now(), not
        # django.utils.timezone.now() — pass it explicitly or frozen-time tests (and any
        # other timezone.now() patch) silently compute against real wall-clock time instead.
        # It also wraps its result in a non-breaking space (avoid_wrapping) — normalize back
        # to a plain space so "3 minutes ago" matches what the copy spec shows.
        ago = timesince(self.checked_at, dj_timezone.now()).replace("\xa0", " ")
        updated = f"updated {ago} ago"
        parts: list[str]
        if state == "verified":
            move = "Lands" if arriving else "Departs"
            label = f"{code} · {move} {time_word}" if time_word else code
            checked = dateformat.format(self.local(self.checked_at), "M j")
            parts = [f"{verb} {time_word}".strip(), terminal, side, f"checked {checked}"]
        elif state == "on_time":
            label = f"{code} · On time" + (f" · {time_word}" if time_word else "")
            parts = [f"{verb} {time_word}".strip(), terminal, gate, side, updated]
        elif state == "delayed":
            label = f"{code} · +{self.effective_delay}m" + (f" · {time_word}" if time_word else "")
            parts = [
                f"{verb} {time_word}".strip(),
                f"scheduled {sched_clock}",
                terminal,
                gate,
                side,
                updated,
            ]
        elif state == "landed":
            word = "Landed" if arriving else "Departed"
            label = f"{code} · {word}" + (f" {time_word}" if time_word else "")
            parts = [terminal, gate, side, updated]
        elif state == "cancelled":
            word = "Diverted" if self.status == self.Status.DIVERTED else "Cancelled"
            label = f"{code} · {word}"
            moving = "arriving" if arriving else "departing"
            was = f"was {moving} {self._staff_time(self.scheduled_at)}" if sched_clock else ""
            parts = [was, side, updated]
        elif state == "not_found":
            label = f"{code} · Not found"
            when = dateformat.format(self.flight_date, "M j")
            clause = "" if self.is_live_phase else " — not found, or not published yet"
            parts = [
                f"No {code} {'arriving' if arriving else 'departing'} at {self.airport.iata} "
                f"on {when}{clause}. Check the number, or the flight may use another airport."
            ]
            moving = "arriving at" if arriving else "departing from"
            missing = f"No {code} {moving} {self.airport.iata} on {when}."
            warning_final = (
                f"{missing} Check the flight number and the airport: the flight may use "
                "a different airport."
            )
            if recheck_after:
                other = "a departing" if arriving else "an arriving"
                warning = f"{missing} Still checking whether it is {other} flight…"
            else:
                warning = warning_final
        elif state == "wrong_direction":
            label, warning = self._wrong_direction_copy(position)
            at = self.opposite_at
            compact_abbr = self.local(at).strftime("%Z") if at else ""
            parts = [warning]
        else:
            label = f"{code} · Live on the day"
            parts = ["Live data available on the day of travel"]
        if self.operated_by_iata:
            parts.append(f"Operated by {self.operated_by_name or self.operated_by_iata}")
        direction_icon = "ti-plane-arrival" if arriving else "ti-plane-departure"
        return {
            "state": state,
            "chip": _PILL_CHIP[state],
            "icon": _PILL_ICON.get(state, direction_icon),
            "label": label,
            "label_compact": label.replace(f" {compact_abbr}", "") if compact_abbr else label,
            "detail": " · ".join(p for p in parts if p),
            "warning": warning,
            # A pending look the other way: when to ask again, and what to say if that
            # second ask gets no answer at all (the editor swaps to it, fix round 2).
            **(
                {"recheck_after": recheck_after, "warning_final": warning_final}
                if recheck_after and state == "not_found"
                else {}
            ),
            "code": code,
            "direction": self.direction,
            "status": self.status,
            "source": self.source,
            "time_local": clock,
            # The day `time_local` falls on at the airport: the editor checks the pickup
            # against the landing with it (2026-12-05).
            "date_local": self.local(self.best_at).date().isoformat() if self.best_at else "",
            "scheduled_local": sched_clock,
            "tz_abbr": abbr,
            "terminal": self.terminal,
            "gate": self.gate,
            "other_airport": other,
            "operated_by": self.operated_by_name or self.operated_by_iata,
            "checked_at": self.checked_at.isoformat(),
            "checked_ago": ago,
            "refresh_allowed_at": self.refresh_allowed_at.isoformat(),
        }


class TripStatusEvent(TimeStampedModel):
    """Dispatch-status history for a reservation (from LA writeback or a manual change)."""

    class Source(models.TextChoices):
        LIMOANYWHERE = "limoanywhere", "LimoAnywhere"
        MANUAL = "manual", "Manual"
        # Set by the app itself: booking, coverage offered, confirmed or let go.
        SYSTEM = "system", "System"
        # The driver tapped the status on their trip link.
        DRIVER_LINK = "driver_link", "Driver link"

    reservation = models.ForeignKey(
        Reservation, related_name="status_events", on_delete=models.CASCADE
    )
    # The coverage the driver acted under, when the change came from a driver link.
    assignment = models.ForeignKey(
        "dispatch.Assignment",
        related_name="status_events",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
    )
    status = models.CharField(max_length=32, choices=Reservation.TripStatus.choices)
    source = models.CharField(max_length=20, choices=Source.choices, default=Source.LIMOANYWHERE)
    changed_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL
    )

    def __str__(self) -> str:
        return f"{self.reservation_id} → {self.status_label}"

    @property
    def status_label(self) -> str:
        """Old rows keep the raw value they were written with, retired ones included."""
        return trip_status_label(self.status)


class TripReview(TimeStampedModel):
    """The Operations review that opens once a trip has run (APC-59, Stage 1 of the
    post-trip workflow). Completing it closes the trip's `ops_review` task.

    Overtime is always a person's call (client answer A2): the system stores what it
    *suggests* and a person sets what's *billable*, may waive it with a reason, and is
    recorded as having decided. Nothing here charges anyone — that's APC-60.
    """

    reservation = models.OneToOneField(Reservation, related_name="review", on_delete=models.CASCADE)
    # UTC like every timestamp; entered and shown in the trip's zone (`reviews.from_local`).
    actual_pickup_at = models.DateTimeField(null=True, blank=True)
    actual_dropoff_at = models.DateTimeField(null=True, blank=True)

    suggested_overtime_minutes = models.PositiveIntegerField(default=0)
    billable_overtime_minutes = models.PositiveIntegerField(default=0)
    overtime_waived = models.BooleanField(default=False)
    waive_reason = models.CharField(max_length=255, blank=True)
    # Set when a person makes the overtime call — the suggestion alone isn't a decision.
    decided_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        related_name="+",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
    )
    decided_at = models.DateTimeField(null=True, blank=True)

    # Driver pay (APC-61). An affiliate's overtime rises with the customer's billed
    # overtime at the trip's affiliate share (`reviews.affiliate_share`); the override is
    # for real exceptions — the customer's overtime was waived but the affiliate still
    # worked the time — and always carries a note saying why.
    affiliate_overtime_override = models.DecimalField(
        max_digits=10, decimal_places=2, null=True, blank=True
    )
    affiliate_overtime_note = models.CharField(max_length=255, blank=True)
    # In-house pay, stamped when the review is completed so a later change to the driver's
    # rate never rewrites what this trip paid. Null until then (and on farmed-out trips).
    driver_hourly_rate = models.DecimalField(max_digits=10, decimal_places=2, null=True, blank=True)
    driver_pay_amount = models.DecimalField(max_digits=10, decimal_places=2, null=True, blank=True)

    # Farmed-out trips only; feeds affiliate performance (Phase D).
    affiliate_rating = models.PositiveSmallIntegerField(null=True, blank=True)

    completed_at = models.DateTimeField(null=True, blank=True)
    completed_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        related_name="+",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
    )

    # Trip Processing (APC-102, spec 2026-10-25 §4.6). Processing settles the trip's money
    # and locks its customer side; unlocking (payments access + a reason) reopens it. The
    # last unlock is kept here; every step is in `events`.
    processed_at = models.DateTimeField(null=True, blank=True)
    processed_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        related_name="+",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
    )
    unlocked_at = models.DateTimeField(null=True, blank=True)
    unlocked_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        related_name="+",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
    )
    unlock_reason = models.CharField(max_length=255, blank=True)
    # What the order's prepaid money (deposit, balance) covered of this trip when it was
    # processed. A processed trip keeps it, so a later change on the order (a sibling
    # cancelled) lands on the sibling, never back on a trip settled cleanly (Moe,
    # 2026-10-25). Cleared on unlock.
    prepaid_share = models.DecimalField(max_digits=10, decimal_places=2, null=True, blank=True)

    class Meta(TimeStampedModel.Meta):
        constraints = [
            models.CheckConstraint(
                condition=models.Q(affiliate_rating__isnull=True)
                | models.Q(affiliate_rating__gte=1, affiliate_rating__lte=5),
                name="trip_review_rating_1_to_5",
            )
        ]

    def __str__(self) -> str:
        return f"Review of {self.reservation.reference}"

    @property
    def zone(self) -> ZoneInfo:
        return ZoneInfo(self.reservation.pickup_timezone or settings.TIME_ZONE)

    @property
    def actual_pickup_local(self) -> datetime | None:
        return self.actual_pickup_at.astimezone(self.zone) if self.actual_pickup_at else None

    @property
    def actual_dropoff_local(self) -> datetime | None:
        return self.actual_dropoff_at.astimezone(self.zone) if self.actual_dropoff_at else None

    @property
    def actual_pickup_display(self) -> str:
        return _local_display(self.actual_pickup_local)

    @property
    def actual_dropoff_display(self) -> str:
        return _local_display(self.actual_dropoff_local)

    @property
    def actual_minutes(self) -> int | None:
        """Real minutes on the job. Subtracted in UTC: two values sharing one zone would
        subtract as wall clocks, an hour off across a DST change."""
        if not (self.actual_pickup_at and self.actual_dropoff_at):
            return None
        span = self.actual_dropoff_at.astimezone(UTC) - self.actual_pickup_at.astimezone(UTC)
        return int(span.total_seconds() // 60)

    @property
    def is_complete(self) -> bool:
        return self.completed_at is not None

    @property
    def nothing_to_bill(self) -> bool:
        """A completed review decided there's no overtime to invoice."""
        return self.is_complete and (self.overtime_waived or not self.billable_overtime_minutes)

    @property
    def is_processed(self) -> bool:
        return self.processed_at is not None

    @property
    def overtime_undecided(self) -> bool:
        """Overtime is suggested and nobody has kept or changed it: processing waits."""
        return self.decided_at is None and self.suggested_overtime_minutes > 0


class ProcessingEvent(TimeStampedModel):
    """One step in a trip's processing history (APC-102, spec §4.6): processed, unlocked,
    charged, refunded, a pay link sent, a charge added, the cleaning hold captured or found
    lapsed (APC-95). Append-only."""

    class Kind(models.TextChoices):
        PROCESSED = "processed", "Processed"
        UNLOCKED = "unlocked", "Unlocked"
        CHARGED = "charged", "Charged"
        REFUNDED = "refunded", "Refunded"
        PAY_LINK_SENT = "pay_link_sent", "Payment link sent"
        CHARGE_ADDED = "charge_added", "Charge added"
        # APC-95: the trip's cleaning fee taken from the order's card hold, or the hold
        # found already let go by the bank (the fee was then collected the normal way).
        HOLD_CAPTURED = "hold_captured", "Cleaning hold captured"
        HOLD_LAPSED = "hold_lapsed", "Cleaning hold lapsed"
        # Another trip on the order captured the hold first (one capture per hold).
        HOLD_USED = "hold_used", "Cleaning hold already used"

    review = models.ForeignKey(TripReview, related_name="events", on_delete=models.CASCADE)
    kind = models.CharField(max_length=20, choices=Kind.choices)
    actor = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        related_name="+",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
    )
    note = models.CharField(max_length=255, blank=True)
    amount = models.DecimalField(max_digits=10, decimal_places=2, null=True, blank=True)
    charge = models.ForeignKey(
        "payments.Charge", related_name="+", null=True, blank=True, on_delete=models.SET_NULL
    )

    class Meta:
        ordering = ("created_at", "pk")

    def __str__(self) -> str:
        return f"{self.get_kind_display()} · {self.review.reservation.reference}"


class TripReviewPhoto(TimeStampedModel):
    """A photo kept on a trip's review (APC-95, spec §5): the evidence for a cleaning fee,
    added from the processing pane. Images only; stored on the default storage (S3 in
    prod)."""

    review = models.ForeignKey(TripReview, related_name="photos", on_delete=models.CASCADE)
    image = models.ImageField(upload_to="trip-reviews/%Y/%m/")
    uploaded_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        related_name="+",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
    )

    class Meta:
        ordering = ("created_at", "pk")

    def __str__(self) -> str:
        return f"Photo · {self.review.reservation.reference}"


def _local_display(moment: datetime | None) -> str:
    """`Sep 26, 01:30 PDT` — the trip's zone with its abbreviation, always (staff)."""
    if moment is None:
        return ""
    return f"{staff_datetime(moment)} {moment.tzname()}"


class TripIssueQuerySet(models.QuerySet):
    def open(self):
        return self.filter(resolved_at__isnull=True)


class TripIssue(TimeStampedModel):
    """Something that went wrong on a trip (APC-59). An open issue keeps the trip from
    being green-lit, and Phase D reads these for affiliate performance."""

    class Category(models.TextChoices):
        VEHICLE = "vehicle", "Vehicle"
        DRIVER = "driver", "Driver"
        SERVICE = "service", "Service"
        COMPLAINT = "complaint", "Customer complaint"

    class Severity(models.TextChoices):
        LOW = "low", "Low"
        MEDIUM = "medium", "Medium"
        HIGH = "high", "High"

    review = models.ForeignKey(TripReview, related_name="issues", on_delete=models.CASCADE)
    category = models.CharField(max_length=20, choices=Category.choices)
    severity = models.CharField(max_length=10, choices=Severity.choices)
    note = models.TextField()
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        related_name="+",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
    )
    resolved_at = models.DateTimeField(null=True, blank=True)
    resolved_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        related_name="+",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
    )

    objects = TripIssueQuerySet.as_manager()

    class Meta(TimeStampedModel.Meta):
        indexes = [models.Index(fields=["resolved_at"])]

    def __str__(self) -> str:
        return f"{self.get_category_display()} · {self.get_severity_display()}"

    @property
    def is_open(self) -> bool:
        return self.resolved_at is None


# Trip statuses that count as earned revenue (the vehicle was provided), per spec §5.1.
EARNED_TERMINAL_STATUSES = (
    Reservation.TripStatus.DONE,
    Reservation.TripStatus.NO_SHOW,
)
# What processing recognises (spec 2026-10-25 §4.4): a late cancel carries a charge the
# agent settles at processing, so it is earned there — never by the nightly job.
PROCESSED_EARNED_STATUSES = EARNED_TERMINAL_STATUSES + (Reservation.TripStatus.LATE_CANCEL,)


class PricingConfig(models.Model):
    """Singleton — the default cost ratio the trip editor pre-fills (spec 2026-09-05 §3.4).

    One row (pk=1), edited on the Settings screen. Lives here rather than in `apps.settings`
    because pricing is this app's domain, matching `DispatchAlertConfig` in `apps.dispatch`
    and `NotificationConfig` in `apps.messaging` — the settings app only renders it.
    """

    singleton_id = models.PositiveSmallIntegerField(primary_key=True, default=1, editable=False)
    # The affiliate's share of the sell price, NOT a margin — see `Reservation.cost_ratio_pct`.
    # The client works between 60% and 70% depending on the deal; this is the starting point,
    # and every trip can override it.
    default_cost_ratio_pct = models.DecimalField(max_digits=5, decimal_places=2, default=65)

    class Meta:
        verbose_name = "Pricing settings"
        verbose_name_plural = "Pricing settings"

    def __str__(self) -> str:
        return f"Pricing — vendor keeps {self.default_cost_ratio_pct}%"

    @classmethod
    def load(cls) -> "PricingConfig":
        return cls.objects.get_or_create(pk=1)[0]
