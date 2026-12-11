"""Undoing a LimoAnywhere backfill run (APC-146)."""

import pytest

from apps.accounts.factories import UserFactory
from apps.audit.context import audit_context
from apps.contacts.factories import ContactFactory
from apps.contacts.models import Contact
from apps.dispatch.models import Assignment
from apps.imports import la_import
from apps.imports.models import ImportRun
from apps.imports.services import ApplyRefused
from apps.leads.factories import LeadFactory, VehicleTypeFactory
from apps.leads.models import Lead
from apps.payments.models import AffiliatePayable, PaymentPlan
from apps.reservations.factories import ReservationFactory
from apps.reservations.models import Reservation
from apps.vendors.models import Vendor

from .la_helpers import apply_all, preview, trip_pair

pytestmark = pytest.mark.django_db


@pytest.fixture(autouse=True)
def catalog():
    VehicleTypeFactory(name="Luxury Sedans")


@pytest.fixture
def user():
    return UserFactory()


@pytest.fixture
def applied(user):
    keeper = ContactFactory(name="Jordan Example")
    pairs = [
        trip_pair("50001", -30, **{"Affiliate Name": "Brand New Coaches"}),
        trip_pair("50002", 30, **{"Billing Contact": "Riley Newcomer"}),
    ]
    run = apply_all(preview(pairs, user=user), user)
    return run, keeper


def test_undo_deletes_everything_the_run_made_and_nothing_else(applied, user):
    run, keeper = applied
    other = LeadFactory()
    la_import.undo(run.pk, user=user)
    run.refresh_from_db()
    assert run.status == ImportRun.Status.UNDONE
    assert list(Lead.objects.all()) == [other]
    assert not Reservation.objects.filter(imported_run=run).exists()
    assert not Assignment.objects.exists() and not AffiliatePayable.objects.exists()
    assert not Contact.objects.filter(name="Riley Newcomer").exists()
    assert Contact.objects.filter(pk=keeper.pk).exists()
    assert not Vendor.objects.filter(name="Brand New Coaches").exists()


def test_a_created_contact_with_another_order_is_kept(applied, user):
    run, _ = applied
    newcomer = Contact.objects.get(name="Riley Newcomer")
    LeadFactory(contact=newcomer)
    la_import.undo(run.pk, user=user)
    assert Contact.objects.filter(pk=newcomer.pk).exists()


def test_undo_is_refused_after_a_payment(applied, user):
    run, _ = applied
    PaymentPlan.objects.create(lead=Lead.objects.filter(imported_run=run).first())
    with pytest.raises(ApplyRefused, match="payment"):
        la_import.undo(run.pk, user=user)
    assert Lead.objects.filter(imported_run=run).count() == 2


def test_undo_is_refused_after_a_change_outside_the_import(applied, user):
    run, _ = applied
    trip = Reservation.objects.filter(imported_run=run).first()
    with audit_context(actor=user, source="test", cid="someone-else"):
        trip.passengers = 9
        trip.save()
    with pytest.raises(ApplyRefused, match="changed since"):
        la_import.undo(run.pk, user=user)


def test_undo_is_refused_when_a_trip_was_added_to_an_imported_order(applied, user):
    run, _ = applied
    ReservationFactory(lead=Lead.objects.filter(imported_run=run).first())
    with pytest.raises(ApplyRefused, match="changed since"):
        la_import.undo(run.pk, user=user)


def test_only_an_applied_run_can_be_undone(user):
    run = preview([trip_pair("50001", -30)], user=user)
    with pytest.raises(ApplyRefused):
        la_import.undo(run.pk, user=user)


def test_a_copy_of_an_imported_trip_is_not_imported_and_blocks_undo(applied, user):
    from apps.reservations import groups

    run, _ = applied
    trip = Reservation.objects.filter(imported_run=run).first()
    copy = groups.clone_reservation(trip, 5)
    assert copy.imported_run is None and copy.la_confirmation == ""
    with pytest.raises(ApplyRefused, match="changed since"):
        la_import.undo(run.pk, user=user)
