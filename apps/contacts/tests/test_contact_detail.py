import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.urls import reverse

from apps.accounts.factories import UserFactory
from apps.addresses.factories import AddressFactory
from apps.contacts.factories import ContactFactory
from apps.leads.factories import LeadFactory
from apps.reservations.factories import ReservationFactory

pytestmark = pytest.mark.django_db


def test_contact_detail_renders(client):
    c = ContactFactory(name="Priya")
    client.force_login(UserFactory())
    resp = client.get(reverse("contact_detail", args=[c.pk]))
    assert resp.status_code == 200
    assert b"Priya" in resp.content


def test_contact_update_writes_fields_and_resolves_company(client):
    c = ContactFactory(name="Priya", company=None)
    client.force_login(UserFactory())
    resp = client.post(
        reverse("contact_update", args=[c.pk]),
        {"name": "Priya A", "company": "Anand Family Office"},
    )
    assert resp.status_code == 200 and resp.json() == {"ok": True}
    c.refresh_from_db()
    assert c.name == "Priya A"
    assert c.company.name == "Anand Family Office"


def test_contact_update_rejects_duplicate_email(client):
    ContactFactory(email="taken@example.com")
    c = ContactFactory(email="me@example.com")
    client.force_login(UserFactory())
    resp = client.post(reverse("contact_update", args=[c.pk]), {"email": "TAKEN@example.com"})
    assert resp.status_code == 400
    assert "email" in resp.json()["error"].lower()


def test_order_history_rows_carry_trip_count(logged_in_client):
    contact = ContactFactory()
    lead = LeadFactory(contact=contact)
    ReservationFactory.create_batch(2, lead=lead)
    resp = logged_in_client.get(reverse("contact_detail", args=[contact.pk]))
    assert resp.status_code == 200
    leads = resp.context["leads"]
    assert len(leads) == 1
    assert leads[0].trip_count == 2


def test_contact_detail_query_count_flat_across_leads(logged_in_client):
    def query_count(pk):
        with CaptureQueriesContext(connection) as ctx:
            resp = logged_in_client.get(reverse("contact_detail", args=[pk]))
            assert resp.status_code == 200
        return len(ctx)

    small = ContactFactory()
    ReservationFactory(lead=LeadFactory(contact=small))
    big = ContactFactory()
    for _ in range(3):
        ReservationFactory.create_batch(2, lead=LeadFactory(contact=big))
    assert query_count(big.pk) == query_count(small.pk)


def test_smart_address_view_block_renders_formatted_address(logged_in_client):
    addr = AddressFactory(
        line1="123 Main St",
        line2="Suite 400",
        city="Boston",
        state="MA",
        postal="02110",
        country="United States",
    )
    contact = ContactFactory(primary_address=addr)
    html = logged_in_client.get(reverse("contact_detail", args=[contact.pk])).content.decode()
    assert "123 Main St, Suite 400" in html
    assert "Boston, MA 02110" in html
    assert ">United States<" not in html  # US country line suppressed


def test_smart_address_view_block_shows_foreign_country(logged_in_client):
    addr = AddressFactory(line1="5 Rue Cler", city="Paris", country="France")
    contact = ContactFactory(primary_address=addr)
    html = logged_in_client.get(reverse("contact_detail", args=[contact.pk])).content.decode()
    assert ">France<" in html


def test_smart_address_view_block_empty_address(logged_in_client):
    contact = ContactFactory(primary_address=None)
    html = logged_in_client.get(reverse("contact_detail", args=[contact.pk])).content.decode()
    assert "No address on file" in html


def test_smart_address_view_block_city_postal_without_state(logged_in_client):
    addr = AddressFactory(line1="1 Elm St", city="Boston", state="", postal="02110")
    contact = ContactFactory(primary_address=addr)
    html = logged_in_client.get(reverse("contact_detail", args=[contact.pk])).content.decode()
    assert "Boston, 02110" in html
    assert "Boston,  02110" not in html


def test_smart_address_view_block_line2_only_address(logged_in_client):
    addr = AddressFactory(line2="Suite 400")
    contact = ContactFactory(primary_address=addr)
    html = logged_in_client.get(reverse("contact_detail", args=[contact.pk])).content.decode()
    assert "Suite 400" in html
    # the "No address on file" placeholder must start hidden for a line2-only address
    assert 'style="display:none" x-show="!hasAddress()"' in html


def test_contact_page_smart_address_starts_in_view_mode(logged_in_client):
    contact = ContactFactory(primary_address=AddressFactory(line1="1 Elm St"))
    html = logged_in_client.get(reverse("contact_detail", args=[contact.pk])).content.decode()
    assert '<div class="sa-view" x-show=' in html
    assert '<div class="sa-edit" style="display:none"' in html


def test_zero_orders_hides_card_and_shows_note(logged_in_client):
    contact = ContactFactory()
    html = logged_in_client.get(reverse("contact_detail", args=[contact.pk])).content.decode()
    assert "Orders &amp; quotes" not in html
    assert "No orders yet" in html


def test_orders_render_with_trip_count_text(logged_in_client):
    contact = ContactFactory()
    ReservationFactory.create_batch(2, lead=LeadFactory(contact=contact))
    html = logged_in_client.get(reverse("contact_detail", args=[contact.pk])).content.decode()
    assert "Orders &amp; quotes" in html
    assert "2 trips" in html
    assert "No orders yet" not in html


def test_details_view_mode_renders_readable_values(logged_in_client):
    contact = ContactFactory(phone="+16175550188", email="grant@example.com")
    html = logged_in_client.get(reverse("contact_detail", args=[contact.pk])).content.decode()
    assert 'href="tel:+16175550188"' in html
    assert 'href="mailto:grant@example.com"' in html
    assert "(617) 555-0188" in html  # phone_display national format


def test_channel_labels_use_json_string_escaping(logged_in_client):
    contact = ContactFactory()
    html = logged_in_client.get(reverse("contact_detail", args=[contact.pk])).content.decode()
    assert "'website': &quot;Website&quot;" in html


def test_contact_page_titles_itself_with_the_contacts_name(client):
    """SET-04: the top bar read "Lead Manager" on a contact's page."""
    c = ContactFactory(name="Priya Anand")
    client.force_login(UserFactory())
    resp = client.get(reverse("contact_detail", args=[c.pk]))
    assert resp.context["page_title"] == "Priya Anand"
    assert "<title>Priya Anand · All Pro Charter</title>" in resp.content.decode()


# --- CON-03: in-place edits show up in the header; a refused edit rolls back -------------


def test_header_subline_follows_inline_edits(client):
    from apps.contacts.models import Company

    c = ContactFactory(name="Priya", company=Company.objects.create(name="BigCo"))
    client.force_login(UserFactory())
    body = client.get(reverse("contact_detail", args=[c.pk])).content.decode()

    assert "x-text=\"'Came in via ' + (channelLabels[header.channel]" in body
    assert "x-text=\"header.company || 'No company'\"" in body
    assert 'x-text="header.name"' in body  # the empty-orders sentence


_REFUSED_HARNESS = """
const vm = require("vm");
const fs = require("fs");
const toasts = [];
const ctx = {
  toasts,
  URLSearchParams,
  getCookie: () => "csrf",
  Alpine: { store: () => ({ push: (t) => toasts.push(t.title) }) },
  fetch: async () => ({ ok: false, json: async () => ({ error: "That email is already used." }) }),
};
vm.createContext(ctx);
const p = vm.runInContext(fs.readFileSync(0, "utf8") + `
  const p = contactProfile({ updateUrl: "/u/", header: { name: "Priya", email: "me@x.test" } });
  p.init();
  p.header.email = "taken@x.test";
  p;
`, ctx);
p.saveHeader();
setTimeout(() => process.stdout.write(JSON.stringify({ email: p.header.email, toasts })), 20);
"""


def test_a_refused_edit_puts_the_saved_value_back():
    """CON-03: after "That email is already used by another contact." the box kept the
    rejected address until a reload."""
    import json
    import shutil
    import subprocess
    from pathlib import Path

    if shutil.which("node") is None:
        pytest.skip("node is not installed")
    js = (Path(__file__).resolve().parents[3] / "static" / "js" / "app.js").read_text()
    start = js.index("function contactProfile(")
    source = js[start : js.index("window.contactProfile = contactProfile;", start)]
    result = subprocess.run(
        ["node", "-e", _REFUSED_HARNESS], input=source, capture_output=True, text=True, timeout=30
    )
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout) == {"email": "me@x.test", "toasts": ["Could not save"]}


def test_smart_address_has_an_international_box(logged_in_client):
    addr = AddressFactory(line1="5 Rue Cler", city="Paris", country="France")
    contact = ContactFactory(primary_address=addr, billing_address=addr)
    html = logged_in_client.get(reverse("contact_detail", args=[contact.pk])).content.decode()
    assert html.count('x-model="international"') == 2  # primary + billing


def test_smart_address_box_opens_ticked_only_for_a_saved_foreign_country():
    from pathlib import Path

    js = (Path(__file__).resolve().parents[3] / "static/js/app.js").read_text()
    # Blank country (nothing saved yet) and every spelling of the US stay unticked.
    assert (
        'this.international = !!(this.fields.country || "").trim()'
        " && !this.isUS(this.fields.country);"
    ) in js
    assert 'if (this.international) url += "&intl=1";' in js
