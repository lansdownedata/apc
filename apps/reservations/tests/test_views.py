import json
from decimal import Decimal

import pytest
from django.urls import reverse

from apps.accounts.factories import UserFactory
from apps.addresses.factories import AirportFactory
from apps.leads.factories import LeadFactory, ServiceTypeFactory
from apps.leads.models import Lead
from apps.reservations import groups
from apps.reservations.factories import TransferReservationFactory
from apps.reservations.models import Reservation, Stop

pytestmark = pytest.mark.django_db


def _draft(lead, **over):
    base = {
        "lead_id": lead.pk,
        "tripType": "transfer",
        "date": "2026-07-04",
        "time": "15:00",
        "vehicle": "",
        "pax": 2,
        "rate": 200,
        "hours": 1,
        "minHours": 0,
        "stops": [{"address": "A"}, {"address": "B"}],
    }
    base.update(over)
    return base


def _post(client, payload):
    return client.post(
        reverse("reservation_save"),
        data=json.dumps(payload),
        content_type="application/json",
    )


def test_save_creates_transfer(client):
    lead = LeadFactory()
    client.force_login(UserFactory())
    resp = _post(client, _draft(lead))
    assert resp.status_code == 302
    res = lead.reservations.get()
    assert res.line_total == Decimal("200.00")
    assert res.stops.count() == 2


def test_save_creates_hourly_with_minimum(client):
    lead = LeadFactory()
    client.force_login(UserFactory())
    _post(client, _draft(lead, tripType="hourly", rate=295, hours=0, minHours=5))
    assert lead.reservations.get().line_total == Decimal("1475.00")


def test_save_updates_existing(client):
    res = TransferReservationFactory(service_type=ServiceTypeFactory(name="Old Service"))
    client.force_login(UserFactory())
    new_service = ServiceTypeFactory(name="New Service")
    _post(client, _draft(res.lead, id=res.pk, serviceType=new_service.pk, rate=200))
    res.refresh_from_db()
    assert res.service_type == new_service
    assert res.lead.reservations.count() == 1


def test_editing_booked_lead_keeps_status_booked(client):
    res = TransferReservationFactory(lead=LeadFactory(status=Lead.Status.BOOKED))
    client.force_login(UserFactory())
    _post(client, _draft(res.lead, id=res.pk, rate=999))
    res.lead.refresh_from_db()
    assert res.lead.status == Lead.Status.BOOKED


def test_save_rejects_malformed_json(client):
    client.force_login(UserFactory())
    resp = client.post(reverse("reservation_save"), data="{bad", content_type="application/json")
    assert resp.status_code == 400


def test_save_rejects_negative_amount(client):
    lead = LeadFactory()
    client.force_login(UserFactory())
    resp = _post(client, _draft(lead, rate=-1))
    assert resp.status_code == 400


def test_save_requires_login(client):
    lead = LeadFactory()
    resp = _post(client, _draft(lead))
    assert resp.status_code == 302


def test_duplicate_clones_reservation_and_stops(client):
    wedding = ServiceTypeFactory(name="Wedding Transportation")
    res = TransferReservationFactory(service_type=wedding, la_reservation_id="LA-1")
    Stop.objects.filter(reservation=res).delete()
    Stop.objects.create(reservation=res, sequence=0, address="A")
    Stop.objects.create(reservation=res, sequence=1, address="B", note="wait")
    client.force_login(UserFactory())
    resp = client.post(reverse("reservation_duplicate", args=[res.pk]))
    assert resp.status_code == 302
    clone = res.lead.reservations.exclude(pk=res.pk).get()
    assert clone.service_type == wedding  # the copy keeps the same catalog entry
    assert clone.la_reservation_id == ""
    assert [s.address for s in clone.ordered_stops] == ["A", "B"]
    assert clone.ordered_stops[1].note == "wait"


def test_duplicate_count_makes_n_independent_copies(client):
    res = TransferReservationFactory()
    Stop.objects.filter(reservation=res).delete()
    Stop.objects.create(reservation=res, sequence=0, address="A")
    Stop.objects.create(reservation=res, sequence=1, address="B", note="wait")
    client.force_login(UserFactory())

    resp = client.post(reverse("reservation_duplicate", args=[res.pk]), {"count": 4})

    assert resp.status_code == 302
    clones = list(res.lead.reservations.exclude(pk=res.pk).order_by("sort_order"))
    assert len(clones) == 4
    assert len({c.pk for c in clones}) == 4  # four distinct rows
    orders = [c.sort_order for c in clones]
    assert orders == sorted(orders) and len(set(orders)) == 4  # sequential, no collision
    for clone in clones:
        assert [s.address for s in clone.ordered_stops] == ["A", "B"]
        assert clone.ordered_stops[1].note == "wait"  # each got its own stop set


def test_duplicate_without_count_makes_one_copy(client):
    res = TransferReservationFactory()
    client.force_login(UserFactory())
    client.post(reverse("reservation_duplicate", args=[res.pk]))
    assert res.lead.reservations.exclude(pk=res.pk).count() == 1


def test_duplicate_count_is_capped(client):
    from apps.reservations.views import DUPLICATE_MAX

    res = TransferReservationFactory()
    client.force_login(UserFactory())
    client.post(reverse("reservation_duplicate", args=[res.pk]), {"count": 999})
    assert res.lead.reservations.exclude(pk=res.pk).count() == DUPLICATE_MAX


def test_duplicate_count_falls_back_to_one_for_bad_values(client):
    res = TransferReservationFactory()
    client.force_login(UserFactory())
    for bad in ("0", "-3", "abc", "", "2.5"):
        client.post(reverse("reservation_duplicate", args=[res.pk]), {"count": bad})
    assert res.lead.reservations.exclude(pk=res.pk).count() == 5  # one per request


def test_duplicate_carries_coordinates_airport_and_timezone(client):
    lax = AirportFactory(iata="LAX", timezone="America/Los_Angeles")
    res = TransferReservationFactory(pickup_timezone="America/Los_Angeles")
    Stop.objects.filter(reservation=res).delete()
    Stop.objects.create(
        reservation=res,
        sequence=0,
        address="LAX",
        latitude=Decimal("33.941600"),
        longitude=Decimal("-118.408500"),
        airport=lax,
        note="curb",
    )
    Stop.objects.create(reservation=res, sequence=1, address="Hotel")
    client.force_login(UserFactory())
    client.post(reverse("reservation_duplicate", args=[res.pk]))
    clone = res.lead.reservations.exclude(pk=res.pk).get()
    pickup = clone.stops.order_by("sequence").first()
    assert pickup.latitude == Decimal("33.941600")
    assert pickup.longitude == Decimal("-118.408500")
    assert pickup.airport_id == lax.pk
    assert clone.pickup_timezone == "America/Los_Angeles"


def test_delete_removes_reservation_and_stops(client):
    res = TransferReservationFactory()
    client.force_login(UserFactory())
    resp = client.post(reverse("reservation_delete", args=[res.pk]))
    assert resp.status_code == 302
    assert not Reservation.objects.filter(pk=res.pk).exists()
    assert not Stop.objects.filter(reservation_id=res.pk).exists()


def test_delete_withdraws_affiliate_coverage_first(client, monkeypatch):
    """A deleted trip must not leave an affiliate holding coverage nobody can withdraw —
    no screen lists assignments by vendor. The Assignment row goes with the trip (CASCADE),
    so the withdrawal is observed at the service door it has to pass through."""
    from apps.dispatch import services as dispatch_services
    from apps.dispatch.models import Assignment
    from apps.vendors.factories import VendorFactory

    res = TransferReservationFactory(lead=LeadFactory(status=Lead.Status.BOOKED))
    dispatch_services.send_offer(res, VendorFactory(), payout=Decimal("100.00"))
    released = []
    real = dispatch_services.release_trips

    def spy(reservations, *, note):
        withdrawn = real(reservations, note=note)
        released.extend((a.status, a.note) for a in withdrawn)
        return withdrawn

    monkeypatch.setattr(dispatch_services, "release_trips", spy)
    client.force_login(UserFactory())
    client.post(reverse("reservation_delete", args=[res.pk]))

    assert released == [(Assignment.Status.WITHDRAWN, "Trip removed")]
    assert not Assignment.objects.filter(reservation_id=res.pk).exists()


def test_duplicate_requires_login(client):
    res = TransferReservationFactory()
    resp = client.post(reverse("reservation_duplicate", args=[res.pk]))
    assert resp.status_code == 302
    assert "/login" in resp.url


def test_duplicate_carries_stop_names_times_and_flight_info(client):
    """APC-14 moved the clone into `groups.clone_reservation` — a copy is now the whole
    stop, not just its address. A duplicated airport run that lost its flight is wrong."""
    from datetime import time

    from apps.addresses.factories import AirlineFactory

    iad = AirportFactory(iata="IAD", timezone="America/New_York")
    res = TransferReservationFactory()
    Stop.objects.filter(reservation=res).delete()
    Stop.objects.create(
        reservation=res,
        sequence=0,
        address="IAD",
        name="Dulles curbside",
        scheduled_time=time(14, 30),
        airport=iad,
        airline=AirlineFactory(iata="UA"),
        flight_number="123",
        flight_direction=Stop.FlightDirection.ARRIVAL,
    )
    Stop.objects.create(reservation=res, sequence=1, address="Hotel")
    client.force_login(UserFactory())

    client.post(reverse("reservation_duplicate", args=[res.pk]))

    pickup = res.lead.reservations.exclude(pk=res.pk).get().stops.order_by("sequence").first()
    assert pickup.name == "Dulles curbside"
    assert pickup.scheduled_time == time(14, 30)
    assert pickup.airport_id == iad.pk
    assert pickup.flight_number == "123"
    assert pickup.flight_direction == Stop.FlightDirection.ARRIVAL


def test_duplicate_leaves_the_copies_unlinked(client):
    """Duplicate is APC-13's independent copy — linkage is what the quantity field does."""
    res = TransferReservationFactory()
    client.force_login(UserFactory())

    client.post(reverse("reservation_duplicate", args=[res.pk]), {"count": 3})

    assert set(res.lead.reservations.values_list("group_key", flat=True)) == {None}


# --- APC-14: quantity + apply-to-all on the editor save path ---------------------------


def _grouped(lead):
    return lead.reservations.exclude(group_key=None)


def test_saving_with_a_quantity_creates_a_linked_set(client):
    lead = LeadFactory()
    client.force_login(UserFactory())

    _post(client, _draft(lead, quantity=4))

    assert lead.reservations.count() == 4
    assert len(set(_grouped(lead).values_list("group_key", flat=True))) == 1


def test_saving_with_a_quantity_of_one_leaves_the_trip_ungrouped(client):
    lead = LeadFactory()
    client.force_login(UserFactory())

    _post(client, _draft(lead, quantity=1))

    assert lead.reservations.count() == 1
    assert lead.reservations.get().group_key is None


def test_a_draft_with_no_quantity_never_resizes_the_set(client):
    """An older payload, or one from a surface with no quantity control, must not
    silently collapse a set of four to one."""
    res = TransferReservationFactory()
    groups.set_group_size(res, 4)
    client.force_login(UserFactory())

    _post(client, _draft(res.lead, id=res.pk))

    assert res.lead.reservations.count() == 4


def test_an_unparseable_quantity_leaves_the_set_alone(client):
    res = TransferReservationFactory()
    groups.set_group_size(res, 3)
    client.force_login(UserFactory())

    for bad in ("", "abc", None, "2.5", 0, -4):
        _post(client, _draft(res.lead, id=res.pk, quantity=bad))

    assert res.lead.reservations.count() == 3


def test_raising_the_quantity_on_a_saved_trip_grows_its_set(client):
    res = TransferReservationFactory()
    groups.set_group_size(res, 2)
    res.refresh_from_db()
    key = res.group_key
    client.force_login(UserFactory())

    _post(client, _draft(res.lead, id=res.pk, quantity=5))

    assert res.lead.reservations.filter(group_key=key).count() == 5


def test_lowering_the_quantity_on_a_saved_trip_shrinks_its_set(client):
    res = TransferReservationFactory()
    groups.set_group_size(res, 5)
    client.force_login(UserFactory())

    _post(client, _draft(res.lead, id=res.pk, quantity=2))

    assert res.lead.reservations.count() == 2


def test_apply_to_group_fans_the_edit_out_to_the_siblings(client):
    res = TransferReservationFactory(passengers=2)
    groups.set_group_size(res, 3)
    client.force_login(UserFactory())

    _post(client, _draft(res.lead, id=res.pk, pax=48, applyToGroup=True))

    assert list(res.lead.reservations.values_list("passengers", flat=True)) == [48, 48, 48]


def test_a_plain_save_leaves_the_siblings_alone(client):
    res = TransferReservationFactory(passengers=2)
    groups.set_group_size(res, 3)
    client.force_login(UserFactory())

    _post(client, _draft(res.lead, id=res.pk, pax=48))

    assert sorted(res.lead.reservations.values_list("passengers", flat=True)) == [2, 2, 48]


def test_apply_to_group_flags_every_la_synced_sibling_as_stale(client):
    from apps.notifications.models import Notification

    res = TransferReservationFactory()
    groups.set_group_size(res, 3)
    synced = res.lead.reservations.exclude(pk=res.pk).first()
    synced.la_reservation_id = "LA-7"
    synced.save(update_fields=["la_reservation_id"])
    client.force_login(UserFactory())

    _post(client, _draft(res.lead, id=res.pk, pax=9, applyToGroup=True))

    alerts = Notification.objects.filter(lead=res.lead, kind=Notification.Kind.LA_CHANGED)
    assert [str(synced.pk) in a.detail for a in alerts] == [True]


def test_group_delete_removes_the_whole_set(client):
    lead = LeadFactory()
    doomed = TransferReservationFactory(lead=lead)
    keep = TransferReservationFactory(lead=lead)
    groups.set_group_size(doomed, 4)
    client.force_login(UserFactory())

    resp = client.post(reverse("reservation_group_delete", args=[doomed.pk]))

    assert resp.status_code == 302
    assert [r.pk for r in lead.reservations.all()] == [keep.pk]


def test_group_delete_requires_login(client):
    res = TransferReservationFactory()
    resp = client.post(reverse("reservation_group_delete", args=[res.pk]))
    assert resp.status_code == 302
    assert "/login" in resp.url


def _booked_trip():
    return TransferReservationFactory(lead=LeadFactory(status=Lead.Status.BOOKED))


def test_duplicate_on_a_booked_order_schedules_the_new_trips_messages_and_tasks(client):
    """As the editor's save and Copy to dates do: a trip added to a booked order gets its
    service-date messages and its checklist."""
    from unittest.mock import patch

    res = _booked_trip()
    client.force_login(UserFactory())
    with (
        patch("apps.messaging.events.schedule_dates") as schedule,
        patch("apps.tasks.services.ensure_tasks") as ensure,
    ):
        client.post(reverse("reservation_duplicate", args=[res.pk]), {"count": 2})
    assert res.lead.reservations.count() == 3
    schedule.assert_called_once()
    assert schedule.call_args.args[0].pk == res.lead_id
    ensure.assert_called_once()


def test_duplicate_on_an_unbooked_order_schedules_nothing(client):
    from unittest.mock import patch

    res = TransferReservationFactory()
    client.force_login(UserFactory())
    with patch("apps.messaging.events.schedule_dates") as schedule:
        client.post(reverse("reservation_duplicate", args=[res.pk]))
    schedule.assert_not_called()
