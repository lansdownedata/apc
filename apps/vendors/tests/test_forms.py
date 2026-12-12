import pytest
from django.urls import reverse

from apps.leads.models import VehicleType
from apps.vendors.factories import VendorFactory
from apps.vendors.models import Vendor

pytestmark = pytest.mark.django_db


def _login(client, django_user_model):
    client.force_login(django_user_model.objects.create_user(username="agent", password="x"))


def test_create_vendor_normalizes_phone_and_saves_types(client, django_user_model):
    _login(client, django_user_model)
    suv = VehicleType.objects.create(name="SUV")
    resp = client.post(
        reverse("vendor_create"),
        {
            "name": "Elite Sedans",
            "phone": "(617) 555-0200",
            "status": "active",
            "vehicle_types": [suv.pk],
        },
    )
    assert resp.status_code == 302
    vendor = Vendor.objects.get(name="Elite Sedans")
    assert vendor.phone == "+16175550200"
    assert list(vendor.vehicle_types.all()) == [suv]


def test_edit_vendor_updates_fields(client, django_user_model):
    _login(client, django_user_model)
    vendor = VendorFactory(name="Old Name")
    resp = client.post(
        reverse("vendor_edit", args=[vendor.pk]),
        {"name": "New Name", "status": "inactive"},
    )
    assert resp.status_code == 302
    vendor.refresh_from_db()
    assert vendor.name == "New Name"
    assert vendor.status == Vendor.Status.INACTIVE


def test_new_form_notes_records_need_save_first(client, django_user_model):
    _login(client, django_user_model)
    resp = client.get(reverse("vendor_create"))
    assert resp.status_code == 200
    # The compliance/records section is previewed but gated until the vendor exists.
    assert b"once this vendor is saved" in resp.content


def test_edit_form_shows_records_add_links(client, django_user_model):
    _login(client, django_user_model)
    vendor = VendorFactory()
    resp = client.get(reverse("vendor_edit", args=[vendor.pk]))
    assert resp.status_code == 200
    assert reverse("insurance_create", args=[vendor.pk]).encode() in resp.content
    assert reverse("driver_create", args=[vendor.pk]).encode() in resp.content
    assert reverse("document_create", args=[vendor.pk]).encode() in resp.content


def test_invalid_email_is_rejected(client, django_user_model):
    _login(client, django_user_model)
    resp = client.post(
        reverse("vendor_create"),
        {"name": "Bad Email Co", "email": "not-an-email", "status": "active"},
    )
    assert resp.status_code == 200  # re-rendered with errors, not redirected
    assert not Vendor.objects.filter(name="Bad Email Co").exists()


def test_insurance_dates_use_the_app_datepicker_not_the_native_one():
    from apps.vendors.forms import VendorInsuranceForm

    form = VendorInsuranceForm()
    for name in ("effective_date", "expiry_date"):
        html = str(form[name])
        assert 'type="text"' in html
        assert "data-flatpickr" in html
        assert "data-fp-past" in html  # policies usually started in the past


def test_edit_vendor_sets_gnet_grid_id(client, django_user_model):
    _login(client, django_user_model)
    vendor = VendorFactory(name="Ground Coach")
    resp = client.get(reverse("vendor_edit", args=[vendor.pk]))
    assert b"GNet griddID" in resp.content
    resp = client.post(
        reverse("vendor_edit", args=[vendor.pk]),
        {"name": "Ground Coach", "status": "active", "gnet_grid_id": " groundcoach "},
    )
    assert resp.status_code == 302
    vendor.refresh_from_db()
    assert vendor.gnet_grid_id == "groundcoach"


def test_detail_shows_gnet_grid_id(client, django_user_model):
    _login(client, django_user_model)
    vendor = VendorFactory(gnet_grid_id="groundcoach")
    resp = client.get(reverse("vendor_detail", args=[vendor.pk]))
    assert b"GNet groundcoach" in resp.content
