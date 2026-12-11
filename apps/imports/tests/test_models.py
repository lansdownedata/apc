from datetime import timedelta

import pytest
from django.utils import timezone

from apps.imports.factories import ImportRunFactory
from apps.imports.models import ImportRun

pytestmark = pytest.mark.django_db


def _age(run: ImportRun, delta: timedelta) -> ImportRun:
    ImportRun.objects.filter(pk=run.pk).update(created_at=timezone.now() - delta)
    run.refresh_from_db()
    return run


def test_preview_expires_after_24_hours():
    old = _age(ImportRunFactory(), timedelta(hours=25))
    fresh = _age(ImportRunFactory(), timedelta(hours=23))
    applied = _age(ImportRunFactory(status=ImportRun.Status.APPLIED), timedelta(hours=25))
    assert old.is_expired
    assert not fresh.is_expired
    assert not applied.is_expired


def test_trip_run_links_its_order_and_survives_its_deletion():
    from apps.leads.factories import LeadFactory

    lead = LeadFactory()
    run = ImportRunFactory(screen=ImportRun.Screen.TRIPS, lead=lead, lookups={"a": {}})
    assert list(lead.import_runs.all()) == [run]
    lead.delete()
    run.refresh_from_db()
    assert run.lead is None
    assert run.lookups == {"a": {}}


def test_applying_runs_never_expire():
    run = _age(ImportRunFactory(status=ImportRun.Status.APPLYING), timedelta(hours=25))
    assert not run.is_expired
