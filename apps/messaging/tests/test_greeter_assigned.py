"""Telling the customer who their greeter is (greeter add-on spec, "Telling the customer"):
the `{greeter_info}` field and the "Greeter assigned" row, which ships switched off in draft
wording. The row sends when a booked order's greeter first gets a person, and again only when
the name or mobile changes."""

from datetime import timedelta
from importlib import import_module

import pytest
from django.utils import timezone

from apps.leads.factories import LeadFactory
from apps.leads.models import Lead
from apps.messaging import defaults, fields, recipients, rules, sender
from apps.messaging.models import MessageTemplate, TouchPoint
from apps.reservations import greeters
from apps.reservations.factories import GreeterFactory, ReservationFactory
from apps.reservations.models import Greeter

pytestmark = pytest.mark.django_db

KEY = "greeter_assigned"


def _tomorrow():
    return timezone.localdate() + timedelta(days=1)


def _order(status=Lead.Status.BOOKED, **lead_kw):
    lead = LeadFactory(status=status, **lead_kw)
    trip = ReservationFactory(
        lead=lead,
        pickup_date=_tomorrow(),
        pickup_timezone="America/New_York",
        hours=1,
        min_hours=0,
        rate=100,
    )
    return lead, trip


def _row() -> MessageTemplate:
    row = MessageTemplate.objects.get(key=KEY)
    row.enabled = True
    row.save()
    return row


def _sent(lead):
    return TouchPoint.objects.filter(lead=lead, kind=KEY)


def _data(**over):
    return {"pricing": "fixed", "amount": "120", "firstName": "Ana", "lastName": "Diaz", **over}


def _trip_row(**over):
    row = {
        "pricing": "fixed",
        "amount": 100,
        "rate": 0,
        "hours": 0,
        "first_name": "Ana",
        "last_name": "Diaz",
        "email": "",
        "mobile": "",
        "notes": "",
    }
    return row | over


# --- the row -----------------------------------------------------------------------------


def test_the_row_ships_switched_off_for_the_driver_details_people():
    row = MessageTemplate.objects.get(key=KEY)

    assert row.enabled is False
    assert row.seeded is True
    assert row.trigger == KEY
    assert row.recipients == list(defaults.DEFAULTS["driver_released"].recipients)
    assert "{greeter_info}" in row.sms_body


def test_the_wording_is_marked_draft_in_the_defaults_source():
    import inspect

    source = inspect.getsource(import_module("apps.messaging.touchpoint_templates"))
    assert "DRAFT COPY" in source.split('"greeter_assigned": TouchPointTemplate')[0][-600:]


def test_the_seed_migration_runs_backwards_and_forwards():
    from django.apps import apps

    migration = import_module("apps.messaging.migrations.0039_greeter_assigned")
    migration.unseed_rows(apps, None)
    assert not MessageTemplate.objects.filter(key=KEY).exists()

    migration.seed_rows(apps, None)
    assert MessageTemplate.objects.get(key=KEY).enabled is False


# The seeded driver-details wording as it stood before the greeter add-on (sha256 of the
# subject, email body and text body joined by NUL): the field is not added to it unasked.
BASE_WORDING = {
    "driver_released": "7a5e28e6ff49ac063052fb7b155c0c56f4d8334fd0133b084b02c71bfabe7feb",
    "driver_updated": "2fa1da2c9b71a42d48d4770cedaf54dfe8d23dec6713494f9ed8a49cef982c7e",
}


def test_existing_driver_wording_is_untouched():
    import hashlib

    for key, digest in BASE_WORDING.items():
        row = MessageTemplate.objects.get(key=key)
        text = "\x00".join([row.subject, row.email_body, row.sms_body])
        assert hashlib.sha256(text.encode()).hexdigest() == digest, key


# --- the field ---------------------------------------------------------------------------


def test_the_field_is_offered_on_the_greeter_row_and_the_driver_details_rows_only():
    def offered(trigger):
        return {f.key for f in fields.fields_for(trigger, "customer")}

    for trigger in ("greeter_assigned", "pickup_dispatched", "driver_changed"):
        assert "greeter_info" in offered(trigger), trigger
    for trigger in ("pickup", "status_arrived", "order_confirmed"):
        assert "greeter_info" not in offered(trigger), trigger
    assert fields.FIELDS["greeter_info"].group == "Greeter"


def test_a_trips_own_greeter_is_its_info():
    lead, trip = _order()
    GreeterFactory(reservation=trip, mobile="+12025550142")

    assert rules.greeter_info(lead, trip) == "Ana Diaz · (202) 555-0142"


def test_an_unassigned_or_cancelled_greeter_is_blank():
    lead, trip = _order()
    unassigned = GreeterFactory(reservation=trip, first_name="", last_name="")
    assert rules.greeter_info(lead, trip) == ""

    unassigned.delete()
    GreeterFactory(
        order_level=True, lead=lead, service_date=trip.pickup_date, cancelled_at=timezone.now()
    )
    assert rules.greeter_info(lead, trip) == ""


def test_with_no_trip_greeter_the_order_greeters_on_the_pickup_date_are_joined():
    lead, trip = _order()
    GreeterFactory(
        order_level=True, lead=lead, service_date=trip.pickup_date, mobile="+12025550142"
    )
    GreeterFactory(
        order_level=True,
        lead=lead,
        service_date=trip.pickup_date,
        first_name="Bo",
        last_name="Lee",
        mobile="+12025550143",
    )
    GreeterFactory(order_level=True, lead=lead, service_date=trip.pickup_date + timedelta(days=3))

    assert rules.greeter_info(lead, trip) == "Ana Diaz · (202) 555-0142; Bo Lee · (202) 555-0143"


def test_a_driver_message_fills_the_field_only_when_its_wording_uses_it():
    lead, trip = _order()
    GreeterFactory(reservation=trip, mobile="+12025550142")
    row = MessageTemplate.objects.get(key="driver_released")
    tp = TouchPoint.objects.create(
        lead=lead, reservation=trip, message=row, kind=row.key, scheduled_for=timezone.now()
    )
    person = recipients.resolve(row, lead, trip)[0]

    assert sender.context(tp, row, person)["greeter_info"] == ""

    row.sms_body += " Greeter: {greeter_info}"
    assert sender.context(tp, row, person)["greeter_info"] == "Ana Diaz · (202) 555-0142"


# --- when it sends -----------------------------------------------------------------------


def test_a_booked_orders_first_person_sends_once():
    _row()
    lead, trip = _order()

    greeters.replace_trip_greeters(trip, [_trip_row(mobile="+12025550142")])

    (tp,) = _sent(lead)
    assert tp.values["greeter_info"] == "Ana Diaz · (202) 555-0142"
    assert tp.reservation_id is None


def test_saving_the_same_person_twice_sends_once():
    _row()
    lead, trip = _order()
    (g,) = greeters.replace_trip_greeters(trip, [_trip_row(mobile="+12025550142")])

    greeters.replace_trip_greeters(trip, [_trip_row(id=g.pk, mobile="+12025550142")])

    assert _sent(lead).count() == 1


def test_a_changed_name_or_mobile_sends_again():
    _row()
    lead, trip = _order()
    (g,) = greeters.replace_trip_greeters(trip, [_trip_row(mobile="+12025550142")])

    greeters.replace_trip_greeters(trip, [_trip_row(id=g.pk, mobile="+12025550199")])
    greeters.replace_trip_greeters(
        trip, [_trip_row(id=g.pk, mobile="+12025550199", first_name="Bea")]
    )

    assert _sent(lead).count() == 3


def test_notes_price_and_pay_edits_never_send():
    _row()
    lead, trip = _order()
    (g,) = greeters.replace_trip_greeters(trip, [_trip_row(mobile="+12025550142")])

    greeters.replace_trip_greeters(
        trip, [_trip_row(id=g.pk, mobile="+12025550142", notes="Door 4", amount=150)]
    )

    assert _sent(lead).count() == 1


def test_an_email_only_greeter_has_nobody_to_name():
    _row()
    lead, trip = _order()

    greeters.replace_trip_greeters(trip, [_trip_row(first_name="", last_name="", email="a@b.co")])

    assert not _sent(lead).exists()


def test_an_order_greeter_sends_on_add_and_on_a_person_change_only():
    _row()
    lead, trip = _order()

    g = greeters.add_order_greeter(lead, _data(mobile="+12025550142"))
    assert _sent(lead).count() == 1

    greeters.update_greeter(g, _data(mobile="+12025550142", notes="Hall B", amount="200"))
    assert _sent(lead).count() == 1

    greeters.update_greeter(g, _data(mobile="+12025550177"))
    assert _sent(lead).count() == 2


def test_an_order_greeter_set_a_person_later_sends_then():
    _row()
    lead, trip = _order()
    g = greeters.add_order_greeter(lead, _data(firstName="", lastName=""))
    assert not _sent(lead).exists()

    greeters.update_greeter(g, _data(mobile="+12025550142"))

    assert _sent(lead).count() == 1


@pytest.mark.parametrize("status", [Lead.Status.NEW, Lead.Status.QUOTED, Lead.Status.ENGAGED])
def test_an_unbooked_order_never_sends(status):
    _row()
    lead, trip = _order(status=status)

    greeters.replace_trip_greeters(trip, [_trip_row(mobile="+12025550142")])
    greeters.add_order_greeter(lead, _data())

    assert not _sent(lead).exists()


def test_a_history_order_never_sends():
    _row()
    lead, trip = _order(imported_history=True)

    greeters.replace_trip_greeters(trip, [_trip_row(mobile="+12025550142")])

    assert not _sent(lead).exists()


def test_a_greeter_whose_trip_date_has_passed_never_sends():
    _row()
    lead, trip = _order()
    trip.pickup_date = timezone.localdate() - timedelta(days=2)
    trip.save()

    greeters.replace_trip_greeters(trip, [_trip_row(mobile="+12025550142")])

    assert not _sent(lead).exists()


def test_an_order_greeter_whose_date_has_passed_never_sends():
    _row()
    lead, trip = _order()
    g = greeters.add_order_greeter(lead, _data(firstName="", lastName=""))

    greeters.update_greeter(
        g, _data(mobile="+12025550142", serviceDate=str(timezone.localdate() - timedelta(days=2)))
    )

    assert not _sent(lead).exists()


def test_the_row_switched_off_queues_nothing():
    lead, trip = _order()

    greeters.replace_trip_greeters(trip, [_trip_row(mobile="+12025550142")])

    assert not _sent(lead).exists()


# --- fix round 1 -------------------------------------------------------------------------


def test_a_stale_instance_second_save_sends_nothing():
    _row()
    lead, trip = _order()
    g = greeters.add_order_greeter(lead, _data(firstName="", lastName=""))
    stale = Greeter.objects.get(pk=g.pk)
    greeters.update_greeter(g, _data(mobile="+12025550142"))

    greeters.update_greeter(stale, _data(mobile="+12025550142"))

    assert _sent(lead).count() == 1


def test_an_identical_announce_twice_creates_one_touchpoint():
    _row()
    lead, trip = _order()
    g = GreeterFactory(reservation=trip, mobile="+12025550142")

    greeters.announce(g, None)
    greeters.announce(g, None)

    assert _sent(lead).count() == 1


def test_a_change_and_back_is_told_each_time():
    _row()
    lead, trip = _order()
    g = greeters.add_order_greeter(lead, _data(mobile="+12025550142"))
    greeters.update_greeter(g, _data(mobile="+12025550199"))
    greeters.update_greeter(g, _data(mobile="+12025550142"))

    assert _sent(lead).count() == 3


def test_removing_and_re_adding_the_same_person_in_one_save_is_not_news():
    _row()
    lead, trip = _order()
    greeters.replace_trip_greeters(trip, [_trip_row(mobile="+12025550142")])

    greeters.replace_trip_greeters(trip, [_trip_row(mobile="+12025550142")])

    assert _sent(lead).count() == 1
    assert Greeter.objects.filter(reservation=trip).count() == 1


def test_a_different_person_in_a_row_without_an_id_is_news():
    _row()
    lead, trip = _order()
    greeters.replace_trip_greeters(trip, [_trip_row(mobile="+12025550142")])

    greeters.replace_trip_greeters(trip, [_trip_row(first_name="Bea", mobile="+12025550142")])

    assert _sent(lead).count() == 2


def test_a_gnet_farm_in_order_never_sends():
    from apps.dispatch.factories import FarmInRequestFactory

    _row()
    req = FarmInRequestFactory()
    lead = req.lead
    lead.status = Lead.Status.BOOKED
    lead.save()
    trip = ReservationFactory(lead=lead, pickup_date=_tomorrow(), hours=1, min_hours=0, rate=100)

    greeters.replace_trip_greeters(trip, [_trip_row(mobile="+12025550142")])

    assert not _sent(lead).exists()


def _render(tp, row):
    from apps.messaging.touchpoint_templates import render

    person = recipients.resolve(row, tp.lead, tp.reservation)[0]
    ctx = sender.context(tp, row, person)
    return {
        "subject": render(row.subject, ctx),
        "email": render(row.email_body, ctx),
        "sms": render(row.sms_body, ctx),
    }


def test_the_greeter_message_renders_with_the_person_in_both_channels():
    row = _row()
    lead, trip = _order()
    greeters.replace_trip_greeters(trip, [_trip_row(mobile="+12025550142")])
    (tp,) = _sent(lead)

    out = _render(tp, row)

    assert "Ana Diaz · (202) 555-0142" in out["email"]
    assert "Ana Diaz · (202) 555-0142" in out["sms"]
    assert "{" not in out["email"] + out["sms"] + out["subject"]


def test_a_driver_details_message_on_the_same_order_names_the_greeter_when_worded_to():
    _row()
    lead, trip = _order()
    greeters.replace_trip_greeters(trip, [_trip_row(mobile="+12025550142")])
    driver = MessageTemplate.objects.get(key="driver_released")
    driver.sms_body += " Your greeter: {greeter_info}"
    tp = TouchPoint.objects.create(
        lead=lead, reservation=trip, message=driver, kind=driver.key, scheduled_for=timezone.now()
    )

    out = _render(tp, driver)

    assert out["sms"].endswith("Your greeter: Ana Diaz · (202) 555-0142")
