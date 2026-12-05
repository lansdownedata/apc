"""APC-59 — the Trip Review pages and the trip review endpoints."""

from datetime import UTC, datetime, time, timedelta
from decimal import Decimal
from unittest.mock import patch

import pytest
from django.urls import reverse
from django.utils import timezone

from apps.accounts.factories import UserFactory
from apps.dispatch.factories import AssignmentFactory
from apps.dispatch.models import Assignment
from apps.leads.factories import LeadFactory
from apps.leads.models import Lead
from apps.payments.factories import PaymentPlanFactory
from apps.reservations import reviews
from apps.reservations.factories import ReservationFactory
from apps.reservations.models import Reservation, TripIssue, TripReview
from apps.tasks.jobs import run_tasks
from apps.tasks.models import Task

pytestmark = pytest.mark.django_db


@pytest.fixture(autouse=True)
def _quiet():
    with (
        patch("apps.integrations.la_sync.push_lead_bookings"),
    ):
        yield


@pytest.fixture
def staff(client):
    client.force_login(UserFactory())
    return client


def _order(*, farmed_out=True, status=Reservation.TripStatus.DONE, zone="America/Los_Angeles"):
    lead = LeadFactory(status=Lead.Status.BOOKED)
    trip = ReservationFactory(
        lead=lead,
        pickup_date=timezone.localdate() - timedelta(days=1),
        pickup_time=time(22, 0),
        pickup_timezone=zone,
        rate=Decimal("168"),
        hours=Decimal("3"),
        trip_type=Reservation.TripType.HOURLY,
        trip_status=status,
    )
    if farmed_out:
        AssignmentFactory(reservation=trip, status=Assignment.Status.CONFIRMED, payout=420)
    else:
        AssignmentFactory(reservation=trip, in_house=True)
    PaymentPlanFactory(lead=lead, quote_total=lead.quote_total)
    run_tasks()
    return lead, trip


def _trip_url(name, trip):
    return reverse(name, args=[trip.pk])


# --- list ----------------------------------------------------------------------------


def test_the_sidebar_leads_to_processing_not_trip_review(staff):
    """APC-102: Trip Processing replaces the order-level Trip Review."""
    body = staff.get(reverse("dashboard")).content.decode()

    assert reverse("processing") in body
    assert ">Trip Review<" not in body


def test_the_trip_review_shows_both_panes_in_the_trips_zone(staff):
    _lead, trip = _order()

    body = staff.get(_trip_url("trip_review_trip", trip)).content.decode()

    assert "Customer billing" in body and "Driver pay" in body
    assert "Affiliate overtime" in body and "Expected to pay" in body
    assert "Approve payable" not in body  # a plain agent can't approve
    assert "PDT" in body or "PST" in body
    # APC-91: the rule is the client's now; the chip states the grace, not a caveat.
    assert "client to confirm" not in body
    assert "15-min grace · full hours" in body
    assert "Over by" in body


def test_a_transfer_review_labels_the_wait_not_the_overrun(staff):
    _lead, trip = _order()
    Reservation.objects.filter(pk=trip.pk).update(trip_type=Reservation.TripType.TRANSFER)

    body = staff.get(_trip_url("trip_review_trip", trip)).content.decode()

    assert "Waited" in body
    assert "Over by" not in body
    # A pickup alone yields a suggestion here, so "Suggested" keys off the clock, not duration.
    assert "state.over_minutes === null ? '—' : state.suggested_minutes" in body
    assert "state.actual_minutes === null ? '—' : state.suggested_minutes" not in body


def test_an_in_house_trip_shows_driver_pay_and_no_payable(staff):
    _lead, trip = _order(farmed_out=False)

    body = staff.get(_trip_url("trip_review_trip", trip)).content.decode()

    assert "Total time on the job" in body
    driver = trip.assignments.get().driver
    assert f"Set an hourly rate on {driver.name}" in body
    assert reverse("fleet:driver_edit", args=[driver.pk]) in body
    assert "Affiliate overtime" not in body
    assert "Payable" not in body


def test_a_payments_user_can_work_the_payable_in_the_pane(client):
    client.force_login(UserFactory(can_manage_payments=True))
    _lead, trip = _order()

    body = client.get(_trip_url("trip_review_trip", trip)).content.decode()

    assert "Invoice missing" in body or "invoice_missing" in body
    assert "Approve payable" in body and "Mark paid" in body
    assert "Save invoice" in body


def test_the_pane_does_not_send_anyone_to_limoanywhere(client):
    """LimoAnywhere is out (2026-11-20): no status feed, no second place to record payment."""
    client.force_login(UserFactory(can_manage_payments=True))
    _lead, trip = _order()

    body = client.get(_trip_url("trip_review_trip", trip)).content.decode()

    assert "Mark paid" in body
    assert "LimoAnywhere" not in body


def test_a_cancelled_trip_has_nothing_to_review(staff):
    lead, _trip = _order()
    cancelled = ReservationFactory(lead=lead, trip_status=Reservation.TripStatus.CANCELLED)

    assert staff.get(_trip_url("trip_review_trip", cancelled)).status_code == 404


def test_the_pane_shows_the_wedding_fee_acknowledgment(staff):
    from apps.leads.factories import ServiceTypeFactory

    lead, trip = _order()
    Reservation.objects.filter(pk=trip.pk).update(
        service_type=ServiceTypeFactory(name="Wedding Transportation")
    )

    before = staff.get(_trip_url("trip_review_trip", trip)).content.decode()
    Lead.objects.filter(pk=lead.pk).update(
        fees_acknowledged_at=timezone.now(), fees_acknowledged_version="feed1234"
    )
    after = staff.get(_trip_url("trip_review_trip", trip)).content.decode()

    assert "Cleaning fee and overtime not yet acknowledged" in before
    assert "Cleaning fee and overtime acknowledged" in after


def test_review_pane_shows_reported_final(staff):
    """APC-135: the CLOSE amount GNet accepted shows on the pane; nothing before it's sent."""
    from apps.dispatch.factories import FarmInRequestFactory, FarmInStatusPushFactory
    from apps.dispatch.models import FarmInRequest, FarmInStatusPush

    _lead, trip = _order()
    req = FarmInRequestFactory(status=FarmInRequest.Status.ACCEPTED, reservation=trip)
    push = FarmInStatusPushFactory(
        request=req,
        status="CLOSE",
        state=FarmInStatusPush.State.PENDING,
        total_amount=Decimal("165"),
    )

    before = staff.get(_trip_url("trip_review_trip", trip)).content.decode()
    FarmInStatusPush.objects.filter(pk=push.pk).update(state=FarmInStatusPush.State.SENT)
    after = staff.get(_trip_url("trip_review_trip", trip)).content.decode()

    assert "Reported to GNet as final" not in before
    assert "Reported to GNet as final: $165.00" in after


def test_a_trip_on_an_order_that_isnt_booked_404s(staff):
    trip = ReservationFactory(lead=LeadFactory(status=Lead.Status.QUOTED), trip_status="done")

    assert staff.get(_trip_url("trip_review_trip", trip)).status_code == 404


def test_the_old_trip_review_urls_redirect_to_processing(staff):
    lead, trip = _order()

    listing = staff.get(reverse("trip_review_list"))
    issues = staff.get(reverse("trip_review_list") + "?issues=1")
    order = staff.get(reverse("trip_review_order", args=[lead.pk]))

    assert listing.status_code == 302 and listing.url == reverse("processing")
    assert issues.url == reverse("processing") + "?issues=1"
    assert order.url == f"{reverse('processing')}?trip={trip.pk}"


def test_saving_times_entered_in_the_trips_zone(staff):
    _lead, trip = _order()
    day = trip.pickup_date

    resp = staff.post(
        _trip_url("trip_review_save", trip),
        {
            "pickup_date": day.isoformat(),
            "pickup_time": "22:05",
            "dropoff_date": (day + timedelta(days=1)).isoformat(),
            "dropoff_time": "01:45",
        },
    )

    assert resp.status_code == 200
    data = resp.json()["review"]
    review = TripReview.objects.get(reservation=trip)
    local = review.actual_dropoff_local
    assert (local.date(), local.hour, local.minute) == (day + timedelta(days=1), 1, 45)
    assert data["actual_minutes"] == 220
    assert data["suggested_minutes"] == 60  # 40 over, 15-min grace, a full hour
    assert (data["basis"], data["grace_minutes"]) == ("hourly", 15)


def test_half_a_time_is_refused(staff):
    _lead, trip = _order()

    resp = staff.post(_trip_url("trip_review_save", trip), {"pickup_date": "2026-09-25"})

    assert resp.status_code == 400
    assert "date and the time" in resp.json()["error"]


def test_saving_the_customer_decision_and_driver_pay_separately(staff):
    _lead, trip = _order()
    url = _trip_url("trip_review_save", trip)
    start = trip.pickup_at
    review = reviews.review_for(trip)
    reviews.save_review(
        review,
        user=UserFactory(),
        actual_pickup_at=start,
        actual_dropoff_at=start + timedelta(hours=3, minutes=40),
    )

    staff.post(url, {"billable_minutes": "30", "waived": "0"})
    resp = staff.post(url, {"override": "60", "override_note": "Waited at the FBO"})

    data = resp.json()["review"]
    assert data["billable_minutes"] == 30
    assert data["customer_amount"] == "168.00"  # 30 min bills the full hour
    # 30 billed min bill the hour: $200 × the 70% share would be $140; the adjustment replaces it.
    assert data["affiliate_overtime_derived"] == "140.00"
    assert data["affiliate_overtime_overridden"] is True
    assert data["expected_affiliate_amount"] == "480.00"
    assert data["decided"] is True


def test_an_adjustment_without_a_note_is_refused(staff):
    _lead, trip = _order()

    resp = staff.post(_trip_url("trip_review_save", trip), {"override": "60"})

    assert resp.status_code == 400
    assert "note" in resp.json()["error"]


def test_waiving_without_a_reason_is_refused(staff):
    _lead, trip = _order()

    resp = staff.post(
        _trip_url("trip_review_save", trip), {"billable_minutes": "30", "waived": "1"}
    )

    assert resp.status_code == 400
    assert "reason" in resp.json()["error"]


def test_rating_the_affiliate(staff):
    _lead, trip = _order()

    staff.post(_trip_url("trip_review_save", trip), {"rating": "4"})

    assert TripReview.objects.get(reservation=trip).affiliate_rating == 4


def test_completing_from_the_pop_up(staff):
    _lead, trip = _order()
    start = trip.pickup_at
    reviews.save_review(
        reviews.review_for(trip),
        user=UserFactory(),
        actual_pickup_at=start,
        actual_dropoff_at=start + timedelta(hours=3),
        billable_overtime_minutes=0,
    )

    resp = staff.post(_trip_url("trip_review_complete", trip))

    assert resp.status_code == 200
    assert Task.objects.get(reservation=trip, kind="ops_review").status == Task.Status.DONE


def test_completing_without_a_decision_explains_why(staff):
    _lead, trip = _order()

    resp = staff.post(_trip_url("trip_review_complete", trip))

    assert resp.status_code == 400
    assert "actual" in resp.json()["error"]


def test_logging_and_resolving_an_issue(staff):
    _lead, trip = _order()

    resp = staff.post(
        _trip_url("trip_review_issue_add", trip),
        {"category": "complaint", "severity": "high", "note": "Left early"},
    )
    assert resp.status_code == 200
    issue = TripIssue.objects.get()

    resp = staff.post(reverse("trip_review_issue_resolve", args=[issue.pk]))

    assert resp.status_code == 200
    issue.refresh_from_db()
    assert issue.resolved_at is not None


def test_an_issue_needs_a_note(staff):
    _lead, trip = _order()

    resp = staff.post(
        _trip_url("trip_review_issue_add", trip), {"category": "driver", "severity": "low"}
    )

    assert resp.status_code == 400


def test_the_saved_times_come_back_in_the_form(staff):
    _lead, trip = _order()
    reviews.save_review(
        reviews.review_for(trip),
        user=UserFactory(),
        actual_pickup_at=datetime(2026, 9, 26, 5, 5, tzinfo=UTC),  # 10:05 PM PDT
        actual_dropoff_at=datetime(2026, 9, 26, 8, 45, tzinfo=UTC),
    )

    body = staff.get(_trip_url("trip_review_trip", trip)).content.decode()

    assert 'value="22:05"' in body and 'value="01:45"' in body


# --- APC-101: each trip's money is settled from its pop-up ------------------------------
from unittest.mock import MagicMock  # noqa: E402

from apps.payments import ledger  # noqa: E402
from apps.payments.models import Charge, JournalEntry  # noqa: E402


@pytest.fixture
def accountant(client):
    client.force_login(UserFactory(can_manage_payments=True))
    return client


def _owing(card=True):
    """An order in review, paid in full at booking, whose trip then grew by an hour."""
    lead, trip = _order()
    trip.booked_total = trip.line_total
    trip.save(update_fields=["booked_total"])
    plan = lead.payment  # `_order` already made one
    plan.quote_total = trip.line_total
    plan.stripe_customer_id = "cus_1" if card else ""
    plan.stripe_payment_method_id = "pm_1" if card else ""
    plan.card_brand = "visa" if card else ""
    plan.card_last4 = "4242" if card else ""
    plan.save()
    # Paid in full at booking: the Stripe charge row (what allocation reads) and its cash.
    plan.charges.create(
        kind=Charge.Kind.BALANCE,
        amount=trip.line_total,
        status=Charge.Status.SUCCEEDED,
        stripe_payment_intent_id="pi_full",
        idempotency_key="bal",
    )
    ledger.post_capture(
        lead=lead,
        amount=trip.line_total,
        kind=JournalEntry.Kind.BALANCE_CAPTURED,
        idempotency_key="paid",
    )
    trip.overtime_hours = Decimal("1")
    trip.save(update_fields=["overtime_hours"])
    return lead, plan, trip


def _pi(pi_id="pi_trip", amount=16800):
    return MagicMock(
        id=pi_id,
        status="succeeded",
        amount=amount,
        client_secret=f"{pi_id}_secret",
        payment_method=MagicMock(id="pm_1", card=MagicMock(brand="visa", last4="4242")),
    )


def test_the_popup_hands_alpine_real_json_not_a_python_repr(accountant):
    """`json_string` is for scalars: a dict through it becomes "{'billed_minutes': 180}", and
    every figure on the screen reads "undefined". The objects go through `json_attr`."""
    _lead, _plan, trip = _owing()

    body = accountant.get(_trip_url("trip_review_trip", trip)).content.decode()

    assert "&quot;billed_minutes&quot;: 180" in body
    assert "&quot;difference&quot;: &quot;168.00&quot;" in body
    assert "&#x27;billed_minutes&#x27;" not in body


def test_the_review_route_names_a_place_before_its_address(staff):
    """Fix round 1: the editor stores a picked place's name apart from its street."""
    _lead, trip = _order()
    first = trip.stops.order_by("sequence").first()
    first.name, first.address = "The Hay-Adams", "800 16th Street Northwest, Washington, DC"
    first.save()
    body = staff.get(_trip_url("trip_review_trip", trip)).content.decode()
    route = body[body.index(">Route</dt>") :]
    route = route[: route.index("</dd>")]
    assert "The Hay-Adams" in route and "800 16th Street" not in route
