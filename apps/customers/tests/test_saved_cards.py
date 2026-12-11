"""The Account page's "Saved cards": the signed-in customer's own cards, last four only."""

import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from apps.contacts.factories import CompanyFactory, ContactFactory
from apps.customers.factories import CustomerAccountFactory
from apps.payments.models import SavedCard

pytestmark = pytest.mark.django_db

EMPTY = "No saved cards. A card is saved when you pay for a booking."


def _card(contact, last4: str, brand: str = "visa", **over) -> SavedCard:
    return SavedCard.objects.create(
        contact=contact,
        stripe_payment_method_id=f"pm_{contact.pk}_{last4}",
        brand=brand,
        last4=last4,
        exp_month=11,
        exp_year=2031,
        fingerprint=f"fp_{last4}",
        **over,
    )


def _page(client) -> str:
    response = client.get(reverse("customers:account"))
    assert response.status_code == 200
    return response.content.decode()


def _section(body: str) -> str:
    """The Saved cards section's own markup."""
    start = body.index('id="saved-cards"')
    return body[start : body.index("</section>", start)]


def test_the_customer_sees_their_cards_by_brand_and_last_four(client_as):
    account = CustomerAccountFactory()
    _card(account.contact, "4242", "visa", is_default=True, last_used_at=timezone.now())
    _card(account.contact, "0005", "amex")
    section = _section(_page(client_as(account)))
    assert "Saved cards" in section
    assert "Visa ending 4242" in section
    assert "American Express ending 0005" in section
    assert section.count("<li") == 2
    assert section.count("Default") == 1
    assert section.index("Default") < section.index("American Express")  # on the Visa's line
    assert EMPTY not in section


def test_nothing_but_brand_and_last_four_is_shown(client_as):
    account = CustomerAccountFactory()
    card = _card(account.contact, "4242", is_default=True)
    section = _section(_page(client_as(account)))
    for hidden in (card.stripe_payment_method_id, "fp_4242", "2031", "11/", "Expires", "pm_"):
        assert hidden not in section, hidden
    # Read-only: nothing to add, remove or change.
    for control in ("<button", "<form", "<input", "<a "):
        assert control not in section, control


def test_a_customer_with_no_cards_is_told_how_one_gets_saved(client_as):
    section = _section(_page(client_as(CustomerAccountFactory())))
    assert EMPTY in section
    assert "<li" not in section


def test_a_customer_never_sees_someone_elses_cards(client_as):
    """Not a colleague's at the same company, and not another customer's."""
    company = CompanyFactory()
    me = CustomerAccountFactory(contact=ContactFactory(company=company))
    colleague = CustomerAccountFactory(contact=ContactFactory(company=company))
    stranger = CustomerAccountFactory()
    _card(me.contact, "1111")
    _card(colleague.contact, "2222")
    _card(stranger.contact, "3333")

    mine = _section(_page(client_as(me)))
    assert "ending 1111" in mine
    assert "2222" not in mine and "3333" not in mine

    theirs = _section(_page(client_as(colleague)))
    assert "ending 2222" in theirs
    assert "1111" not in theirs and "3333" not in theirs


def test_a_card_with_no_brand_is_just_a_card(client_as):
    account = CustomerAccountFactory()
    _card(account.contact, "9000", "")
    assert "Card ending 9000" in _section(_page(client_as(account)))


def test_the_cards_cost_one_query_however_many_there_are(client_as):
    account = CustomerAccountFactory()
    _card(account.contact, "1001")
    client = client_as(account)
    with CaptureQueriesContext(connection) as one:
        _page(client)
    for last4 in ("1002", "1003", "1004"):
        _card(account.contact, last4)
    with CaptureQueriesContext(connection) as four:
        _page(client)
    assert len(four) == len(one)


def test_the_page_still_needs_sign_in(client):
    response = client.get(reverse("customers:account"))
    assert response.status_code == 302
