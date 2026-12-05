"""reservations.Flight — the aviationstack cache row and the one pill it renders."""

from datetime import UTC, date, datetime, timedelta
from unittest.mock import patch

import pytest
from django.db import IntegrityError
from django.utils import timezone

from apps.addresses.factories import AirlineFactory, AirportFactory
from apps.reservations.factories import FlightFactory, ReservationFactory, StopFactory
from apps.reservations.models import Flight, FlightDirection, Stop, today_at

pytestmark = pytest.mark.django_db

NOW = datetime(2026, 9, 1, 15, 0, tzinfo=UTC)  # 11:00 EDT


@pytest.fixture
def iad():
    return AirportFactory(iata="IAD", name="Washington Dulles Intl", timezone="America/New_York")


@pytest.fixture
def united():
    return AirlineFactory(iata="UA", name="United Airlines")


@pytest.fixture
def lax():
    return AirportFactory(iata="LAX", name="Los Angeles Intl", timezone="America/Los_Angeles")


def _flight(iad, united, **over):
    kwargs = dict(
        airline=united,
        airport=iad,
        flight_number="123",
        flight_date=date(2026, 10, 15),
        direction=FlightDirection.ARRIVAL,
        scheduled_at=datetime(2026, 10, 15, 21, 35, tzinfo=UTC),  # 5:35 PM EDT
        checked_at=NOW,
        source=Flight.Source.FUTURE,
        other_airport_iata="DEN",
        other_airport_name="Denver International",
        terminal="C",
    )
    kwargs.update(over)
    return FlightFactory(**kwargs)


def test_today_at_uses_the_airport_zone():
    with patch("django.utils.timezone.now", return_value=datetime(2026, 9, 2, 3, 0, tzinfo=UTC)):
        assert today_at("America/New_York") == date(2026, 9, 1)  # 11 PM EDT the day before
        assert today_at("Europe/London") == date(2026, 9, 2)
        assert today_at("") == timezone.localdate()


def test_str_and_uniqueness(iad, united):
    f = _flight(iad, united)
    assert str(f) == "UA 123 · IAD arrival · 2026-10-15"
    with pytest.raises(IntegrityError):
        _flight(iad, united)


def test_live_phase_is_the_day_of_travel_in_the_airport_zone(iad, united):
    """NOW is Sep 1 15:00 UTC = 11:00 EDT, so Sep 1 is today at IAD."""
    with patch("django.utils.timezone.now", return_value=NOW):
        assert _flight(iad, united, flight_date=date(2026, 9, 1)).is_live_phase  # today
        assert not _flight(iad, united, flight_date=date(2026, 9, 2)).is_live_phase  # +1


def test_recheck_windows(iad, united):
    with patch("django.utils.timezone.now", return_value=NOW):
        future = _flight(iad, united)
        assert future.recheck_window == timedelta(hours=24)
        assert future.refresh_allowed_at == NOW + timedelta(hours=24)
        assert _flight(
            iad, united, flight_number="9", status=Flight.Status.NOT_FOUND
        ).recheck_window == timedelta(hours=1)
        assert _flight(
            iad, united, flight_number="8", status=Flight.Status.UNAVAILABLE
        ).recheck_window == timedelta(hours=1)
        live = _flight(iad, united, flight_number="7", flight_date=date(2026, 9, 1))
        assert live.recheck_window == timedelta(minutes=5)  # the day of travel only
        tomorrow = _flight(iad, united, flight_number="6", flight_date=date(2026, 9, 2))
        assert tomorrow.recheck_window == timedelta(hours=24)


def test_best_at_and_effective_delay(iad, united):
    f = _flight(iad, united, estimated_at=datetime(2026, 10, 15, 22, 15, tzinfo=UTC))
    assert f.best_at == f.estimated_at
    assert f.effective_delay == 40
    f.delay_minutes = 12
    assert f.effective_delay == 12
    early = _flight(
        iad, united, flight_number="5", estimated_at=datetime(2026, 10, 15, 21, 20, tzinfo=UTC)
    )
    assert early.effective_delay == 0


def test_times_render_in_the_airport_zone_with_abbreviation(iad, united):
    f = _flight(iad, united)
    assert f.time_local == "5:35 PM"
    assert f.tz_abbr == "EDT"
    f.flight_date = date(2026, 12, 10)
    f.scheduled_at = datetime(2026, 12, 10, 22, 35, tzinfo=UTC)
    assert (f.time_local, f.tz_abbr) == ("5:35 PM", "EST")


def test_pill_state_by_status_and_source(iad, united):
    with patch("django.utils.timezone.now", return_value=NOW):
        assert _flight(iad, united).pill_state == "verified"
        live = dict(
            flight_date=date(2026, 9, 2),
            source=Flight.Source.LIVE,
            scheduled_at=datetime(2026, 9, 2, 21, 35, tzinfo=UTC),
        )
        assert _flight(iad, united, flight_number="1", **live).pill_state == "on_time"
        assert (
            _flight(iad, united, flight_number="2", delay_minutes=11, **live).pill_state
            == "delayed"
        )
        assert (
            _flight(iad, united, flight_number="3", delay_minutes=10, **live).pill_state
            == "on_time"
        )
        assert (
            _flight(iad, united, flight_number="4", status=Flight.Status.LANDED, **live).pill_state
            == "landed"
        )
        assert (
            _flight(
                iad, united, flight_number="5", status=Flight.Status.CANCELLED, **live
            ).pill_state
            == "cancelled"
        )
        assert (
            _flight(
                iad, united, flight_number="6", status=Flight.Status.DIVERTED, **live
            ).pill_state
            == "cancelled"
        )
        assert (
            _flight(iad, united, flight_number="7", status=Flight.Status.NOT_FOUND).pill_state
            == "not_found"
        )
        assert (
            _flight(iad, united, flight_number="8", status=Flight.Status.UNAVAILABLE).pill_state
            == "unavailable"
        )
        # A future snapshot that aged into the live window still reads as "verified", never
        # "on time" — it has no live data until someone refreshes it.
        aged = _flight(
            iad,
            united,
            flight_number="9",
            flight_date=date(2026, 9, 2),
            scheduled_at=datetime(2026, 9, 2, 21, 35, tzinfo=UTC),
        )
        assert aged.pill_state == "verified"


def test_pill_verified_future(iad, united):
    with patch("django.utils.timezone.now", return_value=NOW):
        p = _flight(iad, united).pill()
    assert p["state"] == "verified" and p["chip"] == "chip-ok" and p["icon"] == "ti-plane-arrival"
    assert p["label"] == "UA 123 · Lands 17:35 EDT"
    assert p["label_compact"] == "UA 123 · Lands 17:35"
    assert p["detail"] == (
        "Arrives 17:35 EDT · Terminal C · from Denver International (DEN) · checked Sep 1"
    )
    assert p["refresh_allowed_at"] == (NOW + timedelta(hours=24)).isoformat()
    assert p["other_airport"] == "Denver International (DEN)"


def test_pill_checked_date_uses_the_airport_zone_not_the_server(lax, united):
    """The "checked" date in a verified pill must come from the airport's own zone
    (self.local()), never settings.TIME_ZONE (America/New_York here). 05:30 UTC on
    2026-09-02 is Sep 2 in Eastern but still Sep 1 in Pacific — pick a non-Eastern airport
    (LAX) and a checked_at that straddles that boundary to catch a server-zone regression."""
    checked_at = datetime(2026, 9, 2, 5, 30, tzinfo=UTC)
    with patch("django.utils.timezone.now", return_value=checked_at):
        p = _flight(lax, united, checked_at=checked_at).pill()
    assert p["detail"] == (
        "Arrives 14:35 PDT · Terminal C · from Denver International (DEN) · checked Sep 1"
    )


def test_pill_other_airport_renders_bare_code_when_name_is_blank(iad, united):
    """Neither aviationstack endpoint sends an airport-name field, so a row whose far-end
    IATA code isn't in our own Airport table (final review #1) has a blank
    `other_airport_name` — the label must fall back to the bare code cleanly, never
    'from  (DEN)' or a stray trailing separator."""
    with patch("django.utils.timezone.now", return_value=NOW):
        p = _flight(iad, united, other_airport_name="").pill()
    assert p["other_airport"] == "DEN"
    assert "from DEN" in p["detail"]
    assert "(DEN)" not in p["detail"]


def test_pill_guards_a_found_flight_with_no_parseable_time(iad, united):
    """found=True but scheduled/estimated/actual all blank (a malformed provider time) must
    not leave a trailing ' · ' in the label or a double space in the detail (final review
    #8's pill() guard)."""
    with patch("django.utils.timezone.now", return_value=NOW):
        p = _flight(iad, united, scheduled_at=None).pill()
    assert p["label"] == "UA 123"
    assert "  " not in p["detail"]
    assert p["detail"] == ("Arrives · Terminal C · from Denver International (DEN) · checked Sep 1")


def test_pill_delayed_live(iad, united):
    with patch("django.utils.timezone.now", return_value=NOW):
        p = _flight(
            iad,
            united,
            flight_date=date(2026, 9, 2),
            source=Flight.Source.LIVE,
            status=Flight.Status.ACTIVE,
            gate="C7",
            scheduled_at=datetime(2026, 9, 2, 21, 35, tzinfo=UTC),
            estimated_at=datetime(2026, 9, 2, 22, 15, tzinfo=UTC),
            checked_at=NOW - timedelta(minutes=3),
        ).pill()
    assert p["state"] == "delayed" and p["chip"] == "chip-warn"
    assert p["icon"] == "ti-clock-exclamation"
    assert p["label"] == "UA 123 · +40m · 18:15 EDT"
    assert p["scheduled_local"] == "17:35"  # the pill is staff-only: the staff clock too
    assert p["detail"].startswith("Arrives 18:15 EDT · scheduled 17:35 · Terminal C · Gate C7")
    assert p["detail"].endswith("from Denver International (DEN) · updated 3 minutes ago")
    assert p["checked_ago"] == "3 minutes"


def test_pill_departure_landed_reads_departed(iad, united):
    with patch("django.utils.timezone.now", return_value=NOW):
        p = _flight(
            iad,
            united,
            direction=FlightDirection.DEPARTURE,
            flight_date=date(2026, 9, 2),
            source=Flight.Source.LIVE,
            status=Flight.Status.ACTIVE,
            scheduled_at=datetime(2026, 9, 2, 11, 15, tzinfo=UTC),
            actual_at=datetime(2026, 9, 2, 11, 12, tzinfo=UTC),
        ).pill()
    assert p["state"] == "landed" and p["icon"] == "ti-plane-departure"
    assert p["label"] == "UA 123 · Departed 07:12 EDT"
    assert "to Denver International (DEN)" in p["detail"]


def test_pill_cancelled(iad, united):
    with patch("django.utils.timezone.now", return_value=NOW):
        p = _flight(
            iad,
            united,
            flight_date=date(2026, 9, 2),
            source=Flight.Source.LIVE,
            status=Flight.Status.CANCELLED,
            scheduled_at=datetime(2026, 9, 2, 21, 35, tzinfo=UTC),
        ).pill()
    assert p["chip"] == "chip-danger" and p["icon"] == "ti-plane-off"
    assert p["label"] == "UA 123 · Cancelled"
    assert p["detail"].startswith("was arriving 17:35 EDT · from Denver International (DEN)")


def test_pill_not_found_copy_differs_by_phase(iad, united):
    with patch("django.utils.timezone.now", return_value=NOW):
        future = _flight(iad, united, status=Flight.Status.NOT_FOUND, scheduled_at=None).pill()
        live = _flight(
            iad,
            united,
            flight_number="7",
            flight_date=date(2026, 9, 1),
            status=Flight.Status.NOT_FOUND,
            scheduled_at=None,
        ).pill()
    assert future["label"] == "UA 123 · Not found" and future["icon"] == "ti-help-circle"
    assert future["detail"] == (
        "No UA 123 arriving at IAD on Oct 15 — not found, or not published yet. "
        "Check the number, or the flight may use another airport."
    )
    assert live["detail"] == (
        "No UA 7 arriving at IAD on Sep 1. Check the number, or the flight may use another airport."
    )


def test_pill_unavailable_and_operated_by(iad, united):
    with patch("django.utils.timezone.now", return_value=NOW):
        p = _flight(iad, united, status=Flight.Status.UNAVAILABLE, scheduled_at=None).pill()
        op = _flight(
            iad, united, flight_number="7601", operated_by_iata="LH", operated_by_name="Lufthansa"
        ).pill()
    assert p["label"] == "UA 123 · Live on the day" and p["chip"] == "chip-ring"
    assert p["detail"] == "Live data available on the day of travel"
    assert op["detail"].endswith(" · Operated by Lufthansa")


def test_pill_labels_name_the_movement_on_a_24_hour_clock(iad, united):
    """Staff pills say what the time is (feedback A5) and read 24-hour; the shared
    `time_local` that trip sheets and the driver link print stays AM/PM."""
    with patch("django.utils.timezone.now", return_value=NOW):
        departing = _flight(
            iad,
            united,
            direction=FlightDirection.DEPARTURE,
            scheduled_at=datetime(2026, 10, 15, 11, 5, tzinfo=UTC),
        )
        on_time = _flight(
            iad,
            united,
            flight_number="9",
            flight_date=date(2026, 9, 2),
            source=Flight.Source.LIVE,
            status=Flight.Status.ACTIVE,
            scheduled_at=datetime(2026, 9, 2, 21, 35, tzinfo=UTC),
        ).pill()
        p = departing.pill()
    assert p["label"] == "UA 123 · Departs 07:05 EDT"
    assert p["detail"].startswith("Departs 07:05 EDT · Terminal C · to Denver")
    assert on_time["label"] == "UA 9 · On time · 17:35 EDT"
    assert departing.time_local == "7:05 AM"
    assert p["warning"] == "" and on_time["warning"] == ""


def _not_found_with_opposite(iad, united, direction, opposite_at=None):
    """The stop's own row, not found, after the opposite movement was looked up."""
    other = FlightDirection.DEPARTURE if direction == FlightDirection.ARRIVAL else "arrival"
    mine = _flight(
        iad,
        united,
        direction=direction,
        status=Flight.Status.NOT_FOUND,
        scheduled_at=None,
        terminal="",
        other_airport_iata="",
        other_airport_name="",
    )
    found = _flight(
        iad,
        united,
        direction=other,
        scheduled_at=opposite_at or datetime(2026, 10, 15, 21, 35, tzinfo=UTC),
    )
    mine.record_opposite(found)
    return mine


def test_a_pickup_whose_flight_departs_here_reads_wrong_direction(iad, united):
    with patch("django.utils.timezone.now", return_value=NOW):
        row = _not_found_with_opposite(iad, united, FlightDirection.ARRIVAL)
        p = row.pill(position="pickup")
    assert p["state"] == "wrong_direction" and p["chip"] == "chip-warn"
    assert p["icon"] == "ti-alert-triangle"
    assert p["label"] == "UA 123 · Departs IAD 17:35 EDT"
    assert p["label_compact"] == "UA 123 · Departs IAD 17:35"
    assert p["warning"] == (
        "UA 123 departs from IAD at 17:35 EDT. "
        "This stop is a pickup, which expects an arriving flight."
    )
    assert p["detail"] == p["warning"]


def test_a_drop_off_whose_flight_lands_here_reads_wrong_direction(iad, united):
    with patch("django.utils.timezone.now", return_value=NOW):
        p = _not_found_with_opposite(iad, united, FlightDirection.DEPARTURE).pill(
            position="dropoff"
        )
    assert p["state"] == "wrong_direction"
    assert p["label"] == "UA 123 · Lands IAD 17:35 EDT"
    assert p["warning"] == (
        "UA 123 lands at IAD at 17:35 EDT. "
        "This stop is a drop-off, which expects a departing flight."
    )


def test_a_middle_stop_names_the_direction_it_is_set_to(iad, united):
    with patch("django.utils.timezone.now", return_value=NOW):
        arriving = _not_found_with_opposite(iad, united, FlightDirection.ARRIVAL).pill()
    with patch("django.utils.timezone.now", return_value=NOW):
        Flight.objects.all().delete()
        departing = _not_found_with_opposite(iad, united, FlightDirection.DEPARTURE).pill()
    assert arriving["warning"].endswith(". This stop is set to Arriving.")
    assert arriving["warning"].startswith("UA 123 departs from IAD at 17:35 EDT")
    assert departing["warning"].endswith(". This stop is set to Departing.")


def test_recording_the_opposite_never_touches_the_stops_own_answer(iad, united):
    """The stop's row stays NOT_FOUND with no time: links, roll-ups and the customer
    flight line keep reading it as not found. Only the pill derives the mismatch."""
    from apps.reservations.services import flight_line

    with patch("django.utils.timezone.now", return_value=NOW):
        row = _not_found_with_opposite(iad, united, FlightDirection.ARRIVAL)
    row.refresh_from_db()
    assert row.status == Flight.Status.NOT_FOUND and row.direction == "arrival"
    assert row.scheduled_at is None and row.best_at is None and row.time_local == ""
    assert row.pill_state == "wrong_direction"
    res = ReservationFactory(pickup_date=date(2026, 10, 15))
    stop = res.stops.order_by("sequence").first()
    stop.airport, stop.airline, stop.flight_number = iad, united, "123"
    stop.flight_direction, stop.flight = "arrival", row
    stop.save()
    assert flight_line(stop) == "UA 123"
    assert res.flight_summary["state"] == "not_found"


def test_an_opposite_that_was_not_found_either_leaves_not_found(iad, united):
    with patch("django.utils.timezone.now", return_value=NOW):
        row = _not_found_with_opposite(iad, united, FlightDirection.ARRIVAL)
        gone = Flight.objects.get(direction="departure")
        gone.status = Flight.Status.NOT_FOUND
        row.record_opposite(gone)
        p = row.pill(position="pickup")
        row.record_opposite(None)
        departing = _flight(
            iad,
            united,
            flight_number="7",
            direction=FlightDirection.DEPARTURE,
            status=Flight.Status.NOT_FOUND,
            scheduled_at=None,
        ).pill()
    assert p["state"] == "not_found" and p["label"] == "UA 123 · Not found"
    assert p["warning"] == (
        "No UA 123 arriving at IAD on Oct 15. "
        "Check the flight number and the airport: the flight may use a different airport."
    )
    assert departing["warning"].startswith("No UA 7 departing from IAD on Oct 15. ")
    assert row.pill()["state"] == "not_found"


def test_unavailable_carries_no_warning(iad, united):
    with patch("django.utils.timezone.now", return_value=NOW):
        p = _flight(iad, united, status=Flight.Status.UNAVAILABLE, scheduled_at=None).pill()
    assert p["warning"] == ""


def test_stop_fields_default_blank_and_link_is_nullable(iad, united):
    stop = StopFactory(
        reservation=ReservationFactory(), airport=iad, airline=united, flight_number="123"
    )
    assert stop.flight_direction == "" and stop.flight is None and stop.flight_pill is None
    stop.flight = _flight(iad, united)
    stop.flight_direction = Stop.FlightDirection.ARRIVAL
    stop.save()
    assert Stop.objects.get(pk=stop.pk).flight_pill["state"] == "verified"


def test_flight_verify_payload_includes_the_stop_id(iad, united):
    """The drawer's Refresh posts this verbatim (templates/dispatch/_assign_panel.html) —
    `stop` is what lets the verify endpoint link the answer back to this row."""
    stop = StopFactory(
        reservation=ReservationFactory(pickup_date=date(2026, 10, 15)),
        airport=iad,
        airline=united,
        flight_number="123",
    )
    assert stop.flight_verify_payload["stop"] == stop.pk


def test_deleting_a_flight_row_unlinks_stops_rather_than_cascading(iad, united):
    f = _flight(iad, united)
    stop = StopFactory(
        reservation=ReservationFactory(), airport=iad, airline=united, flight_number="123", flight=f
    )
    f.delete()
    stop.refresh_from_db()
    assert stop.flight is None


def test_migration_backfills_direction_by_position(iad, united):
    """Existing airport stops get arrival/departure from their position (spec §4.2). Verified
    here through the same rule the migration uses, applied to freshly created rows."""
    from apps.reservations.migrations import backfill_flight_direction

    res = ReservationFactory(stops=["IAD", "Hotel", "DCA"])
    for stop in res.stops.all():
        if stop.address in ("IAD", "DCA"):
            stop.airport = iad
            stop.save()
    backfill_flight_direction(Reservation=type(res), Stop=Stop)
    by_seq = {s.sequence: s.flight_direction for s in res.stops.all()}
    assert by_seq == {0: "arrival", 1: "", 2: "departure"}


# --- fix wave C (I-2): a saved stop's pill words the warning by its real place -------------


def _mismatched_route(iad, united):
    """A three-stop trip whose every flight was found only moving the other way: the
    pickup's arrival departs, the middle stop (set to Departing) lands, the drop-off's
    departure lands. Returned with its stops prefetched, as every surface loads them."""
    from django.db.models import Prefetch

    from apps.reservations.models import Reservation

    res = ReservationFactory(pickup_date=date(2026, 10, 15), stops=["P", "M", "D"])
    for stop, direction in zip(
        res.stops.order_by("sequence"),
        (FlightDirection.ARRIVAL, FlightDirection.DEPARTURE, FlightDirection.DEPARTURE),
        strict=True,
    ):
        number = str(100 + stop.sequence)
        other = "departure" if direction == FlightDirection.ARRIVAL else "arrival"
        row = _flight(
            iad,
            united,
            flight_number=number,
            direction=direction,
            status=Flight.Status.NOT_FOUND,
            scheduled_at=None,
        )
        row.record_opposite(_flight(iad, united, flight_number=number, direction=other))
        stop.airport, stop.airline, stop.flight_number = iad, united, number
        stop.flight_direction, stop.flight = direction, row
        stop.save()
    return Reservation.objects.prefetch_related(
        Prefetch(
            "stops",
            queryset=Stop.objects.select_related(
                "airline", "airport", "flight", "flight__airport", "flight__airline"
            ).order_by("sequence"),
        )
    ).get(pk=res.pk)


def test_a_saved_stops_pill_words_its_warning_by_its_place_on_the_route(
    iad, united, django_assert_num_queries
):
    with patch("django.utils.timezone.now", return_value=NOW):
        res = _mismatched_route(iad, united)
        pickup, middle, dropoff = res.stops.all()
        with django_assert_num_queries(0):
            pills = [s.flight_pill for s in (pickup, middle, dropoff)]
            positions = [s.flight_verify_payload.get("position") for s in (pickup, middle, dropoff)]
    assert [p["state"] for p in pills] == ["wrong_direction"] * 3
    assert pills[0]["detail"].endswith("This stop is a pickup, which expects an arriving flight.")
    assert pills[1]["detail"].endswith("This stop is set to Departing.")
    assert pills[2]["detail"].endswith("This stop is a drop-off, which expects a departing flight.")
    assert positions == ["pickup", "", "dropoff"]


# --- fix wave C (M-4): the roll-up says a mismatched flight is to check, not missing -------


def test_the_roll_up_counts_mismatched_flights_as_to_check(iad, united):
    with patch("django.utils.timezone.now", return_value=NOW):
        res = _mismatched_route(iad, united)
        three = res.flight_summary
        pickup, middle, dropoff = res.stops.all()
        middle.flight.record_opposite(None)  # the middle stop's flight: plainly not found
        dropoff.flight_id = dropoff.flight = None
        dropoff.airline = None
        dropoff.flight_number = ""
        dropoff.save()
        res = type(res).objects.prefetch_related("stops__flight__airport").get(pk=res.pk)
        mixed = res.flight_summary
        middle.airline, middle.flight_number, middle.flight = None, "", None
        middle.save()
        res = type(res).objects.prefetch_related("stops__flight__airport").get(pk=res.pk)
        one = res.flight_summary
    assert three == {
        "state": "not_found",
        "label": "3 flights to check",
        "icon": "ti-help-circle",
        "chip": "chip-warn",
    }
    assert (mixed["state"], mixed["label"], mixed["chip"]) == (
        "not_found",
        "2 flights to check",
        "chip-warn",
    )
    assert (one["state"], one["label"]) == ("not_found", "1 flight to check")


def test_the_flight_pill_include_names_the_prefetches_it_relies_on():
    """The pill words a mismatch by the stop's route position, read from the reservation's
    prefetched stops: the include's own comment must say so (fix wave C, round 1)."""
    from pathlib import Path

    root = Path(__file__).resolve().parents[3]
    src = (root / "templates" / "components" / "flight_pill.html").read_text()
    head = src[: src.index("{% endcomment %}")]
    assert "stops" in head and "route_position" in head


def test_the_pill_carries_the_local_date_of_its_time(iad, united):
    """The editor compares the pickup with the landing (2026-12-05), so the pill says which
    day its time falls on in the airport's zone: 02:10 UTC on Oct 16 is still Oct 15 at IAD."""
    with patch("django.utils.timezone.now", return_value=NOW):
        late = _flight(iad, united, scheduled_at=datetime(2026, 10, 16, 2, 10, tzinfo=UTC))
        pill = late.pill(position="pickup")
    assert (pill["date_local"], pill["time_local"]) == ("2026-10-15", "22:10")
    with patch("django.utils.timezone.now", return_value=NOW):
        assert _flight(iad, united, flight_number="9", scheduled_at=None).pill()["date_local"] == ""
