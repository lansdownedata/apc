"""The fields the LimoAnywhere backfill adds (APC-146)."""

from decimal import Decimal

import pytest

from apps.imports.factories import ImportRunFactory
from apps.imports.models import ImportRun
from apps.leads.factories import LeadFactory
from apps.leads.models import Lead
from apps.reservations.factories import ReservationFactory

pytestmark = pytest.mark.django_db


def test_actionable_leaves_out_imported_history():
    normal = LeadFactory()
    history = LeadFactory(imported_history=True)
    actionable = set(Lead.objects.actionable())
    assert normal in actionable
    assert history not in actionable


def test_new_fields_start_empty():
    lead = LeadFactory()
    assert lead.imported_history is False
    assert lead.imported_run is None
    assert lead.paid_outside_amount == Decimal("0")
    assert lead.paid_outside_source == ""
    assert lead.paid_outside_at is None
    assert lead.outside_invoice_number == ""
    assert ReservationFactory(lead=lead).imported_run is None


def test_an_import_run_owns_its_orders_and_trips():
    run = ImportRunFactory(screen=ImportRun.Screen.LA_TRIPS)
    lead = LeadFactory(imported_run=run)
    trip = ReservationFactory(lead=lead, imported_run=run)
    assert list(run.imported_orders.all()) == [lead]
    assert list(run.imported_trips.all()) == [trip]
    assert ImportRun.Status.UNDONE == "undone"
