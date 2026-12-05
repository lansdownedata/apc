"""The 24-hour staff clock, end to end (owner feedback, 2026-12-04): staff pages carry no
AM/PM clock at all, while the public quote page and the affiliate trip sheet still do."""

import re
from datetime import UTC, datetime, time, timedelta
from decimal import Decimal

import pytest
from django.template.loader import render_to_string
from django.urls import reverse
from django.utils import timezone

from apps.accounts.factories import UserFactory
from apps.leads.factories import LeadFactory
from apps.leads.models import Lead
from apps.reservations.factories import ReservationFactory
from apps.reservations.models import Reservation

pytestmark = pytest.mark.django_db

AM_PM = re.compile(r"\b\d{1,2}(:\d{2})?\s?(AM|PM|[ap]\.m\.)", re.I)
DAY = timezone.localdate() + timedelta(days=20)


@pytest.fixture
def staff(client, two_factor_off):
    client.force_login(UserFactory(can_manage_payments=True))
    return client


def _order(status=Lead.Status.BOOKED, day=DAY, trip_status=None):
    lead = LeadFactory(status=status)
    extra = {"trip_status": trip_status} if trip_status else {}
    early = ReservationFactory(
        lead=lead,
        pickup_date=day,
        pickup_time=time(0, 15),
        pickup_timezone="America/Los_Angeles",
        customer_confirmed_at=datetime(2026, 11, 2, 1, 35, tzinfo=UTC),
        **extra,
    )
    late = ReservationFactory(
        lead=lead,
        pickup_date=day,
        pickup_time=time(17, 35),
        pickup_timezone="America/New_York",
        dropoff_time=time(23, 40),
        **extra,
    )
    for trip in (early, late):
        stop = trip.stops.get(sequence=0)
        stop.scheduled_time = trip.pickup_time
        stop.save(update_fields=["scheduled_time"])
    return lead, early, late


def _wedding():
    """A wedding lead from the intake: answers, a ceremony time and an out-by time."""
    return LeadFactory(
        intake_payload={
            "wedding_date": (DAY + timedelta(days=60)).isoformat(),
            "venue_name": "The Oak Barn",
            "same_site": True,
            "groups": ["guests"],
            "guest_count": 80,
            "ceremony_time": "15:00",
            "end_time": "23:30",
            "times_tbd": False,
        }
    )


def _clocks(html: str) -> list[str]:
    return [m.group(0) for m in AM_PM.finditer(html)]


def test_staff_pages_read_the_24_hour_clock(staff):
    lead, early, late = _order()
    done_lead, done, _ = _order(
        day=timezone.localdate() - timedelta(days=1), trip_status=Reservation.TripStatus.DONE
    )
    pages = {
        "lead detail": reverse("lead_detail", args=[lead.pk]),
        "order": reverse("order_detail", args=[lead.pk]),
        "leads list": reverse("lead_list"),
        "dispatch board": f"{reverse('dispatch_board')}?day={DAY.isoformat()}",
        "assign panel": reverse("dispatch_assign_panel", args=[early.pk]),
        "processing / trip review": f"{reverse('processing')}?trip={done.pk}",
        "wedding workspace": reverse("lead_detail", args=[_wedding().pk]),
    }
    seen = {}
    for name, url in pages.items():
        resp = staff.get(url)
        assert resp.status_code == 200, name
        html = resp.content.decode()
        assert _clocks(html) == [], name
        seen[name] = html
    pacific = re.compile(r"\b00:15 P[SD]T\b")  # the trip's own zone, never the viewer's
    assert pacific.search(seen["dispatch board"])
    assert "17:35" in seen["dispatch board"]
    assert pacific.search(seen["lead detail"])
    assert "17:35" in seen["order"]
    assert "15:00" in seen["wedding workspace"]  # ceremony
    assert "23:30" in seen["wedding workspace"]  # everyone out by


def test_customer_and_affiliate_output_keeps_am_pm(client):
    from apps.leads import services
    from apps.payments.factories import PaymentPlanFactory

    lead, early, late = _order(status=Lead.Status.QUOTED)
    lead.quote_expires_at = timezone.now() + timedelta(days=10)
    lead.save(update_fields=["quote_expires_at"])
    PaymentPlanFactory(lead=lead, quote_total=Decimal("185.00"), deposit_pct=50)
    quote = client.get(reverse("quote_page", args=[services.make_deposit_token(lead)]))
    assert quote.status_code == 200
    assert re.search(r"5:35 PM E[SD]T", quote.content.decode())

    sheet = render_to_string(
        "email/blocks/trip_sheet.html", {"trip": early, "stops": list(early.ordered_stops)}
    )
    assert re.search(r"12:15 AM P[SD]T", sheet)
