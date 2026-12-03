from django.db import models

from apps.core.fields import MoneyField


class BalanceSnapshot(models.Model):
    """One open card-order balance on one business day (spec 2026-12-02 §9). Balances
    can't be reconstructed for a past day, so `run-tasks` records them daily and the
    Unpaid balances card's 7-day bars read these."""

    day = models.DateField()
    lead = models.ForeignKey("leads.Lead", related_name="+", on_delete=models.CASCADE)
    earliest_pickup = models.DateField()
    owed = MoneyField()
    needs_action = models.BooleanField(default=False)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["day", "lead"], name="one_balance_snapshot_per_day")
        ]
        indexes = [models.Index(fields=["day"], name="balance_snapshot_day")]

    def __str__(self) -> str:
        return f"{self.day} · order {self.lead_id} · {self.owed}"


class DashboardCard(models.Model):
    """One card on the shared Reports dashboard (spec 2026-12-02 §6.1): which report, where,
    how wide, and its own dates. One layout for every admin, so one row per report. A key
    no longer in the registry is skipped on render, never an error."""

    class Size(models.TextChoices):
        S = "S", "Small"
        M = "M", "Medium"
        L = "L", "Large"
        XL = "XL", "Full width"

    report_key = models.CharField(max_length=64, unique=True)
    position = models.PositiveSmallIntegerField(default=0)
    size = models.CharField(max_length=2, choices=Size.choices, default=Size.L)
    # A preset id (ranges.PRESETS), else the custom start and end, else the report's default.
    range_preset = models.CharField(max_length=16, blank=True)
    range_start = models.DateField(null=True, blank=True)
    range_end = models.DateField(null=True, blank=True)

    class Meta:
        ordering = ["position", "pk"]

    def __str__(self) -> str:
        return f"{self.position} · {self.report_key} ({self.size})"
