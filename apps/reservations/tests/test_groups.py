"""APC-14 — linked sets of identical trips (`Reservation.group_key`)."""

from datetime import date, time, timedelta
from decimal import Decimal

import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from apps.addresses.factories import AirlineFactory, AirportFactory
from apps.dispatch.factories import AssignmentFactory
from apps.dispatch.models import Assignment
from apps.leads.factories import LeadFactory, ServiceTypeFactory, VehicleTypeFactory
from apps.leads.models import Lead
from apps.messaging.models import TouchPoint
from apps.reservations import groups
from apps.reservations.factories import TransferReservationFactory
from apps.reservations.models import Reservation, Stop

pytestmark = pytest.mark.django_db


def _group_of(reservation) -> list[Reservation]:
    return list(Reservation.objects.filter(group_key=reservation.group_key).order_by("sort_order"))


# --- building a set -------------------------------------------------------------------


def test_set_group_size_links_the_source_and_its_clones_under_one_key():
    res = TransferReservationFactory()

    groups.set_group_size(res, 4)

    res.refresh_from_db()
    assert res.group_key is not None
    assert res.lead.reservations.count() == 4
    assert {r.group_key for r in res.lead.reservations.all()} == {res.group_key}


def test_set_group_size_of_one_leaves_the_reservation_ungrouped():
    res = TransferReservationFactory()

    groups.set_group_size(res, 1)

    res.refresh_from_db()
    assert res.group_key is None
    assert res.lead.reservations.count() == 1


def test_set_group_size_gives_every_member_a_distinct_sort_order():
    res = TransferReservationFactory()

    groups.set_group_size(res, 5)

    orders = [r.sort_order for r in _group_of(res)]
    assert len(set(orders)) == 5
    assert orders == sorted(orders)


def test_group_clones_carry_the_whole_stop_including_flight_info():
    """A set is only "identical trips" if the airport run copies across too."""
    iad = AirportFactory(iata="IAD", timezone="America/New_York")
    united = AirlineFactory(iata="UA")
    res = TransferReservationFactory(pickup_timezone="America/New_York")
    Stop.objects.filter(reservation=res).delete()
    Stop.objects.create(
        reservation=res,
        sequence=0,
        address="IAD",
        name="Dulles curbside",
        note="meet inside",
        scheduled_time=time(14, 30),
        latitude=Decimal("38.944500"),
        longitude=Decimal("-77.455800"),
        airport=iad,
        airline=united,
        flight_number="123",
        flight_direction=Stop.FlightDirection.ARRIVAL,
    )
    Stop.objects.create(reservation=res, sequence=1, address="Hotel", scheduled_time=time(15, 30))

    groups.set_group_size(res, 2)

    clone = res.lead.reservations.exclude(pk=res.pk).get()
    pickup = clone.stops.order_by("sequence").first()
    assert pickup.name == "Dulles curbside"
    assert pickup.note == "meet inside"
    assert pickup.scheduled_time == time(14, 30)
    assert pickup.airport_id == iad.pk
    assert pickup.airline_id == united.pk
    assert pickup.flight_number == "123"
    assert pickup.flight_direction == Stop.FlightDirection.ARRIVAL
    assert clone.pickup_timezone == "America/New_York"


def test_group_clones_start_with_no_la_link_and_deferred_revenue():
    res = TransferReservationFactory(
        la_reservation_id="LA-1",
        trip_status=Reservation.TripStatus.DISPATCHED,
        revenue_status=Reservation.RevenueStatus.RECOGNIZED,
        recognized_amount=500,
    )

    groups.set_group_size(res, 3)

    for clone in res.lead.reservations.exclude(pk=res.pk):
        assert clone.la_reservation_id == ""
        assert clone.trip_status == Reservation.TripStatus.PENDING
        assert clone.revenue_status == Reservation.RevenueStatus.DEFERRED
        assert clone.recognized_amount == 0
        assert clone.recognized_at is None


def test_set_group_size_is_capped():
    res = TransferReservationFactory()

    groups.set_group_size(res, 9999)

    assert res.lead.reservations.count() == groups.DUPLICATE_MAX


def test_set_group_size_rolls_back_entirely_when_a_clone_fails(monkeypatch):
    res = TransferReservationFactory()
    calls = {"n": 0}
    real = groups.clone_reservation

    def explode(*args, **kwargs):
        calls["n"] += 1
        if calls["n"] == 3:
            raise RuntimeError("boom")
        return real(*args, **kwargs)

    monkeypatch.setattr(groups, "clone_reservation", explode)

    with pytest.raises(RuntimeError):
        groups.set_group_size(res, 5)

    res.refresh_from_db()
    assert res.lead.reservations.count() == 1
    assert res.group_key is None  # the anchor was never left half-grouped


# --- resizing an existing set ---------------------------------------------------------


def test_growing_an_existing_group_keeps_the_same_key():
    res = TransferReservationFactory()
    groups.set_group_size(res, 3)
    res.refresh_from_db()
    key = res.group_key

    groups.set_group_size(res, 6)

    res.refresh_from_db()
    assert res.group_key == key
    assert len(_group_of(res)) == 6


def test_shrinking_a_group_deletes_from_the_end():
    res = TransferReservationFactory()
    groups.set_group_size(res, 5)
    res.refresh_from_db()
    keep = [r.pk for r in _group_of(res)[:2]]

    groups.set_group_size(res, 2)

    assert [r.pk for r in _group_of(res)] == keep


def test_shrinking_never_deletes_the_reservation_being_edited():
    res = TransferReservationFactory()
    groups.set_group_size(res, 4)
    res.refresh_from_db()
    anchor = _group_of(res)[-1]  # the last copy, first in line to be removed

    groups.set_group_size(anchor, 2)

    survivors = [r.pk for r in _group_of(res)]
    assert anchor.pk in survivors
    assert len(survivors) == 2


def test_shrinking_to_one_clears_the_key_off_the_survivor():
    res = TransferReservationFactory()
    groups.set_group_size(res, 4)
    res.refresh_from_db()

    groups.set_group_size(res, 1)

    res.refresh_from_db()
    assert res.group_key is None
    assert res.lead.reservations.count() == 1


def test_shrinking_releases_the_affiliate_offers_on_the_removed_trips(monkeypatch):
    """The row cascades away with the trip, so the release has to happen before it."""
    from apps.dispatch import services as dispatch_services

    res = TransferReservationFactory()
    groups.set_group_size(res, 3)
    res.refresh_from_db()
    doomed = _group_of(res)[-1]
    AssignmentFactory(reservation=doomed, status=Assignment.Status.OFFERED)
    released = []
    real = dispatch_services.release_trips

    def spy(reservations, *, note):
        withdrawn = real(reservations, note=note)
        released.extend((a.reservation_id, a.status) for a in withdrawn)
        return withdrawn

    monkeypatch.setattr(dispatch_services, "release_trips", spy)

    groups.set_group_size(res, 2)

    assert released == [(doomed.pk, Assignment.Status.WITHDRAWN)]
    assert not Assignment.objects.filter(reservation_id=doomed.pk).exists()


def test_resizing_only_touches_its_own_group():
    lead = LeadFactory()
    mine = TransferReservationFactory(lead=lead)
    theirs = TransferReservationFactory(lead=lead)
    groups.set_group_size(mine, 3)
    groups.set_group_size(theirs, 3)
    mine.refresh_from_db()

    groups.set_group_size(mine, 1)

    theirs.refresh_from_db()
    assert len(_group_of(theirs)) == 3
    assert lead.reservations.count() == 4


# --- apply to all in group ------------------------------------------------------------


def test_propagated_fields_are_pinned():
    """Drift guard: a new Reservation field must be a deliberate propagate-or-not call."""
    assert groups.propagated_fields() == {
        "trip_type",
        "service_type",
        "vehicle",
        "pickup_date",
        "pickup_time",
        "pickup_timezone",
        "dropoff_date",
        "dropoff_time",
        # Propagates: every copy in a set runs the same route on the same schedule, so
        # whether that end time was derived or typed is true of all of them at once.
        "dropoff_estimated",
        "passengers",
        "rate",
        "hours",
        "min_hours",
        # A set of identical coaches positions identically (APC-142).
        "travel_hours",
        "garage_hours",
        "gratuity_pct",
        "gratuity_flat",
        "discount_pct",
        "discount_flat",
        # Cost-based pricing propagates with the rest of the pricing: the four coaches in a
        # set are bought from the affiliate at the same cost and sold at the same ratio.
        "affiliate_cost",
        "cost_ratio_pct",
        # A set of coaches to the same foreign venue all search abroad.
        "international",
    }


def test_apply_to_group_copies_the_editor_fields_onto_the_siblings():
    coach = VehicleTypeFactory(name="56-Passenger Coach")
    wedding = ServiceTypeFactory(name="Wedding Transportation")
    res = TransferReservationFactory()
    groups.set_group_size(res, 4)
    res.refresh_from_db()
    res.vehicle = coach
    res.service_type = wedding
    res.pickup_date = date(2026, 10, 3)
    res.pickup_time = time(16, 0)
    res.passengers = 52
    res.rate = Decimal("950.00")
    res.save()

    groups.apply_to_group(res)

    for sibling in Reservation.objects.filter(group_key=res.group_key).exclude(pk=res.pk):
        assert sibling.vehicle_id == coach.pk
        assert sibling.service_type_id == wedding.pk
        assert sibling.pickup_date == date(2026, 10, 3)
        assert sibling.pickup_time == time(16, 0)
        assert sibling.passengers == 52
        assert sibling.rate == Decimal("950.00")


def test_apply_to_group_leaves_each_copys_own_lifecycle_alone():
    res = TransferReservationFactory()
    groups.set_group_size(res, 3)
    res.refresh_from_db()
    sibling = Reservation.objects.filter(group_key=res.group_key).exclude(pk=res.pk).first()
    sibling.la_reservation_id = "LA-9"
    sibling.trip_status = Reservation.TripStatus.DISPATCHED
    sibling.revenue_status = Reservation.RevenueStatus.RECOGNIZED
    sibling.save()
    order = sibling.sort_order
    res.la_reservation_id = "LA-1"
    res.trip_status = Reservation.TripStatus.ON_THE_WAY
    res.save()

    groups.apply_to_group(res)

    sibling.refresh_from_db()
    assert sibling.la_reservation_id == "LA-9"
    assert sibling.trip_status == Reservation.TripStatus.DISPATCHED
    assert sibling.revenue_status == Reservation.RevenueStatus.RECOGNIZED
    assert sibling.sort_order == order
    assert sibling.group_key == res.group_key


def test_apply_to_group_replaces_the_sibling_route():
    res = TransferReservationFactory()
    groups.set_group_size(res, 3)
    res.refresh_from_db()
    res.stops.all().delete()
    Stop.objects.create(reservation=res, sequence=0, address="Church", name="Ceremony")
    Stop.objects.create(reservation=res, sequence=1, address="Vineyard", note="rear gate")
    Stop.objects.create(reservation=res, sequence=2, address="Hotel")

    groups.apply_to_group(res)

    for sibling in Reservation.objects.filter(group_key=res.group_key).exclude(pk=res.pk):
        stops = list(sibling.stops.order_by("sequence"))
        assert [s.address for s in stops] == ["Church", "Vineyard", "Hotel"]
        assert stops[0].name == "Ceremony"
        assert stops[1].note == "rear gate"


def test_apply_to_group_refreshes_the_sibling_pickup_timezone():
    lax = AirportFactory(iata="LAX", timezone="America/Los_Angeles")
    res = TransferReservationFactory()
    groups.set_group_size(res, 2)
    res.refresh_from_db()
    res.stops.all().delete()
    Stop.objects.create(reservation=res, sequence=0, address="LAX", airport=lax)
    Stop.objects.create(reservation=res, sequence=1, address="Santa Monica")
    res.refresh_pickup_timezone()

    groups.apply_to_group(res)

    sibling = Reservation.objects.filter(group_key=res.group_key).exclude(pk=res.pk).get()
    assert sibling.pickup_timezone == "America/Los_Angeles"


def test_apply_to_group_never_reaches_another_group():
    lead = LeadFactory()
    mine = TransferReservationFactory(lead=lead, passengers=2)
    theirs = TransferReservationFactory(lead=lead, passengers=7)
    groups.set_group_size(mine, 2)
    groups.set_group_size(theirs, 2)
    mine.refresh_from_db()
    mine.passengers = 40
    mine.save()

    groups.apply_to_group(mine)

    theirs.refresh_from_db()
    assert [r.passengers for r in _group_of(theirs)] == [7, 7]


def test_apply_to_group_on_an_ungrouped_reservation_does_nothing():
    lead = LeadFactory()
    res = TransferReservationFactory(lead=lead, passengers=3)
    other = TransferReservationFactory(lead=lead, passengers=9)

    assert groups.apply_to_group(res) == []

    other.refresh_from_db()
    assert other.passengers == 9


def test_apply_to_group_reads_the_source_route_once_not_once_per_sibling():
    """`Reservation.pickup`/`ordered_stops` are properties over `stops`, so a route read
    per sibling is the easy N+1 here. Cost must grow only by each sibling's own writes."""

    def cost(size: int) -> int:
        res = TransferReservationFactory()
        groups.set_group_size(res, size)
        res.refresh_from_db()
        with CaptureQueriesContext(connection) as ctx:
            groups.apply_to_group(res)
        return len(ctx)

    three, nine = cost(3), cost(9)
    assert (nine - three) % 6 == 0
    per_sibling = (nine - three) // 6
    # its own update, one stop-delete, one bulk_create
    # +1 SELECT: audit log of the Reservation save reads the old row; +2 SELECT: track_children
    # snapshots the sibling's route before and after (unchanged, so no INSERT); +1 SELECT: the
    # order's open deposit plan, which follows a price change (leads.signals); +1 SELECT: the
    # sibling's own overtime and extras, for its stored price
    assert per_sibling == 8


def test_apply_to_group_returns_the_siblings_it_updated():
    """The caller needs the rows, not just a count — an LA-synced sibling has to be
    flagged stale the same way a hand-edited one is."""
    res = TransferReservationFactory()
    groups.set_group_size(res, 4)
    res.refresh_from_db()
    expected = {r.pk for r in _group_of(res)} - {res.pk}

    updated = groups.apply_to_group(res)

    assert {r.pk for r in updated} == expected


# --- collapsing a set into one quote line ---------------------------------------------


def test_as_lines_collapses_a_set_into_a_single_line():
    lead = LeadFactory()
    alone = TransferReservationFactory(lead=lead)
    setof3 = TransferReservationFactory(lead=lead)
    groups.set_group_size(setof3, 3)

    lines = groups.as_lines(lead.reservations.all())

    assert [line.size for line in lines] == [1, 3]
    assert [line.reservation.pk for line in lines] == [alone.pk, setof3.pk]
    assert lines[0].is_group is False
    assert lines[1].is_group is True


def test_a_line_totals_every_trip_in_its_set():
    res = TransferReservationFactory(rate=200, hours=1)
    groups.set_group_size(res, 4)

    line = groups.as_lines(res.lead.reservations.all())[0]

    assert line.total == res.line_total * 4


def test_as_lines_keeps_two_different_sets_apart():
    lead = LeadFactory()
    first = TransferReservationFactory(lead=lead)
    second = TransferReservationFactory(lead=lead)
    groups.set_group_size(first, 2)
    groups.set_group_size(second, 3)

    lines = groups.as_lines(lead.reservations.all())

    assert [line.size for line in lines] == [2, 3]


def test_a_lines_anchor_is_its_earliest_member():
    res = TransferReservationFactory()
    groups.set_group_size(res, 3)

    line = groups.as_lines(res.lead.reservations.all())[0]

    assert line.reservation.pk == res.pk
    assert [m.pk for m in line.members] == [r.pk for r in _group_of(res)]


# --- removing a whole set --------------------------------------------------------------


def test_delete_group_removes_every_member():
    lead = LeadFactory()
    doomed = TransferReservationFactory(lead=lead)
    keep = TransferReservationFactory(lead=lead)
    groups.set_group_size(doomed, 4)

    groups.delete_group(doomed)

    assert [r.pk for r in lead.reservations.all()] == [keep.pk]


def test_delete_group_releases_coverage_on_every_member(monkeypatch):
    from apps.dispatch import services as dispatch_services

    res = TransferReservationFactory()
    groups.set_group_size(res, 3)
    res.refresh_from_db()
    for member in _group_of(res):
        AssignmentFactory(reservation=member, status=Assignment.Status.OFFERED)
    released = []
    real = dispatch_services.release_trips
    monkeypatch.setattr(
        dispatch_services,
        "release_trips",
        lambda reservations, *, note: released.extend(real(reservations, note=note)) or released,
    )

    groups.delete_group(res)

    assert len(released) == 3
    assert not Assignment.objects.exists()


def test_delete_group_on_an_ungrouped_reservation_removes_just_that_trip():
    lead = LeadFactory()
    res = TransferReservationFactory(lead=lead)
    other = TransferReservationFactory(lead=lead)

    groups.delete_group(res)

    assert [r.pk for r in lead.reservations.all()] == [other.pk]


def test_a_clone_is_not_owned_by_the_wedding_builder():
    """`source_leg_id` is the builder's handle on a trip it generated, so it is per-copy
    like every other lineage field: a copy is a hand-added trip the builder must never
    match, update or delete. The wedding rebuild stamps its own members explicitly."""
    res = TransferReservationFactory(source_leg_id="guests-in")

    clone = groups.clone_reservation(res, 5)

    assert clone.source_leg_id == ""
    assert "source_leg_id" not in groups.propagated_fields()


def test_dissolving_a_set_clears_the_key_on_the_rows_it_hands_back():
    """A caller may save these instances straight back — a stale key on one would write
    itself onto the row the dissolve just cleared, resurrecting a group of one."""
    res = TransferReservationFactory()
    groups.set_group_size(res, 3)
    res.refresh_from_db()

    survivors = groups.set_group_size(res, 1)

    assert [r.group_key for r in survivors] == [None]
    survivors[0].save()
    survivors[0].refresh_from_db()
    assert survivors[0].group_key is None


def test_a_line_totals_the_headcount_across_its_set():
    """The movement's own passenger count — what the customer asked for, before we split
    it across the vehicles it takes."""
    res = TransferReservationFactory(passengers=53)
    groups.set_group_size(res, 2)
    members = _group_of(res)
    members[1].passengers = 52
    members[1].save()

    line = groups.as_lines(res.lead.reservations.all())[0]

    assert line.passengers == 105


# --- reservation-lifecycle messaging wiring (APC-18-22 review fixes) -------------------


def _booked(**kw):
    return LeadFactory(status=Lead.Status.BOOKED, **kw)


def _future(days=30):
    return (timezone.now() + timedelta(days=days)).date()


def test_clone_reservation_does_not_inherit_a_stale_confirmation():
    source = TransferReservationFactory(customer_confirmed_at=timezone.now())
    clone = groups.clone_reservation(source, sort_order=1)
    assert clone.customer_confirmed_at is None


def test_growing_a_group_on_a_booked_lead_schedules_the_new_members():
    lead = _booked()
    res = TransferReservationFactory(lead=lead, pickup_date=_future())
    groups.set_group_size(res, 3)
    assert (
        TouchPoint.objects.filter(
            kind=TouchPoint.Kind.TRIP_CONFIRM_CUSTOMER, reservation__lead=lead
        ).count()
        == 3
    )


def test_copy_to_dates_on_a_booked_lead_schedules_each_copy():
    lead = _booked()
    source = TransferReservationFactory(lead=lead, pickup_date=_future())
    copies = groups.copy_to_dates(source, [_future(31), _future(32)])
    for copy in copies:
        assert TouchPoint.objects.filter(
            reservation=copy, kind=TouchPoint.Kind.TRIP_CONFIRM_CUSTOMER
        ).exists()


def test_apply_to_group_reschedules_a_sibling_whose_pickup_date_moved():
    lead = _booked()
    res = TransferReservationFactory(lead=lead, pickup_date=_future())
    groups.set_group_size(res, 2)
    sibling = _group_of(res)[1]
    original = TouchPoint.objects.get(
        reservation=sibling, kind=TouchPoint.Kind.TRIP_CONFIRM_CUSTOMER
    )

    res.pickup_date = _future(45)
    res.save(update_fields=["pickup_date"])
    groups.apply_to_group(res)

    original.refresh_from_db()
    sibling.refresh_from_db()
    assert original.status == TouchPoint.Status.CANCELLED
    fresh = TouchPoint.objects.get(
        reservation=sibling,
        kind=TouchPoint.Kind.TRIP_CONFIRM_CUSTOMER,
        status=TouchPoint.Status.SCHEDULED,
    )
    assert fresh.scheduled_for == sibling.pickup_at - timedelta(hours=72)


def _confirmed_sibling(res):
    """`res`'s sibling, Dispatched with confirmed coverage both sides acknowledged, its
    customer confirmation already sent."""
    sibling = _group_of(res)[1]
    sibling.trip_status = Reservation.TripStatus.DISPATCHED
    sibling.customer_confirmed_at = timezone.now()
    sibling.save(update_fields=["trip_status", "customer_confirmed_at", "updated_at"])
    assignment = AssignmentFactory(
        reservation=sibling,
        status=Assignment.Status.CONFIRMED,
        affiliate_confirmed_at=timezone.now(),
    )
    sent = TouchPoint.objects.get(reservation=sibling, kind=TouchPoint.Kind.TRIP_CONFIRM_CUSTOMER)
    TouchPoint.objects.filter(pk=sent.pk).update(status=TouchPoint.Status.SENT)
    return sibling, assignment, sent


def test_apply_to_group_resends_a_sibling_whose_trip_sheet_changed():
    """MSG-05: a vehicle change fanned out to the set re-sends each sibling's messages,
    asks both sides to confirm again, and puts a Dispatched sibling back to Assigned."""
    from apps.reservations.models import TripStatusEvent
    from apps.tasks import services as tasks
    from apps.tasks.models import Task

    lead = _booked()
    res = TransferReservationFactory(lead=lead, pickup_date=_future())
    groups.set_group_size(res, 2)
    sibling, assignment, sent = _confirmed_sibling(res)
    tasks.ensure_tasks(lead)
    task = Task.objects.get(reservation=sibling, kind="affiliate_confirmed")
    assert task.status == Task.Status.DONE

    res.vehicle = VehicleTypeFactory(name="Sprinter Van")
    res.save(update_fields=["vehicle"])
    groups.apply_to_group(res)

    sent.refresh_from_db()
    sibling.refresh_from_db()
    assignment.refresh_from_db()
    task.refresh_from_db()
    assert sent.status == TouchPoint.Status.CANCELLED
    assert TouchPoint.objects.filter(
        reservation=sibling,
        kind=TouchPoint.Kind.TRIP_CONFIRM_CUSTOMER,
        status=TouchPoint.Status.SCHEDULED,
    ).exists()
    assert sibling.customer_confirmed_at is None
    assert assignment.affiliate_confirmed_at is None
    assert sibling.trip_status == Reservation.TripStatus.ASSIGNED
    assert list(
        TripStatusEvent.objects.filter(reservation=sibling).values_list("status", "source")
    ) == [(Reservation.TripStatus.ASSIGNED, TripStatusEvent.Source.SYSTEM)]
    assert task.status in Task.UNRESOLVED


def test_apply_to_group_leaves_a_sibling_whose_price_alone_changed():
    lead = _booked()
    res = TransferReservationFactory(lead=lead, pickup_date=_future())
    groups.set_group_size(res, 2)
    sibling, assignment, sent = _confirmed_sibling(res)

    res.rate = Decimal("999")
    res.save(update_fields=["rate"])
    groups.apply_to_group(res)

    sent.refresh_from_db()
    sibling.refresh_from_db()
    assert sent.status == TouchPoint.Status.SENT
    assert sibling.customer_confirmed_at is not None
    assert sibling.trip_status == Reservation.TripStatus.DISPATCHED


def test_a_copy_on_a_booked_order_starts_with_no_overtime_no_extras_and_a_zero_booked_total():
    """Spec 2026-10-25 §4.4: each copy runs its own clock and bill, and a trip added to a
    booked order has no prepaid money behind it."""
    from decimal import Decimal

    from apps.reservations.factories import TripExtraFactory

    lead = LeadFactory(status=Lead.Status.BOOKED)
    source = TransferReservationFactory(
        lead=lead, overtime_hours=Decimal("2"), booked_total=Decimal("500")
    )
    TripExtraFactory(reservation=source, amount=Decimal("40"))
    source.refresh_from_db()

    groups.set_group_size(source, 2)

    copy = [m for m in _group_of(source) if m.pk != source.pk][0]
    assert copy.overtime_hours == 0 and copy.extras_total == 0 and not copy.extras.exists()
    assert copy.booked_total == Decimal("0.00")
    source.refresh_from_db()
    assert source.booked_total == Decimal("500.00") and source.extras_total == Decimal("40.00")


def test_apply_to_group_carries_the_international_flag():
    res = TransferReservationFactory()
    groups.set_group_size(res, 2)
    res.refresh_from_db()
    res.international = True
    res.save()

    groups.apply_to_group(res)

    sibling = Reservation.objects.filter(group_key=res.group_key).exclude(pk=res.pk).get()
    assert sibling.international is True
