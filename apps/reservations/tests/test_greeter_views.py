"""The order-level greeter endpoints: add, change, remove, and what they say is owing."""

import json
from datetime import date, time
from decimal import Decimal

import pytest
from django.urls import reverse

from apps.accounts.factories import UserFactory
from apps.accounts.models import User
from apps.billing.factories import AccountGroupFactory
from apps.dispatch.factories import FarmInRequestFactory
from apps.leads.factories import LeadFactory
from apps.leads.models import Lead
from apps.payments.models import PaymentPlan
from apps.reservations.factories import GreeterFactory, ReservationFactory
from apps.reservations.models import Greeter

pytestmark = pytest.mark.django_db

BAL = PaymentPlan.BalanceStatus


def _order(**over) -> Lead:
    lead = LeadFactory(**over)
    ReservationFactory(
        lead=lead,
        rate=Decimal("100"),
        hours=1,
        min_hours=0,
        pickup_date=date(2026, 9, 1),
        pickup_time=time(9, 0),
    )
    return lead


def _admin(client):
    user = UserFactory(role=User.Role.OWNER_ADMIN)
    client.force_login(user)
    return user


def _agent(client):
    user = UserFactory(role=User.Role.AGENT)
    client.force_login(user)
    return user


def _post(client, url, **data):
    return client.post(url, json.dumps(data), content_type="application/json")


def _add_url(lead) -> str:
    return reverse("order_greeter_add", args=[lead.pk])


FORM = {"pricing": "fixed", "amount": "120", "firstName": "Ana", "lastName": "Diaz"}


def test_add_round_trip(client):
    _admin(client)
    lead = _order()
    res = _post(client, _add_url(lead), **FORM, serviceDate="2026-09-02", startTime="08:15")
    assert res.status_code == 200
    body = res.json()
    assert body["ok"] and body["owing"] is None
    assert body["greeter"]["total"] == "120.00" and body["greeter"]["startTime"] == "08:15"
    g = Greeter.objects.get(pk=body["greeter"]["id"])
    assert g.is_order_level and g.service_date == date(2026, 9, 2)


def test_update_round_trip(client):
    _admin(client)
    lead = _order()
    g = Greeter.objects.get(pk=_post(client, _add_url(lead), **FORM).json()["greeter"]["id"])
    res = _post(
        client,
        reverse("order_greeter_update", args=[g.pk]),
        pricing="hourly",
        rate="47.33",
        hours="2.75",
        firstName="Bo",
        startTime="07:00",
    )
    assert res.status_code == 200 and res.json()["greeter"]["total"] == "130.16"
    g.refresh_from_db()
    assert g.first_name == "Bo" and g.start_time == time(7, 0)


def test_remove_round_trip(client):
    _admin(client)
    lead = _order()
    pk = _post(client, _add_url(lead), **FORM).json()["greeter"]["id"]
    res = client.post(reverse("order_greeter_remove", args=[pk]))
    assert res.status_code == 200 and res.json()["ok"]
    assert not Greeter.objects.filter(pk=pk).exists()


@pytest.mark.parametrize(
    "make, sentence",
    [
        (lambda: LeadFactory(), "Add a trip before adding a greeter to the order."),
        (
            lambda: _order(imported_history=True),
            "Greeters can't be added to an imported history order.",
        ),
        (lambda: FarmInRequestFactory().lead, "Greeters can't be added to a GNet farm-in order."),
    ],
)
def test_add_refusals_are_400_with_the_sentence(client, make, sentence):
    _admin(client)
    res = _post(client, _add_url(make()), **FORM)
    assert res.status_code == 400 and res.json()["error"] == sentence


def test_a_bad_figure_is_a_400(client):
    _admin(client)
    res = _post(client, _add_url(_order()), pricing="hourly", rate="40", hours="0")
    assert res.status_code == 400 and "hours" in res.json()["error"]


def test_remove_on_a_booked_order_says_cancel_instead(client):
    _admin(client)
    lead = _order(status=Lead.Status.BOOKED)
    g = GreeterFactory(order_level=True, lead=lead)
    res = client.post(reverse("order_greeter_remove", args=[g.pk]))
    assert res.status_code == 400 and res.json()["error"] == "Cancel this greeter instead."
    assert Greeter.objects.filter(pk=g.pk).exists()


def test_update_of_a_cancelled_greeter_is_a_400(client):
    from django.utils import timezone

    _admin(client)
    lead = _order()
    g = GreeterFactory(order_level=True, lead=lead, cancelled_at=timezone.now())
    res = _post(client, reverse("order_greeter_update", args=[g.pk]), **FORM)
    assert res.status_code == 400


def _paid_plan(lead, balance) -> PaymentPlan:
    return PaymentPlan.objects.create(
        lead=lead, quote_total=lead.quote_total, balance_status=balance
    )


def _paid_in_full(lead) -> None:
    from apps.payments import ledger
    from apps.payments.models import JournalEntry

    ledger.post_capture(
        lead=lead,
        amount=lead.quote_total,
        kind=JournalEntry.Kind.DEPOSIT_CAPTURED,
        idempotency_key="paid-in-full",
    )


def test_owing_is_the_greeter_when_the_balance_is_already_charged(client):
    _admin(client)
    lead = _order(status=Lead.Status.BOOKED)
    _paid_plan(lead, BAL.PAID)
    _paid_in_full(lead)
    body = _post(client, _add_url(lead), **FORM).json()
    assert body["owing"] == "120.00"


def test_owing_is_null_while_the_balance_is_scheduled(client):
    _admin(client)
    lead = _order(status=Lead.Status.BOOKED)
    _paid_plan(lead, BAL.SCHEDULED)
    assert _post(client, _add_url(lead), **FORM).json()["owing"] is None


def test_owing_is_null_on_a_billing_account_order(client):
    _admin(client)
    lead = _order(status=Lead.Status.BOOKED, billing_group=AccountGroupFactory())
    _paid_plan(lead, BAL.PAID)
    assert _post(client, _add_url(lead), **FORM).json()["owing"] is None


def test_a_user_without_payments_access_adds_and_edits_a_priced_greeter(client):
    _admin(client)
    lead = _order(status=Lead.Status.BOOKED)
    _paid_plan(lead, BAL.PAID)
    _paid_in_full(lead)
    client.logout()
    _agent(client)
    body = _post(client, _add_url(lead), **FORM).json()
    assert body["ok"] and body["greeter"]["total"] == "120.00"
    assert body["owing"] is None  # what is owed is payment state: hidden from them
    res = _post(
        client,
        reverse("order_greeter_update", args=[body["greeter"]["id"]]),
        **{**FORM, "amount": "95"},
    )
    assert res.json()["greeter"]["total"] == "95.00" and res.json()["owing"] is None


def test_owing_is_the_whole_remaining_balance_not_just_the_greeter(client):
    from apps.payments import ledger
    from apps.payments.models import JournalEntry

    _admin(client)
    lead = _order(status=Lead.Status.BOOKED)
    _paid_plan(lead, BAL.PAID)
    ledger.post_capture(
        lead=lead,
        amount=Decimal("40.00"),
        kind=JournalEntry.Kind.DEPOSIT_CAPTURED,
        idempotency_key="part-paid",
    )
    body = _post(client, _add_url(lead), **FORM).json()
    assert body["owing"] == "180.00"  # $60 still unpaid on the trip + $120 greeter


def test_update_and_remove_refuse_a_draft_order(client):
    _admin(client)
    lead = _order()
    g = GreeterFactory(order_level=True, lead=lead)
    Lead.objects.filter(pk=lead.pk).update(status=Lead.Status.DRAFT)
    assert _post(client, reverse("order_greeter_update", args=[g.pk]), **FORM).status_code == 404
    assert client.post(reverse("order_greeter_remove", args=[g.pk])).status_code == 404
    assert Greeter.objects.filter(pk=g.pk).exists()


def test_anonymous_is_sent_to_sign_in(client):
    lead = _order()
    assert _post(client, _add_url(lead), **FORM).status_code == 302


def test_the_order_page_lists_the_greeter_and_offers_add(client):
    from apps.leads.factories import LeadFactory  # noqa: F401

    _admin(client)
    lead = _order(status=Lead.Status.BOOKED)
    _paid_plan(lead, BAL.SCHEDULED)
    GreeterFactory(
        order_level=True,
        lead=lead,
        first_name="Ana",
        last_name="Diaz",
        amount=Decimal("120"),
        service_date=date(2026, 9, 1),
        start_time=time(9, 5),
        timezone="America/New_York",
    )
    html = client.get(reverse("order_detail", args=[lead.pk])).content.decode()
    assert "data-add-order-greeter" in html
    assert "Greeter &middot; Ana Diaz" in html or "Greeter · Ana Diaz" in html
    assert "Tue Sep 1 · 09:05 EDT" in html and "$120.00" in html
    client.logout()
    _agent(client)
    html = client.get(reverse("order_detail", args=[lead.pk])).content.decode()
    assert "Ana Diaz" in html and "$120.00" in html


# A real request runs outside any transaction (no ATOMIC_REQUESTS): `update_greeter`'s row
# locks need its own `transaction.atomic`, which the default per-test transaction would hide.
# serialized_rollback + `restore_seeded_rows`: the flush would otherwise drop the seeded
# rows (airports, message rows) later tests read.


@pytest.mark.django_db(transaction=True, serialized_rollback=True)
def test_update_view_saves_outside_a_transaction(client, restore_seeded_rows):
    from django.db import transaction

    _admin(client)
    lead = _order()
    g = GreeterFactory(order_level=True, lead=lead, amount=Decimal("75"))
    assert transaction.get_autocommit()
    res = _post(client, reverse("order_greeter_update", args=[g.pk]), **FORM)
    assert res.status_code == 200 and res.json()["greeter"]["total"] == "120.00"
    g.refresh_from_db()
    assert g.total == Decimal("120.00") and g.first_name == "Ana"


@pytest.mark.django_db(transaction=True, serialized_rollback=True)
def test_update_greeter_runs_in_its_own_transaction(restore_seeded_rows):
    from django.db import transaction

    from apps.reservations.greeters import update_greeter

    g = GreeterFactory(order_level=True, lead=_order(), amount=Decimal("75"))
    assert transaction.get_autocommit()
    update_greeter(g, {"id": g.pk, **FORM})
    assert Greeter.objects.get(pk=g.pk).total == Decimal("120.00")
