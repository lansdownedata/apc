"""The order page's draft banner, Discard buttons and the three completion indicators."""

import re
from datetime import date, time

import pytest
from django.urls import reverse

from apps.accounts.factories import UserFactory
from apps.contacts.factories import ContactFactory
from apps.leads import services
from apps.leads.factories import LeadFactory
from apps.leads.models import Lead
from apps.public.wedding import blank_payload
from apps.reservations.factories import ReservationFactory
from apps.reservations.models import Stop

pytestmark = pytest.mark.django_db

BANNER = "Draft: nothing is saved to the customer's history until you add a trip."
WEDDING_BANNER = (
    "Draft: nothing is saved to the customer's history until you save the wedding details."
)


@pytest.fixture
def staff_client(client):
    client.force_login(UserFactory())
    return client


def _page(client, lead) -> str:
    return client.get(reverse("lead_detail", args=[lead.pk])).content.decode()


def _trip(lead, **over):
    data = {"pickup_date": date(2026, 9, 1), "pickup_time": time(9, 0)}
    data.update(over)
    return ReservationFactory(lead=lead, **data)


def _loaded(lead):
    """The reservations the way `lead_detail` loads them: stops prefetched."""
    return list(lead.reservations.prefetch_related("stops").select_related("vehicle"))


def _lead(**over):
    return LeadFactory(contact=ContactFactory(phone="+12025550100", email=""), **over)


def test_completion_all_done():
    lead = _lead()
    _trip(lead)
    assert services.completion(lead, _loaded(lead), "set") == {
        "customer": "done",
        "trips": "done",
        "payment": "done",
    }


def test_customer_open_without_phone_or_email():
    lead = LeadFactory(contact=ContactFactory(phone="", email=""))
    assert services.completion(lead, [], "unset")["customer"] == "open"


def test_customer_done_with_only_an_email():
    lead = LeadFactory(contact=ContactFactory(phone="", email="a@example.com"))
    assert services.completion(lead, [], "unset")["customer"] == "done"


def test_trips_open_with_no_trips():
    lead = _lead()
    assert services.completion(lead, [], "set")["trips"] == "open"


def test_trips_open_when_one_trip_lacks_a_time():
    lead = _lead()
    _trip(lead)
    _trip(lead, pickup_time=None)
    assert services.completion(lead, _loaded(lead), "set")["trips"] == "open"


def test_trips_open_when_one_trip_lacks_a_dropoff_address():
    lead = _lead()
    _trip(lead)
    bare = _trip(lead)
    Stop.objects.filter(reservation=bare, sequence=1).update(address="")
    assert services.completion(lead, _loaded(lead), "set")["trips"] == "open"


def test_trips_open_when_a_trip_has_one_stop():
    lead = _lead()
    _trip(lead, stops=["Only stop"])
    assert services.completion(lead, _loaded(lead), "set")["trips"] == "open"


def test_trips_open_when_a_trip_lacks_a_vehicle():
    lead = _lead()
    trip = _trip(lead)
    trip.vehicle = None
    assert services.completion(lead, [trip], "set")["trips"] == "open"


def test_payment_warn_when_unset_or_waiting():
    lead = _lead()
    _trip(lead)
    assert services.completion(lead, _loaded(lead), "unset")["payment"] == "warn"
    assert services.completion(lead, _loaded(lead), "waiting")["payment"] == "warn"


def test_payment_open_with_no_trips():
    """No trip, no Payment button to act on: nothing to warn about yet."""
    lead = _lead()
    assert services.completion(lead, [], "unset")["payment"] == "open"
    assert services.completion(lead, [], "waiting")["payment"] == "open"


def test_completion_adds_no_queries(django_assert_num_queries):
    lead = _lead()
    _trip(lead)
    _trip(lead)
    reservations = _loaded(lead)
    for r in reservations:  # warm the lazy reads the page has already done
        list(r.stops.all())
    with django_assert_num_queries(0):
        services.completion(lead, reservations, "set")


def test_draft_banner_copy_and_discard_button(staff_client):
    lead = LeadFactory(status=Lead.Status.DRAFT, started_by=UserFactory())
    html = _page(staff_client, lead)
    assert BANNER in html
    assert "data-draft-banner" in html
    assert "data-discard" in html
    assert f'action="{reverse("lead_discard", args=[lead.pk])}"' in html
    assert "Discard this draft?" in html


def test_draft_wedding_gets_the_banner_and_discard_beside_the_summary(staff_client):
    lead = LeadFactory(status=Lead.Status.DRAFT, started_by=UserFactory())
    html = staff_client.get(reverse("lead_detail", args=[lead.pk]) + "?wedding=1").content.decode()
    assert BANNER in html
    assert "data-discard" in html


def test_draft_wedding_banner_names_the_wedding_details_and_sits_above_the_summary(
    staff_client,
):
    """A wedding leaves draft when its details are first saved, not when a trip is added."""
    lead = LeadFactory(
        status=Lead.Status.DRAFT, started_by=UserFactory(), intake_payload=blank_payload()
    )
    html = staff_client.get(reverse("lead_detail", args=[lead.pk]) + "?wedding=1").content.decode()
    assert WEDDING_BANNER in html
    assert BANNER not in html
    assert html.index("data-draft-banner") < html.index("Day-of wedding details")
    assert html.index("data-draft-banner") < html.index("Edit details\n")


def test_ordinary_draft_keeps_the_trip_sentence(staff_client):
    lead = LeadFactory(status=Lead.Status.DRAFT, started_by=UserFactory())
    html = _page(staff_client, lead)
    assert BANNER in html
    assert WEDDING_BANNER not in html


def test_draft_header_has_no_empty_actions_row(staff_client):
    lead = LeadFactory(status=Lead.Status.DRAFT, started_by=UserFactory())
    assert "data-order-actions" not in _page(staff_client, lead)


def test_new_order_header_keeps_its_actions_row(staff_client):
    lead = LeadFactory(status="new", started_by=UserFactory())
    _trip(lead)
    html = _page(staff_client, lead)
    row = html[html.index("data-order-actions") :]
    assert "Book now" in row and "Mark lost" in row


def test_header_side_column_wraps_below_the_name_on_small_screens(staff_client):
    """Status, total and the Payment button take their own row under sm, so the editable
    customer name keeps its width at 375px."""
    lead = LeadFactory(status="new", started_by=UserFactory())
    _trip(lead)
    html = _page(staff_client, lead)
    side = html[html.index("data-header-side") :].split(">", 1)[0]
    assert "w-full" in side and "sm:w-auto" in side


def test_old_booking_in_progress_banner_is_gone(staff_client):
    lead = LeadFactory(status="new", started_by=UserFactory())
    html = staff_client.get(reverse("lead_detail", args=[lead.pk]) + "?booking=1").content.decode()
    assert "Booking in progress" not in html


def test_lead_create_booking_redirects_without_the_booking_flag(staff_client):
    resp = staff_client.post(
        reverse("lead_create"),
        {"name": "Phone Booker", "phone": "+12025550100", "channel": "phone", "intent": "booking"},
    )
    assert resp.url == reverse("lead_detail", args=[Lead.objects.latest("id").pk])


def test_discard_button_on_untouched_new_order(staff_client):
    lead = LeadFactory(status="new", started_by=UserFactory())
    _trip(lead)
    html = _page(staff_client, lead)
    assert "Discard this order?" in html
    assert "Its trips are deleted. This cannot be undone." in html
    assert BANNER not in html
    assert f'action="{reverse("lead_discard", args=[lead.pk])}"' in html


def test_no_discard_button_on_quoted_order(staff_client):
    lead = LeadFactory(status="quoted", started_by=UserFactory())
    _trip(lead)
    html = _page(staff_client, lead)
    assert "data-discard" not in html
    assert BANNER not in html


def test_draft_hides_book_send_quote_and_mark_lost(staff_client):
    lead = LeadFactory(status=Lead.Status.DRAFT, started_by=UserFactory())
    html = _page(staff_client, lead)
    assert "Send quote" not in html
    assert "Book now" not in html
    assert "Mark lost" not in html


def test_progress_row_renders_three_items(staff_client):
    lead = _lead(status="new", started_by=UserFactory())
    html = _page(staff_client, lead)
    found = re.findall(r'data-progress="(\w+)" data-state="(\w+)"', html)
    assert found == [("customer", "done"), ("trips", "open"), ("payment", "open")]


def test_progress_row_has_no_box_or_border(staff_client):
    html = _page(staff_client, _lead(status="new", started_by=UserFactory()))
    row = html[html.index("data-progress-row") :].split(">", 1)[0]
    assert "border" not in row and "ring" not in row and "card" not in row


def test_book_now_still_gated_only_on_a_trip(staff_client):
    lead = _lead(status="new", started_by=UserFactory())
    _trip(lead)
    html = _page(staff_client, lead)
    button = re.search(r"<button[^>]*>(?:(?!</button>).)*Book now\s*</button>", html, re.S)
    assert button and " disabled " not in button.group(0).split("@click", 1)[0]
    assert dict(re.findall(r'data-progress="(\w+)" data-state="(\w+)"', html))["payment"] == "warn"


def test_lead_detail_query_count_unchanged(staff_client, django_assert_max_num_queries):
    lead = _lead(status="new", started_by=UserFactory())
    for _ in range(3):
        _trip(lead)
    staff_client.get(reverse("lead_detail", args=[lead.pk]))  # warm caches (content types etc.)
    with django_assert_max_num_queries(BASELINE_QUERIES):
        _page(staff_client, lead)


# Measured before this task: three trips, no indicators (50), plus the greeter form's one
# "Paid to" vendor list per page (greeter pay, 2026-12-12), not one per row, plus the
# customer's Inbox messages in the Messages card (one, however many).
BASELINE_QUERIES = 52
