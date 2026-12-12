"""Three customer messages about money moved without the customer present (go-live fix round,
task 8): a receipt for an off-session card charge, a refund notice, and a trip-cancelled
notice for one trip of a larger order. All three ship switched off, in draft wording.

The emit points (the balance run, Charge card, the order console's refund, Cancel & refund)
are tested in `apps/payments/tests/test_payment_messages.py`; this file holds the rows, their
wording rules and the Settings page.
"""

import json
from datetime import timedelta
from decimal import Decimal
from importlib import import_module

import pytest
from django.urls import reverse
from django.utils import timezone

from apps.accounts.factories import UserFactory
from apps.accounts.models import User
from apps.contacts.factories import ContactFactory
from apps.leads.factories import LeadFactory
from apps.leads.models import Lead
from apps.messaging import defaults, editor, events, fields, rules, triggers
from apps.messaging.models import MessageTemplate, TouchPoint
from apps.payments import ledger
from apps.payments.factories import PaymentPlanFactory
from apps.payments.models import Charge, JournalEntry
from apps.reservations.factories import TransferReservationFactory
from apps.reservations.models import Reservation

pytestmark = pytest.mark.django_db

KEYS = ("card_payment_receipt", "refund_notice", "trip_cancelled_customer")
TRIGGERS = {
    "card_payment_receipt": "card_charged",
    "refund_notice": "refund_issued",
    "trip_cancelled_customer": "trip_cancelled",
}
WAIT = "Please allow 5–10 business days for it to appear on your statement."


def _booked(collected: str | None = None):
    contact = ContactFactory(name="Dana Whitfield", email="dana@example.com", phone="5551234567")
    lead = LeadFactory(contact=contact, status=Lead.Status.BOOKED)
    when = timezone.now() + timedelta(days=10)
    trip = TransferReservationFactory(
        lead=lead, rate=Decimal("600.00"), pickup_date=when.date(), pickup_time=when.time()
    )
    plan = PaymentPlanFactory(lead=lead, quote_total=Decimal("600.00"))
    if collected:
        plan.charges.create(
            kind=Charge.Kind.DEPOSIT,
            amount=Decimal(collected),
            status=Charge.Status.SUCCEEDED,
            stripe_payment_intent_id=f"pi_dep_{plan.pk}",
            idempotency_key=f"seed-dep-{plan.pk}",
        )
        ledger.post_capture(
            lead=lead,
            amount=Decimal(collected),
            kind=JournalEntry.Kind.DEPOSIT_CAPTURED,
            idempotency_key=f"cap-dep-{plan.pk}",
        )
    return lead, trip


# --- the rows ---------------------------------------------------------------------------


def test_new_rows_ship_switched_off():
    rows = {r.key: r for r in MessageTemplate.objects.filter(key__in=KEYS)}

    assert set(rows) == set(KEYS)
    for key, row in rows.items():
        assert row.enabled is False, key
        assert row.seeded is True
        assert row.trigger == TRIGGERS[key]
        assert row.audience == MessageTemplate.Audience.CUSTOMER
        assert row.recipients == ["booking_contact"]
        assert row.channels == ("sms", "email")
        assert row.offset == timedelta(0)


def test_the_seed_migration_runs_backwards_and_forwards():
    from django.apps import apps

    migration = import_module("apps.messaging.migrations.0038_payment_messages")
    migration.unseed_rows(apps, None)
    assert not MessageTemplate.objects.filter(key__in=KEYS).exists()

    migration.seed_rows(apps, None)
    assert MessageTemplate.objects.filter(key__in=KEYS, enabled=False).count() == 3


def test_the_two_new_triggers_are_order_level_events_for_people():
    for key in ("card_charged", "refund_issued"):
        trigger = triggers.get(key)
        assert (trigger.kind, trigger.level) == ("event", "order")
        assert "customer" in trigger.audiences


def test_each_row_offers_its_own_fields():
    def offered(key):
        row = defaults.ORIGINALS[key]
        return {f.key for f in fields.fields_for(row.trigger, row.audience, key)}

    assert {"amount_charged", "card_label", "charged_on", "payment_for"} <= offered(
        "card_payment_receipt"
    )
    assert {"amount_refunded", "card_label"} <= offered("refund_notice")
    assert "trip_payment_status" in offered("trip_cancelled_customer")
    assert "amount_charged" not in offered("refund_notice")


def test_an_affiliate_message_on_trip_cancelled_is_not_offered_the_customers_money():
    keys = {f.key for f in fields.fields_for("trip_cancelled", "affiliate")}
    assert "trip_payment_status" not in keys


def test_every_seeded_wording_passes_the_editors_check():
    for key in KEYS:
        row = MessageTemplate.objects.get(key=key)
        data = {
            "trigger": row.trigger,
            "audience": row.audience,
            "send_sms": row.send_sms,
            "send_email": row.send_email,
            "subject": row.subject,
            "email_body": row.email_body,
            "sms_body": row.sms_body,
            "recipients": row.recipients,
            "staff_emails": row.staff_emails,
            "timing_direction": row.timing_direction,
            "key": row.key,
            "seeded": True,
        }
        assert fields.validate(data) == {}, key


# --- the trip's money sentence ------------------------------------------------------------


def _cancelled(trip, refund: str = "0.00") -> Reservation:
    trip.trip_status = Reservation.TripStatus.CANCELLED
    trip.cancel_refund = Decimal(refund)
    trip.save(update_fields=["trip_status", "cancel_refund", "updated_at"])
    return trip


def test_a_refunded_trip_says_how_much_went_back_to_the_card():
    lead, trip = _booked(collected="600.00")
    said = rules.trip_payment_status(lead, _cancelled(trip, "300.00"))
    assert said == f"We've refunded $300.00 to your card. {WAIT}"


def test_a_trip_on_an_order_that_never_took_money_says_not_charged():
    lead, trip = _booked()
    said = rules.trip_payment_status(lead, _cancelled(trip))
    assert said == "You have not been charged for this trip."


def test_a_trip_whose_money_was_kept_never_says_not_charged():
    lead, trip = _booked(collected="300.00")
    said = rules.trip_payment_status(lead, _cancelled(trip))
    assert said == "No refund was made for this trip; what you have paid stays on your booking."


def test_a_trip_on_an_order_refunded_in_full_never_says_its_money_stays():
    """Money collected and all refunded since: nothing is kept on the booking."""
    lead, trip = _booked(collected="600.00")
    lead.payment.charges.create(
        kind=Charge.Kind.REFUND,
        amount=Decimal("600.00"),
        status=Charge.Status.SUCCEEDED,
        idempotency_key=f"seed-refund-{lead.pk}",
    )
    said = rules.trip_payment_status(lead, _cancelled(trip))
    assert "stays on your booking" not in said
    assert said == "You have not been charged for this trip."


def test_a_trip_on_an_order_billed_to_an_account_says_so():
    from apps.billing.factories import AccountGroupFactory

    lead, trip = _booked()
    lead.billing_group = AccountGroupFactory(account__contact=lead.contact)
    lead.save(update_fields=["billing_group"])
    said = rules.trip_payment_status(lead, _cancelled(trip))
    assert said == "This order is billed to your account; no card was charged."


# --- the customer's trip-cancelled notice's own rules --------------------------------------


def _check(lead, trip):
    row = MessageTemplate.objects.get(key="trip_cancelled_customer")
    row.enabled = True
    tp = TouchPoint(lead=lead, reservation=trip, message=row, kind=row.key)
    return rules.check(tp, row, master=True)


def test_a_plainly_cancelled_trip_on_a_booked_order_is_told():
    lead, trip = _booked(collected="600.00")
    assert _check(lead, _cancelled(trip, "300.00")) == rules.SEND


@pytest.mark.parametrize(
    "status", [Reservation.TripStatus.NO_SHOW, Reservation.TripStatus.LATE_CANCEL]
)
def test_a_no_show_or_late_cancel_is_never_told_it_was_cancelled(status):
    lead, trip = _booked(collected="600.00")
    trip.trip_status = status
    trip.save(update_fields=["trip_status", "updated_at"])
    verdict, _reason = _check(lead, trip)
    assert verdict == "skip"


def test_a_trip_of_a_wholly_cancelled_order_is_left_to_order_cancelled():
    lead, trip = _booked(collected="600.00")
    _cancelled(trip, "600.00")
    lead.status = Lead.Status.LOST
    lead.save(update_fields=["status", "updated_at"])
    verdict, _reason = _check(lead, trip)
    assert verdict == "skip"


# --- the event's values, kept on the queued row ---------------------------------------------


def test_an_event_keeps_its_values_on_the_queued_row(settings):
    lead, _trip = _booked()
    MessageTemplate.objects.filter(key="card_payment_receipt").update(enabled=True)
    settings.TOUCHPOINTS_ENABLED = False  # queued, not sent

    values = {"amount_charged": "$10.00", "card_label": "Visa ending 4242"}
    (tp,) = events.emit("card_charged", lead, values=values)

    tp.refresh_from_db()
    assert tp.values == values


def test_a_second_charge_is_a_second_message(settings):
    lead, _trip = _booked()
    MessageTemplate.objects.filter(key__in=KEYS).update(enabled=True)
    settings.TOUCHPOINTS_ENABLED = False

    events.emit("card_charged", lead, values={"amount_charged": "$10.00"})
    events.emit("card_charged", lead, values={"amount_charged": "$20.00"})
    events.emit("refund_issued", lead, values={"amount_refunded": "$5.00"})
    events.emit("refund_issued", lead, values={"amount_refunded": "$6.00"})

    kinds = list(TouchPoint.objects.filter(lead=lead).values_list("kind", flat=True))
    assert kinds.count("card_payment_receipt") == 2
    assert kinds.count("refund_notice") == 2


def test_imported_history_order_sends_nothing(settings):
    lead, trip = _booked()
    lead.imported_history = True
    lead.save(update_fields=["imported_history", "updated_at"])
    MessageTemplate.objects.filter(key__in=KEYS).update(enabled=True)

    assert events.emit("card_charged", lead, values={"amount_charged": "$1.00"}) == []
    assert events.emit("refund_issued", lead, values={"amount_refunded": "$1.00"}) == []
    assert events.emit("trip_cancelled", lead, _cancelled(trip)) == []
    assert not TouchPoint.objects.filter(lead=lead).exists()


# --- Settings -> Messages ------------------------------------------------------------------


def _owner_admin():
    return UserFactory(role=User.Role.OWNER_ADMIN)


def test_settings_lists_the_three_rows(client):
    client.force_login(_owner_admin())
    page = client.get(reverse("messages")).content.decode()
    for name in ("Card payment receipt", "Refund notice", "Trip cancelled (customer)"):
        assert name in page


@pytest.mark.parametrize("key", KEYS)
def test_the_sample_preview_fills_every_field(key):
    rendered = editor.preview(MessageTemplate.objects.get(key=key), None)
    for text in (rendered["sms"], rendered["email"]):
        assert text and "{" not in text


def test_the_previews_read_as_sent():
    receipt = editor.preview(MessageTemplate.objects.get(key="card_payment_receipt"), None)
    refund = editor.preview(MessageTemplate.objects.get(key="refund_notice"), None)
    assert "$780.50" in receipt["email"] and "Visa ending 4242" in receipt["email"]
    assert "$50.00" in refund["email"] and WAIT in refund["email"]


@pytest.mark.parametrize("key", KEYS)
def test_the_preview_against_an_order_renders(client, key):
    lead, _trip = _booked(collected="600.00")
    row = MessageTemplate.objects.get(key=key)
    client.force_login(_owner_admin())
    data = {
        "name": row.name,
        "section": row.section,
        "audience": row.audience,
        "trigger": row.trigger,
        "timing_amount": row.timing_amount,
        "timing_unit": row.timing_unit,
        "timing_direction": row.timing_direction,
        "subject": row.subject,
        "email_body": row.email_body,
        "sms_body": row.sms_body,
        "recipients": list(row.recipients),
        "staff_emails": [],
        "send_sms": "on",
        "send_email": "on",
        "lead": lead.pk,
    }
    resp = client.post(reverse("message_preview", args=[key]), data)

    body = json.loads(resp.content)
    assert body["ok"] is True, body
    assert "Dana" in body["sms"] and lead.quote_no in body["email"]
    assert "{" not in body["sms"] + body["email"]
