import json

import pytest
from django.urls import reverse

from apps.accounts.factories import UserFactory
from apps.leads.factories import LeadFactory
from apps.reservations.drafts import DraftError, save_reservation_from_draft
from apps.reservations.factories import HourlyReservationFactory, TransferReservationFactory
from apps.reservations.models import Reservation

pytestmark = pytest.mark.django_db

TOO_MANY = "Transfers allow one extra stop. Switch the trip to Hourly to add more."
REMOVE_FIRST = "Remove extra stops first: a transfer allows one."


def _stops(count):
    return [{"address": f"Stop {i}"} for i in range(count)]


def _payload(trip_type="transfer", stops=3, **over):
    base = {
        "tripType": trip_type,
        "date": "2026-07-04",
        "time": "15:00",
        "pax": 4,
        "rate": 200,
        "hours": 1,
        "minHours": 0,
        "stops": _stops(stops),
    }
    base.update(over)
    return base


def _existing(factory, count):
    return factory(stops=[f"Old {i}" for i in range(count)])


def test_new_transfer_with_one_extra_stop_saves():
    lead = LeadFactory()
    res = save_reservation_from_draft(lead, _payload(stops=3))
    assert res.stops.count() == 3


def test_new_transfer_with_two_extra_stops_is_refused():
    lead = LeadFactory()
    with pytest.raises(DraftError, match=TOO_MANY):
        save_reservation_from_draft(lead, _payload(stops=4))
    assert not Reservation.objects.filter(lead=lead).exists()


def test_hourly_with_five_stops_saves():
    res = save_reservation_from_draft(LeadFactory(), _payload("hourly", stops=5))
    assert res.stops.count() == 5


def test_adding_a_second_extra_stop_to_a_transfer_is_refused():
    res = _existing(TransferReservationFactory, 3)
    with pytest.raises(DraftError, match=TOO_MANY):
        save_reservation_from_draft(res.lead, _payload(stops=4), instance=res)
    assert res.stops.count() == 3


def test_grandfathered_transfer_saves_when_no_stop_is_added():
    res = _existing(TransferReservationFactory, 5)
    save_reservation_from_draft(res.lead, _payload(stops=5, rate=250), instance=res)
    res.refresh_from_db()
    assert res.rate == 250
    assert res.stops.count() == 5


def test_grandfathered_transfer_can_remove_a_stop():
    res = _existing(TransferReservationFactory, 5)
    save_reservation_from_draft(res.lead, _payload(stops=4), instance=res)
    assert res.stops.count() == 4


def test_grandfathered_transfer_cannot_add_a_stop():
    res = _existing(TransferReservationFactory, 5)
    with pytest.raises(DraftError, match=TOO_MANY):
        save_reservation_from_draft(res.lead, _payload(stops=6), instance=res)
    assert res.stops.count() == 5


def test_hourly_to_transfer_with_two_extra_stops_is_refused():
    res = _existing(HourlyReservationFactory, 4)
    with pytest.raises(DraftError, match=REMOVE_FIRST):
        save_reservation_from_draft(res.lead, _payload("transfer", stops=4), instance=res)
    res.refresh_from_db()
    assert res.trip_type == Reservation.TripType.HOURLY


def test_hourly_to_transfer_with_one_extra_stop_saves():
    res = _existing(HourlyReservationFactory, 3)
    save_reservation_from_draft(res.lead, _payload("transfer", stops=3), instance=res)
    res.refresh_from_db()
    assert res.trip_type == Reservation.TripType.TRANSFER


def test_view_returns_400_with_the_message(client):
    client.force_login(UserFactory())
    lead = LeadFactory()
    resp = client.post(
        reverse("reservation_save"),
        data=json.dumps({**_payload(stops=4), "lead_id": lead.pk}),
        content_type="application/json",
    )
    assert resp.status_code == 400
    assert resp.content.decode() == TOO_MANY
    assert not lead.reservations.exists()


def test_a_failure_after_the_trip_row_saves_rolls_everything_back():
    from unittest import mock

    res = _existing(TransferReservationFactory, 3)
    with mock.patch("apps.reservations.pricing.replace_extras", side_effect=RuntimeError("boom")):
        with pytest.raises(RuntimeError):
            save_reservation_from_draft(res.lead, _payload(stops=2, rate=999), instance=res)
    res.refresh_from_db()
    assert res.rate != 999
    assert res.stops.count() == 3
