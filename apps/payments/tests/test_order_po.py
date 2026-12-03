"""A PO is a field on the order, editable after booking; a missing one never blocks billing."""

import pytest
from django.urls import reverse

from apps.accounts.factories import UserFactory
from apps.billing.factories import AccountGroupFactory
from apps.billing.tests._helpers import _processed_trip
from apps.leads.factories import LeadFactory
from apps.leads.models import Lead

pytestmark = pytest.mark.django_db


def _po_order(*, po_required=True):
    accountant = UserFactory(can_manage_payments=True)
    trip = _processed_trip(AccountGroupFactory(po_required=po_required), accountant=accountant)
    return trip.lead, accountant


def test_set_po_after_trips_are_processed(client):
    lead, accountant = _po_order()
    client.force_login(accountant)

    r = client.post(reverse("order_set_po", args=[lead.pk]), {"po_number": "  4500-221 "})

    assert r.json() == {"ok": True, "po_number": "4500-221"}
    lead.refresh_from_db()
    assert lead.po_number == "4500-221"


def test_set_po_caps_at_64_chars(client):
    lead, accountant = _po_order()
    client.force_login(accountant)

    r = client.post(reverse("order_set_po", args=[lead.pk]), {"po_number": "x" * 70})

    assert r.json()["po_number"] == "x" * 64
    lead.refresh_from_db()
    assert lead.po_number == "x" * 64


def test_set_po_needs_payment_access(client):
    lead, _ = _po_order()
    client.force_login(UserFactory())

    r = client.post(reverse("order_set_po", args=[lead.pk]), {"po_number": "1"})

    assert r.status_code == 403
    lead.refresh_from_db()
    assert lead.po_number == ""


def test_set_po_refused_on_a_card_order(client):
    lead = LeadFactory(status=Lead.Status.BOOKED)
    client.force_login(UserFactory(can_manage_payments=True))

    r = client.post(reverse("order_set_po", args=[lead.pk]), {"po_number": "1"})

    assert r.status_code == 400
    assert r.json()["error"] == "This order isn't billed to an account."


@pytest.mark.parametrize("page", ["order_detail", "lead_detail"])
def test_money_card_shows_po_missing_badge_then_the_po(client, page):
    lead, accountant = _po_order()
    client.force_login(accountant)
    url = reverse(page, args=[lead.pk])

    html = client.get(url).content.decode()
    assert "PO missing" in html
    assert "Can&#x27;t be invoiced until the PO is entered." in html or (
        "Can't be invoiced until the PO is entered." in html
    )

    lead.po_number = "4500-221"
    lead.save(update_fields=["po_number"])
    html = client.get(url).content.decode()
    assert "PO missing" not in html
    assert "PO 4500-221" in html
