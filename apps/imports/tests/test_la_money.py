"""Money paid in LimoAnywhere counts as paid in the portal (APC-146)."""

from decimal import Decimal

import pytest
from django.urls import reverse

from apps.accounts.factories import UserFactory
from apps.accounts.models import User
from apps.billing.factories import AccountGroupFactory
from apps.billing.invoices import billable_amount
from apps.contacts.models import Contact
from apps.customers import receipts
from apps.leads.factories import VehicleTypeFactory
from apps.leads.models import Lead
from apps.payments import services, trip_money
from apps.payments.reports import payment_summary

from .la_helpers import apply_all, preview, trip_pair

pytestmark = pytest.mark.django_db
TOTAL = Decimal("1681.63")


@pytest.fixture
def importer():
    VehicleTypeFactory(name="Luxury Sedans")
    user = UserFactory()

    def run(*pairs):
        apply_all(preview(list(pairs), user=user), user)
        return Lead.objects.filter(imported_run__isnull=False).order_by("-pk").first()

    return run


def test_a_history_order_owes_nothing_and_its_trip_is_paid(importer):
    lead = importer(trip_pair("50001", -30))
    trip = lead.reservations.get()
    assert services.remaining_balance(lead) == 0
    assert services.remaining_balances([lead]) == {lead.pk: Decimal("0")}
    money = trip_money.money_for(trip)
    assert (money.allocated, money.difference) == (TOTAL, Decimal("0.00"))


def test_a_part_paid_live_order_owes_the_rest(importer):
    lead = importer(
        trip_pair("50001", 20, **{"Payment Status": "BILLED", "Total Payments": "200.00"})
    )
    assert services.remaining_balance(lead) == TOTAL - Decimal("200.00")


def test_the_payment_label_says_where_it_was_paid(importer):
    history = importer(trip_pair("50001", -30))
    assert payment_summary(history)["payment_label"] == "Paid in LimoAnywhere"
    assert history.payment_chip == "Paid in LimoAnywhere"
    owing = importer(
        trip_pair("50002", 20, **{"Payment Status": "UNPAID", "Total Payments": "0.00"})
    )
    assert payment_summary(owing)["payment_label"] == "Waiting on billing account"
    assert owing.payment_chip == ""


def test_an_imported_trip_has_a_price_the_customer_may_see(importer):
    trip = importer(trip_pair("50001", -30)).reservations.get()
    assert trip.rate == 0
    assert receipts.priced(trip) is True


def test_lifetime_value_counts_imported_orders(client, importer):
    lead = importer(trip_pair("50001", -30))
    contact = Contact.objects.get(pk=lead.contact_id)
    client.force_login(UserFactory(role=User.Role.OWNER_ADMIN))
    stats = client.get(reverse("contact_detail", args=[contact.pk])).context["stats"]
    assert stats["ltv"] == TOTAL
    listing = client.get(reverse("contact_list") + "?scope=all").context["contacts"]
    row = next(c for c in listing if c.pk == contact.pk)
    assert row.lifetime_value == TOTAL


def test_an_invoice_bills_only_what_was_not_paid_in_limoanywhere(importer):
    lead = importer(
        trip_pair("50001", 20, **{"Payment Status": "BILLED", "Total Payments": "200.00"})
    )
    Lead.objects.filter(pk=lead.pk).update(billing_group=AccountGroupFactory())
    trip = lead.reservations.get()
    assert billable_amount(trip) == TOTAL - Decimal("200.00")


def test_a_refund_of_limoanywhere_money_is_refused(importer):
    # A live order: a history one refuses every refund before this (test_la_history_closed).
    trip = importer(trip_pair("50001", 20)).reservations.get()
    with pytest.raises(services.PaymentError, match="Paid in LimoAnywhere"):
        trip_money.refund_trip(trip, Decimal("10.00"), reason="x", user=UserFactory())


def test_an_owner_admin_corrects_the_amount_and_it_is_logged(client, importer):
    from apps.audit.models import AuditEntry

    lead = importer(trip_pair("50001", -30))
    admin = UserFactory(role=User.Role.OWNER_ADMIN)
    client.force_login(admin)
    url = reverse("la_paid_outside", args=[lead.pk])
    client.post(url, {"amount": "1500.00"})
    lead.refresh_from_db()
    assert lead.paid_outside_amount == Decimal("1500.00")
    changed = AuditEntry.objects.filter(order_id=lead.pk).exclude(cid__startswith="import-")
    entry = changed.get(content_type__model="lead")
    assert changed.filter(content_type__model="reservation").exists()
    assert "paid_outside_amount" in entry.changes
    page = client.get(reverse("lead_detail", args=[lead.pk])).content.decode()
    assert "Paid in LimoAnywhere" in page and "data-paid-outside" in page


@pytest.mark.parametrize("amount", ["-1", "abc", "999999"])
def test_a_bad_amount_is_refused(client, importer, amount):
    lead = importer(trip_pair("50001", -30))
    client.force_login(UserFactory(role=User.Role.OWNER_ADMIN))
    client.post(reverse("la_paid_outside", args=[lead.pk]), {"amount": amount})
    lead.refresh_from_db()
    assert lead.paid_outside_amount == TOTAL


def test_agents_cannot_change_it(client, importer):
    lead = importer(trip_pair("50001", -30))
    client.force_login(UserFactory(role=User.Role.AGENT))
    response = client.post(reverse("la_paid_outside", args=[lead.pk]), {"amount": "1"})
    assert response.status_code == 403


def test_each_trip_keeps_what_was_paid_for_it(importer):
    lead = importer(
        trip_pair("50001", 20, **{"Payment Status": "BILLED", "Total Payments": "0.00"}),
        trip_pair("50002", 21, **{"Payment Status": "PAID"}),
    )
    first, second = lead.reservations.order_by("pickup_date")
    assert trip_money.money_for(first).allocated == Decimal("0.00")
    assert trip_money.money_for(second).allocated == TOTAL
    assert billable_amount(first) == TOTAL
    assert billable_amount(second) == Decimal("0.00")


def test_a_live_imported_order_that_owes_is_on_the_unpaid_deposit_report(importer):
    from apps.payments.reports import unpaid_deposit_leads

    owing = importer(trip_pair("50001", 5, **{"Payment Status": "UNPAID", "Total Payments": "0"}))
    paid = importer(trip_pair("50002", 6))
    leads = {lead.pk for lead in unpaid_deposit_leads()}
    assert owing.pk in leads and paid.pk not in leads


def test_correcting_the_amount_moves_it_onto_the_trips(client, importer):
    lead = importer(trip_pair("50001", -30), trip_pair("50002", -29))
    client.force_login(UserFactory(role=User.Role.OWNER_ADMIN))
    client.post(reverse("la_paid_outside", args=[lead.pk]), {"amount": "2000.00"})
    first, second = lead.reservations.order_by("pickup_date")
    assert trip_money.money_for(first).allocated == TOTAL
    assert trip_money.money_for(second).allocated == Decimal("2000.00") - TOTAL


def test_revenue_on_a_live_imported_trip_is_only_what_the_portal_is_owed(importer):
    from datetime import timedelta

    from django.utils import timezone

    from apps.payments import tasks
    from apps.payments.models import JournalEntry
    from apps.reservations.models import Reservation

    lead = importer(
        trip_pair("50001", 20, **{"Payment Status": "BILLED", "Total Payments": "200.00"})
    )
    trip = lead.reservations.get()
    Reservation.objects.filter(pk=trip.pk).update(
        pickup_date=timezone.localdate() - timedelta(days=1),
        trip_status=Reservation.TripStatus.DONE,
    )
    tasks.recognize_due_revenue()
    entry = JournalEntry.objects.get(reservation=trip, kind=JournalEntry.Kind.REVENUE_RECOGNIZED)
    recognised = sum(line.credit for line in entry.lines.all())
    assert recognised == TOTAL - Decimal("200.00")
