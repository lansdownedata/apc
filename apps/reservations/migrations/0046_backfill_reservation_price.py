"""Fill `Reservation.price` on every trip that was there before the column.

The money formulas are copied from `Reservation.line_total` on purpose: a migration cannot
read model properties, and must keep giving this answer if they change later. Rows are saved
one at a time, only `price`, so nothing else on the trip (its `updated_at` included) moves.
"""

from decimal import Decimal

from django.db import migrations

CENTS = Decimal("0.01")
ZERO = Decimal("0.00")


def _d(value) -> Decimal:
    return Decimal(value or 0)


def _line_total(trip) -> Decimal:
    billed = _d(trip.hours) if _d(trip.hours) > 0 else _d(trip.min_hours)
    service, travel, garage = (
        (_d(trip.rate) * hours).quantize(CENTS)
        for hours in (billed, _d(trip.travel_hours), _d(trip.garage_hours))
    )
    subtotal = service + travel + garage
    if _d(trip.discount_flat) > 0:
        discount = _d(trip.discount_flat).quantize(CENTS)
    else:
        discount = (subtotal * _d(trip.discount_pct) / 100).quantize(CENTS)
    base = max(subtotal - discount, ZERO).quantize(CENTS)
    overtime = ZERO
    if billed > 0 and subtotal > 0:
        discounted_rate = (base * service / subtotal / billed).quantize(CENTS)
        overtime = (_d(trip.overtime_hours) * discounted_rate).quantize(CENTS)
    if _d(trip.gratuity_flat) > 0:
        gratuity = _d(trip.gratuity_flat).quantize(CENTS)
    else:
        pct = _d(trip.gratuity_pct)
        gratuity = (base * pct / 100).quantize(CENTS) + (overtime * pct / 100).quantize(CENTS)
    return max(base + overtime + gratuity + _d(trip.extras_total), ZERO).quantize(CENTS)


def backfill(Reservation) -> int:
    """Returns how many trips changed."""
    changed = 0
    for trip in Reservation.objects.order_by("pk").iterator(chunk_size=500):
        price = _line_total(trip)
        if trip.price != price:
            trip.price = price
            trip.save(update_fields=["price"])
            changed += 1
    return changed


def forwards(apps, schema_editor):
    backfill(apps.get_model("reservations", "Reservation"))


class Migration(migrations.Migration):
    dependencies = [("reservations", "0045_reservation_price")]

    operations = [migrations.RunPython(forwards, migrations.RunPython.noop)]
