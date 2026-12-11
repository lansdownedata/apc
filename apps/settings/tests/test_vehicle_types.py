"""Vehicle Types CRUD — owner-admin only, guarded delete."""

import re
from decimal import Decimal

import pytest
from django.core.files.uploadedfile import SimpleUploadedFile
from django.urls import reverse

from apps.accounts.factories import UserFactory
from apps.leads.factories import VehicleTypeFactory
from apps.leads.models import VehicleType

pytestmark = pytest.mark.django_db

# A 1x1 transparent GIF — the smallest valid image Pillow will accept.
TINY_GIF = (
    b"GIF89a\x01\x00\x01\x00\x80\x00\x00\x00\x00\x00\xff\xff\xff!"
    b"\xf9\x04\x01\x00\x00\x00\x00,\x00\x00\x00\x00\x01\x00\x01\x00\x00\x02\x02D\x01\x00;"
)


def test_list_requires_owner_admin(client):
    client.force_login(UserFactory(role="agent"))
    assert client.get(reverse("vehicle_type_list")).status_code == 403


def test_owner_admin_sees_the_list(client):
    client.force_login(UserFactory(role="owner_admin"))
    # "Vintage Trolley" is deliberately NOT one of the six names seeded by
    # reservations/0003_seed_vehicles, so this only passes if the created row
    # actually renders (a seeded name would pass even with the factory line deleted).
    VehicleTypeFactory(name="Vintage Trolley")
    response = client.get(reverse("vehicle_type_list"))
    assert response.status_code == 200
    assert b"Vintage Trolley" in response.content


def test_create_with_an_image(client, settings, tmp_path):
    settings.MEDIA_ROOT = tmp_path
    client.force_login(UserFactory(role="owner_admin"))
    response = client.post(
        reverse("vehicle_type_create"),
        {
            "name": "28-Passenger Mini Bus",
            "capacity": 28,
            "description": "Perfect for wedding parties.",
            "sort_order": 3,
            "active": "on",
            "overtime_class": "standard",
            "image": SimpleUploadedFile("bus.gif", TINY_GIF, content_type="image/gif"),
        },
    )
    assert response.status_code == 302
    vt = VehicleType.objects.get(name="28-Passenger Mini Bus")
    assert vt.capacity == 28
    assert "vehicle-types/" in vt.image.name


def test_create_without_an_image_is_allowed(client):
    client.force_login(UserFactory(role="owner_admin"))
    client.post(
        reverse("vehicle_type_create"),
        {
            "name": "Trolley",
            "capacity": 30,
            "description": "",
            "sort_order": 0,
            "active": "on",
            "overtime_class": "standard",
        },
    )
    assert VehicleType.objects.filter(name="Trolley").exists()


def test_delete_deactivates_when_in_use(client):
    from apps.reservations.factories import ReservationFactory

    client.force_login(UserFactory(role="owner_admin"))
    vt = VehicleTypeFactory(name="In Use SUV")
    ReservationFactory(vehicle=vt)
    client.post(reverse("vehicle_type_delete", args=[vt.pk]))
    vt.refresh_from_db()
    assert vt.active is False, "a referenced type must survive so old quotes still render"


def test_delete_removes_when_unused(client):
    client.force_login(UserFactory(role="owner_admin"))
    vt = VehicleTypeFactory(name="Never Booked")
    client.post(reverse("vehicle_type_delete", args=[vt.pk]))
    assert not VehicleType.objects.filter(pk=vt.pk).exists()


def test_edit_page_delete_form_is_not_nested(client):
    """A <form> start tag encountered while another form is still open is a parse
    error under the HTML5 spec — a spec-compliant (browser) parser drops the token
    and no delete-form element is created in the DOM. That silently kills the Delete
    button (`getElementById('delete-form')` returns null), and a POST-directly test
    against the delete view can't catch it because it never renders the template.

    The page also carries an unrelated, already-closed <form> (base.html's logout
    form in the nav), so we can't just count "<form " tags — instead we walk the
    open/close tags in document order and check how many are still open at the
    point the delete form's own start tag appears.
    """
    client.force_login(UserFactory(role="owner_admin"))
    vt = VehicleTypeFactory(name="Vintage Trolley")
    html = client.get(reverse("vehicle_type_edit", args=[vt.pk])).content.decode()

    tags = re.finditer(r"<form\b[^>]*>|</form>", html)
    depth = 0
    depth_at_delete_form_open = None
    for match in tags:
        tag = match.group()
        if tag.startswith("</form"):
            depth -= 1
        else:
            if 'id="delete-form"' in tag:
                depth_at_delete_form_open = depth
            depth += 1

    assert depth_at_delete_form_open is not None, "delete form was not found in the response"
    assert depth_at_delete_form_open == 0, (
        "the delete form's <form> tag opens while another form is still open — "
        "a real browser drops it, so #delete-form never exists in the DOM"
    )


def test_form_carries_multipart_enctype(client):
    """django.test.Client encodes multipart itself whenever a file is in the data
    dict, so a POST-only test never proves the template emits the attribute. Without
    it a real browser posts urlencoded and the file vanishes with no error."""
    client.force_login(UserFactory(role="owner_admin"))
    response = client.get(reverse("vehicle_type_create"))
    assert b'enctype="multipart/form-data"' in response.content


def test_create_page_uses_the_custom_uploader_not_native_chrome(client):
    """The Photo field should render the styled dropzone (an Alpine imageUpload
    component driving a still-real, still-submittable <input type=file name=image>),
    not the browser's native "Choose File / No file chosen" control."""
    client.force_login(UserFactory(role="owner_admin"))
    html = client.get(reverse("vehicle_type_create")).content.decode()
    assert 'x-data="imageUpload(' in html, "modern uploader component is missing"
    # the real input must survive, or the upload silently stops working
    assert 'type="file"' in html
    assert 'name="image"' in html
    # exactly one file input — a stray one signals a leaked/duplicated widget
    assert html.count('type="file"') == 1


def test_local_assets_carry_a_cache_busting_version(client):
    """Dev serves app.js at a stable URL, so a browser keeps a cached copy after an
    edit — a stale app.js missing a new Alpine component leaves the widget blank. The
    ?v=<mtime> stamp makes the URL change with the file."""
    client.force_login(UserFactory(role="owner_admin"))
    html = client.get(reverse("vehicle_type_list")).content.decode()
    assert "js/app.js?v=" in html, "app.js is not cache-busted — edits will serve stale"
    assert "css/app.css?v=" in html


@pytest.mark.parametrize(
    "url_name",
    ["vehicle_type_create", "vehicle_type_list"],
)
def test_template_comments_do_not_leak_into_settings_pages(client, url_name, settings, tmp_path):
    """Django's {# #} comments are single-line only (the lexer regex is not DOTALL),
    so a multi-line one renders its body as real HTML. This class of bug has now
    shipped twice in these templates; guard every settings page that carries one."""
    settings.MEDIA_ROOT = tmp_path
    client.force_login(UserFactory(role="owner_admin"))
    if url_name == "vehicle_type_list":
        # a row with an image exercises the comment inside the {% if vt.image %} branch
        VehicleType.objects.create(
            name="Commented Coach",
            capacity=40,
            image=SimpleUploadedFile("c.gif", TINY_GIF, content_type="image/gif"),
        )
    html = client.get(reverse(url_name)).content.decode()
    assert "{#" not in html and "#}" not in html, "a template comment leaked into the page"
    assert "White plate" not in html, "list comment body rendered as text"
    assert "still submittable" not in html, "uploader comment body rendered as text"


def test_edit_page_has_no_clearable_fileinput_chrome(client, settings, tmp_path):
    """Switching the widget to FileInput drops Django's ClearableFileInput markup —
    the "Currently: … Clear" checkbox (id image-clear_id) that reads as old-school.
    Its absence on an edit page (which has an existing image) proves the plain widget
    is in use."""
    settings.MEDIA_ROOT = tmp_path
    client.force_login(UserFactory(role="owner_admin"))
    vt = VehicleType.objects.create(
        name="Photographed Coach",
        capacity=40,
        image=SimpleUploadedFile("coach.gif", TINY_GIF, content_type="image/gif"),
    )
    html = client.get(reverse("vehicle_type_edit", args=[vt.pk])).content.decode()
    assert "image-clear" not in html, "ClearableFileInput chrome leaked into the page"


def test_edit_page_seeds_the_uploader_with_the_existing_image(client, settings, tmp_path):
    """Editing a type that already has a photo should show it inside the uploader as
    the initial preview, so the admin sees what the customer will."""
    settings.MEDIA_ROOT = tmp_path
    client.force_login(UserFactory(role="owner_admin"))
    vt = VehicleType.objects.create(
        name="Previewed SUV",
        capacity=6,
        image=SimpleUploadedFile("suv.gif", TINY_GIF, content_type="image/gif"),
    )
    html = client.get(reverse("vehicle_type_edit", args=[vt.pk])).content.decode()
    assert vt.image.url in html, "existing photo not seeded into the uploader preview"


def test_create_sets_rate_card(client):
    from decimal import Decimal

    client.force_login(UserFactory(role="owner_admin"))
    client.post(
        reverse("vehicle_type_create"),
        {
            "name": "Priced Coach",
            "capacity": 30,
            "description": "",
            "rate": "150.00",
            "hourly_min_hours": "4",
            "transfer_min_hours": "2",
            "sort_order": 0,
            "active": "on",
            "overtime_class": "standard",
        },
    )
    vt = VehicleType.objects.get(name="Priced Coach")
    assert vt.rate == Decimal("150.00") and vt.hourly_min_hours == Decimal("4")


def test_list_thumbnails_show_the_whole_vehicle(client, settings, tmp_path):
    """Vehicle photos are landscape; a square object-cover crop lops off the front and
    rear. The list must contain the full vehicle, so the thumbnail is object-contain."""
    settings.MEDIA_ROOT = tmp_path
    client.force_login(UserFactory(role="owner_admin"))
    VehicleType.objects.create(
        name="Landscape Limo",
        capacity=10,
        image=SimpleUploadedFile("limo.gif", TINY_GIF, content_type="image/gif"),
    )
    html = client.get(reverse("vehicle_type_list")).content.decode()
    assert "object-contain" in html
    assert "object-cover" not in html, "object-cover crops the vehicle out of frame"


# --- overtime class (APC-91) -----------------------------------------------------------


def test_vehicle_types_default_to_the_standard_overtime_class():
    assert VehicleTypeFactory(name="Sedan").overtime_class == VehicleType.OvertimeClass.STANDARD


def test_owner_admin_sets_the_overtime_class_on_the_form(client):
    client.force_login(UserFactory(role="owner_admin"))
    bus = VehicleTypeFactory(name="Coach")

    response = client.post(
        reverse("vehicle_type_edit", args=[bus.pk]),
        {
            "name": "Coach",
            "capacity": 50,
            "description": "",
            "sort_order": 0,
            "active": "on",
            "overtime_class": "large",
        },
    )

    assert response.status_code == 302
    bus.refresh_from_db()
    assert bus.overtime_class == VehicleType.OvertimeClass.LARGE


def test_the_overtime_class_picker_is_a_searchable_select_not_native(client):
    client.force_login(UserFactory(role="owner_admin"))
    vt = VehicleTypeFactory(name="Stretch")

    html = client.get(reverse("vehicle_type_edit", args=[vt.pk])).content.decode()

    select = re.search(r"<select[^>]*name=\"overtime_class\"[^>]*>", html)
    assert select is not None
    assert "data-tom" in select.group(0)


def test_vehicle_type_fee_saves(client):
    """APC-95: the cleaning fee (and the card hold) lives on each vehicle type."""
    client.force_login(UserFactory(role="owner_admin"))
    response = client.post(
        reverse("vehicle_type_create"),
        {
            "name": "Test Coach",
            "capacity": 56,
            "description": "",
            "sort_order": 0,
            "active": "on",
            "overtime_class": "large",
            "cleaning_fee": "500.00",
        },
    )
    assert response.status_code == 302
    coach = VehicleType.objects.get(name="Test Coach")
    assert coach.cleaning_fee == Decimal("500.00")

    body = client.get(reverse("vehicle_type_edit", args=[coach.pk])).content.decode()
    assert "Cleaning fee" in body
    assert "Also the card hold placed before the trip. 0 = no fee and no hold." in body


def test_a_blank_cleaning_fee_saves_as_no_fee(client):
    client.force_login(UserFactory(role="owner_admin"))
    vt = VehicleTypeFactory(name="Fee Cleared Van")
    vt.cleaning_fee = Decimal("250")
    vt.save()

    client.post(
        reverse("vehicle_type_edit", args=[vt.pk]),
        {
            "name": "Fee Cleared Van",
            "capacity": 14,
            "sort_order": 0,
            "active": "on",
            "overtime_class": "large",
            "cleaning_fee": "",
        },
    )

    vt.refresh_from_db()
    assert vt.cleaning_fee == Decimal("0.00")


# --- travel and garage time (APC-142) --------------------------------------------------


def _vehicle_post(client, **over):
    data = {
        "name": "Positioned Coach",
        "capacity": 56,
        "description": "",
        "sort_order": 0,
        "active": "on",
        "overtime_class": "large",
    }
    data.update(over)
    return client.post(reverse("vehicle_type_create"), data)


def test_travel_and_garage_time_save(client):
    client.force_login(UserFactory(role="owner_admin"))
    response = _vehicle_post(client, travel_hours="0.5", garage_hours="1")
    assert response.status_code == 302
    coach = VehicleType.objects.get(name="Positioned Coach")
    assert (coach.travel_hours, coach.garage_hours) == (Decimal("0.5"), Decimal("1"))


def test_blank_travel_and_garage_time_save_as_zero(client):
    client.force_login(UserFactory(role="owner_admin"))
    assert _vehicle_post(client, travel_hours="", garage_hours="").status_code == 302
    coach = VehicleType.objects.get(name="Positioned Coach")
    assert (coach.travel_hours, coach.garage_hours) == (Decimal("0"), Decimal("0"))


@pytest.mark.parametrize("field", ["travel_hours", "garage_hours"])
@pytest.mark.parametrize("value", ["25", "-1"])
def test_travel_and_garage_time_stay_within_a_day(client, field, value):
    client.force_login(UserFactory(role="owner_admin"))
    response = _vehicle_post(client, **{field: value})
    assert response.status_code == 200
    assert field in response.context["form"].errors
    assert not VehicleType.objects.filter(name="Positioned Coach").exists()


def test_the_form_shows_travel_and_garage_time_with_one_help_line(client):
    client.force_login(UserFactory(role="owner_admin"))
    html = client.get(reverse("vehicle_type_create")).content.decode()
    assert 'name="travel_hours"' in html and 'name="garage_hours"' in html
    assert "Travel time (hours)" in html and "Garage time (hours)" in html
    assert html.count("Charged at the hourly rate. Does not change trip times.") == 1
