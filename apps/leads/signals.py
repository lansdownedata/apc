"""An open deposit plan follows its order's total (`services.refresh_deposit_basis`).

On `Reservation` saves and deletes, wherever they come from (the editor, Duplicate, Copy to
dates, a linked set, the return trip, extras, overtime, a cancel's refund, the admin), so no
trip path can leave the deposit worked out from a total the order no longer has.
"""

from __future__ import annotations

from django.db.models.signals import post_delete, post_save
from django.dispatch import receiver

from apps.reservations.models import Reservation

from . import services
from .models import Lead


@receiver(post_save, sender=Reservation, dispatch_uid="leads-deposit-basis-save")
def follow_total_on_save(sender, instance: Reservation, raw: bool = False, **kwargs) -> None:
    """A save that names its fields and touches no price (a trip status, a stop time) costs
    nothing."""
    update_fields = kwargs.get("update_fields")
    if raw or (update_fields and not set(update_fields) & services.PRICE_FIELDS):
        return
    services.refresh_deposit_basis(instance.lead_id)


@receiver(post_delete, sender=Reservation, dispatch_uid="leads-deposit-basis-delete")
def follow_total_on_delete(sender, instance: Reservation, **kwargs) -> None:
    """Not while the whole order is being deleted (a discard): its plan goes with it."""
    if isinstance(kwargs.get("origin"), Lead):
        return
    services.refresh_deposit_basis(instance.lead_id)
