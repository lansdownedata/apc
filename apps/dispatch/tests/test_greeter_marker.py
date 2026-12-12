"""A trip's greeter shows beside the trip on the dispatch board and drawer, and never
touches coverage, status or the monitor's alerts."""

from datetime import timedelta

import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from apps.dispatch import monitoring
from apps.dispatch.models import DispatchAlertConfig, DispatchException
from apps.leads.factories import LeadFactory
from apps.leads.models import Lead
from apps.reservations.factories import GreeterFactory, ReservationFactory

pytestmark = pytest.mark.django_db

DAY = timezone.localdate() + timedelta(days=30)


def _trip(**kw):
    lead = kw.pop("lead", None) or LeadFactory(status=Lead.Status.BOOKED)
    return ReservationFactory(lead=lead, pickup_date=DAY, pickup_time=timezone.now().time(), **kw)


def _board(client):
    return client.get(reverse("dispatch_board"), {"view": "day", "day": DAY.isoformat()})


def test_drawer_names_an_assigned_greeter(logged_in_client):
    trip = _trip()
    GreeterFactory(reservation=trip, first_name="Ana", last_name="Diaz")

    body = logged_in_client.get(reverse("dispatch_assign_panel", args=[trip.pk])).content.decode()

    assert "Greeter · Ana Diaz" in body


def test_drawer_flags_an_unassigned_greeter(logged_in_client):
    trip = _trip()
    GreeterFactory(reservation=trip, first_name="", last_name="")

    body = logged_in_client.get(reverse("dispatch_assign_panel", args=[trip.pk])).content.decode()

    assert "Greeter unassigned" in body


def test_drawer_ignores_an_order_level_greeter(logged_in_client):
    trip = _trip()
    GreeterFactory(order_level=True, lead=trip.lead, first_name="Ana", last_name="Diaz")

    body = logged_in_client.get(reverse("dispatch_assign_panel", args=[trip.pk])).content.decode()

    assert "data-greeter-marker" not in body


def test_board_shows_the_marker_and_its_queries_stay_flat(logged_in_client):
    def queries(trips: int) -> int:
        for _ in range(trips):
            GreeterFactory(reservation=_trip(), first_name="", last_name="")
        with CaptureQueriesContext(connection) as ctx:
            body = _board(logged_in_client).content.decode()
        assert "Greeter unassigned" in body
        return len(ctx)

    one = queries(1)
    assert queries(3) == one


def test_an_unassigned_greeter_raises_no_dispatch_alert():
    cfg = DispatchAlertConfig.load()
    when = timezone.localtime() + timedelta(hours=40)
    trip = ReservationFactory(
        lead=LeadFactory(status=Lead.Status.BOOKED),
        pickup_date=when.date(),
        pickup_time=when.time().replace(microsecond=0),
    )
    baseline = monitoring.evaluate(trip, cfg, timezone.now())
    GreeterFactory(reservation=trip, first_name="", last_name="")

    assert monitoring.evaluate(trip, cfg, timezone.now()) == baseline
    monitoring.run_dispatch_monitor()
    assert {e.kind for e in DispatchException.objects.filter(reservation=trip)} == set(baseline)


@pytest.mark.parametrize(
    ("person", "said"),
    [
        ({"first_name": "Ana", "last_name": "Diaz"}, "Greeter · Ana Diaz"),
        ({}, "Greeter unassigned"),
    ],
)
def test_the_compact_board_marker_has_an_accessible_name(person, said):
    """The board's marker is an icon alone: a screen reader hears what the tooltip shows."""
    import re

    from django.template.loader import render_to_string

    trip = _trip()
    GreeterFactory(reservation=trip, **{"first_name": "", "last_name": "", **person})

    html = render_to_string("components/greeter_marker.html", {"trip": trip, "compact": 1})

    tag = re.search(r"<span data-greeter-marker[^>]*>", html).group(0)
    assert 'role="img"' in tag and f'aria-label="{said}"' in tag
    assert '<i class="ti ti-user-star text-[13px]" aria-hidden="true">' in html
