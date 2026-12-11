"""The LimoAnywhere import pages (APC-146). Every row is synthetic."""

import io

import pytest
from django.urls import reverse

from apps.accounts.factories import UserFactory
from apps.accounts.models import User
from apps.contacts.factories import ContactFactory
from apps.imports.models import ImportRun
from apps.leads.factories import VehicleTypeFactory
from apps.leads.models import Lead

from .la_helpers import b_bytes, c_bytes, preview, trip_pair

pytestmark = pytest.mark.django_db


@pytest.fixture(autouse=True)
def catalog():
    VehicleTypeFactory(name="Luxury Sedans")


@pytest.fixture
def admin(client):
    user = UserFactory(role=User.Role.OWNER_ADMIN)
    client.force_login(user)
    return user


def _files(pairs):
    c = io.BytesIO(c_bytes([c for c, _ in pairs]))
    c.name = "report (3).csv"
    b = io.BytesIO(b_bytes([b for _, b in pairs]))
    b.name = "report (2).csv"
    return {"trip_report": c, "address_report": b}


def test_upload_previews_and_opens_the_run(client, admin):
    response = client.post(reverse("la_import"), _files([trip_pair("50001", -30)]))
    run = ImportRun.objects.get()
    assert response.status_code == 302
    assert response.url == reverse("import_run", args=[run.pk])
    assert run.screen == ImportRun.Screen.LA_TRIPS and run.status == ImportRun.Status.PREVIEWED
    page = client.get(response.url).content.decode()
    assert "1 trip in 1 order" in page
    assert "Nothing has been saved yet." in page
    assert "<select" not in page or "data-tom" in page


def test_upload_needs_both_files(client, admin):
    files = _files([trip_pair("50001", -30)])
    del files["address_report"]
    response = client.post(reverse("la_import"), files, follow=True)
    assert not ImportRun.objects.exists()
    assert "Upload both exports" in response.content.decode()


def test_a_non_csv_fails_the_run_with_a_sentence(client, admin):
    files = _files([trip_pair("50001", -30)])
    files["trip_report"].name = "report.xlsx"
    response = client.post(reverse("la_import"), files, follow=True)
    assert ImportRun.objects.get().status == ImportRun.Status.FAILED
    assert "isn&#x27;t a .csv file" in response.content.decode()


@pytest.mark.parametrize("name", ["la_import"])
def test_only_owner_admins_reach_the_page(client, name):
    client.force_login(UserFactory(role=User.Role.AGENT))
    assert client.get(reverse(name)).status_code == 403


def test_agents_cannot_apply_or_undo(client, admin):
    run = preview([trip_pair("50001", -30)], user=admin)
    client.force_login(UserFactory(role=User.Role.AGENT))
    assert client.post(reverse("la_apply", args=[run.pk])).status_code == 403
    assert client.post(reverse("la_undo", args=[run.pk])).status_code == 403
    assert client.get(reverse("import_run", args=[run.pk])).status_code == 403


def test_mapping_saves_a_choice_and_apply_imports(client, admin):
    ContactFactory(name="Jordan Example")
    keeper = ContactFactory(name="Jordan Example")
    run = preview([trip_pair("50001", -30)], user=admin)
    entry = run.filters["mapping"]["customers"]["jordan example"]
    assert client.post(reverse("la_apply", args=[run.pk])).status_code == 400
    client.post(reverse("la_mapping", args=[run.pk]), {f"customers-{entry['id']}": keeper.pk})
    response = client.post(reverse("la_apply", args=[run.pk]))
    assert response.json() == {"done": True, "applied": 1, "remaining": 0}
    assert Lead.objects.get().contact == keeper
    page = client.get(reverse("import_run", args=[run.pk])).content.decode()
    assert "imported" in page and "Undo this import" in page


def test_undo_from_the_page(client, admin):
    run = preview([trip_pair("50001", -30)], user=admin)
    client.post(reverse("la_apply", args=[run.pk]))
    response = client.post(reverse("la_undo", args=[run.pk]))
    assert response.json() == {"done": True, "applied": 1, "remaining": 0}
    run.refresh_from_db()
    assert run.status == ImportRun.Status.UNDONE and not Lead.objects.exists()


def test_the_generic_confirm_and_errors_routes_refuse_la_runs(client, admin):
    run = preview([trip_pair("50001", -30)], user=admin)
    assert client.post(reverse("import_confirm", args=[run.pk])).status_code == 404
    assert client.get(reverse("import_errors", args=[run.pk])).status_code == 404


def test_history_lists_la_runs(client, admin):
    preview([trip_pair("50001", -30)], user=admin)
    page = client.get(reverse("import_history")).content.decode()
    assert "1 trip in 1 order ready" in page


def test_settings_menu_has_the_import(client, admin):
    from apps.settings.menu import sections

    labels = [item.label for s in sections() for item in s.items]
    assert "LimoAnywhere import" in labels


def test_largest_orders_read_in_the_staff_date_style(client, admin):
    from datetime import timedelta

    from django.utils import timezone

    run = preview([trip_pair("50001", -30)], user=admin)
    page = client.get(reverse("import_run", args=[run.pk])).content.decode()
    day = timezone.localdate() - timedelta(days=30)
    section = page[page.index('data-section="largest"') :]
    section = section[: section.index("</section>")]
    assert f"Jordan Example · 1 trip · {day:%b} {day.day}, {day.year}</li>" in section
    assert "1 trips" not in section
    assert day.isoformat() not in section


def test_the_upload_page_uses_the_styled_drop_zone(client, admin):
    import re

    page = client.get(reverse("la_import")).content.decode()
    for name in ("trip_report", "address_report"):
        zone = rf'<label[^>]*border-dashed[^>]*>(?:(?!</label>).)*name="{name}"'
        assert re.search(zone, page, re.S), name
        tag = re.search(rf'<input[^>]*name="{name}"[^>]*>', page).group(0)
        assert 'type="file"' in tag and 'accept=".csv"' in tag and "sr-only" in tag
    assert page.count("Drop a .csv file") == 2


@pytest.mark.parametrize(
    ("section", "offset", "cells"),
    [
        ("payment-needed", 30, {"Payment Status": "UNPAID", "Total Payments": "0.00"}),
        ("unpaid-past", -30, {"Payment Status": "UNPAID", "Total Payments": "0.00"}),
        ("pay-no-vendor", -30, {"Affiliate Name": ""}),
    ],
)
def test_trip_lists_read_in_the_staff_date_style(client, admin, section, offset, cells):
    from datetime import timedelta

    from django.utils import timezone

    run = preview([trip_pair("50001", offset, **cells)], user=admin)
    page = client.get(reverse("import_run", args=[run.pk])).content.decode()
    day = timezone.localdate() + timedelta(days=offset)
    found = page[page.index(f'data-section="{section}"') :]
    found = found[: found.index("</details>")]
    assert f">{day:%b} {day.day}, {day.year}</td>" in found
    assert day.isoformat() not in found


def test_an_imported_trip_shows_no_zero_rate_and_its_la_hours(client, admin):
    from .la_helpers import apply_all

    apply_all(preview([trip_pair("50001", -30, Duration="4")], user=admin), admin)
    lead = Lead.objects.get()
    page = client.get(reverse("lead_detail", args=[lead.pk])).content.decode()
    assert "$0/hr" not in page
    assert "4 hrs" in page


def test_a_trip_with_no_hours_and_no_rate_shows_neither(client, admin):
    from decimal import Decimal

    from apps.leads.factories import LeadFactory
    from apps.reservations.factories import ReservationFactory

    lead = LeadFactory()
    ReservationFactory(
        lead=lead, trip_type="hourly", rate=Decimal("0"), hours=Decimal("0"), min_hours=Decimal("0")
    )
    page = client.get(reverse("lead_detail", args=[lead.pk])).content.decode()
    assert "$0/hr" not in page
    assert " 0 hrs" not in page
