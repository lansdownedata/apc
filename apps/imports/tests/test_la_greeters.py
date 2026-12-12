"""LimoAnywhere rows whose vehicle is a greeter import as greeters (spec 2026-12-11,
"LimoAnywhere import"). Every row is synthetic."""

from datetime import date, time, timedelta
from decimal import Decimal

import pytest
from django.urls import reverse
from django.utils import timezone

from apps.accounts.factories import UserFactory
from apps.accounts.models import User
from apps.audit.context import audit_context
from apps.contacts.models import Contact
from apps.imports import la_import, la_match
from apps.imports.models import ImportRun
from apps.imports.services import ApplyRefused
from apps.leads.factories import LeadFactory, VehicleTypeFactory
from apps.leads.models import Lead
from apps.payments import payables, services
from apps.payments.models import AffiliatePayable, JournalEntry
from apps.payments.tasks import recognize_due_revenue
from apps.reservations.factories import GreeterFactory, ReservationFactory
from apps.reservations.models import Greeter, Reservation
from apps.vendors.factories import VendorFactory

from .la_helpers import apply_all, preview, trip_pair

pytestmark = pytest.mark.django_db
TRIP = Decimal("1681.63")
GREETER = Decimal("357.00")
GREETER_KEY = "greeter/coordinator"


@pytest.fixture(autouse=True)
def catalog():
    VehicleTypeFactory(name="Luxury Sedans")
    return VendorFactory(name="Example Coach, Inc")


@pytest.fixture
def user():
    return UserFactory()


def greeter_pair(conf: str, offset: int, **cells):
    """One greeter row: LimoAnywhere's Greeter/Coordinator vehicle, $357, paid, $150 pay."""
    base = {
        "Vehicle Type": "Greeter/Coordinator",
        "Trip Total": "357.00",
        "Total Payments": "357.00",
        "Affiliate Total Net Pay": "150.00",
    }
    return trip_pair(conf, offset, **(base | cells))


def run_of(pairs, user):
    return apply_all(preview(pairs, user=user), user)


def _day(offset: int) -> date:
    return timezone.localdate() + timedelta(days=offset)


# ---- the vehicle choice ----------------------------------------------------------------


def test_every_vehicle_name_offers_greeter_and_a_greeter_name_suggests_it():
    run = preview([trip_pair("50001", -30), greeter_pair("50002", -30)])
    vehicles = run.filters["mapping"]["vehicles"]
    entry = vehicles[GREETER_KEY]
    assert (entry["state"], entry["choice"]) == ("suggested", la_match.GREETER)
    assert [la_match.GREETER, "Greeter (not a vehicle)"] in entry["options"]
    assert [la_match.GREETER, "Greeter (not a vehicle)"] in vehicles["luxury sedans"]["options"]
    assert vehicles["luxury sedans"]["state"] == "matched"


# ---- a new order with trips and a greeter --------------------------------------------


def test_a_new_order_takes_three_trips_and_a_greeter(user, catalog):
    pairs = [
        greeter_pair(
            "50009", 20, **{"Payment Status": "UNPAID", "Total Payments": "0.00", "Invoice #": "88"}
        ),
        trip_pair("50001", 20),
        trip_pair("50002", 21),
        trip_pair("50003", 21),
    ]
    run = preview(pairs, user=user)
    counts = run.preview_counts
    assert (counts["trips"], counts["orders"], counts["live_orders"]) == (3, 1, 1)
    assert (counts["greeters"], counts["greeters_attached"]) == (1, 0)
    run = apply_all(run, user)
    lead = Lead.objects.get()
    assert lead.reservations.count() == 3
    greeter = Greeter.objects.get()
    assert greeter.lead == lead and greeter.reservation is None
    assert (greeter.pricing, greeter.amount, greeter.booked_total) == (
        Greeter.Pricing.FIXED,
        GREETER,
        GREETER,
    )
    assert (greeter.service_date, greeter.start_time, greeter.timezone) == (
        _day(20),
        time(14, 30),
        "America/New_York",
    )
    assert (greeter.vendor, greeter.pay_amount) == (catalog, Decimal("150.00"))
    assert (greeter.la_confirmation, greeter.imported_run) == ("50009", run)
    assert not greeter.is_assigned
    assert greeter.paid_outside_amount == 0
    assert lead.paid_outside_amount == 3 * TRIP
    assert lead.awaiting_billing_account is True
    assert lead.outside_invoice_number == "88"
    assert lead.quote_total == 3 * TRIP + GREETER
    assert services.remaining_balance(lead) == GREETER
    assert not AffiliatePayable.objects.filter(greeter=greeter).exists()
    assert run.counts["orders_created"] == 1


def test_a_history_order_with_a_greeter_is_closed(user):
    run_of([trip_pair("50001", -30), greeter_pair("50009", -30)], user)
    lead = Lead.objects.get()
    greeter = Greeter.objects.get()
    assert lead.imported_history is True
    assert greeter.paid_outside_amount == GREETER
    assert lead.paid_outside_amount == TRIP + GREETER
    assert services.remaining_balance(lead) == 0
    payable = greeter.payable
    assert (payable.status, payable.expected_amount, payable.paid_reference) == (
        AffiliatePayable.Status.PAID,
        Decimal("150.00"),
        "LimoAnywhere",
    )


def test_a_cancelled_greeter_row_is_dropped(user):
    run = run_of([trip_pair("50001", -30), greeter_pair("50009", -30, Status="Cancelled")], user)
    assert not Greeter.objects.exists()
    assert {r["conf"]: r["outcome"] for r in run.rows}["50009"] == "cancelled"


def test_a_greeter_with_no_affiliate_has_no_pay(user):
    run_of([trip_pair("50001", -30), greeter_pair("50009", -30, **{"Affiliate Name": ""})], user)
    greeter = Greeter.objects.get()
    assert (greeter.vendor, greeter.pay_amount) == (None, 0)


# ---- attaching to an order already in the portal -------------------------------------


def test_a_greeter_attached_to_a_closed_history_order(user):  # Review Focus 5
    run_of([trip_pair("50001", -30)], user)
    lead = Lead.objects.get()
    trip = lead.reservations.get()
    attach = preview([greeter_pair("50009", -30)], user=user)
    counts = attach.preview_counts
    assert (counts["greeters"], counts["greeters_attached"]) == (1, 1)
    assert (counts["trips"], counts["orders"]) == (0, 0)
    attach = apply_all(attach, user)
    assert attach.counts["orders_created"] == 0
    greeter = Greeter.objects.get()
    lead.refresh_from_db()
    trip.refresh_from_db()
    assert greeter.lead == lead and greeter.imported_run == attach
    assert lead.paid_outside_amount == TRIP + GREETER
    assert greeter.paid_outside_amount == GREETER
    assert trip.paid_outside_amount == TRIP
    assert services.remaining_balance(lead) == 0
    recognize_due_revenue()
    greeter.refresh_from_db()
    assert greeter.revenue_status == Reservation.RevenueStatus.DEFERRED
    assert not JournalEntry.objects.exists()
    assert greeter.payable.status == AffiliatePayable.Status.PAID
    assert payables.ensure_greeter_payables(lead) == []

    la_import.undo(attach.pk, user=user)
    attach.refresh_from_db()
    lead.refresh_from_db()
    trip.refresh_from_db()
    assert attach.status == ImportRun.Status.UNDONE
    assert (
        not Greeter.objects.exists()
        and not AffiliatePayable.objects.filter(greeter__isnull=False).exists()
    )
    assert lead.paid_outside_amount == TRIP
    assert trip.paid_outside_amount == TRIP
    assert services.remaining_balance(lead) == 0


def test_a_greeter_attaches_to_the_nearest_order_of_the_same_customer(user):
    run_of(
        [
            trip_pair("50001", 10),
            trip_pair("50002", 13, **{"Date Time Created": "03/02/2025 09:15 AM"}),
            trip_pair("50003", 12, **{"Billing Contact": "Riley Newcomer"}),
        ],
        user,
    )
    near = Reservation.objects.get(la_confirmation="50002").lead
    before = services.remaining_balance(near)
    run_of([greeter_pair("50009", 12, **{"Payment Status": "UNPAID", "Total Payments": "0"})], user)
    greeter = Greeter.objects.get()
    near.refresh_from_db()
    assert greeter.lead == near
    assert near.paid_outside_amount == TRIP
    assert near.awaiting_billing_account is True
    assert services.remaining_balance(near) == before + GREETER


def test_a_wedding_greeter_reaches_seven_days_and_any_other_two(user):
    run_of([trip_pair("50001", 10, **{"Service Type": "Wedding"})], user)
    attach = run_of(
        [
            greeter_pair("50008", 15, **{"Service Type": "Wedding"}),
            greeter_pair("50009", 13),
        ],
        user,
    )
    assert Greeter.objects.get().la_confirmation == "50008"
    outcome = {r["conf"]: (r["outcome"], r.get("reason")) for r in attach.rows}
    assert outcome["50009"] == ("error", "No order to attach this greeter to")


def test_no_order_to_attach_to_is_a_row_error(user):
    run = run_of([greeter_pair("50009", -30)], user)
    (row,) = run.rows
    assert (row["outcome"], row["reason"]) == ("error", "No order to attach this greeter to")
    assert run.status == ImportRun.Status.APPLIED
    assert not Greeter.objects.exists()
    assert not Lead.objects.exists()
    assert not Contact.objects.exists()


def test_another_customers_order_is_never_attached_to(user):
    run_of([trip_pair("50001", -30, **{"Billing Contact": "Riley Newcomer"})], user)
    run = run_of([greeter_pair("50009", -30)], user)
    assert run.rows[0]["outcome"] == "error"
    assert not Greeter.objects.exists()


def test_a_greeter_booked_on_another_day_attaches_to_the_order_made_in_the_same_run(user):
    run = preview(
        [
            trip_pair("50001", 10),
            greeter_pair("50009", 9, **{"Date Time Created": "03/05/2025 10:00 AM"}),
        ],
        user=user,
    )
    assert (run.preview_counts["greeters"], run.preview_counts["greeters_attached"]) == (1, 1)
    run = apply_all(run, user)
    lead = Lead.objects.get()
    assert Greeter.objects.get().lead == lead
    assert run.counts["orders_created"] == 1
    la_import.undo(run.pk, user=user)
    assert not Lead.objects.exists() and not Greeter.objects.exists()


# ---- re-runs -------------------------------------------------------------------------


def test_uploading_the_greeter_again_skips_it(user):
    run_of([trip_pair("50001", -30)], user)
    run_of([greeter_pair("50009", -30)], user)
    again = preview([trip_pair("50001", -30), greeter_pair("50009", -30)], user=user)
    assert {r["outcome"] for r in again.rows} == {"already"}
    apply_all(again, user)
    assert Greeter.objects.count() == 1
    assert Lead.objects.get().paid_outside_amount == TRIP + GREETER


def test_a_greeter_that_arrived_after_the_preview_is_skipped(user):
    run_of([trip_pair("50001", -30)], user)
    first = preview([greeter_pair("50009", -30)], user=user)
    second = preview([greeter_pair("50009", -30)], user=user)
    apply_all(first, user)
    second = apply_all(second, user)
    assert Greeter.objects.count() == 1
    assert second.rows[0]["outcome"] == "already"
    assert Lead.objects.get().paid_outside_amount == TRIP + GREETER


# ---- undo ----------------------------------------------------------------------------


def test_undoing_the_original_run_takes_the_attached_greeters_with_its_orders(user):
    original = run_of([trip_pair("50001", -30)], user)
    attach = run_of([greeter_pair("50009", -30)], user)
    la_import.undo(original.pk, user=user)
    assert not Lead.objects.exists() and not Greeter.objects.exists()
    la_import.undo(attach.pk, user=user)
    attach.refresh_from_db()
    assert attach.status == ImportRun.Status.UNDONE


UNPAID = {"Payment Status": "UNPAID", "Total Payments": "0"}


def _shares(lead) -> tuple:
    """The order's LimoAnywhere figure and each trip's and order greeter's share of it."""
    lead.refresh_from_db()
    rows = la_import._claimants(lead)
    return lead.paid_outside_amount, {
        la_import._claimant_key(r): r.paid_outside_amount for r in rows
    }


def _out_of_order(user):
    """A live order whose LimoAnywhere money sits on its later trip, not its earlier one."""
    run_of([trip_pair("50001", 10, **UNPAID), trip_pair("50002", 11)], user)
    return Lead.objects.get()


def test_an_earlier_attaching_run_waits_for_the_later_one(user):
    lead = _out_of_order(user)
    original = _shares(lead)
    first = run_of([greeter_pair("50008", 10, **UNPAID)], user)
    after_first = _shares(lead)
    second = run_of([greeter_pair("50009", 10, **UNPAID)], user)
    after_both = _shares(lead)
    with pytest.raises(ApplyRefused) as refused:
        la_import.undo(first.pk, user=user)
    assert str(refused.value) == la_import.UNDO_LATER_IMPORT == "Undo the later import first."
    assert Greeter.objects.count() == 2 and _shares(lead) == after_both
    la_import.undo(second.pk, user=user)
    assert _shares(lead) == after_first
    la_import.undo(first.pk, user=user)
    assert _shares(lead) == original
    assert original[1][f"r{Reservation.objects.get(la_confirmation='50002').pk}"] == TRIP


CHANGED = (
    "This order was changed after this import, so the import can't be undone. "
    "Cancel the greeter on the order instead."
)


def _refused_and_untouched(run, user, lead) -> None:
    before = (_shares(lead), Greeter.objects.count(), Reservation.objects.count())
    with pytest.raises(ApplyRefused) as refused:
        la_import.undo(run.pk, user=user)
    assert str(refused.value) == la_import.UNDO_CHANGED_BY_HAND == CHANGED
    assert (_shares(lead), Greeter.objects.count(), Reservation.objects.count()) == before
    run.refresh_from_db()
    assert run.status == ImportRun.Status.APPLIED


def test_a_greeter_added_and_cancelled_by_hand_blocks_undo(user):
    from apps.payments import services as payment_services
    from apps.reservations import greeters as greeter_services

    lead = _out_of_order(user)
    attach = run_of([greeter_pair("50008", 10)], user)
    by_hand = greeter_services.add_order_greeter(
        lead, {"pricing": "fixed", "amount": "500", "firstName": "Ana"}, user=user
    )
    payment_services.cancel_order_greeter(lead, by_hand, user=user, refund=False, reason="x")
    by_hand.refresh_from_db()
    assert by_hand.cancelled_at is not None
    _refused_and_untouched(attach, user, lead)


def test_a_trip_deleted_by_hand_blocks_undo(user):
    lead = _out_of_order(user)
    attach = run_of([greeter_pair("50008", 10)], user)
    Reservation.objects.get(la_confirmation="50002").delete()
    _refused_and_untouched(attach, user, lead)


def test_a_greeter_deleted_by_hand_blocks_undo(user):
    lead = _out_of_order(user)
    earlier = GreeterFactory(order_level=True, lead=lead, booked_total=Decimal("0.00"))
    attach = run_of([greeter_pair("50008", 10)], user)
    earlier.delete()
    _refused_and_untouched(attach, user, lead)


def test_a_cancelled_trip_still_restores_exactly(user):
    lead = _out_of_order(user)
    original = _shares(lead)
    attach = run_of([greeter_pair("50008", 10, **UNPAID)], user)
    late = Reservation.objects.get(la_confirmation="50002")
    services.cancel_trips(lead, [late], user=user, reason="x")
    late.refresh_from_db()
    assert late.trip_status == Reservation.TripStatus.CANCELLED
    la_import.undo(attach.pk, user=user)
    assert _shares(lead) == original


def test_an_undo_in_several_steps_takes_the_greeters_off_once(user):
    run_of([trip_pair("50001", 10, **UNPAID), trip_pair("50002", 11)], user)
    lead = Lead.objects.get()
    original = _shares(lead)
    both = run_of(
        [
            greeter_pair("50008", 10, **UNPAID),
            trip_pair("50005", 40, **{"Billing Contact": "Riley Newcomer"}),
            trip_pair("50006", 60, **{"Billing Contact": "Casey Other"}),
        ],
        user,
    )
    first = la_import.undo_batch(both.pk, user=user, max_orders=1)
    assert first["done"] is False
    assert la_import.undo_batch(both.pk, user=user, max_orders=1)["done"] is True
    assert _shares(lead) == original
    assert Lead.objects.count() == 1


def test_undo_leaves_the_billing_flags_of_an_order_since_billed_to_an_account(user):
    from apps.billing import services as billing
    from apps.billing.factories import AccountGroupFactory, BillingAccountFactory

    run_of([trip_pair("50001", 10, **UNPAID, **{"Invoice #": "77"})], user)
    lead = Lead.objects.get()
    attach = run_of([greeter_pair("50008", 10)], user)
    group = AccountGroupFactory(account=BillingAccountFactory(contact=lead.contact))
    billing.bill_to_account(lead, group, po_number="", user=user)
    lead.refresh_from_db()
    billed = (lead.awaiting_billing_account, lead.outside_invoice_number, lead.billing_group_id)
    assert billed[0] is False and billed[2] == group.pk
    la_import.undo(attach.pk, user=user)
    lead.refresh_from_db()
    assert (
        lead.awaiting_billing_account,
        lead.outside_invoice_number,
        lead.billing_group_id,
    ) == billed


def test_undoing_an_attaching_run_is_refused_after_its_greeter_changed(user):
    run_of([trip_pair("50001", -30)], user)
    attach = run_of([greeter_pair("50009", -30)], user)
    greeter = Greeter.objects.get()
    with audit_context(actor=user, source="test", cid="someone-else"):
        greeter.notes = "Meet at door 4"
        greeter.save()
    with pytest.raises(ApplyRefused, match="changed since"):
        la_import.undo(attach.pk, user=user)
    assert Greeter.objects.exists()


def test_undoing_an_attaching_run_is_refused_after_the_paid_figure_was_corrected(user):
    run_of([trip_pair("50001", -30)], user)
    attach = run_of([greeter_pair("50009", -30)], user)
    lead = Lead.objects.get()
    with audit_context(actor=user, source="test", cid="someone-else"):
        la_import.set_paid_outside(lead, TRIP)
    with pytest.raises(ApplyRefused, match="changed since"):
        la_import.undo(attach.pk, user=user)


def test_undoing_an_attaching_run_puts_back_the_orders_billing_flags(user):
    run_of([trip_pair("50001", 10)], user)
    lead = Lead.objects.get()
    assert (lead.awaiting_billing_account, lead.outside_invoice_number) == (False, "")
    attach = run_of(
        [
            greeter_pair(
                "50009",
                10,
                **{"Payment Status": "UNPAID", "Total Payments": "0", "Invoice #": "91"},
            )
        ],
        user,
    )
    lead.refresh_from_db()
    assert (lead.awaiting_billing_account, lead.outside_invoice_number) == (True, "91")
    la_import.undo(attach.pk, user=user)
    lead.refresh_from_db()
    assert (lead.awaiting_billing_account, lead.outside_invoice_number) == (False, "")
    assert lead.paid_outside_amount == TRIP


def test_an_attaching_run_applied_after_an_earlier_one_is_the_later_import(user):
    """Run `first` is previewed first (lower pk) but applied after `second`: "later" is the
    order the runs were applied in, so `first` comes off before `second` can."""
    lead = _out_of_order(user)
    original = _shares(lead)
    first = preview([greeter_pair("50008", 10, **UNPAID)], user=user)
    second = run_of([greeter_pair("50009", 10, **UNPAID)], user)
    after_second = _shares(lead)
    first = apply_all(first, user)
    assert first.pk < second.pk
    after_both = _shares(lead)
    with pytest.raises(ApplyRefused) as refused:
        la_import.undo(second.pk, user=user)
    assert str(refused.value) == la_import.UNDO_LATER_IMPORT
    assert Greeter.objects.count() == 2 and _shares(lead) == after_both
    la_import.undo(first.pk, user=user)
    assert _shares(lead) == after_second
    la_import.undo(second.pk, user=user)
    assert _shares(lead) == original


def _refused_as_invoiced(run, user) -> None:
    """Undo refuses while the run's greeter is on an invoice, and changes nothing."""
    from apps.billing.models import InvoiceLine

    def everything():
        leads = list(Lead.objects.order_by("pk"))
        return (
            [_shares(lead) for lead in leads],
            list(Greeter.objects.order_by("pk").values_list("pk", "lead_id")),
            list(Reservation.objects.order_by("pk").values_list("pk", flat=True)),
            list(AffiliatePayable.objects.order_by("pk").values_list("pk", flat=True)),
            list(InvoiceLine.objects.values_list("pk", "greeter_id")),
        )

    before = everything()
    with pytest.raises(ApplyRefused) as refused:
        la_import.undo(run.pk, user=user)
    assert str(refused.value) == la_import.UNDO_INVOICED
    assert la_import.UNDO_INVOICED == (
        "A trip or greeter from this import is on an invoice, so it can't be undone."
    )
    assert everything() == before
    run.refresh_from_db()
    assert run.status == ImportRun.Status.APPLIED


def test_undoing_the_original_run_is_refused_while_its_greeter_is_on_an_invoice(user):
    from apps.billing.factories import InvoiceLineFactory

    run = run_of([trip_pair("50001", 10), greeter_pair("50009", 10, **UNPAID)], user)
    greeter = Greeter.objects.get(imported_run=run)
    InvoiceLineFactory(reservation=None, greeter=greeter)
    _refused_as_invoiced(run, user)


def test_undoing_an_attaching_run_is_refused_while_its_greeter_is_on_an_invoice(user):
    from apps.billing.factories import InvoiceLineFactory

    run_of([trip_pair("50001", 10)], user)
    attach = run_of([greeter_pair("50009", 10, **UNPAID)], user)
    greeter = Greeter.objects.get(imported_run=attach)
    assert greeter.lead.imported_run != attach
    InvoiceLineFactory(reservation=None, greeter=greeter)
    _refused_as_invoiced(attach, user)


# ---- the paid-outside spread ---------------------------------------------------------


def test_paid_outside_spreads_over_trips_and_greeters_in_date_order():
    lead = LeadFactory()
    day = date(2026, 5, 2)
    trip = ReservationFactory(lead=lead, pickup_date=day, pickup_time=time(9), booked_total=100)
    greeter = GreeterFactory(
        order_level=True, lead=lead, service_date=day - timedelta(days=1), booked_total=50
    )
    la_import.set_paid_outside(lead, Decimal("120.00"))
    greeter.refresh_from_db()
    trip.refresh_from_db()
    assert (greeter.paid_outside_amount, trip.paid_outside_amount) == (50, 70)


# ---- the page ------------------------------------------------------------------------


@pytest.fixture
def admin(client):
    user = UserFactory(role=User.Role.OWNER_ADMIN)
    client.force_login(user)
    return user


def test_the_preview_counts_greeters_and_offers_the_choice(client, admin):
    run_of([trip_pair("50001", -30)], admin)
    run = preview([greeter_pair("50009", -30), greeter_pair("50010", -31)], user=admin)
    page = client.get(reverse("import_run", args=[run.pk])).content.decode()
    assert "2 greeters, 2 attached to existing orders" in page
    assert "Greeter (not a vehicle)" in page
    assert "Import 2 greeters" in page


def test_saving_a_vehicle_as_greeter_recounts_the_preview(client, admin):
    run_of([trip_pair("50001", -30)], admin)
    run = preview([trip_pair("50002", -30), trip_pair("50003", -30)], user=admin)
    assert run.preview_counts["greeters"] == 0
    entry = run.filters["mapping"]["vehicles"]["luxury sedans"]
    client.post(reverse("la_mapping", args=[run.pk]), {f"vehicles-{entry['id']}": "greeter"})
    run.refresh_from_db()
    counts = run.preview_counts
    assert (counts["greeters"], counts["greeters_attached"], counts["trips"]) == (2, 2, 0)


# ---- fix round 1 ---------------------------------------------------------------------


def test_undoing_an_attaching_run_is_refused_after_a_payment_on_its_order(user):
    from apps.payments.models import PaymentPlan

    run_of([trip_pair("50001", 10, **{"Payment Status": "UNPAID", "Total Payments": "0"})], user)
    attach = run_of([greeter_pair("50009", 10)], user)
    PaymentPlan.objects.create(lead=Lead.objects.get())
    with pytest.raises(ApplyRefused, match="added a greeter to has a payment"):
        la_import.undo(attach.pk, user=user)
    assert Greeter.objects.exists()


def test_a_future_greeter_never_attaches_to_a_history_order(user):
    run_of([trip_pair("50001", -1)], user)
    assert Lead.objects.get().imported_history is True
    run = preview([greeter_pair("50009", 1)], user=user)
    (problem,) = run.preview_counts["greeter_errors"]
    assert (problem["conf"], problem["reason"]) == ("50009", la_import.NO_HISTORY)
    assert (run.preview_counts["greeters"], run.preview_counts["greeters_attached"]) == (0, 0)
    run = apply_all(run, user)
    assert (run.rows[0]["outcome"], run.rows[0]["reason"]) == ("error", la_import.NO_HISTORY)
    assert la_import.NO_HISTORY == (
        "The matching order is closed history, so this greeter can't be added to it."
    )
    assert not Greeter.objects.exists()


def test_undo_puts_back_shares_that_were_out_of_date_order(user):
    run_of(
        [
            trip_pair("50001", 10, **{"Payment Status": "UNPAID", "Total Payments": "0"}),
            trip_pair("50002", 11),
        ],
        user,
    )
    early = Reservation.objects.get(la_confirmation="50001")
    late = Reservation.objects.get(la_confirmation="50002")
    assert (early.paid_outside_amount, late.paid_outside_amount) == (0, TRIP)
    attach = run_of(
        [greeter_pair("50009", 10, **{"Payment Status": "UNPAID", "Total Payments": "0"})], user
    )
    early.refresh_from_db()
    late.refresh_from_db()
    assert (early.paid_outside_amount, late.paid_outside_amount) == (TRIP, 0)
    la_import.undo(attach.pk, user=user)
    early.refresh_from_db()
    late.refresh_from_db()
    assert (early.paid_outside_amount, late.paid_outside_amount) == (0, TRIP)
    assert Lead.objects.get().paid_outside_amount == TRIP


def test_billing_flags_follow_the_greeters_still_on_the_order(user):
    run_of([trip_pair("50001", 10)], user)
    unpaid = {"Payment Status": "UNPAID", "Total Payments": "0"}
    first = run_of([greeter_pair("50008", 10, **unpaid, **{"Invoice #": "91"})], user)
    second = run_of([greeter_pair("50009", 10, **unpaid, **{"Invoice #": "92"})], user)
    lead = Lead.objects.get()
    assert (lead.awaiting_billing_account, lead.outside_invoice_number) == (True, "91, 92")
    la_import.undo(second.pk, user=user)
    lead.refresh_from_db()
    assert (lead.awaiting_billing_account, lead.outside_invoice_number) == (True, "91")
    la_import.undo(first.pk, user=user)
    lead.refresh_from_db()
    assert (lead.awaiting_billing_account, lead.outside_invoice_number) == (False, "")


def test_the_preview_lists_a_greeter_with_no_order_as_an_error(client, admin):
    run = preview([greeter_pair("50009", -30)], user=admin)
    counts = run.preview_counts
    assert (counts["greeters"], counts["greeters_attached"]) == (0, 0)
    assert [(e["conf"], e["reason"]) for e in counts["greeter_errors"]] == [
        ("50009", la_import.NO_ORDER)
    ]
    page = client.get(reverse("import_run", args=[run.pk])).content.decode()
    assert "1 error" in page and la_import.NO_ORDER in page


def test_a_future_greeter_makes_its_new_order_live(user):
    run = preview([trip_pair("50001", -1), greeter_pair("50009", 1)], user=user)
    assert (run.preview_counts["history_orders"], run.preview_counts["live_orders"]) == (0, 1)
    apply_all(run, user)
    assert Lead.objects.get().imported_history is False


def test_a_tie_goes_to_the_order_made_first(user):
    run_of(
        [
            trip_pair("50001", 10),
            trip_pair("50002", 10, **{"Date Time Created": "03/02/2025 09:15 AM"}),
        ],
        user,
    )
    first = Reservation.objects.get(la_confirmation="50001").lead
    run = preview([greeter_pair("50009", 10)], user=user)
    assert run.preview_counts["greeters_attached"] == 1
    apply_all(run, user)
    assert Greeter.objects.get().lead == first


def test_a_greeter_in_another_zone_is_matched_on_the_real_moment(user):
    run_of(
        [
            trip_pair("50001", 10, **{"PU Time": "01:00 PM"}),
            trip_pair(
                "50002", 10, **{"PU Time": "04:00 PM", "Date Time Created": "03/02/2025 09:15 AM"}
            ),
        ],
        user,
    )
    later = Reservation.objects.get(la_confirmation="50002").lead
    west = {"PU Time": "01:00 PM", "State": "CA", "Pickup Latitude": "", "Pickup Longitude": ""}
    apply_all(preview([greeter_pair("50009", 10, **west)], user=user), user)
    greeter = Greeter.objects.get()
    assert greeter.timezone == "America/Los_Angeles"
    assert greeter.lead == later
