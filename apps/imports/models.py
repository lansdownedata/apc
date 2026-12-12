from django.conf import settings
from django.db import models
from django.utils import timezone

from apps.core.models import TimeStampedModel


class ImportRun(TimeStampedModel):
    """One workbook import or export on the Contacts / Vendors screens, or trips imported into
    one order (APC-144)."""

    class Kind(models.TextChoices):
        IMPORT = "import", "Import"
        EXPORT = "export", "Export"

    class Screen(models.TextChoices):
        CONTACTS = "contacts", "Contacts"
        VENDORS = "vendors", "Vendors"
        REPORTS = "reports", "Reports"
        TRIPS = "trips", "Trips"
        # APC-146: LimoAnywhere's trip history, two CSV exports joined on Conf#.
        LA_TRIPS = "la_trips", "LimoAnywhere trips"
        PIPELINE = "pipeline", "Pipeline"

    class Status(models.TextChoices):
        PREVIEWED = "previewed", "Preview"
        APPLIED = "applied", "Applied"
        # A trip import applies in batches (Heroku's 30 s limit); it resumes from here.
        APPLYING = "applying", "Applying"
        FAILED = "failed", "Failed"
        # A LimoAnywhere import whose orders were deleted again by "Undo this import".
        UNDOING = "undoing", "Undoing"
        UNDONE = "undone", "Undone"

    kind = models.CharField(max_length=10, choices=Kind.choices)
    screen = models.CharField(max_length=10, choices=Screen.choices)
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        on_delete=models.SET_NULL,
        related_name="+",
    )
    filename = models.CharField(max_length=255)
    file = models.FileField(upload_to="imports/%Y/%m/", blank=True)
    status = models.CharField(max_length=10, choices=Status.choices)
    filters = models.JSONField(default=dict, blank=True)
    preview_counts = models.JSONField(default=dict, blank=True)
    counts = models.JSONField(default=dict, blank=True)
    rows = models.JSONField(default=list, blank=True)
    error = models.TextField(blank=True)
    applied_at = models.DateTimeField(null=True, blank=True)
    # Who pressed Apply: any owner-admin may apply another's preview. `user` stays the uploader.
    applied_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="+",
    )
    # The order a trip import adds to (APC-144); blank for every other screen. A discarded
    # draft order leaves its run in the history.
    lead = models.ForeignKey(
        "leads.Lead",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="import_runs",
    )
    # A trip import's address lookups, one per distinct address, so confirm never repeats one.
    lookups = models.JSONField(default=dict, blank=True)

    class Meta:
        ordering = ["-created_at"]
        indexes = [
            models.Index(fields=["screen", "kind", "-created_at"], name="imports_screen_kind_idx")
        ]

    def __str__(self) -> str:
        return f"{self.get_kind_display()} {self.get_screen_display()} {self.filename}"

    @property
    def is_expired(self) -> bool:
        """A preview is confirmable for PREVIEW_TTL; applied/failed runs never expire."""
        from .services import PREVIEW_TTL

        cutoff = timezone.now() - PREVIEW_TTL
        return self.status == self.Status.PREVIEWED and self.created_at < cutoff
