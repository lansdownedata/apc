"""Previewing and applying the LimoAnywhere backfill (APC-146). Every row is synthetic."""

from datetime import UTC, datetime, time
from decimal import Decimal
from zoneinfo import ZoneInfo

import pytest
from django.conf import settings

from apps.accounts.factories import UserFactory
from apps.addresses.factories import AirportFactory
from apps.audit.models import AuditEntry
from apps.contacts.factories import ContactFactory
from apps.contacts.models import Contact
from apps.core.choices import Channel
from apps.dispatch.models import Assignment
from apps.imports import la_import
from apps.imports.models import ImportRun
from apps.imports.services import ApplyRefused
from apps.leads.factories import VehicleTypeFactory
from apps.leads.models import Lead
from apps.messaging.models import TouchPoint
from apps.payments.models import AffiliatePayable, Charge, JournalEntry, PaymentPlan
from apps.reservations.models import Reservation, Stop
from apps.tasks.models import Task
from apps.vendors.factories import VendorFactory
from apps.vendors.models import Vendor

from .la_helpers import apply_all, preview, trip_pair

pytestmark = pytest.mark.django_db
S = Reservation.TripStatus
EASTERN = ZoneInfo("America/New_York")


@pytest.fixture(autouse=True)
def catalog():
    VehicleTypeFactory(name="Luxury Sedans")
    return VendorFactory(name="Example Coach, Inc")


@pytest.fixture
def user():
    return UserFactory()


# ---- preview -------------------------------------------------------------------------


def test_preview_saves_nothing_but_the_run():
    run = preview([trip_pair("50001", -30), trip_pair("50002", 30)])
    assert run.status == ImportRun.Status.PREVIEWED
    assert [r["outcome"] for r in run.rows] == ["new", "new"]
    counts = run.preview_counts
    assert (counts["trips"], counts["orders"]) == (2, 2)
    assert (counts["history_orders"], counts["live_orders"]) == (1, 1)
    assert Lead.objects.count() == 0 and Contact.objects.count() == 0


def test_preview_drops_cancelled_trips_and_orders_left_empty():
    run = preview(
        [
            trip_pair("50001", -30, Status="Cancelled"),
            trip_pair("50002", -30, Status="Done"),
            trip_pair("50003", -90, Status="COVID-19 Cancellation"),
        ]
    )
    outcomes = {r["conf"]: r["outcome"] for r in run.rows}
    assert outcomes == {"50001": "cancelled", "50002": "new", "50003": "cancelled"}
    assert run.preview_counts["orders"] == 1


def test_an_unknown_status_is_a_row_error():
    run = preview([trip_pair("50001", -30, Status="Teleported")])
    (row,) = run.rows
    assert (row["outcome"], row["reason"]) == ("error", 'Unknown status "Teleported"')


def test_a_missing_file_column_fails_the_run():
    run = preview([trip_pair("50001", -30)])
    la_import.start_preview(run, b"Conf#\n1\n", b"PU Date\n1\n")
    run.refresh_from_db()
    assert run.status == ImportRun.Status.FAILED
    assert "The trip report is missing these columns" in run.error


def test_preview_lists_what_staff_should_know():
    run = preview(
        [
            trip_pair("50001", -30, **{"Payment Status": "UNPAID"}),
            trip_pair("50002", -40, **{"Affiliate Name": "", "Affiliate Total Net Pay": "90.00"}),
            trip_pair(
                "50003",
                20,
                **{"Payment Status": "BILLED", "Total Payments": "100.00", "Invoice #": "7781"},
            ),
        ]
    )
    counts = run.preview_counts
    assert [r["conf"] for r in counts["unpaid_past"]] == ["50001"]
    assert counts["pay_no_vendor"] == [
        {
            "conf": "50002",
            "customer": "Jordan Example",
            "date": counts["pay_no_vendor"][0]["date"],
            "net_pay": "90.00",
        }
    ]
    (needed,) = counts["payment_needed"]
    assert (needed["conf"], needed["owed"], needed["invoice"]) == ("50003", "1581.63", "7781")


# ---- a history order -----------------------------------------------------------------


def test_a_past_order_comes_in_as_closed_history(user, catalog):
    run = apply_all(preview([trip_pair("50001", -30, **{"PO/Client #": "PO-77"})], user=user), user)
    assert run.status == ImportRun.Status.APPLIED
    lead = Lead.objects.get()
    assert lead.status == Lead.Status.BOOKED
    assert lead.channel == Channel.LIMOANYWHERE
    assert lead.imported_history is True and lead.imported_run == run
    assert lead.notes == "Imported from LimoAnywhere (Conf. 50001)"
    assert lead.paid_outside_amount == Decimal("1681.63")
    assert lead.paid_outside_source == "LimoAnywhere"
    assert lead.awaiting_billing_account is False
    assert lead.created_at == datetime(2025, 3, 1, 9, 15, tzinfo=EASTERN)
    assert lead.contact.name == "Jordan Example"
    assert lead.contact.channel == Channel.LIMOANYWHERE
    trip = lead.reservations.get()
    assert trip.la_confirmation == "50001"
    assert trip.imported_run == run
    assert trip.trip_status == S.DONE
    assert trip.customer_reference == "PO-77"
    assert trip.line_total == trip.booked_total == Decimal("1681.63")
    assert [(e.label, e.amount) for e in trip.extras.all()] == [
        ("Trip total (LimoAnywhere)", Decimal("1681.63"))
    ]
    assert trip.pickup_time == time(14, 30) and trip.dropoff_time == time(18, 30)
    assert trip.pickup_timezone == "America/New_York"
    assert trip.passengers == 3
    stops = list(trip.stops.order_by("sequence"))
    assert [s.stop_type for s in stops] == [Stop.StopType.PICKUP, Stop.StopType.DROPOFF]
    assert stops[0].address.startswith("1600 Pennsylvania")
    assert stops[0].latitude == Decimal("38.897700")
    (passenger,) = trip.named_passengers.all()
    assert (passenger.name, passenger.mobile, passenger.is_lead) == (
        "Pat Rider",
        "+12025550143",
        True,
    )
    assignment = trip.assignments.get()
    assert (assignment.vendor, assignment.status, assignment.payout) == (
        catalog,
        Assignment.Status.CONFIRMED,
        Decimal("1200.00"),
    )
    payable = assignment.payable
    assert payable.status == AffiliatePayable.Status.PAID
    assert payable.expected_amount == Decimal("1200.00")
    assert payable.paid_method == AffiliatePayable.Method.OTHER
    assert payable.paid_reference == "LimoAnywhere"
    assert payable.paid_at == datetime.combine(trip.pickup_date, time(0, 0), EASTERN)


def test_history_creates_no_message_task_charge_or_ledger_entry(user):
    apply_all(preview([trip_pair("50001", -3)], user=user), user)
    lead = Lead.objects.get()
    assert not TouchPoint.objects.filter(lead=lead).exists()
    assert not Task.objects.filter(lead=lead).exists()
    assert not JournalEntry.objects.filter(lead=lead).exists()
    assert not Charge.objects.exists()
    assert not PaymentPlan.objects.exists()


def test_a_past_trip_left_in_a_running_status_becomes_done(user):
    apply_all(preview([trip_pair("50001", -10, Status="Pending")], user=user), user)
    assert Reservation.objects.get().trip_status == S.DONE


def test_a_late_cancel_keeps_its_total(user):
    apply_all(preview([trip_pair("50001", -10, Status="Late Cancel")], user=user), user)
    trip = Reservation.objects.get()
    assert trip.trip_status == S.LATE_CANCEL
    assert trip.booked_total == Decimal("1681.63")


def test_a_past_unpaid_trip_is_still_closed_as_paid_outside(user):
    apply_all(preview([trip_pair("50001", -10, **{"Payment Status": "UNPAID"})], user=user), user)
    assert Lead.objects.get().paid_outside_amount == Decimal("1681.63")


# ---- live orders ---------------------------------------------------------------------


def test_a_future_paid_order_is_live_and_paid_outside(user):
    apply_all(preview([trip_pair("50001", 20, Status="Affiliate is Assigned")], user=user), user)
    lead = Lead.objects.get()
    assert lead.imported_history is False
    assert lead.paid_outside_amount == Decimal("1681.63")
    assert lead.awaiting_billing_account is False
    trip = lead.reservations.get()
    assert trip.trip_status == S.ASSIGNED
    assert not AffiliatePayable.objects.exists()
    assert trip.assignments.get().payout == Decimal("1200.00")


def test_a_future_billed_order_owes_the_rest_against_its_la_invoice(user):
    pair = trip_pair(
        "50001",
        20,
        **{"Payment Status": "BILLED", "Total Payments": "200.00", "Invoice #": "1234"},
    )
    apply_all(preview([pair], user=user), user)
    lead = Lead.objects.get()
    assert lead.paid_outside_amount == Decimal("200.00")
    assert lead.outside_invoice_number == "1234"
    assert lead.awaiting_billing_account is True


def test_a_future_unpaid_order_owes_everything(user):
    pair = trip_pair("50001", 20, **{"Payment Status": "UNPAID", "Total Payments": "0.00"})
    apply_all(preview([pair], user=user), user)
    lead = Lead.objects.get()
    assert lead.paid_outside_amount == Decimal("0.00")
    assert lead.paid_outside_at is None
    assert lead.awaiting_billing_account is True


def test_a_live_order_skips_messages_already_due_and_keeps_later_ones(user):
    apply_all(preview([trip_pair("50001", 1), trip_pair("50002", 30)], user=user), user)
    soon = Reservation.objects.get(la_confirmation="50001")
    later = Reservation.objects.get(la_confirmation="50002")
    confirm = TouchPoint.Kind.TRIP_CONFIRM_CUSTOMER
    assert TouchPoint.objects.get(reservation=soon, kind=confirm).status == "skipped"
    assert TouchPoint.objects.get(reservation=later, kind=confirm).status == "scheduled"
    assert not TouchPoint.objects.filter(status__in=("sent", "failed")).exists()


# ---- matching at apply ---------------------------------------------------------------


def test_customers_and_vendors_are_reused_or_created_once(user):
    existing = ContactFactory(name="Jordan Example", channel=Channel.LIMOANYWHERE)
    pairs = [
        trip_pair("50001", -30, **{"Affiliate Name": "Brand New Coaches"}),
        trip_pair("50002", -60, **{"Affiliate Name": "Brand New Coaches"}),
        trip_pair("50003", -30, **{"Billing Contact": "Riley Newcomer"}),
    ]
    run = apply_all(preview(pairs, user=user), user)
    assert Lead.objects.filter(contact=existing).count() == 2
    assert Contact.objects.filter(name="Riley Newcomer").count() == 1
    assert Vendor.objects.filter(name="Brand New Coaches").count() == 1
    assert run.counts["contacts_created"] == 1 and run.counts["vendors_created"] == 1


def test_the_passenger_who_is_the_customer_fills_missing_details(user):
    pair = trip_pair(
        "50001",
        -30,
        **{"Passenger First Name": "Jordan", "Passenger Last Name": "Example"},
    )
    apply_all(preview([pair], user=user), user)
    contact = Contact.objects.get(name="Jordan Example")
    assert contact.email == "pat.rider@example.com"
    assert contact.phone == "+12025550143"


def test_an_email_another_contact_holds_is_not_copied(user):
    ContactFactory(name="Someone Else", email="pat.rider@example.com")
    pair = trip_pair(
        "50001", -30, **{"Passenger First Name": "Jordan", "Passenger Last Name": "Example"}
    )
    apply_all(preview([pair], user=user), user)
    assert Contact.objects.get(name="Jordan Example").email is None


def test_apply_waits_for_every_decision(user):
    ContactFactory(name="Jordan Example")
    ContactFactory(name="Jordan Example")
    run = preview([trip_pair("50001", -30)], user=user)
    with pytest.raises(ApplyRefused, match="still need a decision"):
        la_import.apply_batch(run.pk, user=user)


# ---- timezones -----------------------------------------------------------------------


def test_timezone_comes_from_the_airport_first(user):
    AirportFactory(iata="QLA", timezone="America/Los_Angeles")
    pair = trip_pair("50001", -30, **{"Pickup Airport Code": "QLA"})
    apply_all(preview([pair], user=user), user)
    trip = Reservation.objects.get()
    assert trip.pickup_timezone == "America/Los_Angeles"
    assert trip.stops.get(sequence=0).airport.iata == "QLA"


def test_timezone_then_from_coordinates_then_the_state(user):
    chicago = trip_pair(
        "50001", -30, **{"Pickup Latitude": "41.8781", "Pickup Longitude": "-87.6298"}
    )
    california = trip_pair(
        "50002", -60, **{"Pickup Latitude": "", "Pickup Longitude": "", "State": "CA"}
    )
    nowhere = trip_pair(
        "50003", -90, **{"Pickup Latitude": "", "Pickup Longitude": "", "State": ""}
    )
    apply_all(preview([chicago, california, nowhere], user=user), user)
    zones = dict(Reservation.objects.values_list("la_confirmation", "pickup_timezone"))
    assert zones == {
        "50001": "America/Chicago",
        "50002": "America/Los_Angeles",
        "50003": settings.TIME_ZONE,
    }


def test_the_import_day_is_the_trips_own_date_not_utcs():
    # 03:00 UTC on Dec 10 is still Dec 9 in New York: a trip that day is not yet past.
    now = datetime(2026, 12, 10, 3, 0, tzinfo=UTC)
    eastern = {"date": "2026-12-09", "zone": "America/New_York"}
    assert la_import.is_past(eastern, now) is False
    assert la_import.is_past(eastern | {"date": "2026-12-08"}, now) is True
    assert la_import.is_past({"date": "2026-12-09", "zone": "UTC"}, now) is True


# ---- re-runs, batches, audit ---------------------------------------------------------


def test_uploading_the_same_files_again_adds_nothing(user):
    pairs = [trip_pair("50001", -30), trip_pair("50002", 30)]
    apply_all(preview(pairs, user=user), user)
    again = preview(pairs, user=user)
    assert {r["outcome"] for r in again.rows} == {"already"}
    assert again.preview_counts["orders"] == 0
    apply_all(again, user)
    assert Lead.objects.count() == 2 and Reservation.objects.count() == 2


def test_a_conf_that_arrived_after_the_preview_is_skipped(user):
    first = preview([trip_pair("50001", -30)], user=user)
    second = preview([trip_pair("50001", -30)], user=user)
    apply_all(first, user)
    apply_all(second, user)
    assert Reservation.objects.count() == 1
    assert second.rows[0]["outcome"] == "already"


def test_apply_runs_in_batches_and_resumes(user):
    run = preview([trip_pair("50001", -30), trip_pair("50002", -60)], user=user)
    first = la_import.apply_batch(run.pk, user=user, max_trips=1)
    assert first == {"done": False, "applied": 1, "remaining": 1}
    run.refresh_from_db()
    assert run.status == ImportRun.Status.APPLYING and run.applied_by == user
    assert la_import.apply_batch(run.pk, user=user, max_trips=1)["done"] is True
    assert Lead.objects.count() == 2
    with pytest.raises(ApplyRefused):
        la_import.apply_batch(run.pk, user=user)


def test_every_write_carries_the_runs_audit_id(user):
    run = apply_all(preview([trip_pair("50001", -30)], user=user), user)
    logged = set(
        AuditEntry.objects.filter(cid=f"import-{run.pk}").values_list(
            "content_type__model", flat=True
        )
    )
    assert {"lead", "reservation", "assignment", "affiliatepayable", "contact"} <= logged
    assert (
        not AuditEntry.objects.exclude(cid=f"import-{run.pk}")
        .filter(order_id=Lead.objects.get().pk)
        .exists()
    )


def test_a_second_run_waits_while_another_is_importing(user):
    first = preview([trip_pair("50001", -30), trip_pair("50002", -60)], user=user)
    second = preview([trip_pair("50001", -30)], user=user)
    la_import.apply_batch(first.pk, user=user, max_trips=1)
    with pytest.raises(ApplyRefused, match="Another LimoAnywhere import"):
        la_import.apply_batch(second.pk, user=user)


def test_past_due_messages_are_skipped_even_with_the_switch_off(user):
    from apps.messaging import events
    from apps.messaging.models import NotificationConfig

    config = NotificationConfig.load()
    config.enabled = False
    config.save()
    apply_all(preview([trip_pair("50001", 1)], user=user), user)
    lead = Lead.objects.get()
    config.enabled = True
    config.save()
    events.schedule_dates(lead, send_inline=False)
    due = TouchPoint.objects.filter(
        lead=lead, status="scheduled", scheduled_for__lte=datetime.now(UTC)
    )
    assert not due.exists()
    assert TouchPoint.objects.filter(lead=lead, status="skipped").exists()


# ---- hours ----------------------------------------------------------------------------


def test_an_hourly_trip_keeps_las_duration_and_its_price(user):
    apply_all(preview([trip_pair("50001", -30, Duration="4.5")], user=user), user)
    trip = Lead.objects.get().reservations.get()
    assert trip.trip_type == Reservation.TripType.HOURLY
    assert trip.hours == Decimal("4.50") and trip.billed_hours == Decimal("4.50")
    assert trip.rate == 0
    assert trip.line_total == trip.booked_total == Decimal("1681.63")
    assert trip.lead.quote_total == Decimal("1681.63")


def test_a_transfer_or_an_unreadable_duration_stores_no_hours(user):
    apply_all(
        preview(
            [
                trip_pair("50001", -30, **{"Service Type": "Point-to-Point", "Duration": "2"}),
                trip_pair("50002", -31, Duration="soon"),
            ],
            user=user,
        ),
        user,
    )
    transfer = Reservation.objects.get(la_confirmation="50001")
    hourly = Reservation.objects.get(la_confirmation="50002")
    assert transfer.trip_type == Reservation.TripType.TRANSFER
    assert transfer.hours == 0 and hourly.hours == 0
    assert transfer.line_total == hourly.line_total == Decimal("1681.63")
