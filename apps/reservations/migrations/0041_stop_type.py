"""Stop types (APC-143). Every saved route gets its types from position: the first stop is
the Pickup, the last the Drop-off, the ones between are Stops. Reversing drops the column."""

from django.db import migrations, models


def backfill(apps, schema_editor):
    Stop = apps.get_model("reservations", "Stop")
    first_pk, last_pk = {}, {}
    for pk, reservation_id in Stop.objects.order_by("reservation_id", "sequence", "pk").values_list(
        "pk", "reservation_id"
    ):
        first_pk.setdefault(reservation_id, pk)
        last_pk[reservation_id] = pk
    pickups = list(first_pk.values())
    dropoffs = [pk for res, pk in last_pk.items() if pk != first_pk[res]]
    Stop.objects.filter(pk__in=pickups).update(stop_type="pickup")
    Stop.objects.filter(pk__in=dropoffs).update(stop_type="dropoff")


class Migration(migrations.Migration):
    dependencies = [("reservations", "0040_travel_garage_hours")]

    operations = [
        migrations.AddField(
            model_name="stop",
            name="stop_type",
            field=models.CharField(
                choices=[("pickup", "Pickup"), ("dropoff", "Drop-off"), ("stop", "Stop")],
                default="stop",
                max_length=8,
                verbose_name="type",
            ),
        ),
        migrations.RunPython(backfill, migrations.RunPython.noop),
    ]
