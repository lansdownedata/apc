"""Greeters on billing-account invoices (spec 2026-12-11, "Billing-account invoices" and
"QuickBooks"): every greeter is its own invoice line on its own QuickBooks item. A trip's line
plus its greeters' lines bill exactly what the trip billed before, to the cent; an order's own
greeter is ready once its date has passed and the order's trips are over; a greeter is never
billed twice, and a void releases it."""

from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal
from unittest.mock import patch

import pytest
from django.db import IntegrityError, connection, transaction
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from apps.accounts.factories import UserFactory
from apps.billing import invoices, qbo_invoices
from apps.billing.factories import AccountGroupFactory, InvoiceFactory, QboItemFactory
from apps.billing.models import Invoice, InvoiceLine, QboAccountMapping, SyncState
from apps.contacts.factories import ContactFactory
from apps.leads.factories import LeadFactory
from apps.leads.models import Lead
from apps.payments import trip_money
from apps.payments.qbo_bills import _Refused
from apps.reservations import processing
from apps.reservations.factories import GreeterFactory, ReservationFactory, TripExtraFactory
from apps.reservations.models import Greeter, Reservation

pytestmark = pytest.mark.django_db

NY = "America/New_York"
S = Reservation.TripStatus
REQ = "apps.billing.qbo_invoices.qbo.request"
NO_GREETER_ITEM = "Choose the QuickBooks item for greeters in Settings → QuickBooks."


@pytest.fixture(autouse=True)
def _quiet(settings):
    settings.STRIPE_SECRET_KEY = ""
    with patch("apps.integrations.la_sync.push_lead_bookings"):
        yield


@pytest.fixture
def accountant():
    return UserFactory(can_manage_payments=True)


def _days_ago(n: int) -> date:
    return timezone.localdate() - timedelta(days=n)


def _order(group=None, **kw) -> Lead:
    lead = LeadFactory(status=Lead.Status.BOOKED, contact=ContactFactory(), **kw)
    lead.billing_group = group or AccountGroupFactory(account__contact=lead.contact)
    lead.save(update_fields=["billing_group"])
    return lead


def _trip(lead, *, accountant, greeters=(), credit=None, process=True, **kw) -> Reservation:
    """A finished hourly trip ($600 + gratuity unless `rate`/`hours` say otherwise) on `lead`,
    with `greeters` (GreeterFactory kwargs) and a `credit` on it, processed to "invoice"
    unless `process` is False."""
    kw.setdefault("trip_status", S.DONE)
    kw.setdefault("pickup_date", _days_ago(2))
    kw.setdefault("rate", Decimal("200"))
    kw.setdefault("hours", Decimal("3"))
    trip = ReservationFactory(
        lead=lead,
        trip_type="hourly",
        min_hours=0,
        pickup_time=time(10, 0),
        pickup_timezone=NY,
        **kw,
    )
    if credit is not None:
        TripExtraFactory(reservation=trip, kind="credit", label="Goodwill", amount=credit)
    for row in greeters:
        GreeterFactory(reservation=trip, lead=lead, **row)
    trip = Reservation.objects.get(pk=trip.pk)
    trip.refresh_extras_total()
    trip.booked_total = trip.line_total
    trip.save(update_fields=["booked_total"])
    if process:
        processing.process(trip, user=accountant, expected=str(trip.line_total), collect="invoice")
    return Reservation.objects.get(pk=trip.pk)


def _order_greeter(lead, **kw) -> Greeter:
    kw.setdefault("service_date", _days_ago(2))
    kw.setdefault("timezone", NY)
    return GreeterFactory(order_level=True, lead=lead, **kw)


def _create(group, trips=(), greeters=(), **kw) -> Invoice:
    kw.setdefault("invoice_date", timezone.localdate())
    kw.setdefault("po_number", "")
    kw.setdefault("memo", "")
    kw.setdefault("user", None)
    return invoices.create_invoice(
        group, [t.pk for t in trips], greeter_ids=[g.pk for g in greeters], **kw
    )


def _ready_greeters(group=None) -> list[Greeter]:
    if group is None:
        return invoices.ready_greeters(invoices.BillingFilters())
    return invoices.group_ready_greeters(group, invoices.BillingFilters())


HOURLY_ODD = {"pricing": "hourly", "rate": Decimal("13.33"), "hours": Decimal("2.5")}  # 33.33
FOCUS_4 = {"pricing": "hourly", "rate": Decimal("47.33"), "hours": Decimal("2.75")}  # 130.16


# --- the line model --------------------------------------------------------------------------


def test_a_line_is_a_trip_or_a_greeter_never_both_nor_neither() -> None:
    invoice = InvoiceFactory()
    trip = ReservationFactory()
    greeter = GreeterFactory(order_level=True)
    with pytest.raises(IntegrityError), transaction.atomic():
        InvoiceLine.objects.create(
            invoice=invoice, reservation=trip, greeter=greeter, description="x", amount=1
        )
    with pytest.raises(IntegrityError), transaction.atomic():
        InvoiceLine.objects.create(invoice=invoice, description="x", amount=1)
    InvoiceLine.objects.create(invoice=invoice, greeter=greeter, description="x", amount=1)


def test_a_greeter_is_on_at_most_one_invoice() -> None:
    greeter = GreeterFactory(order_level=True)
    InvoiceLine.objects.create(invoice=InvoiceFactory(), greeter=greeter, description="x", amount=1)
    with pytest.raises(IntegrityError), transaction.atomic():
        InvoiceLine.objects.create(
            invoice=InvoiceFactory(), greeter=greeter, description="x", amount=1
        )


# --- a trip's greeter is split off its trip's line ------------------------------------------


def test_trip_figure_leaves_the_greeter_to_its_own_line(accountant) -> None:
    trip = _trip(_order(), accountant=accountant, greeters=[HOURLY_ODD])
    old_figure = trip.discounted_base + trip.overtime_amount + trip.extras_total
    assert trip.greeter_total == Decimal("33.33")
    assert invoices.trip_figure(trip) + Decimal("33.33") == old_figure


def test_split_lines_add_up_to_the_trip_to_the_cent(accountant) -> None:
    lead = _order()
    trip = _trip(lead, accountant=accountant, greeters=[HOURLY_ODD, {"amount": Decimal("0")}])
    before = invoices.billable_amount(trip)

    invoice = _create(lead.billing_group, [trip])

    lines = list(invoice.lines.order_by("pk"))
    # The $0 greeter is left off; the paid one follows its trip.
    assert [(line.reservation_id, line.greeter_id is not None) for line in lines] == [
        (trip.pk, False),
        (None, True),
    ]
    assert lines[1].amount == Decimal("33.33")
    assert lines[0].amount + lines[1].amount == before == trip.line_total
    assert invoice.total == before


def test_trip_line_text_bills_the_trip_without_its_greeter(accountant) -> None:
    trip = _trip(_order(), accountant=accountant, greeters=[{"amount": Decimal("50")}])
    text = invoices.line_description(trip)
    figure = invoices.trip_figure(trip)
    assert f"Trip ${figure:,.2f}" in text
    assert f"Total ${trip.line_total - Decimal('50'):,.2f}" in text


def test_greeter_line_text_names_the_day_and_the_person(accountant) -> None:
    lead = _order()
    day = date(2026, 12, 1)
    trip = _trip(lead, accountant=accountant, greeters=[{}], pickup_date=day)
    named = trip.greeters.get()
    assert invoices.greeter_line_description(named) == "Greeter · Tue Dec 1 · Ana Diaz"

    nobody = _order_greeter(lead, service_date=date(2026, 12, 2), first_name="", last_name="")
    assert invoices.greeter_line_description(nobody) == "Greeter · Wed Dec 2"


def test_review_focus_4_one_figure_on_the_line_and_in_quickbooks(accountant) -> None:
    lead = _order()
    trip = _trip(lead, accountant=accountant, greeters=[FOCUS_4])
    order_greeter = _order_greeter(lead, **FOCUS_4)
    assert order_greeter.total == Decimal("130.16")

    invoice = _create(lead.billing_group, [trip], [order_greeter])

    greeter_lines = [line for line in invoice.lines.all() if line.greeter_id]
    assert [line.amount for line in greeter_lines] == [Decimal("130.16"), Decimal("130.16")]
    assert invoice.total == trip.line_total + Decimal("130.16")
    body = _payload(invoice)
    amounts = [Decimal(line["Amount"]) for line in body["Line"]]
    assert amounts == [line.amount for line in invoice.lines.order_by("pk")]
    assert sum(amounts) == invoice.total
    for line in body["Line"][1:]:
        assert line["Amount"] == line["SalesItemLineDetail"]["UnitPrice"] == "130.16"


# --- an order's own greeter: when it is ready ------------------------------------------------


def test_order_greeter_is_ready_once_its_day_and_the_trips_are_over(accountant) -> None:
    lead = _order()
    _trip(lead, accountant=accountant)
    greeter = _order_greeter(lead)
    assert _ready_greeters() == [greeter]
    assert _ready_greeters(lead.billing_group) == [greeter]


def test_order_greeter_waits_for_its_own_day(accountant) -> None:
    lead = _order()
    _trip(lead, accountant=accountant)
    _order_greeter(lead, service_date=timezone.localdate())
    _order_greeter(lead, service_date=None)
    assert _ready_greeters() == []


def test_order_greeter_day_is_judged_in_its_own_zone(accountant) -> None:
    lead = _order()
    _trip(lead, accountant=accountant, pickup_date=date(2026, 11, 20))
    greeter = _order_greeter(lead, service_date=date(2026, 12, 1), timezone="America/Los_Angeles")
    now = "apps.billing.invoices.timezone.now"
    # 2 AM UTC on Dec 2 is still Dec 1 in Los Angeles.
    with patch(now, return_value=datetime(2026, 12, 2, 2, tzinfo=UTC)):
        assert _ready_greeters() == []
    with patch(now, return_value=datetime(2026, 12, 2, 9, tzinfo=UTC)):
        assert _ready_greeters() == [greeter]


def test_order_greeter_waits_while_a_trip_is_still_to_come(accountant) -> None:
    lead = _order()
    _trip(lead, accountant=accountant)
    _trip(
        lead,
        accountant=accountant,
        process=False,
        trip_status=S.ASSIGNED,
        pickup_date=timezone.localdate() + timedelta(days=3),
    )
    _order_greeter(lead)
    assert _ready_greeters() == []


def test_a_cancelled_or_past_trip_does_not_hold_the_greeter_back(accountant) -> None:
    lead = _order()
    _trip(
        lead,
        accountant=accountant,
        process=False,
        trip_status=S.CANCELLED,
        pickup_date=timezone.localdate() + timedelta(days=3),
    )
    _trip(
        lead,
        accountant=accountant,
        process=False,
        trip_status=S.ASSIGNED,
        pickup_date=_days_ago(3),
    )
    greeter = _order_greeter(lead)
    assert _ready_greeters() == [greeter]


def test_refunded_free_and_history_greeters_never_become_lines(accountant) -> None:
    lead = _order()
    _trip(lead, accountant=accountant)
    _order_greeter(
        lead, revenue_status=Reservation.RevenueStatus.REVERSED, cancelled_at=timezone.now()
    )
    _order_greeter(lead, amount=Decimal("0"))
    history = _order(imported_history=True)
    _order_greeter(history)
    card = _order()
    Lead.objects.filter(pk=card.pk).update(billing_group=None)
    _order_greeter(card)
    quoted = _order()
    Lead.objects.filter(pk=quoted.pk).update(status=Lead.Status.QUOTED)
    _order_greeter(quoted)
    assert _ready_greeters() == []


def test_a_late_cancel_kept_greeter_is_still_billed(accountant) -> None:
    lead = _order()
    _trip(lead, accountant=accountant)
    kept = _order_greeter(lead, cancelled_at=timezone.now())
    assert _ready_greeters() == [kept]
    invoice = _create(lead.billing_group, greeters=[kept])
    assert invoice.lines.get().greeter == kept


def test_ready_accounts_and_count_carry_order_greeters(accountant) -> None:
    lead = _order()
    trip = _trip(lead, accountant=accountant)
    greeter = _order_greeter(lead, amount=Decimal("75"))
    [account] = invoices.ready_accounts(invoices.BillingFilters())
    [row] = account.groups
    assert row.trips == [trip]
    assert row.greeters == [greeter]
    assert row.total == trip.line_total + Decimal("75")
    assert invoices.ready_count() == 2


def test_ready_accounts_stays_flat_with_greeters(accountant) -> None:
    def count() -> int:
        with CaptureQueriesContext(connection) as ctx:
            invoices.ready_accounts(invoices.BillingFilters())
        return len(ctx)

    lead = _order()
    _trip(lead, accountant=accountant, greeters=[{}])
    _order_greeter(lead)
    one = count()
    for _ in range(4):
        lead = _order()
        _trip(lead, accountant=accountant, greeters=[{}, {}])
        _trip(lead, accountant=accountant)
        _order_greeter(lead)
        _order_greeter(lead)
    assert count() == one


# --- never billed twice ----------------------------------------------------------------------


def test_an_invoiced_greeter_is_never_picked_again(accountant) -> None:
    lead = _order()
    _trip(lead, accountant=accountant)
    greeter = _order_greeter(lead)
    _create(lead.billing_group, greeters=[greeter])
    assert _ready_greeters() == []
    with pytest.raises(invoices.InvoiceError, match="greeters that are ready"):
        _create(lead.billing_group, greeters=[greeter])


def test_a_greeter_already_on_an_invoice_is_named(accountant) -> None:
    lead = _order()
    _trip(lead, accountant=accountant)
    greeter = _order_greeter(lead)
    first = _create(lead.billing_group, greeters=[greeter])
    Invoice.objects.filter(pk=first.pk).update(number="1042")
    ready = Greeter.objects.filter(pk=greeter.pk)
    with (
        patch.object(invoices, "_lock_ready_greeters", return_value=list(ready)),
        pytest.raises(invoices.InvoiceError, match="already on Invoice 1042"),
    ):
        _create(lead.billing_group, greeters=[greeter])


def test_another_groups_greeter_is_refused(accountant) -> None:
    lead = _order()
    _trip(lead, accountant=accountant)
    greeter = _order_greeter(lead)
    with pytest.raises(invoices.InvoiceError, match="greeters that are ready"):
        _create(AccountGroupFactory(), greeters=[greeter])


def test_void_releases_greeters_and_replace_picks_them_again(accountant) -> None:
    lead = _order()
    trip = _trip(lead, accountant=accountant, greeters=[HOURLY_ODD])
    greeter = _order_greeter(lead, amount=Decimal("80"))
    old = _create(lead.billing_group, [trip], [greeter])
    old_lines = [(line.reservation_id, line.greeter_id, line.amount) for line in old.lines.all()]

    new = invoices.void_and_replace(
        old,
        reason="Wrong date",
        invoice_date=timezone.localdate(),
        po_number="",
        memo="",
        user=accountant,
    )

    old.refresh_from_db()
    assert old.status == Invoice.Status.VOID and old.replaced_by == new
    assert [(line.reservation_id, line.greeter_id, line.amount) for line in new.lines.all()] == (
        old_lines
    )
    assert new.total == old.total == trip.line_total + Decimal("80")

    invoices.void_invoice(new, reason="Start over", user=accountant)
    assert _ready_greeters() == [greeter]
    assert list(invoices.ready_queryset(invoices.BillingFilters())) == [trip]


def test_replace_of_a_greeter_only_invoice(accountant) -> None:
    lead = _order()
    _trip(lead, accountant=accountant)
    greeter = _order_greeter(lead)
    old = _create(lead.billing_group, greeters=[greeter])
    new = invoices.void_and_replace(
        old, reason="PO", invoice_date=timezone.localdate(), po_number="", memo="", user=accountant
    )
    assert new.lines.get().greeter == greeter


# --- readers of a line's trip ---------------------------------------------------------------


def test_editing_a_greeter_only_invoice_fills_its_orders_po(accountant) -> None:
    lead = _order()
    _trip(lead, accountant=accountant)
    invoice = _create(lead.billing_group, greeters=[_order_greeter(lead)])
    invoices.edit_invoice(
        invoice, invoice_date=invoice.invoice_date, po_number="PO-7", memo="", user=accountant
    )
    lead.refresh_from_db()
    assert lead.po_number == "PO-7"


def test_the_orders_money_card_lists_a_greeter_only_invoice(accountant) -> None:
    from apps.billing import selectors

    lead = _order()
    _trip(lead, accountant=accountant)
    invoice = _create(lead.billing_group, greeters=[_order_greeter(lead)])
    lead = Lead.objects.get(pk=lead.pk)
    assert selectors.paid_by_context(lead)["order_invoices"] == [invoice]


def test_import_undo_is_refused_once_an_order_greeter_is_invoiced(accountant) -> None:
    from apps.imports import la_import

    lead = _order()
    _trip(lead, accountant=accountant)
    _create(lead.billing_group, greeters=[_order_greeter(lead)])
    assert la_import._undo_refusal(None, [lead.pk], []) == (
        "A trip or greeter from this import is on an invoice, so it can't be undone."
    )


def test_audit_files_a_greeter_line_on_its_order_and_trip(accountant) -> None:
    from apps.audit.registry import _invoice_line_parents

    lead = _order()
    trip = _trip(lead, accountant=accountant, greeters=[{}])
    order_greeter = _order_greeter(lead)
    invoice = _create(lead.billing_group, [trip], [order_greeter])
    by_greeter = {line.greeter_id: line for line in InvoiceLine.objects.filter(invoice=invoice)}
    trip_side = _invoice_line_parents(by_greeter[trip.greeters.get().pk])
    assert (trip_side["trip_id"], trip_side["order_id"]) == (trip.pk, lead.pk)
    order_side = _invoice_line_parents(by_greeter[order_greeter.pk])
    assert order_side["order_id"] == lead.pk
    assert "trip_id" not in order_side


# --- the Customer Billing page ---------------------------------------------------------------


@pytest.fixture
def billing(client, accountant):
    client.force_login(accountant)
    return client


def test_billing_page_offers_the_order_greeter_and_shows_each_line(billing, accountant) -> None:
    lead = _order()
    trip = _trip(lead, accountant=accountant, greeters=[{"amount": Decimal("40")}])
    greeter = _order_greeter(lead, amount=Decimal("75"), service_date=date(2026, 12, 1))
    resp = billing.get(reverse("billing"), {"group": lead.billing_group_id})
    html = resp.content.decode()
    assert resp.context["greeters"] == [greeter]
    assert [(g["id"], g["amount"]) for g in resp.context["draft"]["greeters"]] == [
        (greeter.pk, "75.00")
    ]
    assert f'value="g{greeter.pk}"' in html and f'value="t{trip.pk}"' in html
    assert "Greeter · Tue Dec 1 · Ana Diaz" in html
    assert "$40.00" in html


def test_create_posts_greeters_beside_trips(billing, accountant) -> None:
    lead = _order()
    trip = _trip(lead, accountant=accountant)
    greeter = _order_greeter(lead)
    resp = billing.post(
        reverse("billing_invoice_create", args=[lead.billing_group_id]),
        {
            "trip_ids": [trip.pk],
            "greeter_ids": [greeter.pk],
            "invoice_date": timezone.localdate().isoformat(),
        },
    )
    assert resp.json()["ok"] is True
    invoice = Invoice.objects.get()
    assert {line.greeter_id for line in invoice.lines.all()} == {None, greeter.pk}


def test_open_invoice_row_counts_trips_and_greeters(billing, accountant) -> None:
    lead = _order()
    trip = _trip(lead, accountant=accountant, greeters=[{}])
    _create(lead.billing_group, [trip], [_order_greeter(lead)])
    html = billing.get(reverse("billing"), {"group": lead.billing_group_id}).content.decode()
    assert "1 trip, 2 greeters" in html


# --- QuickBooks ------------------------------------------------------------------------------


@pytest.fixture
def realm():
    with (
        patch("apps.billing.qbo_invoices.current_realm", return_value="123"),
        patch("apps.billing.qbo_sync.current_realm", return_value="123"),
        patch("apps.integrations.qbo.is_connected", return_value=True),
    ):
        yield


def _map(*, greeter_item: bool = True) -> QboAccountMapping:
    config = QboAccountMapping.load()
    config.trip_item = QboItemFactory(realm_id="123", qbo_id="9")
    config.greeter_item = QboItemFactory(realm_id="123", qbo_id="12") if greeter_item else None
    config.customer_docs_from = date(2020, 1, 1)
    config.save()
    return config


def _payload(invoice: Invoice) -> dict:
    with (
        patch("apps.billing.qbo_invoices.current_realm", return_value="123"),
        patch("apps.billing.qbo_sync.current_realm", return_value="123"),
    ):
        if QboAccountMapping.load().trip_item is None:
            _map()
        return qbo_invoices.invoice_payload(invoice, "123")


def _qbo_group(lead) -> None:
    lead.billing_group.qbo_id, lead.billing_group.qbo_realm_id = "55", "123"
    lead.billing_group.save(update_fields=["qbo_id", "qbo_realm_id"])


def test_each_line_carries_its_own_item(accountant, realm) -> None:
    _map()
    lead = _order()
    trip = _trip(lead, accountant=accountant, greeters=[{}])
    invoice = _create(lead.billing_group, [trip], [_order_greeter(lead)])
    body = qbo_invoices.invoice_payload(invoice, "123")
    items = [line["SalesItemLineDetail"]["ItemRef"]["value"] for line in body["Line"]]
    assert items == ["9", "12", "12"]
    assert body["Line"][1]["Description"].startswith("Greeter · ")


def test_a_greeter_line_without_the_greeter_item_is_refused(accountant, realm) -> None:
    _map(greeter_item=False)
    lead = _order()
    trip = _trip(lead, accountant=accountant, greeters=[{}])
    with_greeter = _create(lead.billing_group, [trip])
    assert qbo_invoices.NO_GREETER_ITEM == NO_GREETER_ITEM
    with pytest.raises(_Refused) as err:
        qbo_invoices.invoice_payload(with_greeter, "123")
    assert str(err.value) == NO_GREETER_ITEM
    assert err.value.alert is False

    trips_only = _create(lead.billing_group, [_trip(lead, accountant=accountant)])
    body = qbo_invoices.invoice_payload(trips_only, "123")
    assert [line["SalesItemLineDetail"]["ItemRef"] for line in body["Line"]] == [{"value": "9"}]


def test_sync_holds_back_only_greeter_invoices_until_the_item_is_chosen(accountant, realm):
    from apps.notifications.models import Notification

    config = _map(greeter_item=False)
    lead = _order()
    _qbo_group(lead)
    held = _create(lead.billing_group, greeters=[_order_greeter(lead)])
    sent = _create(lead.billing_group, [_trip(lead, accountant=accountant)])
    answer = {
        "Invoice": {
            "Id": "900",
            "SyncToken": "0",
            "DocNumber": "1042",
            "TxnDate": sent.invoice_date.isoformat(),
            "TotalAmt": float(sent.total),
            "Line": [{"DetailType": "SalesItemLineDetail", "Amount": float(sent.total)}],
        }
    }
    with patch(REQ, return_value=answer) as req:
        assert qbo_invoices.sync_pending() == 1
        qbo_invoices.sync_pending()
    assert req.call_count == 1
    held.refresh_from_db()
    assert (held.qbo_sync_state, held.qbo_sync_error) == (SyncState.ERROR, NO_GREETER_ITEM)
    alerts = Notification.objects.filter(kind=Notification.Kind.SYNC_FAILED)
    assert [a.detail for a in alerts] == [NO_GREETER_ITEM]

    config.greeter_item = QboItemFactory(realm_id="123", qbo_id="12")
    config.save()
    qbo_invoices._clear_blocks(config.customer_docs_from)
    held.refresh_from_db()
    assert (held.qbo_sync_state, held.qbo_sync_error) == (SyncState.NOT_SYNCED, "")


def test_the_greeter_refusal_shows_on_the_invoice_row(billing, accountant, realm) -> None:
    _map(greeter_item=False)
    lead = _order()
    _trip(lead, accountant=accountant)
    invoice = _create(lead.billing_group, greeters=[_order_greeter(lead)])
    Invoice.objects.filter(pk=invoice.pk).update(
        qbo_sync_state=SyncState.ERROR, qbo_sync_error=NO_GREETER_ITEM
    )
    html = billing.get(reverse("billing"), {"group": lead.billing_group_id}).content.decode()
    assert NO_GREETER_ITEM.replace("→", "&rarr;") in html or NO_GREETER_ITEM in html


# --- Settings -> QuickBooks ------------------------------------------------------------------


@pytest.fixture
def owner(client):
    from apps.accounts.models import User

    client.force_login(UserFactory(role=User.Role.OWNER_ADMIN))
    return client


def test_settings_maps_the_greeter_item(owner) -> None:
    from django.test import override_settings

    trip_item = QboItemFactory(realm_id="123", name="Trips")
    greeter_item = QboItemFactory(realm_id="123", name="Greeters")
    with (
        patch("apps.billing.qbo_invoices.current_realm", return_value="123"),
        patch("apps.payments.qbo_bills.customers.current_realm", return_value="123"),
        patch("apps.settings.views._qbo_or_404"),
        override_settings(QBO_CLIENT_ID="id", QBO_CLIENT_SECRET="secret"),
        patch("apps.integrations.qbo.is_connected", return_value=True),
    ):
        html = owner.get(reverse("quickbooks_settings")).content.decode()
        assert 'name="greeter_item"' in html
        assert "Invoices with a greeter won't go to QuickBooks until" in html
        owner.post(
            reverse("quickbooks_customer_docs"),
            {
                "trip_item": trip_item.pk,
                "greeter_item": greeter_item.pk,
                "customer_docs_from": "2026-12-01",
            },
        )
        config = QboAccountMapping.load()
        assert (config.trip_item, config.greeter_item) == (trip_item, greeter_item)
        assert qbo_invoices.greeter_item_ref() == {"value": greeter_item.qbo_id}
        html = owner.get(reverse("quickbooks_settings")).content.decode()
        assert "Invoices with a greeter won't go to QuickBooks until" not in html


def test_settings_leaves_a_foreign_greeter_item_unset(owner) -> None:
    trip_item = QboItemFactory(realm_id="123")
    foreign = QboItemFactory(realm_id="999")
    with (
        patch("apps.billing.qbo_invoices.current_realm", return_value="123"),
        patch("apps.settings.views._qbo_or_404"),
    ):
        owner.post(
            reverse("quickbooks_customer_docs"),
            {"trip_item": trip_item.pk, "greeter_item": foreign.pk, "customer_docs_from": ""},
        )
    assert QboAccountMapping.load().greeter_item is None


# --- fix round 1: no line goes negative; an invoiced greeter is frozen ---------------------


def _assert_split(invoice: Invoice, expected_total: Decimal) -> None:
    """No line below zero, the lines add up to what the trips billed before, and QuickBooks
    gets exactly the line amounts."""
    amounts = [line.amount for line in invoice.lines.order_by("pk")]
    assert all(amount >= 0 for amount in amounts), amounts
    assert sum(amounts) == invoice.total == expected_total
    body = _payload(invoice)
    assert [Decimal(line["Amount"]) for line in body["Line"]] == amounts
    assert all(Decimal(line["Amount"]) >= 0 for line in body["Line"])


def test_a_credit_bigger_than_the_trip_never_makes_a_negative_line(accountant) -> None:
    lead = _order()
    trip = _trip(
        lead,
        accountant=accountant,
        rate=Decimal("100"),
        hours=Decimal("1"),
        credit=Decimal("150"),
        greeters=[{"amount": Decimal("40")}],
    )
    before = invoices.billable_amount(trip)
    assert before == trip.line_total == Decimal("0.00")
    assert "Total $0.00" in invoices.line_description(trip)

    invoice = _create(lead.billing_group, [trip])

    lines = list(invoice.lines.order_by("pk"))
    # The reduction comes off the trip's part first; the greeter stays linked at $0.00.
    assert [(line.greeter_id is not None, line.amount) for line in lines] == [
        (False, Decimal("0.00")),
        (True, Decimal("0.00")),
    ]
    _assert_split(invoice, before)
    assert _ready_greeters() == []


def test_a_smaller_credit_comes_off_the_trip_not_the_greeter(accountant) -> None:
    lead = _order()
    trip = _trip(
        lead,
        accountant=accountant,
        rate=Decimal("100"),
        hours=Decimal("1"),
        credit=Decimal("80"),
        greeters=[{"amount": Decimal("40")}],
    )
    invoice = _create(lead.billing_group, [trip])
    assert [line.amount for line in invoice.lines.order_by("pk")] == [
        Decimal("20.00"),
        Decimal("40.00"),
    ]
    assert "Total $20.00" in invoice.lines.order_by("pk").first().description
    _assert_split(invoice, Decimal("60.00"))


def test_money_paid_outside_comes_off_the_trip_first(accountant) -> None:
    lead = _order()
    trip = _trip(lead, accountant=accountant, process=False, greeters=[FOCUS_4])
    assert trip.line_total == Decimal("730.16")
    paid = Decimal("700.00")
    Reservation.objects.filter(pk=trip.pk).update(paid_outside_amount=paid)
    Lead.objects.filter(pk=lead.pk).update(paid_outside_amount=paid)
    trip = Reservation.objects.get(pk=trip.pk)
    difference = trip_money.money_for(trip).difference
    processing.process(trip, user=accountant, expected=str(difference), collect="invoice")
    trip = Reservation.objects.get(pk=trip.pk)
    before = invoices.billable_amount(trip)
    assert before < Decimal("130.16")  # less than the greeter alone

    invoice = _create(lead.billing_group, [trip])

    assert [line.amount for line in invoice.lines.order_by("pk")] == [Decimal("0.00"), before]
    _assert_split(invoice, before)


def test_the_billing_pane_shows_what_the_invoice_will_bill(billing, accountant) -> None:
    lead = _order()
    trip = _trip(lead, accountant=accountant, process=False, greeters=[{"amount": Decimal("50")}])
    Reservation.objects.filter(pk=trip.pk).update(paid_outside_amount=Decimal("580"))
    Lead.objects.filter(pk=lead.pk).update(paid_outside_amount=Decimal("580"))
    trip = Reservation.objects.get(pk=trip.pk)
    difference = trip_money.money_for(trip).difference
    processing.process(trip, user=accountant, expected=str(difference), collect="invoice")
    resp = billing.get(reverse("billing"), {"group": lead.billing_group_id})
    [(_, preview)] = resp.context["trip_lines"]
    [drafted] = resp.context["draft"]["trips"]

    invoice = _create(lead.billing_group, [Reservation.objects.get(pk=trip.pk)])

    lines = list(invoice.lines.order_by("pk"))
    assert [amount for _, amount in preview] == [line.amount for line in lines]
    assert Decimal(drafted["amount"]) == invoice.total


def test_an_invoiced_greeter_cannot_be_changed(accountant) -> None:
    from apps.reservations.greeters import GreeterRefused, update_greeter

    lead = _order()
    _trip(lead, accountant=accountant)
    greeter = _order_greeter(lead, amount=Decimal("75"))
    invoice = _create(lead.billing_group, greeters=[greeter])
    row = {
        "id": greeter.pk,
        "pricing": "fixed",
        "amount": "90",
        "firstName": "Ana",
        "lastName": "Diaz",
    }
    with pytest.raises(GreeterRefused) as err:
        update_greeter(greeter, row, user=accountant)
    assert str(err.value) == f"On {invoice.label}. Void and replace it to change the price."
    assert Greeter.objects.get(pk=greeter.pk).total == Decimal("75.00")
    later = {**row, "amount": "75", "serviceDate": timezone.localdate().isoformat()}
    with pytest.raises(GreeterRefused, match="Void and replace it to change the price"):
        update_greeter(Greeter.objects.get(pk=greeter.pk), later, user=accountant)
    with pytest.raises(GreeterRefused, match="Void and replace it to change the price"):
        update_greeter(
            Greeter.objects.get(pk=greeter.pk),
            {**row, "pricing": "hourly", "rate": "25", "hours": "3"},
            user=accountant,
        )


def test_an_invoiced_greeter_keeps_its_person_and_notes_editable(accountant) -> None:
    from apps.reservations.greeters import update_greeter

    lead = _order()
    _trip(lead, accountant=accountant)
    greeter = _order_greeter(lead, amount=Decimal("75"))
    _create(lead.billing_group, greeters=[greeter])
    greeter = Greeter.objects.get(pk=greeter.pk)
    row = {
        "id": greeter.pk,
        "pricing": "fixed",
        "amount": "75.00",
        "serviceDate": greeter.service_date.isoformat(),
        "firstName": "Bea",
        "lastName": "Ortiz",
        "notes": "Meets at door 4",
    }
    if greeter.start_time:
        row["startTime"] = greeter.start_time.strftime("%H:%M")

    update_greeter(greeter, row, user=accountant)

    saved = Greeter.objects.get(pk=greeter.pk)
    assert (saved.first_name, saved.last_name, saved.notes) == ("Bea", "Ortiz", "Meets at door 4")
    assert saved.total == Decimal("75.00")
    assert saved.invoice_line.amount == Decimal("75.00")


def test_an_invoiced_greeter_is_not_cancelled_on_its_own(accountant) -> None:
    from apps.accounts.models import User
    from apps.payments import services
    from apps.payments.models import Charge

    admin = UserFactory(role=User.Role.OWNER_ADMIN)
    lead = _order()
    _trip(lead, accountant=accountant)
    greeter = _order_greeter(lead)
    invoice = _create(lead.billing_group, greeters=[greeter])
    with pytest.raises(services.PaymentError) as err:
        services.cancel_order_greeter(lead, greeter, user=admin, refund=True, reason="Not needed")
    assert str(err.value) == f"On {invoice.label}. Void it first."
    greeter.refresh_from_db()
    assert greeter.cancelled_at is None
    assert not Charge.objects.filter(kind=Charge.Kind.REFUND).exists()


def test_the_last_trip_is_not_cancelled_with_an_invoiced_greeter(accountant) -> None:
    from apps.accounts.models import User
    from apps.payments import services

    admin = UserFactory(role=User.Role.OWNER_ADMIN)
    lead = _order()
    trip = _trip(lead, accountant=accountant, process=False, trip_status=S.ASSIGNED)
    greeter = _order_greeter(lead)
    invoice = _create(lead.billing_group, greeters=[greeter])
    with pytest.raises(services.PaymentError) as err:
        services.cancel_trips(lead, [trip], user=admin, reason="Customer called")
    assert str(err.value) == f"On {invoice.label}. Void it first."
    trip.refresh_from_db()
    greeter.refresh_from_db()
    assert trip.trip_status == S.ASSIGNED
    assert greeter.cancelled_at is None


def test_never_ready_greeters_are_not_loaded(accountant) -> None:
    lead = _order()
    _trip(lead, accountant=accountant)
    _order_greeter(lead, amount=Decimal("0"))
    _order_greeter(lead, pricing="hourly", rate=Decimal("40"), hours=Decimal("0"))
    waiting = _order()
    _trip(
        waiting,
        accountant=accountant,
        process=False,
        trip_status=S.ASSIGNED,
        pickup_date=timezone.localdate() + timedelta(days=5),
    )
    _order_greeter(waiting)
    undated = _order()
    _trip(undated, accountant=accountant, process=False, trip_status=S.ASSIGNED, pickup_date=None)
    _order_greeter(undated)
    assert list(invoices._ready_greeter_rows(invoices.BillingFilters())) == []


def test_replace_says_plainly_when_the_order_gained_a_trip(accountant) -> None:
    lead = _order()
    _trip(lead, accountant=accountant)
    greeter = _order_greeter(lead)
    old = _create(lead.billing_group, greeters=[greeter])
    _trip(
        lead,
        accountant=accountant,
        process=False,
        trip_status=S.ASSIGNED,
        pickup_date=timezone.localdate() + timedelta(days=5),
    )
    with pytest.raises(invoices.InvoiceError) as err:
        invoices.void_and_replace(
            old,
            reason="PO",
            invoice_date=timezone.localdate(),
            po_number="",
            memo="",
            user=accountant,
        )
    assert str(err.value) == (
        f"Order {lead.quote_no} now has a trip still to come, so its greeter can't go on a "
        "new invoice until that trip is over. Void this invoice instead."
    )
    old.refresh_from_db()
    assert old.status == Invoice.Status.OPEN
