"""A trip's greeters: the editor posts the full list and this makes it the saved one."""

from __future__ import annotations

from django.db import transaction

from .models import Greeter, Reservation


@transaction.atomic
def replace_trip_greeters(trip: Reservation, rows: list[dict], *, user=None) -> list[Greeter]:
    """Make `rows` the trip's greeters. Each row (see `drafts._greeters`): optional `id`,
    `pricing`, `amount`, `rate`, `hours`, `first_name`, `last_name`, `email`, `mobile`,
    `notes`. A row with the id of one of this trip's greeters updates it (so `created_by` /
    `created_at` keep saying who first added it), a row without one is new, and a greeter
    left out is removed. Refreshes the trip's stored `extras_total` once."""
    existing = {g.pk: g for g in Greeter.objects.filter(reservation=trip)}
    kept: list[Greeter] = []
    for row in rows:
        greeter = existing.pop(row["id"], None) if row.get("id") is not None else None
        if greeter is None:
            greeter = Greeter(reservation=trip, lead_id=trip.lead_id, created_by=user)
        for field in (
            "pricing",
            "amount",
            "rate",
            "hours",
            "first_name",
            "last_name",
            "email",
            "mobile",
            "notes",
        ):
            setattr(greeter, field, row[field])
        greeter.save(skip_refresh=True)
        kept.append(greeter)
    for gone in existing.values():
        gone.delete()
    trip.refresh_extras_total()
    return kept
