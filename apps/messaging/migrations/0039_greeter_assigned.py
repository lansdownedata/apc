"""The "Greeter assigned" customer message (greeter add-on, 2026-12-12), seeded switched off
in draft wording until the client supplies the copy. It tells a booked order's customer who
their greeter is.

Backwards removes the row and any sends of it.
"""

from django.db import migrations

# The message this migration seeds, frozen: later seed migrations own the keys they add.
KEYS = ("greeter_assigned",)


def seed_rows(apps, schema_editor):
    from apps.messaging import defaults

    defaults.seed(apps, keys=KEYS)


def unseed_rows(apps, schema_editor):
    MessageTemplate = apps.get_model("messaging", "MessageTemplate")
    TouchPoint = apps.get_model("messaging", "TouchPoint")
    Delivery = apps.get_model("messaging", "Delivery")
    rows = MessageTemplate.objects.filter(key__in=KEYS)
    Delivery.objects.filter(message__in=rows).delete()
    TouchPoint.objects.filter(message__in=rows).delete()
    rows.delete()


class Migration(migrations.Migration):
    dependencies = [("messaging", "0038_payment_messages")]

    operations = [migrations.RunPython(seed_rows, unseed_rows)]
