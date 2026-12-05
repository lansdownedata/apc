from datetime import datetime, time
from zoneinfo import ZoneInfo

from django.conf import settings
from django.core.validators import MaxValueValidator, MinValueValidator
from django.db import models
from django.db.models import OuterRef, Subquery
from django.utils import dateformat, timezone

from apps.accounts.models import Department
from apps.core.clock import STAFF_CLOCK
from apps.core.models import TimeStampedModel


def format_local(moment: datetime | None, fmt: str = f"M j, {STAFF_CLOCK}") -> str:
    """An already-localised aware datetime as `Sep 4, 07:30 EDT` (staff screens and staff
    mail, so the 24-hour clock)."""
    if moment is None:
        return ""
    return f"{dateformat.format(moment, fmt)} {moment.tzname()}"


def _owner(label: str) -> models.ForeignKey:
    return models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="+",
        verbose_name=f"{label} owner",
    )


class TaskConfig(models.Model):
    """Singleton — who owns each department's work by default and when overdue work
    escalates (APC-49). Mirrors `DispatchAlertConfig`. Who gets the digest and the reports is
    on their message rows (APC-120).
    """

    singleton_id = models.PositiveSmallIntegerField(primary_key=True, default=1, editable=False)
    enabled = models.BooleanField(
        default=True, help_text="Turn task generation and escalation off without losing settings."
    )

    sales_owner = _owner("Sales")
    operations_owner = _owner("Operations")
    affiliate_mgmt_owner = _owner("Affiliate Management")
    customer_service_owner = _owner("Customer Service")
    accounting_owner = _owner("Accounting")

    overdue_grace_hours = models.PositiveIntegerField(
        default=24,
        help_text="How long a task can sit overdue before it escalates to the department "
        "owner and admins.",
    )
    post_trip_grace_hours = models.PositiveIntegerField(
        default=2,
        help_text="How long after a trip's scheduled end, with no Done status, before its "
        "post-trip review opens anyway.",
    )
    # Trip Processing (APC-102) lists unprocessed finished trips from this pickup date on.
    # Set to the deploy day by the migration, so years of trips settled the old way never
    # flood the Ready list.
    processing_from = models.DateField(
        null=True,
        blank=True,
        help_text="Trip Processing lists finished trips picked up on or after this date.",
    )
    # The overtime rule (client, 2026-10-19; APC-91). All settings so a change is an edit
    # on the Tasks settings screen, not a deploy. Suggestion only — a person always decides
    # what's billable. The grace itself is never billed; past it, each hour started bills.
    grace_large_minutes = models.PositiveIntegerField(
        default=5,
        help_text="Minutes over before a bus, van or stretch bills an hour.",
    )
    grace_standard_minutes = models.PositiveIntegerField(
        default=15,
        help_text="Minutes over before a sedan or SUV bills an hour.",
    )
    transfer_grace_minutes = models.PositiveIntegerField(
        default=15,
        help_text="On a transfer, minutes waiting at the pickup (from the scheduled time) "
        "before an hour bills. Any vehicle.",
    )
    airport_domestic_grace_minutes = models.PositiveIntegerField(
        default=25,
        help_text="Minutes after a domestic flight's actual arrival before an hour bills.",
    )
    airport_international_grace_minutes = models.PositiveIntegerField(
        default=50,
        help_text="Minutes after an international flight's actual arrival before an hour bills.",
    )
    overtime_block_minutes = models.PositiveIntegerField(
        default=60,
        validators=[MinValueValidator(1)],
        help_text="Past the grace, overtime bills in blocks this long, each one started.",
    )
    # The cleaning hold (APC-95). The fee itself is on each vehicle type; these say whether
    # holds are placed at all, when, and how long an unused one may stay on the card.
    hold_enabled = models.BooleanField("Place cleaning holds", default=False)
    hold_place_time = models.TimeField(
        "Place the hold at",
        default=time(3, 0),
        help_text="On the day of the order's first held trip, in the trip's local time.",
    )
    # Or this many hours before the first held pickup, whichever comes first, so a trip that
    # picks up before the hold time is held before it runs (Moe, 2026-11-10). A hold lasts
    # about 7 days, so placing it the evening before is safe.
    hold_lead_hours = models.PositiveSmallIntegerField(
        "Or this many hours before the first held pickup",
        default=6,
        validators=[MaxValueValidator(24)],
        help_text="Whichever is earlier: the hold time or this many hours before pickup.",
    )
    hold_release_days = models.PositiveSmallIntegerField(
        "Release an unused hold no later than",
        default=3,
        help_text="Days after the order's last held trip.",
    )
    # When each post-trip report last ran. The complaint report covers what was logged
    # since its stamp; the review report shows its stamp as the period start (which orders
    # it has covered is tracked per order, in `ReportedOrder`).
    review_report_through = models.DateTimeField(null=True, blank=True, editable=False)
    complaint_report_through = models.DateTimeField(null=True, blank=True, editable=False)
    # The business-timezone date the overdue digest last went out (APC-52) — the
    # once-a-day guard, so a 15-minute cron can't send it 96 times.
    digest_sent_on = models.DateField(null=True, blank=True, editable=False)
    # The business-timezone date the exception counts were last snapshotted (APC-69) —
    # the same once-a-day guard, at no query per tick.
    exceptions_snapshot_on = models.DateField(null=True, blank=True, editable=False)

    OWNER_FIELDS = {
        Department.SALES: "sales_owner",
        Department.OPERATIONS: "operations_owner",
        Department.AFFILIATE_MGMT: "affiliate_mgmt_owner",
        Department.CUSTOMER_SERVICE: "customer_service_owner",
        Department.ACCOUNTING: "accounting_owner",
    }

    class Meta:
        verbose_name = "task configuration"

    def __str__(self) -> str:
        return "Task configuration"

    @classmethod
    def load(cls) -> "TaskConfig":
        return cls.objects.get_or_create(pk=1)[0]

    def owner_for(self, department: str):
        """The department's default owner, or None."""
        return getattr(self, self.OWNER_FIELDS[department])


class TaskQuerySet(models.QuerySet):
    def unresolved(self):
        """Work still owed — open now or opening later."""
        return self.filter(status__in=Task.UNRESOLVED)

    def with_order_tz(self):
        """Annotate `order_tz`: the zone of the order's first pickup, which is what an
        order-level task's due date is anchored on — one subquery, not a lookup per row."""
        from apps.reservations.models import Reservation

        first = Reservation.objects.filter(lead_id=OuterRef("lead_id")).order_by(
            "pickup_date", "pickup_time", "pk"
        )
        return self.annotate(order_tz=Subquery(first.values("pickup_timezone")[:1]))


class Task(TimeStampedModel):
    """One unit of owned work on an order or one of its trips (APC-50).

    What the kind means lives in `definitions.KINDS`; `kind` has no DB choices so adding a
    kind never needs a migration.

    Uniqueness: the (lead, reservation, kind) constraint only bites trip-level rows —
    order-level rows have a NULL reservation, and NULLs never collide. `services.ensure_tasks`
    is what keeps those unique, under a lock on the lead.
    """

    class Status(models.TextChoices):
        SCHEDULED = "scheduled", "Not open yet"
        OPEN = "open", "Open"
        DONE = "done", "Done"
        SKIPPED = "skipped", "Skipped"
        NOT_APPLICABLE = "not_applicable", "Not applicable"

    UNRESOLVED = (Status.SCHEDULED, Status.OPEN)
    CLOSED = (Status.DONE, Status.SKIPPED, Status.NOT_APPLICABLE)

    kind = models.CharField(max_length=40)
    # An order task (lead set) or a vendor task (vendor set, APC-71) — never both, never
    # neither (the `task_order_or_vendor` check).
    lead = models.ForeignKey(
        "leads.Lead", related_name="tasks", null=True, blank=True, on_delete=models.CASCADE
    )
    vendor = models.ForeignKey(
        "vendors.Vendor", related_name="tasks", null=True, blank=True, on_delete=models.CASCADE
    )
    # The policy an `insurance_renewal` task chases (APC-71) — one task per policy.
    insurance = models.ForeignKey(
        "vendors.VendorInsurance",
        related_name="tasks",
        null=True,
        blank=True,
        on_delete=models.CASCADE,
    )
    reservation = models.ForeignKey(
        "reservations.Reservation",
        related_name="tasks",
        null=True,
        blank=True,
        on_delete=models.CASCADE,
    )
    department = models.CharField(max_length=32, choices=Department.choices)
    assignee = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        related_name="tasks",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
    )
    status = models.CharField(max_length=20, choices=Status.choices, default=Status.OPEN)
    opens_at = models.DateTimeField()
    due_at = models.DateTimeField(null=True, blank=True)
    completed_at = models.DateTimeField(null=True, blank=True)
    # Null on a closed task = the system closed it (an auto-complete predicate).
    completed_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        related_name="+",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
    )
    escalated_tier = models.PositiveSmallIntegerField(default=0)
    note = models.TextField(blank=True)

    objects = TaskQuerySet.as_manager()

    class Meta(TimeStampedModel.Meta):
        ordering = ["due_at", "pk"]
        constraints = [
            models.UniqueConstraint(
                fields=["lead", "reservation", "kind"], name="one_task_per_kind"
            ),
            models.UniqueConstraint(fields=["insurance", "kind"], name="one_task_per_policy"),
            models.CheckConstraint(
                condition=models.Q(lead__isnull=False, vendor__isnull=True)
                | models.Q(lead__isnull=True, vendor__isnull=False),
                name="task_order_or_vendor",
            ),
        ]
        indexes = [
            models.Index(fields=["status", "due_at"]),
            models.Index(fields=["assignee", "status"]),
        ]

    @property
    def definition(self):
        from .definitions import KINDS

        return KINDS.get(self.kind)

    @property
    def label(self) -> str:
        d = self.definition
        return d.label if d else self.kind

    @property
    def tz_name(self) -> str:
        """The zone this task's times display in: its trip's, or for an order-level task
        the first trip's (`with_order_tz`). Never the viewer's."""
        if self.reservation_id:
            zone = self.reservation.pickup_timezone
        else:
            zone = getattr(self, "order_tz", None) or ""
        return zone or settings.TIME_ZONE

    def local(self, moment: datetime | None) -> datetime | None:
        return moment.astimezone(ZoneInfo(self.tz_name)) if moment else None

    @property
    def due_local(self) -> datetime | None:
        return self.local(self.due_at)

    @property
    def due_display(self) -> str:
        """`Sep 4, 07:30 EDT` in the task's trip zone, abbreviation always shown. Use
        this, never `due_at|date` — the date filter renders in TIME_ZONE, not the trip's."""
        return format_local(self.due_local)

    @property
    def opens_display(self) -> str:
        return format_local(self.local(self.opens_at))

    @property
    def completed_display(self) -> str:
        return format_local(self.local(self.completed_at))

    @property
    def is_overdue_now(self) -> bool:
        return (
            self.status == self.Status.OPEN
            and self.due_at is not None
            and self.due_at < timezone.now()
        )

    @property
    def department_label(self) -> str:
        return self.get_department_display()

    @property
    def pickup_display(self) -> str:
        """The pickup this task is about, in that trip's zone: its own trip, or for an
        order-level task the order's first trip (from `queue.queue_for`'s annotations —
        without them an order-level row shows nothing rather than querying)."""
        if self.reservation_id:
            at = self.reservation.pickup_at
            return format_local(at) if at else ""
        day = getattr(self, "order_pickup_date", None)
        if day is None:
            return ""
        clock = getattr(self, "order_pickup_time", None) or time(0, 0)
        return format_local(datetime.combine(day, clock, tzinfo=ZoneInfo(self.tz_name)))

    @property
    def is_closed(self) -> bool:
        return self.status in self.CLOSED

    @property
    def closed_by_system(self) -> bool:
        return self.status == self.Status.DONE and self.completed_by_id is None

    def __str__(self) -> str:
        return f"{self.label} · {self.get_status_display()}"


class ExceptionSnapshot(models.Model):
    """One exception view's open count on one business day (APC-69). Task history can't
    reconstruct how many were open on a past day, so `run-tasks` records it daily and the
    dashboard's 30-day trend reads these."""

    day = models.DateField()
    key = models.CharField(max_length=40)
    count = models.PositiveIntegerField()

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["day", "key"], name="one_exception_snapshot_per_day")
        ]

    def __str__(self) -> str:
        return f"{self.day} · {self.key} · {self.count}"


class ReportedOrder(models.Model):
    """An order the customer review report has already listed. An order "finishes" at its
    scheduled end, but we only learn that later (a Done status, or the grace running out),
    so a time window alone would skip the ones that finished just before a report ran."""

    lead = models.OneToOneField(
        "leads.Lead", related_name="review_reported", on_delete=models.CASCADE
    )
    reported_at = models.DateTimeField()

    def __str__(self) -> str:
        return f"{self.lead_id} · {self.reported_at:%Y-%m-%d}"


class TaskSchedule(TimeStampedModel):
    """A Settings override of one checklist kind's due timing (the code default stays in
    `definitions.REGISTRY`; a missing row means "use the default"). `variant` picks the
    clock: the standard one, or the farmed-in order's own."""

    class Variant(models.TextChoices):
        STANDARD = "standard", "Standard"
        FARM_IN = "farm_in", "Farmed-in"

    class Unit(models.TextChoices):
        HOURS = "hours", "Hours"
        DAYS = "days", "Days"
        BUSINESS_DAYS = "business_days", "Business days"

    kind = models.CharField(max_length=64)
    variant = models.CharField(max_length=16, choices=Variant.choices, default=Variant.STANDARD)
    amount = models.PositiveIntegerField()
    unit = models.CharField(max_length=16, choices=Unit.choices)
    updated_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="+",
    )

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["kind", "variant"], name="uniq_task_schedule")
        ]

    def __str__(self) -> str:
        return f"{self.kind} ({self.variant}): {self.amount} {self.unit}"
