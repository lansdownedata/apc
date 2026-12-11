"""Adding the previewed trips to the order, in batches (APC-144)."""

from datetime import time, timedelta
from decimal import Decimal
from unittest.mock import patch

import pytest
from django.contrib.contenttypes.models import ContentType
from django.utils import timezone

from apps.accounts.factories import UserFactory
from apps.addresses.factories import AirlineFactory, AirportFactory
from apps.audit.models import AuditEntry
from apps.dispatch.factories import FarmInRequestFactory
from apps.imports import services, trips
from apps.imports.models import ImportRun
from apps.integrations import geocoding
from apps.leads.factories import LeadFactory
from apps.leads.models import Lead
from apps.reservations.drafts import save_reservation_from_draft
from apps.reservations.factories import ReservationFactory
from apps.reservations.models import Reservation

from .trip_helpers import WILLARD, _resolved, _row, _upload

pytestmark = pytest.mark.django_db


@pytest.fixture(autouse=True)
def _media(settings, tmp_path):
    settings.MEDIA_ROOT = tmp_path


@pytest.fixture
def user():
    return UserFactory()


def _apply_all(run, user, **kw) -> int:
    """Poll apply until done, as the page does; returns how many batches it took."""
    batches = 0
    while True:
        batches += 1
        if trips.apply_batch(run.pk, user=user, **kw)["done"]:
            return batches


def test_ready_rows_become_trips_and_errors_are_skipped(lead, sedan, lookups, user):
    run = _resolved(lead, [_row(), _row(Vehicle="Nope"), _row(**{"Trip type": "Hourly"})])
    result = trips.apply_batch(run.pk, user=user)
    assert result == {"done": True, "applied": 2, "remaining": 0}
    run.refresh_from_db()
    assert run.status == ImportRun.Status.APPLIED
    assert run.applied_by == user
    assert run.applied_at is not None
    assert [r["outcome"] for r in run.rows] == ["added", "error", "added"]
    added = list(lead.reservations.order_by("sort_order"))
    assert [r["trip_id"] for r in run.rows if r["outcome"] == "added"] == [t.pk for t in added]
    assert [t.trip_type for t in added] == ["transfer", "hourly"]
    stops = list(added[0].stops.order_by("sequence"))
    assert (stops[1].latitude, stops[1].longitude) == WILLARD
    assert added[0].pickup_timezone == "America/New_York"
    assert run.counts["added"] == 2
    assert run.counts["errors"] == 1
    assert run.counts["before"] == "0.00"
    assert run.counts["after"] == "550.00"


def test_saved_trip_matches_the_same_payload_saved_by_the_editor(lead, sedan, lookups, user):
    run = _resolved(lead, [_row(**{"Gratuity %": "18", "Tolls": "9"})])
    payload = run.rows[0]["payload"]
    by_hand = save_reservation_from_draft(LeadFactory(), payload)
    trips.apply_batch(run.pk, user=user)
    imported = lead.reservations.get()
    fields = (
        "line_total",
        "subtotal",
        "gratuity",
        "travel_hours",
        "garage_hours",
        "min_hours",
        "dropoff_date",
        "dropoff_time",
    )
    assert {f: getattr(imported, f) for f in fields} == {f: getattr(by_hand, f) for f in fields}


def test_apply_makes_no_lookup_and_keeps_the_previewed_drive(
    lead, sedan, lookups, user, settings, monkeypatch
):
    monkeypatch.setattr(trips.geocoding, "drive_seconds", lambda *a, **k: 7200)
    run = _resolved(lead, [_row(**{"Pickup time": "14:30"})])
    # Apply on another worker: its cache is empty and the real lookup would hit LocationIQ.
    monkeypatch.undo()
    monkeypatch.setattr(trips, "LOOKUP_SPACING", 0)
    from django.core.cache import cache

    cache.clear()
    settings.LOCATIONIQ_API_KEY = "liq-key"
    with patch.object(geocoding.requests, "get", side_effect=AssertionError("network")):
        trips.apply_batch(run.pk, user=user)
    trip = lead.reservations.get()
    assert trip.dropoff_time == time(16, 30)  # 14:30 + the 2-hour drive from the preview


def test_every_trip_is_in_the_audit_log_under_the_runs_id(lead, sedan, lookups, user):
    run = _resolved(lead, [_row(), _row(**{"Pickup time": "18:00"})])
    trips.apply_batch(run.pk, user=user)
    entries = AuditEntry.objects.filter(cid=f"import-{run.pk}")
    trip_ids = set(lead.reservations.values_list("pk", flat=True))
    assert len(trip_ids) == 2
    created = entries.filter(
        content_type=ContentType.objects.get_for_model(Reservation), action=AuditEntry.Action.CREATE
    )
    assert {int(e.object_id) for e in created} == trip_ids
    assert {e.source for e in entries} == {"import: trips.xlsx"}
    assert {e.actor_id for e in entries} == {user.pk}


def test_a_draft_order_leaves_draft_once_with_its_first_batch(sedan, lookups, user, monkeypatch):
    lead = LeadFactory(status=Lead.Status.DRAFT)
    calls = []
    real = trips.leave_draft
    monkeypatch.setattr(trips, "leave_draft", lambda lead: calls.append(lead.pk) or real(lead))
    run = _resolved(lead, [_row(), _row(), _row()])
    trips.apply_batch(run.pk, user=user, budget=0)
    lead.refresh_from_db()
    assert lead.status == Lead.Status.NEW  # its first trip is saved: no longer hidden
    assert _apply_all(run, user, budget=0) == 2  # each batch adds at least one trip
    assert calls == [lead.pk]
    lead.refresh_from_db()
    assert lead.status == Lead.Status.NEW
    run.refresh_from_db()
    assert run.counts["added"] == 3


def test_a_partly_applied_run_is_applying_and_resumes(lead, sedan, lookups, user):
    run = _resolved(lead, [_row(), _row()])
    assert trips.apply_batch(run.pk, user=user, budget=0) == {
        "done": False,
        "applied": 1,
        "remaining": 1,
    }
    run.refresh_from_db()
    assert run.status == ImportRun.Status.APPLYING
    assert not run.is_expired
    assert trips.apply_batch(run.pk, user=user)["done"]
    assert lead.reservations.count() == 2


def test_a_booked_orders_total_grows_and_new_trips_have_nothing_prepaid(sedan, lookups, user):
    lead = LeadFactory(status=Lead.Status.BOOKED)
    ReservationFactory(lead=lead, rate=Decimal("200"), hours=Decimal("1"))
    run = _resolved(lead, [_row()])
    assert run.preview_counts["before"] == "200.00"
    assert run.preview_counts["adds"] == "175.00"
    trips.apply_batch(run.pk, user=user)
    run.refresh_from_db()
    assert run.counts["after"] == "375.00"
    new = lead.reservations.get(pk=run.rows[0]["trip_id"])
    assert new.booked_total == Decimal("0.00")


def test_applying_twice_adds_nothing(lead, sedan, lookups, user):
    run = _resolved(lead, [_row()])
    trips.apply_batch(run.pk, user=user)
    with pytest.raises(services.ApplyRefused, match="already applied"):
        trips.apply_batch(run.pk, user=user)
    assert lead.reservations.count() == 1


@pytest.mark.parametrize("closed", ["lost", "farm_in"])
def test_a_lost_or_gnet_order_refuses(sedan, lookups, user, closed):
    lead = LeadFactory()
    run = _resolved(lead, [_row()])
    if closed == "lost":
        Lead.objects.filter(pk=lead.pk).update(status=Lead.Status.LOST)
    else:
        FarmInRequestFactory(lead=lead)
    before = lead.reservations.count()
    with pytest.raises(services.ApplyRefused, match="can't be added"):
        trips.apply_batch(run.pk, user=user)
    assert lead.reservations.count() == before


def test_an_expired_preview_refuses(lead, sedan, lookups, user):
    run = _resolved(lead, [_row()])
    ImportRun.objects.filter(pk=run.pk).update(created_at=timezone.now() - timedelta(hours=25))
    with pytest.raises(services.ApplyRefused, match="expired"):
        trips.apply_batch(run.pk, user=user)


def test_a_run_still_checking_addresses_refuses(lead, sedan, lookups, user):
    run = _upload(lead, [_row()])
    with pytest.raises(services.ApplyRefused, match="still being checked"):
        trips.apply_batch(run.pk, user=user)


def test_a_pickup_that_passed_since_the_preview_is_skipped(lead, sedan, lookups, user):
    run = _resolved(lead, [_row()])
    # As if the preview sat open past the pickup: apply checks the clock again.
    run.rows[0]["trip"]["date"] = (timezone.localdate() - timedelta(days=1)).isoformat()
    run.save(update_fields=["rows"])
    trips.apply_batch(run.pk, user=user)
    run.refresh_from_db()
    assert run.rows[0]["outcome"] == "error"
    assert run.rows[0]["reason"] == "Pickup is in the past"
    assert lead.reservations.count() == 0


def test_a_row_the_editor_refuses_is_an_error_and_the_rest_still_save(lead, sedan, lookups, user):
    AirportFactory(iata="QZX")
    airline = AirlineFactory(iata="Q9")
    airport = {"Pickup street": "", "Pickup airport code": "QZX", "Pickup airline code": "Q9"}
    run = _resolved(lead, [_row(**airport), _row()])
    airline.is_active = False
    airline.save()
    trips.apply_batch(run.pk, user=user)
    run.refresh_from_db()
    assert [r["outcome"] for r in run.rows] == ["error", "added"]
    assert run.rows[0]["reason"] == "Choose an airline from the list"
    assert lead.reservations.count() == 1


def test_a_row_the_database_refuses_is_an_error_and_the_rest_still_save(
    lead, sedan, lookups, user, monkeypatch
):
    from django.db import DataError

    run = _resolved(lead, [_row(), _row()])
    real = trips.save_reservation_from_draft
    seen = []

    def overflow_first(lead, payload, **kw):
        seen.append(1)
        if len(seen) == 1:
            Reservation.objects.create(lead=lead)  # a write the savepoint must undo
            raise DataError("Numeric value out of range")
        return real(lead, payload, **kw)

    monkeypatch.setattr(trips, "save_reservation_from_draft", overflow_first)
    assert trips.apply_batch(run.pk, user=user)["done"]
    run.refresh_from_db()
    assert [r["outcome"] for r in run.rows] == ["error", "added"]
    assert run.rows[0]["reason"] == "This trip couldn't be saved. Check its numbers."
    assert lead.reservations.count() == 1


def test_apply_after_a_busy_drive_lookup_still_makes_no_request(
    lead, sedan, lookups, user, settings, monkeypatch
):
    monkeypatch.setattr(trips.geocoding, "drive_seconds", lambda *a, **k: None)
    run = _resolved(lead, [_row()])
    monkeypatch.undo()
    monkeypatch.setattr(trips, "LOOKUP_SPACING", 0)
    from django.core.cache import cache

    cache.clear()
    settings.LOCATIONIQ_API_KEY = "liq-key"
    with patch.object(geocoding.requests, "get", side_effect=AssertionError("network")):
        trips.apply_batch(run.pk, user=user)
    assert lead.reservations.get().dropoff_time == time(15, 30)  # the 1-hour minimum


def test_a_remembered_no_answer_expires_soon():
    from django.core.cache import cache

    with patch.object(cache, "set") as cache_set:
        geocoding.remember_drive_seconds(38.9, -77.0, 38.95, -77.45, None)
    assert cache_set.call_args.args[1] == 0
    assert cache_set.call_args.args[2] <= 300
