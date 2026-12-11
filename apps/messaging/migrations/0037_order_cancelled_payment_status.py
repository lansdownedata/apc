"""The Order cancelled message told every customer "You have NOT been charged", including
one whose booked order had just been refunded. The sentence is now the `{payment_status}`
field, worded from the order's own charges and refunds when the message goes.

A database that already holds the message keeps its wording, so this swaps the old sentence
for the field wherever it still stands word for word, in a message on the Order cancelled
trigger (the only one that fills the field). The rest of the message is left as the client
wrote it, and a message whose sentence was reworded is left alone entirely. Both sentences
are frozen here.
"""

from django.db import migrations

TRIGGER = "order_cancelled"
FIELD = "{payment_status}"
OLD_SMS = "You have NOT been charged; the hold on your card is gone."
OLD_EMAIL = (
    "**You have not been charged.** The hold placed on your card has been released "
    "and nothing was taken; there's nothing for you to cancel or dispute."
)


def _swap(apps, sms: tuple[str, str], email: tuple[str, str]) -> None:
    MessageTemplate = apps.get_model("messaging", "MessageTemplate")
    for row in MessageTemplate.objects.filter(trigger=TRIGGER):
        changed = []
        for name, (was, now) in (("sms_body", sms), ("email_body", email)):
            text = getattr(row, name) or ""
            if was in text:
                setattr(row, name, text.replace(was, now))
                changed.append(name)
        if changed:
            row.save(update_fields=changed)


def forwards(apps, schema_editor):
    _swap(apps, (OLD_SMS, FIELD), (OLD_EMAIL, FIELD))


def backwards(apps, schema_editor):
    _swap(apps, (FIELD, OLD_SMS), (FIELD, OLD_EMAIL))


class Migration(migrations.Migration):
    dependencies = [("messaging", "0036_customer_invite_past_trips_wording")]

    operations = [migrations.RunPython(forwards, backwards)]
