from datetime import date, timedelta
from decimal import Decimal
from zoneinfo import ZoneInfo

from django.conf import settings
from django.db import models
from django.utils import timezone

from apps.billing.models import QboSyncedModel, SyncState
from apps.core.choices import Account
from apps.core.fields import MoneyField
from apps.core.models import TimeStampedModel


def default_deposit_pct() -> int:
    """Runtime default so the deposit policy follows STRIPE_DEPOSIT_PCT."""
    return settings.STRIPE_DEPOSIT_PCT


class PaymentPlan(TimeStampedModel):
    """Deposit + balance plan for one quote (Stripe). One per Lead."""

    class DepositStatus(models.TextChoices):
        UNSENT = "unsent", "Unsent"
        REQUESTED = "requested", "Requested"
        # Card authorized, money on hold, nothing captured — waiting on APC to confirm
        # the order (APC-26).
        AUTHORIZED = "authorized", "Authorized"
        PAID = "paid", "Paid"

    class BalanceStatus(models.TextChoices):
        NA = "na", "N/A"
        SCHEDULED = "scheduled", "Scheduled"
        PAID = "paid", "Paid"
        FAILED = "failed", "Failed"

    lead = models.OneToOneField("leads.Lead", related_name="payment", on_delete=models.CASCADE)
    deposit_pct = models.PositiveSmallIntegerField(default=default_deposit_pct)
    quote_total = MoneyField()  # snapshot taken when the quote/deposit is sent

    deposit_status = models.CharField(
        max_length=20, choices=DepositStatus.choices, default=DepositStatus.UNSENT
    )
    balance_status = models.CharField(
        max_length=20, choices=BalanceStatus.choices, default=BalanceStatus.NA
    )

    processor = models.CharField(max_length=20, default="stripe")
    stripe_customer_id = models.CharField(max_length=64, blank=True)
    stripe_payment_method_id = models.CharField(max_length=64, blank=True)
    card_brand = models.CharField(max_length=20, blank=True)
    card_last4 = models.CharField(max_length=4, blank=True)
    card_changed_at = models.DateTimeField(null=True, blank=True)
    pay_link_sent_at = models.DateTimeField(null=True, blank=True)
    fail_reason = models.CharField(max_length=255, blank=True)

    # --- amounts ---
    @property
    def deposit_amount(self) -> Decimal:
        return (Decimal(self.quote_total) * Decimal(self.deposit_pct) / Decimal(100)).quantize(
            Decimal("0.01")
        )

    @property
    def balance_amount(self) -> Decimal:
        return (Decimal(self.quote_total) - self.deposit_amount).quantize(Decimal("0.01"))

    def snapshot_total(self, *, save: bool = True) -> None:
        """Freeze the quote total from the lead (so figures don't drift after send)."""
        self.quote_total = self.lead.quote_total
        if save:
            self.save(update_fields=["quote_total", "updated_at"])

    # --- balance schedule ---
    @property
    def earliest_pickup(self):
        """The first pickup the order still owes for. A cancelled trip owes nothing and
        never pulls the balance forward; a no-show or late cancel is chargeable, so it
        counts like a trip that ran. Read from `reservations.all()` so a prefetch serves it."""
        from apps.reservations.models import Reservation

        dates = [
            r.pickup_date
            for r in self.lead.reservations.all()
            if r.pickup_date and r.trip_status != Reservation.TripStatus.CANCELLED
        ]
        return min(dates) if dates else None

    def _zone(self) -> ZoneInfo:
        """The first trip's stored IANA zone, else the project's. Balance days are trip days."""
        for r in self.lead.reservations.all():
            if r.pickup_timezone:
                return ZoneInfo(r.pickup_timezone)
        return ZoneInfo(settings.TIME_ZONE)

    def _today(self) -> date:
        """Today's date in the first trip's zone."""
        return timezone.now().astimezone(self._zone()).date()

    @property
    def balance_due_date(self):
        """Pickup less the charge window, never earlier than the booking day: the day the first
        succeeded deposit was captured (else today), both in the trip's zone. An order booked
        inside the window is charged on the next balance run, so it must not show a past date."""
        pickup = self.earliest_pickup
        if pickup is None:
            return None
        zone = self._zone()
        deposits = [
            c.captured_at or c.created_at
            for c in self.charges.all()
            if c.kind == Charge.Kind.DEPOSIT and c.status == Charge.Status.SUCCEEDED
        ]
        floor = min(deposits).astimezone(zone).date() if deposits else self._today()
        return max(pickup - timedelta(days=settings.BALANCE_CHARGE_DAYS_BEFORE), floor)

    @property
    def balance_due_now(self) -> bool:
        due = self.balance_due_date
        return due is not None and due <= self._today()

    @property
    def is_paid_in_full(self) -> bool:
        return (
            self.deposit_status == self.DepositStatus.PAID
            and self.balance_status == self.BalanceStatus.PAID
        )

    def record_charge(
        self, *, kind: str, amount: Decimal, idempotency_key: str = "", **extra
    ) -> "Charge":
        """Create the next Charge attempt for this plan with a derived idempotency key
        (or the one given — a trip charge's names its trip). `extra` carries kind-specific
        fields (a final bill's overtime split, a trip charge's reservation and note)."""
        attempt = self.charges.filter(kind=kind).count() + 1
        return self.charges.create(
            kind=kind,
            amount=amount,
            attempt_no=attempt,
            idempotency_key=idempotency_key or f"plan{self.pk}-{kind}-{attempt}",
            **extra,
        )

    def __str__(self) -> str:
        return f"Payment plan · {self.lead.quote_no}"


class Charge(QboSyncedModel, TimeStampedModel):
    """A single Stripe charge attempt (deposit or balance) — idempotent + auditable."""

    class Kind(models.TextChoices):
        DEPOSIT = "deposit", "Deposit"
        BALANCE = "balance", "Balance"
        REFUND = "refund", "Refund"
        # Historical (APC-60): one post-trip bill per order. Nothing creates it since
        # APC-101; rows that exist still reconcile, refund and show.
        FINAL = "final", "Final bill"
        # A processed trip's difference against what the order prepaid for it (APC-101,
        # spec 2026-10-25 §4.4). Always carries `reservation`.
        TRIP = "trip", "Trip charge"
        # The order's one cleaning hold (APC-95, spec 2026-10-27 §4): a manual-capture
        # authorization for the highest cleaning fee. Captured for a dirty trip it carries
        # that trip and posts like a trip charge; otherwise it never moves money.
        HOLD = "hold", "Cleaning hold"

    class Status(models.TextChoices):
        PENDING = "pending", "Pending"
        # Manual-capture deposit states (APC-26): the hold exists (AUTHORIZED), was taken
        # (SUCCEEDED), was let go by us (RELEASED), or lapsed on the issuer's clock
        # (EXPIRED). Only SUCCEEDED ever moves money.
        AUTHORIZED = "authorized", "Authorized"
        SUCCEEDED = "succeeded", "Succeeded"
        RELEASED = "released", "Released"
        EXPIRED = "expired", "Expired"
        FAILED = "failed", "Failed"

    class RefundMethod(models.TextChoices):
        # How a REFUND went back (APC-102). Blank on older rows = the card, through Stripe.
        CARD = "card", "Card"
        CHECK = "check", "Check"
        ACH = "ach", "ACH"
        ZELLE = "zelle", "Zelle"
        OTHER = "other", "Other"

    plan = models.ForeignKey(PaymentPlan, related_name="charges", on_delete=models.CASCADE)
    refund_method = models.CharField(max_length=10, choices=RefundMethod.choices, blank=True)
    # A check number, ACH trace or Zelle confirmation: how the books find the money.
    reference = models.CharField(max_length=120, blank=True)
    # The trip this money is about (APC-101): set on every TRIP charge and on a REFUND made
    # for a trip; null on the order-level deposit, balance and historical final bill.
    reservation = models.ForeignKey(
        "reservations.Reservation",
        related_name="charges",
        null=True,
        blank=True,
        on_delete=models.PROTECT,
    )
    kind = models.CharField(max_length=20, choices=Kind.choices)
    amount = MoneyField()
    # Why: the reason behind a refund or an added charge, printed on the receipt.
    note = models.CharField(max_length=255, blank=True)
    status = models.CharField(max_length=20, choices=Status.choices, default=Status.PENDING)
    stripe_payment_intent_id = models.CharField(max_length=64, blank=True)
    # Stored so reusing an open intent stays a local lookup — see services.open_intent_for.
    # Not a standalone credential: it confirms this one intent, and the token-holder it is
    # handed to is already authorised to pay this charge.
    stripe_client_secret = models.CharField(max_length=255, blank=True)
    stripe_refund_id = models.CharField(max_length=64, blank=True)
    # A FINAL charge's overtime part (base + gratuity) and the gratuity within it, so the
    # ledger can split it: amount − overtime posts as a balance payment, the rest as
    # revenue (`services._post_final`). 0 on every other kind.
    overtime_amount = MoneyField()
    overtime_gratuity = MoneyField()
    # The card that actually paid *this* charge, snapshotted when the money moved or was
    # held. `PaymentPlan.card_brand` is only ever the card currently on file, and
    # `save_payment_method` overwrites it — so without this, a customer swapping cards
    # leaves nothing able to say what paid the deposit but Stripe. Brand and last four
    # only; never a PAN, an expiry or a CVC. Blank on every row that predates APC-40.
    card_brand = models.CharField(max_length=20, blank=True)
    card_last4 = models.CharField(max_length=4, blank=True)
    idempotency_key = models.CharField(max_length=120, unique=True)
    failure_reason = models.CharField(max_length=255, blank=True)
    attempt_no = models.PositiveSmallIntegerField(default=1)
    attempted_at = models.DateTimeField(null=True, blank=True)
    # Manual-capture timeline (APC-26). `capture_expires_at` is our *estimate* of the
    # issuer's hold window — the card networks decide, and debit is often shorter than
    # credit, so it drives the countdown and the alerts while Stripe's own state decides
    # whether a capture actually succeeds.
    authorized_at = models.DateTimeField(null=True, blank=True)
    capture_expires_at = models.DateTimeField(null=True, blank=True)
    captured_at = models.DateTimeField(null=True, blank=True)
    # The customer's receipt (APC-103, spec 2026-10-25 §4.5). `receipt_due_at` is the
    # marker: set only where processing moves money (a trip charge succeeding, a trip
    # refund), at that moment — null means this row never sends a receipt. A refund split
    # over several Stripe charges is one receipt: the extra rows point at the first.
    receipt_due_at = models.DateTimeField(null=True, blank=True)
    receipt_sent_at = models.DateTimeField(null=True, blank=True)
    # Lease taken by the QuickBooks receipt push (APC-108).
    qbo_push_started_at = models.DateTimeField(null=True, blank=True)

    class Meta(TimeStampedModel.Meta):
        pass

    receipt_message_id = models.CharField(max_length=120, blank=True)
    # What the charge was for, snapshotted when it was created: [[label, "0.00"], ...].
    receipt_lines = models.JSONField(default=list, blank=True)
    receipt_parent = models.ForeignKey(
        "self",
        related_name="receipt_parts",
        null=True,
        blank=True,
        # Parts carry no `receipt_due_at`, so losing their head never makes them receipts.
        on_delete=models.SET_NULL,
    )
    # The last time a send was tried: the retry tries the never-tried first, so rows that
    # can't send (no email on the order) never crowd out the ones that can.
    receipt_attempted_at = models.DateTimeField(null=True, blank=True)
    # Closed unsent because outgoing messages were off when it fell due: never sent later,
    # so switching them on doesn't send a backlog (Moe 2026-10-26, like touch-points).
    receipt_skipped_at = models.DateTimeField(null=True, blank=True)

    @property
    def succeeded(self) -> bool:
        return self.status == self.Status.SUCCEEDED

    @property
    def receipt_number(self) -> str:
        return f"R-{self.pk}"

    def __str__(self) -> str:
        return f"{self.get_kind_display()} {self.amount} · {self.get_status_display()}"


class JournalEntry(TimeStampedModel):
    """One balanced, immutable accounting event (debits == credits)."""

    class Kind(models.TextChoices):
        DEPOSIT_CAPTURED = "deposit_captured", "Deposit captured"
        BALANCE_CAPTURED = "balance_captured", "Balance captured"
        REVENUE_RECOGNIZED = "revenue_recognized", "Revenue recognized"
        REFUND_ISSUED = "refund_issued", "Refund issued"
        DEPOSIT_FORFEITED = "deposit_forfeited", "Deposit forfeited"
        REVERSAL = "reversal", "Reversal"
        ADJUSTMENT = "adjustment", "Adjustment"
        OVERTIME_CAPTURED = "overtime_captured", "Overtime captured"
        PAYABLE_ACCRUED = "payable_accrued", "Affiliate payable accrued"
        PAYABLE_PAID = "payable_paid", "Affiliate payable paid"

    class Source(models.TextChoices):
        STRIPE = "stripe", "Stripe"
        SYSTEM = "system", "System"
        MANUAL = "manual", "Manual"

    lead = models.ForeignKey("leads.Lead", related_name="journal_entries", on_delete=models.PROTECT)
    reservation = models.ForeignKey(
        "reservations.Reservation",
        related_name="journal_entries",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
    )
    # An order-level greeter's own entries (its recognition, its refunds): the row revenue
    # by trip shows instead of a blank one.
    greeter = models.ForeignKey(
        "reservations.Greeter",
        related_name="journal_entries",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
    )
    kind = models.CharField(max_length=32, choices=Kind.choices)
    source = models.CharField(max_length=20, choices=Source.choices, default=Source.SYSTEM)
    memo = models.CharField(max_length=255, blank=True)
    charge = models.ForeignKey("payments.Charge", null=True, blank=True, on_delete=models.SET_NULL)
    stripe_ref = models.CharField(max_length=64, blank=True)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL
    )
    idempotency_key = models.CharField(max_length=120, unique=True)
    posted_at = models.DateTimeField(auto_now_add=True)

    @property
    def total_debit(self) -> Decimal:
        return sum((line.debit for line in self.lines.all()), Decimal("0.00"))

    @property
    def total_credit(self) -> Decimal:
        return sum((line.credit for line in self.lines.all()), Decimal("0.00"))

    @property
    def is_balanced(self) -> bool:
        agg = self.lines.aggregate(d=models.Sum("debit"), c=models.Sum("credit"))
        if agg["d"] is None:  # no lines yet
            return False
        return agg["d"] == (agg["c"] or Decimal("0.00"))

    def __str__(self) -> str:
        return f"{self.get_kind_display()} · {self.lead.quote_no}"


class JournalLine(TimeStampedModel):
    """One debit-or-credit posting against an account, inside a JournalEntry."""

    entry = models.ForeignKey(JournalEntry, related_name="lines", on_delete=models.CASCADE)
    account = models.CharField(max_length=32, choices=Account.choices)
    debit = MoneyField()
    credit = MoneyField()

    class Meta:
        ordering = ["id"]

    def __str__(self) -> str:
        return f"{self.get_account_display()} D{self.debit}/C{self.credit}"


class AffiliatePayable(QboSyncedModel, TimeStampedModel):
    """What we owe a vendor for one farmed-out trip (APC-61) or one greeter (spec
    2026-12-11, "Greeter pay"). Record only — no money moves from here.

    Exactly one of `assignment` / `greeter` is set. One per confirmed farmed-out assignment,
    created when the order enters review (`payables.ensure_payables`), or per paid greeter
    once its job is done (`payables.ensure_greeter_payables`). Read the vendor, trip and
    order through `vendor` / `trip` / `lead`, never through `assignment`. `expected_amount`
    tracks the trip review (a greeter's pay) until the payable is approved, then stays as
    it was. Approving accrues the *invoice* amount; marking it paid clears that accrual
    (see `payables`).
    """

    class Status(models.TextChoices):
        DRAFT = "draft", "Draft"
        APPROVED = "approved", "Approved"
        PAID = "paid", "Paid"

    class Method(models.TextChoices):
        CHECK = "check", "Check"
        ACH = "ach", "ACH"
        ZELLE = "zelle", "Zelle"
        OTHER = "other", "Other"

    STAGE_LABELS = {
        "invoice_missing": "Invoice missing",
        "awaiting_approval": "Awaiting approval",
        "approved": "Approved",
        "paid": "Paid",
    }

    assignment = models.OneToOneField(
        "dispatch.Assignment",
        related_name="payable",
        null=True,
        blank=True,
        on_delete=models.PROTECT,
    )
    greeter = models.OneToOneField(
        "reservations.Greeter",
        related_name="payable",
        null=True,
        blank=True,
        on_delete=models.PROTECT,
    )
    expected_amount = MoneyField()
    invoice_number = models.CharField(max_length=64, blank=True)
    invoice_file = models.FileField(upload_to="affiliate-invoices/", blank=True)
    # Null = no invoice yet; a $0 invoice is still an invoice.
    invoice_amount = models.DecimalField(max_digits=10, decimal_places=2, null=True, blank=True)
    invoice_received_at = models.DateTimeField(null=True, blank=True)
    status = models.CharField(max_length=20, choices=Status.choices, default=Status.DRAFT)
    # Required when approving with a variance: says why we're paying something other than
    # what we expected.
    approval_note = models.CharField(max_length=255, blank=True)
    approved_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        related_name="+",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
    )
    approved_at = models.DateTimeField(null=True, blank=True)
    paid_at = models.DateTimeField(null=True, blank=True)
    paid_method = models.CharField(max_length=20, choices=Method.choices, blank=True)
    paid_reference = models.CharField(max_length=120, blank=True)

    # APC-74: the mixin's `qbo_*` fields are the QuickBooks **Bill** (pushed once approved);
    # `qbo_payment_*` its **BillPayment** (pushed once marked paid) and `qbo_attachment_*` the
    # invoice file attached to it — each the same shape under its own prefix, so a refused
    # file never holds up the payment. `*_push_started_at` is each one's in-flight lease.
    qbo_push_started_at = models.DateTimeField(null=True, blank=True, editable=False)
    qbo_payment_id = models.CharField(max_length=64, blank=True)
    qbo_payment_sync_token = models.CharField(max_length=32, blank=True)
    qbo_payment_realm_id = models.CharField(max_length=32, blank=True)
    qbo_payment_sync_state = models.CharField(
        max_length=20, choices=SyncState.choices, default=SyncState.NOT_SYNCED
    )
    qbo_payment_sync_error = models.CharField(max_length=255, blank=True)
    qbo_payment_synced_at = models.DateTimeField(null=True, blank=True)
    qbo_payment_create_attempt = models.PositiveSmallIntegerField(default=0, editable=False)
    qbo_payment_push_started_at = models.DateTimeField(null=True, blank=True, editable=False)
    qbo_attachment_id = models.CharField(max_length=64, blank=True)
    qbo_attachment_realm_id = models.CharField(max_length=32, blank=True)
    qbo_attachment_sync_state = models.CharField(
        max_length=20, choices=SyncState.choices, default=SyncState.NOT_SYNCED
    )
    qbo_attachment_sync_error = models.CharField(max_length=255, blank=True)
    qbo_attachment_synced_at = models.DateTimeField(null=True, blank=True)
    qbo_attachment_create_attempt = models.PositiveSmallIntegerField(default=0, editable=False)
    qbo_attachment_push_started_at = models.DateTimeField(null=True, blank=True, editable=False)

    class Meta(TimeStampedModel.Meta):
        indexes = [models.Index(fields=["status"])]
        constraints = [
            models.CheckConstraint(
                name="payable_assignment_or_greeter",
                condition=models.Q(assignment__isnull=False, greeter__isnull=True)
                | models.Q(assignment__isnull=True, greeter__isnull=False),
            ),
        ]

    def __str__(self) -> str:
        return f"Payable · {self.assignment or self.greeter}"

    @property
    def vendor(self):
        """Who is owed: the greeter's vendor, or the farm-out's."""
        return self.greeter.vendor if self.greeter_id else self.assignment.vendor

    @property
    def trip(self):
        """The trip it is for; None for an order-level greeter."""
        return self.greeter.reservation if self.greeter_id else self.assignment.reservation

    @property
    def lead(self):
        return self.greeter.lead if self.greeter_id else self.assignment.reservation.lead

    @property
    def variance(self) -> Decimal | None:
        """Invoice − expected; None until an invoice amount is on file."""
        if self.invoice_amount is None:
            return None
        return Decimal(self.invoice_amount) - Decimal(self.expected_amount)

    @property
    def stage(self) -> str:
        if self.status == self.Status.PAID:
            return "paid"
        if self.status == self.Status.APPROVED:
            return "approved"
        return "awaiting_approval" if self.invoice_amount is not None else "invoice_missing"

    @property
    def stage_label(self) -> str:
        return self.STAGE_LABELS[self.stage]


class SavedCard(TimeStampedModel):
    """A card on the customer's own Stripe customer (APC-47).

    Brand, last four, expiry and Stripe's card fingerprint — nothing else, ever. Stripe
    holds the card; the PaymentMethod id is how we charge it. One row per card per contact:
    the same card entered again is a new PaymentMethod with the same fingerprint, and
    `payments.cards._record` folds it into this row. "Exactly one default per contact" is
    enforced there too, under a row lock, not by a constraint: MySQL (local and test) has no
    partial unique index.
    """

    contact = models.ForeignKey(
        "contacts.Contact", related_name="saved_cards", on_delete=models.CASCADE
    )
    stripe_payment_method_id = models.CharField(max_length=64, unique=True)
    brand = models.CharField(max_length=20, blank=True)
    last4 = models.CharField(max_length=4)
    exp_month = models.PositiveSmallIntegerField()
    exp_year = models.PositiveSmallIntegerField()
    # Stripe's `card.fingerprint`: the same for every PaymentMethod made from one card number
    # on our Stripe account, and not reversible to it. Blank on rows saved before it was kept.
    fingerprint = models.CharField(max_length=64, blank=True, default="")
    is_default = models.BooleanField(default=False)
    last_used_at = models.DateTimeField(null=True, blank=True)

    class Meta(TimeStampedModel.Meta):
        # Never-used cards last on Postgres as on MySQL, which sort NULLs at opposite ends.
        ordering = [
            "-is_default",
            models.F("last_used_at").desc(nulls_last=True),
            "-created_at",
        ]

    def __str__(self) -> str:
        return f"{self.brand or 'card'} ····{self.last4}"

    @property
    def exp_label(self) -> str:
        return f"{self.exp_month:02d}/{self.exp_year % 100:02d}"

    def _months_left(self) -> int:
        today = timezone.localdate()
        return (self.exp_year - today.year) * 12 + (self.exp_month - today.month)

    @property
    def expired(self) -> bool:
        """A card is good through the last day of its expiry month."""
        return self._months_left() < 0

    @property
    def expires_soon(self) -> bool:
        """Expires this month or next — worth replacing before a balance charge needs it."""
        return 0 <= self._months_left() <= 1


class StripeEvent(TimeStampedModel):
    """Inbound Stripe webhook log, one row per event id (APC-126).

    Stripe retries an event until it sees a 200, and retries can overlap, so the unique
    `event_id` is the gate: the insert that wins handles the event, and a later delivery of
    a `processed` event is acknowledged and goes no further. One left unprocessed (its
    handler raised) is handled again by a retry (`webhooks.handle_delivery`). The payload
    is kept so a disputed payment can be traced to exactly what Stripe told us.
    """

    event_id = models.CharField(max_length=64, unique=True)
    event_type = models.CharField(max_length=64)
    payload = models.JSONField(default=dict, blank=True)
    processed = models.BooleanField(default=False)

    def mark_processed(self) -> None:
        self.processed = True
        self.save(update_fields=["processed", "updated_at"])

    def __str__(self) -> str:
        return f"{self.event_type} · {'processed' if self.processed else 'pending'}"
