"""Greeters on the planner's wedding page (spec 2026-12-11, "Telling the customer"). The
page shows no money, so a greeter is a schedule line, never a price. A trip's greeter
follows its trip: the person shows once that trip is Dispatched, as the driver does. An
order's greeter sits in its own day; its person shows once the order is booked and a person
is set."""

import html
import re
from datetime import time
from decimal import Decimal
from unittest.mock import patch

import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from apps.accounts.factories import UserFactory
from apps.contacts.factories import ContactFactory
from apps.leads.models import Lead
from apps.planners import selectors, services
from apps.planners.tests.test_dashboard import PASSWORD, _day, _page, _wedding
from apps.reservations.factories import GreeterFactory
from apps.reservations.models import Reservation

pytestmark = [pytest.mark.django_db, pytest.mark.usefixtures("two_factor_off")]

LA = "America/Los_Angeles"


@pytest.fixture
def planner(client):
    contact = ContactFactory(name="Dana Planner", email="dana@example.com", phone="(571) 555-0142")
    with patch("apps.notifications.email.deliver_html_email", return_value="pm-1"):
        account, _ = services.invite(contact, actor=UserFactory())
    services.register(account, PASSWORD)
    client.post(reverse("planners:login"), {"email": "dana@example.com", "password": PASSWORD})
    return account


def _trip_greeter(trip, **kw):
    kw.setdefault("amount", Decimal("90"))
    kw.setdefault("first_name", "Tomas")
    kw.setdefault("last_name", "Reyes")
    kw.setdefault("mobile", "+13105550199")
    greeter = GreeterFactory(reservation=trip, lead=trip.lead, **kw)
    trip.refresh_extras_total()
    return greeter


def _order_greeter(lead, **kw):
    kw.setdefault("amount", Decimal("150"))
    kw.setdefault("service_date", _day())
    kw.setdefault("start_time", time(11, 30))
    kw.setdefault("timezone", "America/New_York")
    kw.setdefault("mobile", "+12025550142")
    return GreeterFactory(order_level=True, lead=lead, **kw)


def _day_of(lead, day):
    return next(d for d in selectors.dashboard(lead)["days"] if d["date"] == day)


def test_a_trips_greeter_shows_without_its_person_until_the_trip_is_dispatched(client, planner):
    lead, (trip,) = _wedding(planner)
    _trip_greeter(trip)

    [row] = _day_of(lead, trip.pickup_date)["runs"][0]["trips"]
    assert row["greeters"] == [None]
    body = _page(client, lead)
    assert "Greeter" in body and "Tomas Reyes" not in body and "555-0199" not in body

    Reservation.objects.filter(pk=trip.pk).update(trip_status=Reservation.TripStatus.DISPATCHED)

    [row] = _day_of(lead, trip.pickup_date)["runs"][0]["trips"]
    assert row["greeters"] == [
        {"name": "Tomas Reyes", "cell": {"tel": "+13105550199", "display": "(310) 555-0199"}}
    ]
    body = _page(client, lead)
    assert "Tomas Reyes" in body and "tel:+13105550199" in body


def test_an_order_greeter_shows_in_its_day_with_its_person_once_booked(client, planner):
    lead, (trip,) = _wedding(planner)
    _order_greeter(lead)

    day = _day_of(lead, trip.pickup_date)
    [greeter] = day["greeters"]
    assert greeter["time"] == "11:30 AM"
    assert greeter["abbr"] in ("EST", "EDT") and greeter["away"] is False
    assert greeter["person"] == {
        "name": "Ana Diaz",
        "cell": {"tel": "+12025550142", "display": "(202) 555-0142"},
    }
    body = _page(client, lead)
    assert "Ana Diaz" in body and "tel:+12025550142" in body


def test_an_order_greeter_with_no_person_yet_says_so(client, planner):
    lead, (trip,) = _wedding(planner)
    _order_greeter(lead, first_name="", last_name="", mobile="")

    [greeter] = _day_of(lead, trip.pickup_date)["greeters"]

    assert greeter["person"] is None
    text = html.unescape(_page(client, lead))
    assert "Your greeter\u2019s name and cell appear here once assigned." in text


def test_an_order_greeter_on_a_day_with_no_trips_gets_its_own_day(client, planner):
    lead, _ = _wedding(planner)
    _order_greeter(lead, service_date=_day(31), timezone=LA, start_time=time(8, 0))

    day = _day_of(lead, _day(31))

    assert day["runs"] == []
    [greeter] = day["greeters"]
    assert greeter["time"] == "8:00 AM" and greeter["abbr"] in ("PST", "PDT")
    assert greeter["away"] is True, "the wedding runs on Eastern time"


def test_an_unbooked_wedding_shows_no_greeter_and_no_person(client, planner):
    lead, (trip,) = _wedding(planner)
    Lead.objects.filter(pk=lead.pk).update(status=Lead.Status.QUOTED)
    _order_greeter(lead)
    _trip_greeter(trip)

    body = _page(client, lead)

    assert "Ana Diaz" not in body and "Tomas Reyes" not in body
    assert "data-trip-greeter" not in body and "data-order-greeters" not in body
    assert "Greeter" not in body


def test_a_dispatched_trips_greeter_with_no_person_yet_says_details_are_on_the_way(client, planner):
    lead, (trip,) = _wedding(planner)
    _trip_greeter(trip, first_name="", last_name="", mobile="")
    assert "Greeter details are on the way" not in html.unescape(_page(client, lead))

    Reservation.objects.filter(pk=trip.pk).update(trip_status=Reservation.TripStatus.DISPATCHED)

    assert "Greeter details are on the way for this trip." in html.unescape(_page(client, lead))


def test_cancelled_and_free_greeters_are_left_off_like_cancelled_trips(client, planner):
    lead, (trip,) = _wedding(planner)
    _order_greeter(
        lead,
        first_name="Refunded",
        cancelled_at=timezone.now(),
        revenue_status=Reservation.RevenueStatus.REVERSED,
    )
    _order_greeter(lead, first_name="Kept", cancelled_at=timezone.now())
    _order_greeter(lead, first_name="Free", amount=Decimal("0"))

    assert _day_of(lead, trip.pickup_date)["greeters"] == []
    body = _page(client, lead)
    assert "Refunded" not in body and "Kept Diaz" not in body and "Free Diaz" not in body


def test_the_page_still_shows_no_money_with_greeters(client, planner):
    lead, (trip,) = _wedding(planner)
    _trip_greeter(trip)
    _order_greeter(lead)
    Reservation.objects.filter(pk=trip.pk).update(trip_status=Reservation.TripStatus.DISPATCHED)

    body = re.sub(r"\?v=\d+", "", _page(client, lead))

    assert "Greeter" in body
    assert not re.search(r"\$\s?\d", body)


def test_greeters_cost_one_query_whatever_their_number(client, planner):
    lead, trips = _wedding(planner, trips=3)

    def count() -> int:
        with CaptureQueriesContext(connection) as ctx:
            _page(client, lead)
        return len(ctx.captured_queries)

    _trip_greeter(trips[0])
    _order_greeter(lead)
    count()  # the first read pays for singletons (task config, archive grace) once
    one = count()
    for trip in trips:
        _trip_greeter(trip)
        _order_greeter(lead)

    assert count() == one
