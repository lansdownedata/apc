"""The one verify endpoint both the editor and the drawer post to (spec §6.3)."""

import json
from datetime import UTC, date, datetime
from unittest.mock import patch

import pytest
from django.urls import reverse

from apps.accounts.factories import UserFactory
from apps.addresses.factories import AirlineFactory, AirportFactory
from apps.integrations.aviationstack import AviationstackError
from apps.reservations import views
from apps.reservations.factories import FlightFactory
from apps.reservations.flights import FlightLookupError

pytestmark = pytest.mark.django_db

NOW = datetime(2026, 9, 1, 15, 0, tzinfo=UTC)


@pytest.fixture
def staff(client):
    client.force_login(UserFactory())
    return client


@pytest.fixture
def iad():
    return AirportFactory(iata="IAD", timezone="America/New_York")


@pytest.fixture
def united():
    return AirlineFactory(iata="UA", name="United Airlines")


def _post(client, payload):
    return client.post(
        reverse("flight_verify"), data=json.dumps(payload), content_type="application/json"
    )


def _body(iad, united, **over):
    base = {
        "airport": iad.pk,
        "airline": united.pk,
        "flight": "123",
        "date": "2026-10-15",
        "direction": "arrival",
        "time": "16:45",
    }
    base.update(over)
    return base


def test_requires_login(client, iad, united):
    resp = _post(client, _body(iad, united))
    assert resp.status_code == 302 and "/portal/login/" in resp["Location"]


def test_get_is_not_allowed(staff):
    assert staff.get(reverse("flight_verify")).status_code == 405


def test_url_lives_under_portal_reservations():
    assert reverse("flight_verify") == "/portal/reservations/flights/verify/"


@pytest.mark.parametrize(
    "over, code",
    [
        ({"airport": 999999}, "airport"),
        ({"airline": ""}, "airline"),
        ({"flight": "UA12"}, "flight"),
        ({"direction": "sideways"}, "direction"),
        ({"direction": ""}, "direction"),
        ({"date": ""}, "date"),
        ({"date": "Oct 15"}, "date"),
    ],
)
def test_bad_input_is_400_with_a_code(staff, iad, united, over, code):
    resp = _post(staff, _body(iad, united, **over))
    assert resp.status_code == 400
    assert resp.json()["code"] == code and resp.json()["error"]


def test_invalid_json_is_400(staff):
    resp = staff.post(reverse("flight_verify"), data="{nope", content_type="application/json")
    assert resp.status_code == 400 and resp.json()["code"] == "bad_request"


def test_success_returns_the_pill_and_passes_the_time_through(staff, iad, united):
    row = FlightFactory(
        airline=united,
        airport=iad,
        flight_number="123",
        flight_date=date(2026, 10, 15),
        direction="arrival",
        scheduled_at=datetime(2026, 10, 15, 21, 35, tzinfo=UTC),
        checked_at=NOW,
    )
    with patch.object(views.flights, "lookup", return_value=row) as lookup:
        resp = _post(staff, _body(iad, united))
    assert resp.status_code == 200
    kwargs = lookup.call_args.kwargs
    assert kwargs["airline"] == united and kwargs["airport"] == iad
    assert kwargs["flight_number"] == "123" and kwargs["direction"] == "arrival"
    assert kwargs["flight_date"] == date(2026, 10, 15)
    assert kwargs["preferred_time"].strftime("%H:%M") == "16:45"
    body = resp.json()
    assert body["state"] == "verified" and body["label"] == "UA 123 · Lands 17:35 EDT"
    assert body["refresh_allowed_at"] and body["chip"] == "chip-ok"


def test_blank_or_garbled_time_is_simply_no_preference(staff, iad, united):
    row = FlightFactory(airline=united, airport=iad)
    with patch.object(views.flights, "lookup", return_value=row) as lookup:
        _post(staff, _body(iad, united, time="noon"))
    assert lookup.call_args.kwargs["preferred_time"] is None


def test_a_retired_airline_can_still_be_looked_up(staff, iad, united):
    """The flight was booked on that carrier — retiring it stops new bookings, not lookups
    (spec §9)."""
    united.is_active = False
    united.save(update_fields=["is_active"])
    row = FlightFactory(airline=united, airport=iad)
    with patch.object(views.flights, "lookup", return_value=row):
        assert _post(staff, _body(iad, united)).status_code == 200


def test_lookup_refusal_is_400_with_its_code(staff, iad, united):
    with patch.object(
        views.flights,
        "lookup",
        side_effect=FlightLookupError("past_date", "The trip date has passed."),
    ):
        resp = _post(staff, _body(iad, united))
    assert resp.status_code == 400
    assert resp.json() == {"error": "The trip date has passed.", "code": "past_date"}


def test_an_airport_with_no_scheduled_service_is_400_without_calling_the_provider(
    staff, iad, united
):
    """Real (unmocked) flights.lookup — Andrews-style airports must be refused before any
    aviationstack call, not just when the caller happens to mock lookup() away."""
    iad.has_scheduled_service = False
    iad.save()
    with patch("apps.integrations.aviationstack.future_schedule") as future:
        resp = _post(staff, _body(iad, united))
    assert resp.status_code == 400
    assert resp.json()["code"] == "no_scheduled_service"
    future.assert_not_called()


def test_a_private_tail_number_is_400_without_calling_the_provider(staff, iad):
    """Real (unmocked) flights.lookup — a well-formed tail number must reach it (and get
    refused there with a clear message) rather than being rejected earlier by the view's
    own digits-only format check, which would surface the wrong ('digits only') reason."""
    from apps.addresses.models import Airline

    private = Airline.objects.get(iata="N")
    with patch("apps.integrations.aviationstack.future_schedule") as future:
        resp = _post(staff, _body(iad, private, flight="N561FX"))
    assert resp.status_code == 400
    assert resp.json()["code"] == "private_flight"
    future.assert_not_called()


@pytest.mark.parametrize(
    "code, message",
    [
        ("not_configured", "Flight verification isn't configured — add AVIATIONSTACK_API_KEY."),
        ("invalid_key", "Flight service rejected our API key."),
        ("plan", "Your aviationstack plan doesn't include this lookup."),
        ("rate_limited", "Flight service is busy — please try again in a moment."),
        ("quota", "Monthly flight lookups are used up."),
        ("transport", "Couldn't reach the flight service — try again."),
        ("server", "Couldn't reach the flight service — try again."),
    ],
)
def test_provider_errors_are_503_with_spec_copy(staff, iad, united, code, message):
    with patch.object(views.flights, "lookup", side_effect=AviationstackError(code, "x", 429)):
        resp = _post(staff, _body(iad, united))
    assert resp.status_code == 503
    assert resp.json() == {"error": message, "code": code}


# --- a flight that doesn't fit the stop (feedback A6/A7) ---------------------------------


def _departs():
    from apps.integrations import aviationstack as av

    return av.FlightResult(
        found=True,
        status="scheduled",
        scheduled_at=datetime(2026, 10, 15, 21, 35, tzinfo=UTC),
        other_airport_iata="DEN",
    )


def _post_real(staff, iad, united, answers, **over):
    """Through the real flights.verify, only aviationstack faked."""
    from apps.reservations import flights

    with (
        patch("django.utils.timezone.now", return_value=NOW),
        patch.object(flights.aviationstack, "future_schedule", side_effect=answers) as future,
    ):
        resp = _post(staff, _body(iad, united, **over))
    return resp, future


@pytest.mark.parametrize(
    "direction, position, warning",
    [
        (
            "arrival",
            "pickup",
            "UA 123 departs from IAD at 17:35 EDT. "
            "This stop is a pickup, which expects an arriving flight.",
        ),
        (
            "departure",
            "dropoff",
            "UA 123 lands at IAD at 17:35 EDT. "
            "This stop is a drop-off, which expects a departing flight.",
        ),
        (
            "arrival",
            "",
            "UA 123 departs from IAD at 17:35 EDT. This stop is set to Arriving.",
        ),
        (
            "departure",
            "sideways",
            "UA 123 lands at IAD at 17:35 EDT. This stop is set to Departing.",
        ),
    ],
)
def test_a_flight_found_the_other_way_returns_wrong_direction(
    staff, iad, united, direction, position, warning
):
    from apps.integrations import aviationstack as av

    resp, future = _post_real(
        staff, iad, united, [av.NOT_FOUND, _departs()], direction=direction, position=position
    )
    assert resp.status_code == 200
    body = resp.json()
    assert future.call_count == 2
    assert body["state"] == "wrong_direction" and body["chip"] == "chip-warn"
    word = "Departs" if direction == "arrival" else "Lands"
    assert body["label"] == f"UA 123 · {word} IAD 17:35 EDT"
    assert body["warning"] == warning
    assert body["direction"] == direction


def test_not_found_both_ways_returns_the_warning(staff, iad, united):
    from apps.integrations import aviationstack as av

    resp, _ = _post_real(staff, iad, united, [av.NOT_FOUND, av.NOT_FOUND], position="pickup")
    body = resp.json()
    assert resp.status_code == 200 and body["state"] == "not_found"
    assert body["warning"] == (
        "No UA 123 arriving at IAD on Oct 15. "
        "Check the flight number and the airport: the flight may use a different airport."
    )


def test_a_rate_limited_second_call_is_still_a_200(staff, iad, united):
    from apps.integrations import aviationstack as av

    resp, _ = _post_real(
        staff,
        iad,
        united,
        [av.NOT_FOUND, av.AviationstackError("rate_limited", "busy", 429)],
        position="pickup",
    )
    assert resp.status_code == 200
    assert resp.json()["state"] == "not_found"
    assert resp.json()["recheck_after"] == 12
    assert resp.json()["warning_final"].endswith("the flight may use a different airport.")
    assert resp.json()["warning"] == (
        "No UA 123 arriving at IAD on Oct 15. Still checking whether it is a departing flight…"
    )


def test_the_editors_recheck_gets_the_final_answer(staff, iad, united):
    """`recheck` marks the editor's one automatic re-verify: refused again, it ends."""
    from apps.integrations import aviationstack as av

    _post_real(
        staff, iad, united, [av.NOT_FOUND, av.AviationstackError("rate_limited", "busy", 429)]
    )
    resp, future = _post_real(
        staff,
        iad,
        united,
        [av.AviationstackError("rate_limited", "busy", 429)],
        position="pickup",
        recheck=True,
    )
    body = resp.json()
    assert future.call_count == 1 and future.call_args.kwargs["direction"] == "departure"
    assert resp.status_code == 200 and "recheck_after" not in body
    assert body["warning"].endswith("the flight may use a different airport.")


def test_a_verified_flight_carries_an_empty_warning(staff, iad, united):
    resp, future = _post_real(staff, iad, united, [_departs()], direction="departure")
    assert future.call_count == 1
    assert resp.json()["state"] == "verified" and resp.json()["warning"] == ""
