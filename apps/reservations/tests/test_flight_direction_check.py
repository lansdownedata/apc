"""flights.verify — a flight not found in the stop's direction is tried the other way once
(feedback A6/A7), without letting that answer stand in for the stop's own."""

from datetime import UTC, date, datetime, timedelta
from unittest.mock import patch

import pytest

from apps.addresses.factories import AirlineFactory, AirportFactory
from apps.integrations import aviationstack as av
from apps.reservations import flights
from apps.reservations.models import Flight

pytestmark = pytest.mark.django_db

NOW = datetime(2026, 9, 1, 15, 0, tzinfo=UTC)  # Sep 1, 11:00 EDT
FAR = date(2026, 10, 15)
NEAR = date(2026, 9, 3)  # 2 days out: flightsFuture answers it (re-probed 2026-12-05)
DEPARTS = av.FlightResult(
    found=True,
    status="scheduled",
    scheduled_at=datetime(2026, 10, 15, 21, 35, tzinfo=UTC),  # 17:35 EDT
    terminal="C",
    other_airport_iata="DEN",
    raw={"flight": {"iataNumber": "UA918"}},
)


@pytest.fixture
def iad():
    return AirportFactory(iata="IAD", timezone="America/New_York")


@pytest.fixture
def united():
    return AirlineFactory(iata="UA", name="United Airlines")


@pytest.fixture
def now():
    with patch("django.utils.timezone.now", return_value=NOW):
        yield NOW


def _answers(*results):
    """future_schedule answering each call in turn (a result, or an exception to raise)."""
    return patch.object(flights.aviationstack, "future_schedule", side_effect=list(results))


def _verify(iad, united, **over):
    kwargs = dict(
        airline=united, flight_number="918", airport=iad, direction="arrival", flight_date=FAR
    )
    kwargs.update(over)
    return flights.verify(**kwargs)


def test_found_the_other_way_reads_wrong_direction(iad, united, now):
    with _answers(av.NOT_FOUND, DEPARTS) as future:
        row = _verify(iad, united)
    assert [c.kwargs["direction"] for c in future.call_args_list] == ["arrival", "departure"]
    assert all(c.kwargs["airport_iata"] == "IAD" for c in future.call_args_list)
    assert all(c.kwargs["date"] == FAR for c in future.call_args_list)
    assert row.flight.direction == "arrival" and row.flight.status == Flight.Status.NOT_FOUND
    pill = row.pill(position="pickup")
    assert pill["state"] == "wrong_direction"
    assert pill["label"] == "UA 918 · Departs IAD 17:35 EDT"
    assert pill["warning"] == (
        "UA 918 departs from IAD at 17:35 EDT. "
        "This stop is a pickup, which expects an arriving flight."
    )


def test_found_the_first_time_never_asks_the_other_way(iad, united, now):
    with _answers(DEPARTS) as future:
        row = _verify(iad, united, direction="departure")
    assert future.call_count == 1
    assert row.pill()["state"] == "verified"
    assert Flight.objects.count() == 1


def test_missing_both_ways_stays_not_found_with_the_warning(iad, united, now):
    with _answers(av.NOT_FOUND, av.NOT_FOUND) as future:
        row = _verify(iad, united)
    assert future.call_count == 2
    pill = row.pill(position="pickup")
    assert pill["state"] == "not_found"
    assert pill["warning"] == (
        "No UA 918 arriving at IAD on Oct 15. "
        "Check the flight number and the airport: the flight may use a different airport."
    )


@pytest.mark.parametrize("code", ["rate_limited", "server", "transport"])
def test_a_failed_second_call_asks_the_editor_to_check_again(iad, united, now, code):
    """aviationstack 429s calls closer than ~11 s apart and this client does not pace, so
    the second call can fail: the stop still gets its not-found answer, nothing raises,
    nothing is cached for the other way, and the pill says when to look again (fix 2)."""
    with _answers(av.NOT_FOUND, av.AviationstackError(code, "busy", 429)):
        row = _verify(iad, united)
    pill = row.pill(position="pickup")
    assert pill["state"] == "not_found"
    assert pill["recheck_after"] == flights.RECHECK_SECONDS == 12
    assert pill["warning"] == (
        "No UA 918 arriving at IAD on Oct 15. Still checking whether it is a departing flight…"
    )
    assert not Flight.objects.filter(direction="departure").exists()
    assert "opposite_direction" not in Flight.objects.get(direction="arrival").raw
    assert pill["warning_final"] == (
        "No UA 918 arriving at IAD on Oct 15. "
        "Check the flight number and the airport: the flight may use a different airport."
    ), "what the editor shows if its re-check gets no answer (fix round 2)"


def test_still_checking_mirrors_for_a_departing_stop(iad, united, now):
    with _answers(av.NOT_FOUND, av.AviationstackError("rate_limited", "busy", 429)):
        pill = _verify(iad, united, direction="departure").pill(position="dropoff")
    assert pill["warning"] == (
        "No UA 918 departing from IAD on Oct 15. Still checking whether it is an arriving flight…"
    )
    assert pill["warning_final"] == (
        "No UA 918 departing from IAD on Oct 15. "
        "Check the flight number and the airport: the flight may use a different airport."
    )


def test_only_a_pending_pill_carries_a_final_warning(iad, united, now):
    with _answers(av.NOT_FOUND, av.NOT_FOUND):
        pill = _verify(iad, united).pill(position="pickup")
    assert "warning_final" not in pill and "recheck_after" not in pill


def test_the_recheck_spends_one_call_on_the_other_way_only(iad, united, now):
    """12 s later the stop's not-found row is inside its re-check window (1 h future,
    5 min live), so it comes from the cache; the only call is the other direction."""
    with _answers(av.NOT_FOUND, av.AviationstackError("rate_limited", "busy", 429)):
        _verify(iad, united)
    with (
        patch("django.utils.timezone.now", return_value=NOW + timedelta(seconds=12)),
        _answers(DEPARTS) as future,
    ):
        row = _verify(iad, united, recheck=True)
    assert [c.kwargs["direction"] for c in future.call_args_list] == ["departure"]
    pill = row.pill(position="pickup")
    assert pill["state"] == "wrong_direction" and "recheck_after" not in pill


def test_a_recheck_refused_again_ends_with_the_final_wording(iad, united, now):
    with _answers(av.NOT_FOUND, av.AviationstackError("rate_limited", "busy", 429)):
        _verify(iad, united)
    with _answers(av.AviationstackError("rate_limited", "busy", 429)):
        pill = _verify(iad, united, recheck=True).pill(position="pickup")
    assert pill["state"] == "not_found" and "recheck_after" not in pill
    assert pill["warning"] == (
        "No UA 918 arriving at IAD on Oct 15. "
        "Check the flight number and the airport: the flight may use a different airport."
    )


def test_a_genuinely_missing_other_way_never_asks_for_a_recheck(iad, united, now):
    with _answers(av.NOT_FOUND, av.NOT_FOUND):
        pill = _verify(iad, united).pill(position="pickup")
    assert "recheck_after" not in pill
    assert pill["warning"].endswith("the flight may use a different airport.")


def test_a_refusal_that_waiting_cannot_fix_never_asks_for_a_recheck(iad, united, now):
    with _answers(av.NOT_FOUND, av.AviationstackError("quota", "used up", 429)):
        pill = _verify(iad, united).pill(position="pickup")
    assert pill["state"] == "not_found" and "recheck_after" not in pill


def test_a_later_check_retries_only_the_other_way(iad, united, now):
    """The stop's own answer is cached, so the next click spends its one call on the
    direction that failed — and a correct answer then shows."""
    with _answers(av.NOT_FOUND, av.AviationstackError("rate_limited", "busy", 429)):
        _verify(iad, united)
    with _answers(DEPARTS) as future:
        row = _verify(iad, united)
    assert [c.kwargs["direction"] for c in future.call_args_list] == ["departure"]
    assert row.pill(position="pickup")["state"] == "wrong_direction"
    assert "recheck_after" not in row.pill()


def test_both_answers_cached_means_no_calls(iad, united, now):
    with _answers(av.NOT_FOUND, DEPARTS):
        _verify(iad, united)
    with _answers() as future:
        row = _verify(iad, united)
    future.assert_not_called()
    assert row.pill()["state"] == "wrong_direction"


def test_the_opposite_answer_is_cached_under_its_own_direction(iad, united, now):
    """Not poisoned: a stop later set the right way round reads the true departure from
    the cache, and the arrival key still says not found."""
    with _answers(av.NOT_FOUND, DEPARTS):
        _verify(iad, united)
    with _answers() as future:
        right_way = _verify(iad, united, direction="departure")
    future.assert_not_called()
    flight = right_way.flight
    assert flight.direction == "departure" and flight.status == Flight.Status.SCHEDULED
    assert right_way.pill(position="dropoff")["state"] == "verified"
    assert right_way.pill()["label"] == "UA 918 · Departs 17:35 EDT"
    assert right_way.pill()["warning"] == ""
    arrival = Flight.objects.get(direction="arrival")
    assert arrival.status == Flight.Status.NOT_FOUND and arrival.scheduled_at is None


def test_a_refetched_stop_row_forgets_a_stale_opposite(iad, united, now):
    """After the stop's window passes, its row is answered afresh; an opposite that has
    since gone missing no longer turns it into wrong_direction."""
    with _answers(av.NOT_FOUND, DEPARTS):
        _verify(iad, united)
    later = NOW + timedelta(hours=25)
    with (
        patch("django.utils.timezone.now", return_value=later),
        _answers(av.NOT_FOUND, av.NOT_FOUND),
    ):
        row = _verify(iad, united)
    assert row.pill()["state"] == "not_found"


def test_days_one_to_seven_are_checked_both_ways_like_any_scheduled_day(iad, united, now):
    """Two days out is a schedule lookup now, so the wrong-direction check runs there too."""
    with _answers(av.NOT_FOUND, DEPARTS) as future:
        row = _verify(iad, united, flight_date=NEAR)
    assert [c.kwargs["date"] for c in future.call_args_list] == [NEAR, NEAR]
    assert row.pill(position="pickup")["state"] == "wrong_direction"


def test_lookup_alone_still_asks_one_direction_only(iad, united, now):
    """`lookup` is the cache's single-direction primitive; only `verify` looks both ways."""
    with _answers(av.NOT_FOUND) as future:
        row = flights.lookup(
            airline=united, flight_number="918", airport=iad, direction="arrival", flight_date=FAR
        )
    assert future.call_count == 1 and row.pill()["state"] == "not_found"
