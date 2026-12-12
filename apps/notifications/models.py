from django.conf import settings
from django.db import models
from django.utils import timezone

from apps.core.models import TimeStampedModel


class NotificationQuerySet(models.QuerySet):
    def unread(self):
        return self.filter(read=False)

    def for_user(self, user):
        """What `user`'s tray is allowed to show (APC-77): notifications addressed to them,
        plus the shared ones (`user` null — every `Notification.notify` caller that names
        no one: payment, dispatch, sync and lead alerts), which all staff see. Money alerts
        (`Notification.MONEY_KINDS`) go only to people with payments access."""
        mine = self.filter(models.Q(user=user) | models.Q(user__isnull=True))
        if user.has_payments_access:
            return mine
        return mine.exclude(kind__in=Notification.MONEY_KINDS)

    def unread_for(self, user):
        """`for_user`, minus what they've read. A shared alert is read per person (a
        `NotificationRead` receipt), so one reader doesn't hide it from the rest."""
        receipt = NotificationRead.objects.filter(notification=models.OuterRef("pk"), user=user)
        return self.for_user(user).filter(read=False).exclude(models.Exists(receipt))


class Notification(TimeStampedModel):
    """In-app alert that drives the bell (e.g. a failed balance charge)."""

    class Kind(models.TextChoices):
        BALANCE_FAILED = "balance_failed", "Balance charge failed"
        BALANCE_PAID = "balance_paid", "Balance paid"
        DEPOSIT_PAID = "deposit_paid", "Deposit received"
        SYNC_FAILED = "sync_failed", "Sync failed"
        NEW_LEAD = "new_lead", "New lead"
        LA_CHANGED = "la_changed", "Update LimoAnywhere"
        QUOTE_EXPIRED = "quote_expired", "Quote expired"
        DISPATCH_EXCEPTION = "dispatch_exception", "Dispatch exception"
        # A held deposit nearing / past the issuer's release window (APC-26).
        AUTH_EXPIRING = "auth_expiring", "Deposit hold expiring"
        AUTH_EXPIRED = "auth_expired", "Deposit hold released"
        TASK_OVERDUE = "task_overdue", "Task overdue"
        DRIVER_REPORT = "driver_report", "Driver report"
        # GNet farm-in requests (APC-134).
        FARM_IN_NEW = "farm_in_new", "New farm-in request"
        FARM_IN_COVERAGE = "farm_in_coverage", "Farm-in needs coverage"
        FARM_IN_SENT_BACK = "farm_in_sent_back", "Farm-in sent back"
        FARM_IN_UPDATED = "farm_in_updated", "Farm-in updated"
        FARM_IN_PUSH_FAILED = "farm_in_push_failed", "Farm-in status push failed"
        # The cleaning hold could not be placed: no card, or the card declined (APC-95).
        HOLD_FAILED = "hold_failed", "Cleaning hold not placed"
        # A hold captured at Stripe that no trip has taken up yet: money moved, books not.
        HOLD_UNBOOKED = "hold_unbooked", "Cleaning hold not booked"
        # A customer asked, from their portal, to change or cancel a booked trip.
        CUSTOMER_REQUEST = "customer_request", "Customer request"
        # An automated message (nobody clicked) failed for at least one of its recipients.
        MESSAGE_FAILED = "message_failed", "Message not sent"

    # Kinds whose title or detail can carry an amount, a card or why a payment failed: the
    # tray shows them only to people with payments access. SYNC_FAILED stays out: it is
    # shared with LimoAnywhere, offer-email and driver-link failures.
    MONEY_KINDS = frozenset(
        {
            Kind.BALANCE_FAILED,
            Kind.BALANCE_PAID,
            Kind.DEPOSIT_PAID,
            Kind.AUTH_EXPIRING,
            Kind.AUTH_EXPIRED,
            Kind.HOLD_FAILED,
            Kind.HOLD_UNBOOKED,
        }
    )

    # Every notification is about an order, except a vendor task's escalation (APC-71).
    lead = models.ForeignKey(
        "leads.Lead",
        related_name="notifications",
        null=True,
        blank=True,
        on_delete=models.CASCADE,
    )
    vendor = models.ForeignKey(
        "vendors.Vendor",
        related_name="notifications",
        null=True,
        blank=True,
        on_delete=models.CASCADE,
    )
    farm_in_request = models.ForeignKey(
        "dispatch.FarmInRequest",
        related_name="notifications",
        null=True,
        blank=True,
        on_delete=models.CASCADE,
    )
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        related_name="notifications",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
    )
    kind = models.CharField(max_length=20, choices=Kind.choices)
    title = models.CharField(max_length=160)
    detail = models.CharField(max_length=255, blank=True)
    read = models.BooleanField(default=False)
    read_at = models.DateTimeField(null=True, blank=True)

    objects = NotificationQuerySet.as_manager()

    @classmethod
    def notify(
        cls, lead, kind, *, title, detail="", user=None, farm_in_request=None
    ) -> "Notification":
        return cls.objects.create(
            lead=lead,
            kind=kind,
            title=title,
            detail=detail,
            user=user,
            farm_in_request=farm_in_request,
        )

    @property
    def url(self) -> str:
        """Where the tray and dashboard send you: the order, the vendor, or the farm-in order."""
        from django.urls import reverse

        if self.farm_in_request_id:
            lead_id = self.farm_in_request.lead_id
            return reverse("lead_detail", args=[lead_id]) if lead_id else ""
        if self.lead_id:
            return reverse("lead_detail", args=[self.lead_id])
        if self.vendor_id:
            return reverse("vendor_detail", args=[self.vendor_id])
        return ""

    def mark_read(self) -> None:
        if not self.read:
            self.read = True
            self.read_at = timezone.now()
            self.save(update_fields=["read", "read_at", "updated_at"])

    def mark_read_by(self, user) -> None:
        """`user` has seen it: their own notification is read outright, a shared one gets
        their receipt."""
        if self.user_id is None:
            NotificationRead.objects.get_or_create(notification=self, user=user)
        else:
            self.mark_read()

    def __str__(self) -> str:
        return f"{self.get_kind_display()} · {self.title}"


class NotificationRead(models.Model):
    """One person's "seen it" on a shared notification (APC-77)."""

    notification = models.ForeignKey(Notification, related_name="reads", on_delete=models.CASCADE)
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL, related_name="notification_reads", on_delete=models.CASCADE
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["notification", "user"], name="uniq_notification_read")
        ]

    def __str__(self) -> str:
        return f"{self.user_id} read {self.notification_id}"


def mark_all_read(user) -> None:
    """Clear `user`'s tray: their own notifications are read, shared ones get a receipt."""
    unread = Notification.objects.unread_for(user)
    shared = list(unread.filter(user__isnull=True).values_list("pk", flat=True))
    unread.filter(user=user).update(read=True, read_at=timezone.now(), updated_at=timezone.now())
    NotificationRead.objects.bulk_create(
        [NotificationRead(notification_id=pk, user=user) for pk in shared], ignore_conflicts=True
    )
