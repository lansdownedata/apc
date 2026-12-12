"""`affiliate_cost` and `cost_ratio_pct` are internal (spec 2026-09-05 §3.6).

The affiliate seeing what we sold their trip for is a business problem, not a display bug —
and so is the customer seeing what we paid. These assert on the NUMBERS rather than the field
names, so a value reaching a surface under any label still fails.

The cost is chosen to be unmistakable: 1234.56 appears nowhere else in a fixture.
"""

from datetime import date, time
from decimal import Decimal

import pytest
from django.urls import reverse

from apps.dispatch.factories import AssignmentFactory, VendorFactory
from apps.leads import services as lead_services
from apps.leads.factories import LeadFactory
from apps.leads.models import Lead
from apps.reservations.factories import ReservationFactory

pytestmark = pytest.mark.django_db

COST = Decimal("1234.56")
RATIO = Decimal("63.21")
# Paid by the factor instead of a flat rate, the trip below owes its vendor 63.21% of
# 1952.80 — a number no fixture holds, only `Reservation.vendor_pay` can produce.
FACTOR_PAY = Decimal("1234.36")
# What must not appear, in every rendering these surfaces plausibly use.
FORBIDDEN = ("1234.56", "1,234.56", "63.21", "1234.6", "63.2", "1234.36", "1,234.36", "1234.4")


def _assert_clean(text: str, where: str) -> None:
    for needle in FORBIDDEN:
        assert needle not in text, f"{needle!r} leaked into {where}"


@pytest.fixture(params=["flat", "factor"])
def costed_lead(request):
    """Every surface is checked twice: a trip paying a flat rate, and one paying by factor."""
    lead = LeadFactory(status=Lead.Status.QUOTED)
    ReservationFactory(
        lead=lead,
        rate=Decimal("1952.80"),
        hours=Decimal("1"),
        min_hours=0,
        pickup_date=date(2026, 11, 14),
        pickup_time=time(9, 30),
        pickup_timezone="America/New_York",
        affiliate_cost=COST if request.param == "flat" else 0,
        cost_ratio_pct=RATIO,
    )
    return lead


def test_the_factor_fixture_really_owes_the_forbidden_number():
    trip = ReservationFactory(rate=Decimal("1952.80"), hours=1, min_hours=0, cost_ratio_pct=RATIO)
    assert trip.vendor_pay == FACTOR_PAY


# --- customer-facing ---------------------------------------------------------
def test_the_public_quote_page_never_shows_it(client, costed_lead):
    token = lead_services.make_deposit_token(costed_lead)

    body = client.get(reverse("quote_page", args=[token])).content.decode()

    _assert_clean(body, "the public quote page")


def test_the_pay_page_never_shows_it(client, costed_lead):
    token = lead_services.make_deposit_token(costed_lead)

    resp = client.get(reverse("quote_pay", args=[token]))

    _assert_clean(resp.content.decode(), "the pay page")


def test_the_quote_message_never_carries_it(costed_lead):
    from apps.messaging.touchpoint_templates import build_context

    context = build_context(costed_lead)

    _assert_clean(" ".join(str(v) for v in context.values()), "the touch-point context")


# --- vendor-facing -----------------------------------------------------------
def test_the_vendor_offer_email_never_shows_our_sell_price_or_cost(costed_lead):
    """The affiliate is quoted a payout. What we sell it for is none of their business."""
    from apps.dispatch.services import offer_email_context

    reservation = costed_lead.reservations.first()
    assignment = AssignmentFactory(
        reservation=reservation, vendor=VendorFactory(), payout=Decimal("900.00")
    )

    context = offer_email_context(assignment)

    _assert_clean(" ".join(str(v) for v in context.values()), "the vendor offer context")


def test_the_affiliate_trip_sheet_never_shows_it(costed_lead):
    from apps.reservations.services import trip_sheet_text

    reservation = costed_lead.reservations.first()
    AssignmentFactory(reservation=reservation, vendor=VendorFactory(), payout=Decimal("900.00"))

    _assert_clean(trip_sheet_text(reservation), "the trip sheet")


def test_the_driver_page_never_shows_it(client, costed_lead, settings):
    """The driver runs the trip from this page; neither our cost nor their payout is on it."""
    from apps.dispatch.models import Assignment
    from apps.reservations.acknowledgements import make_driver_link_token
    from apps.reservations.models import Reservation
    from apps.reservations.services import set_trip_status

    settings.LOCATIONIQ_PUBLIC_KEY = "pk.public"
    costed_lead.status = Lead.Status.BOOKED
    costed_lead.save(update_fields=["status"])
    reservation = costed_lead.reservations.first()
    assignment = AssignmentFactory(
        reservation=reservation,
        vendor=VendorFactory(),
        status=Assignment.Status.CONFIRMED,
        payout=Decimal("987.65"),
    )
    set_trip_status(reservation, Reservation.TripStatus.DISPATCHED)

    resp = client.get(reverse("driver_link", args=[make_driver_link_token(assignment)]))

    assert resp.status_code == 200
    body = resp.content.decode()
    assert reservation.reference in body, "the live page rendered, not the dead view"
    _assert_clean(body, "the driver page")
    for payout in ("987.65", "987.6"):
        assert payout not in body, f"the payout {payout!r} leaked into the driver page"


# --- integrations ------------------------------------------------------------
def test_the_limoanywhere_booking_payload_never_carries_it(costed_lead):
    from apps.integrations.la_sync import build_booking_payload

    reservation = costed_lead.reservations.first()

    payload = build_booking_payload(reservation, search_result_id=1)

    _assert_clean(str(payload), "the LA booking payload")


def test_the_limoanywhere_rate_lookup_never_carries_it(costed_lead, monkeypatch):
    """The rate lookup goes out *before* the booking — it must be clean too."""
    from apps.integrations.la_sync import build_rate_lookup_payload

    # This payload geocodes its stops; stub the coordinates rather than spending a
    # billed LocationIQ lookup on a test about what the payload must not contain.
    monkeypatch.setattr(
        "apps.integrations.la_sync.geocoding.geocode_stop", lambda stop: (38.9, -77.4)
    )
    reservation = costed_lead.reservations.first()

    _assert_clean(str(build_rate_lookup_payload(reservation)), "the LA rate-lookup payload")


def test_the_gnet_payload_never_carries_it(costed_lead):
    from apps.integrations.gnet import build_send_payload

    reservation = costed_lead.reservations.first()
    assignment = AssignmentFactory(
        reservation=reservation,
        vendor=VendorFactory(gnet_grid_id="GRID123"),
        payout=Decimal("900.00"),
    )

    _assert_clean(str(build_send_payload(assignment)), "the GNet farm-out payload")


# --- the driver link's messages ----------------------------------------------------------
def _booked_trip(lead):
    lead.status = Lead.Status.BOOKED
    lead.save(update_fields=["status"])
    return lead.reservations.first()


def _assert_no_money(text: str, where: str) -> None:
    """Our cost, the customer's price and the vendor's payout: none of it."""
    _assert_clean(text, where)
    for needle in ("1952.8", "1,952.8", "987.65", "987.6", "$"):
        assert needle not in text, f"{needle!r} leaked into {where}"


def test_the_trip_confirmed_email_never_shows_it(
    costed_lead, mailoutbox, django_capture_on_commit_callbacks
):
    from apps.dispatch import services

    reservation = _booked_trip(costed_lead)
    with django_capture_on_commit_callbacks(execute=True):
        services.assign_direct(
            reservation, VendorFactory(email="ops@vendor.example"), payout=Decimal("987.65")
        )

    [message] = [m for m in mailoutbox if m.subject.startswith("Trip confirmed")]
    _assert_no_money(message.subject, "the trip-confirmed subject")
    _assert_no_money(message.body, "the trip-confirmed email")
    _assert_no_money(message.alternatives[0][0], "the trip-confirmed email's HTML")


def test_the_driver_assignment_text_never_shows_it(
    costed_lead, mailoutbox, django_capture_on_commit_callbacks
):
    from unittest.mock import patch

    from apps.dispatch import services
    from apps.fleet.factories import DriverFactory

    reservation = _booked_trip(costed_lead)
    driver = DriverFactory(phone="+15715550142", email="sam@apc.example")
    with patch("apps.integrations.podium.send_message", return_value={"uid": "m"}) as podium:
        with django_capture_on_commit_callbacks(execute=True):
            services.assign_in_house(reservation, driver)

    # The customer may hear about their driver too; only the driver's own messages count.
    [call] = [c for c in podium.call_args_list if c.kwargs["identifier"] == "+15715550142"]
    _assert_no_money(call.kwargs["body"], "the driver assignment text")
    [message] = [m for m in mailoutbox if m.to == ["sam@apc.example"]]
    _assert_no_money(message.body, "the driver assignment email")
    _assert_no_money(message.alternatives[0][0], "the driver assignment email's HTML")


# --- greeter pay (Task 12) ----------------------------------------------------------------
#
# Who a greeter is paid and how much is cost, shown to staff the way the trip's own vendor
# cost is: the trip editor and the dispatch drawer show vendor pay to every staff user, so
# greeter pay is shown to every staff user too. It never reaches a customer or a planner.

GREETER_PAY = Decimal("777.41")
GREETER_VENDOR = "Pinecrest Greeters Ltd"
GREETER_FORBIDDEN = ("777.41", "777.4", GREETER_VENDOR, "Pinecrest")


def _assert_no_greeter_pay(text: str, where: str) -> None:
    for needle in GREETER_FORBIDDEN:
        assert needle not in text, f"{needle!r} leaked into {where}"


def _greeted(lead):
    """A trip-level and an order-level greeter on `lead`, both paid to a vendor."""
    from apps.reservations.factories import GreeterFactory
    from apps.vendors.factories import VendorFactory

    vendor = VendorFactory(name=GREETER_VENDOR)
    trip = lead.reservations.first()
    GreeterFactory(
        reservation=trip, lead=lead, amount=Decimal("90"), vendor=vendor, pay_amount=GREETER_PAY
    )
    GreeterFactory(
        order_level=True,
        lead=lead,
        amount=Decimal("90"),
        vendor=vendor,
        pay_amount=GREETER_PAY,
        service_date=trip.pickup_date,
        start_time=trip.pickup_time,
        timezone=trip.pickup_timezone,
    )
    trip.refresh_extras_total()
    return lead


def test_greeter_pay_never_reaches_the_quote_or_pay_page(client, costed_lead):
    _greeted(costed_lead)
    token = lead_services.make_deposit_token(costed_lead)

    _assert_no_greeter_pay(
        client.get(reverse("quote_page", args=[token])).content.decode(), "the quote page"
    )
    _assert_no_greeter_pay(
        client.get(reverse("quote_pay", args=[token])).content.decode(), "the pay page"
    )


def test_greeter_pay_never_reaches_the_customer_portal(client, costed_lead):
    from importlib import import_module

    from django.conf import settings
    from django.http import HttpRequest

    from apps.customers import auth
    from apps.customers.factories import CustomerAccountFactory

    costed_lead.status = Lead.Status.BOOKED
    costed_lead.save(update_fields=["status"])
    _greeted(costed_lead)
    account = CustomerAccountFactory(contact=costed_lead.contact)
    request = HttpRequest()
    request.session = import_module(settings.SESSION_ENGINE).SessionStore()
    auth.sign_in(request, account)
    request.session.save()
    client.cookies[settings.SESSION_COOKIE_NAME] = request.session.session_key
    trip = costed_lead.reservations.first()

    resp = client.get(reverse("customers:trip", args=[trip.pk]))

    assert resp.status_code == 200
    _assert_no_greeter_pay(resp.content.decode(), "the customer portal trip page")


@pytest.mark.usefixtures("two_factor_off")
def test_greeter_pay_never_reaches_the_planner_portal(client, costed_lead):
    from unittest.mock import patch

    from apps.accounts.factories import UserFactory
    from apps.contacts.factories import ContactFactory
    from apps.leads.models import LeadContact
    from apps.planners import services as planners

    planner = ContactFactory(name="Dana Planner", email="dana@example.com", phone="(571) 555-0142")
    with patch("apps.notifications.email.deliver_html_email", return_value="pm-1"):
        account, _ = planners.invite(planner, actor=UserFactory())
    planners.register(account, "a-long-pass-phrase-77")
    client.post(
        reverse("planners:login"),
        {"email": "dana@example.com", "password": "a-long-pass-phrase-77"},
    )
    costed_lead.status = Lead.Status.BOOKED
    costed_lead.wedding_name = "Whitfield & Okafor"
    costed_lead.save(update_fields=["status", "wedding_name"])
    LeadContact.objects.create(
        lead=costed_lead, contact=planner, role=LeadContact.Role.LEAD_PLANNER
    )
    _greeted(costed_lead)

    resp = client.get(reverse("planners:wedding", args=[costed_lead.pk]))

    assert resp.status_code == 200
    _assert_no_greeter_pay(resp.content.decode(), "the planner's wedding page")


def test_greeter_pay_shows_to_staff_without_payments_access_like_vendor_pay(client, costed_lead):
    """Pinned together: if vendor cost is ever gated on payments access, greeter pay must be
    gated with it (and saved the same way), and this test says so."""
    from apps.accounts.factories import UserFactory

    costed_lead.status = Lead.Status.BOOKED
    costed_lead.save(update_fields=["status"])
    _greeted(costed_lead)
    agent = UserFactory()
    assert not agent.has_payments_access
    client.force_login(agent)

    body = client.get(reverse("order_detail", args=[costed_lead.pk])).content.decode()

    trip = costed_lead.reservations.first()
    assert f'"affiliateCost": {float(trip.affiliate_cost)}' in body, "the trip's vendor pay"
    assert '"payAmount": 777.41' in body, "the trip editor's greeter pay"
    assert "$777.41" in body, "the order-level greeter's pay"
    assert GREETER_VENDOR in body
