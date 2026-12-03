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
