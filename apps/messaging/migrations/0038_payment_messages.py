"""Three customer messages about money moved without the customer there (go-live fix round,
2026-12-11): a receipt for an off-session card charge, a refund notice, and a notice that one
trip of the order was cancelled. Seeded switched off, in draft wording, until the client
signs them off.

A queued send now keeps what its event handed over (`TouchPoint.values`: the amount and
card), so a send held for quiet hours still says what happened then.

Backwards removes the three rows and any sends of theirs.
"""

from django.db import migrations, models

# The messages this migration seeds, frozen: later seed migrations own the keys they add.
KEYS = ("card_payment_receipt", "refund_notice", "trip_cancelled_customer")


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
    dependencies = [("messaging", "0037_order_cancelled_payment_status")]

    operations = [
        migrations.AddField(
            model_name="touchpoint",
            name="values",
            field=models.JSONField(blank=True, default=dict),
        ),
        migrations.RunPython(seed_rows, unseed_rows),
    ]
