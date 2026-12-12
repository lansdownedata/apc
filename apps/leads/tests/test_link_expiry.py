"""Quote and pay links expire 31 days after the order's final trip.

The signed token holds only the order's id and never expires on its own, so a forwarded
link showed the trips and stayed payable for the order's whole life. The rule lives on
`Lead` (`link_expires_at` / `link_expired`); every public quote and pay view reads it. A
staff send on an order that still owes money makes the same link work for 31 more days
(`Lead.link_valid_until`).
"""

import itertools
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from unittest.mock import patch
from zoneinfo import ZoneInfo

import pytest
from django.test import override_settings
from django.urls import reverse
from django.utils import timezone

from apps.accounts.factories import UserFactory
from apps.accounts.models import User
from apps.contacts.factories import ContactFactory
from apps.leads import services
from apps.leads.factories import LeadFactory
from apps.leads.models import HISTORY_CLOSED, Lead
from apps.payments import ledger
from apps.payments import services as payment_services
from apps.payments.factories import PaymentPlanFactory
from apps.payments.models import Charge, JournalEntry, PaymentPlan
from apps.reservations.factories import TransferReservationFactory
from apps.reservations.models import Reservation

pytestmark = pytest.mark.django_db

BASE_URL = "https://portal.example.com"
LA = "America/Los_Angeles"
# A trip on Feb 11, 2027 in Los Angeles: its last day ends at midnight, and day 31 after it
# (Mar 14) ends at midnight PDT on Mar 15, which is 07:00 UTC. New York is three hours
# into day 32 by then, so these instants only read right in the trip's own zone.
TRIP_DAY = date(2027, 2, 11)
LAST_MINUTE = datetime(2027, 3, 15, 6, 59, tzinfo=UTC)
FIRST_DEAD_MINUTE = datetime(2027, 3, 15, 7, 0, tzinfo=UTC)

_PHONES = itertools.count(1200)

PUBLIC_GETS = ("quote_page", "quote_pay", "quote_terms", "quote_deposit_success")


@pytest.fixture(autouse=True)
def _stripe_customer():
    with patch("apps.payments.cards.contact_customer", return_value="cus_test"):
        yield


def _at(moment):
    return patch("django.utils.timezone.now", return_value=moment)


def _today(zone=LA):
    return timezone.now().astimezone(ZoneInfo(zone)).date()


def _lead(*, days_ago=None, pickup_date=None, total="1000.00", **kwargs):
    """A booked order with a $1,000 trip that ran `days_ago` days back in Los Angeles."""
    kwargs.setdefault("status", Lead.Status.BOOKED)
    if "contact" not in kwargs:
        number = next(_PHONES)
        kwargs["contact"] = ContactFactory(
            name="Harriet Quimby", email=f"rider{number}@example.com", phone=f"+1571555{number}"
        )
    lead = LeadFactory(**kwargs)
    if days_ago is not None:
        pickup_date = _today() - timedelta(days=days_ago)
    TransferReservationFactory(
        lead=lead, rate=Decimal(total), pickup_date=pickup_date, pickup_timezone=LA
    )
    PaymentPlanFactory(lead=lead, quote_total=Decimal(total), deposit_pct=50)
    return lead


def _tok(lead):
    return services.make_deposit_token(lead)


def _pay_in_full(lead):
    ledger.post_capture(
        lead=lead,
        amount=Decimal(lead.quote_total),
        kind=JournalEntry.Kind.DEPOSIT_CAPTURED,
        idempotency_key=f"seed-{lead.pk}",
    )
    plan = lead.payment
    plan.deposit_status = PaymentPlan.DepositStatus.PAID
    plan.balance_status = PaymentPlan.BalanceStatus.PAID
    plan.save(update_fields=["deposit_status", "balance_status", "updated_at"])


# --- the rule ---------------------------------------------------------------------------


def test_link_works_through_day_31_and_is_dead_on_day_32_in_the_trips_zone():
    lead = _lead(pickup_date=TRIP_DAY)
    assert lead.link_expires_at == datetime(2027, 3, 15, 0, 0, tzinfo=ZoneInfo(LA))
    with _at(LAST_MINUTE):
        assert not lead.link_expired
    with _at(FIRST_DEAD_MINUTE):
        assert lead.link_expired


def test_expiry_counts_from_the_last_day_of_a_trip_that_ends_on_a_later_date():
    lead = _lead(pickup_date=TRIP_DAY)
    trip = lead.reservations.get()
    trip.dropoff_date = TRIP_DAY + timedelta(days=2)
    trip.save(update_fields=["dropoff_date", "updated_at"])
    assert trip.last_day_ends_at + timedelta(days=31) == lead.link_expires_at
    assert lead.link_expires_at == datetime(2027, 3, 17, 0, 0, tzinfo=ZoneInfo(LA))


def test_expiry_counts_from_the_latest_trip():
    lead = _lead(days_ago=60)
    TransferReservationFactory(lead=lead, pickup_date=_today() - timedelta(days=5))
    assert not lead.link_expired


def test_a_cancelled_trip_does_not_count_while_a_live_dated_trip_exists():
    lead = _lead(days_ago=40)
    TransferReservationFactory(
        lead=lead,
        pickup_date=_today() - timedelta(days=3),
        pickup_timezone=LA,
        trip_status=Reservation.TripStatus.CANCELLED,
    )
    assert lead.link_expired


def test_with_every_trip_cancelled_the_latest_dated_trip_counts():
    lead = _lead(days_ago=40)
    first = lead.reservations.get()
    first.trip_status = Reservation.TripStatus.CANCELLED
    first.save(update_fields=["trip_status", "updated_at"])
    TransferReservationFactory(
        lead=lead,
        pickup_date=_today() - timedelta(days=3),
        pickup_timezone=LA,
        trip_status=Reservation.TripStatus.CANCELLED,
    )
    assert not lead.link_expired


def test_an_order_with_no_dated_trip_never_expires():
    lead = _lead()
    lead.link_valid_until = timezone.now() - timedelta(days=400)
    assert lead.link_expires_at is None
    assert not lead.link_expired


def test_a_later_valid_until_outlives_the_natural_expiry():
    lead = _lead(days_ago=40, link_valid_until=timezone.now() + timedelta(days=2))
    assert not lead.link_expired
    lead.link_valid_until = timezone.now() - timedelta(minutes=1)
    assert lead.link_expired


def test_an_earlier_valid_until_never_shortens_the_natural_expiry():
    lead = _lead(days_ago=10, link_valid_until=timezone.now() - timedelta(days=5))
    assert not lead.link_expired


# --- what an expired link shows ---------------------------------------------------------


@pytest.mark.parametrize("name", PUBLIC_GETS)
@override_settings(COMPANY_PHONE="+17035550100", COMPANY_EMAIL="office@example.com")
def test_an_expired_link_shows_the_expired_page_and_nothing_about_the_order(client, name):
    lead = _lead(days_ago=32)
    resp = client.get(reverse(name, args=[_tok(lead)]))
    assert resp.status_code == 410
    assert [t.name for t in resp.templates][0] == "public/link_expired.html"
    body = resp.content.decode()
    assert "This link has expired" in body
    assert "office@example.com" in body
    assert "tel:+17035550100" in body
    assert lead.quote_no not in body
    assert "Harriet" not in body
    assert "1,000" not in body and "500.00" not in body
    assert "apcPay" not in body


@pytest.mark.parametrize("name", PUBLIC_GETS)
def test_the_link_still_opens_on_day_31(client, name):
    lead = _lead(days_ago=31)
    assert client.get(reverse(name, args=[_tok(lead)])).status_code == 200


@pytest.mark.parametrize("name", [*PUBLIC_GETS, "quote_pay_intent", "quote_pay_complete"])
def test_a_forged_token_still_404s(client, name):
    lead = _lead(days_ago=32)
    url = reverse(name, args=[_tok(lead) + "x"])
    resp = client.post(url) if name.startswith("quote_pay_") else client.get(url)
    assert resp.status_code == 404


def test_an_expired_quote_page_counts_no_view(client):
    lead = _lead(days_ago=32, status=Lead.Status.QUOTED)
    client.get(reverse("quote_page", args=[_tok(lead)]))
    lead.refresh_from_db()
    assert lead.quote_view_count == 0 and lead.quote_viewed_at is None


def test_an_expired_intent_refuses_and_opens_no_stripe_intent(client):
    lead = _lead(days_ago=32)
    with patch("apps.payments.services.stripe.PaymentIntent.create") as create:
        resp = client.post(reverse("quote_pay_intent", args=[_tok(lead)]))
    assert resp.status_code == 410
    assert resp.json()["ok"] is False
    assert "expired" in resp.json()["error"]
    create.assert_not_called()
    assert not Charge.objects.filter(plan__lead=lead).exists()


def test_an_expired_complete_refuses_and_records_nothing(client):
    lead = _lead(days_ago=32)
    Charge.objects.create(
        plan=lead.payment,
        kind=Charge.Kind.BALANCE,
        amount=Decimal("1000.00"),
        stripe_payment_intent_id="pi_old",
    )
    with patch("apps.payments.services.record_payment") as record:
        resp = client.post(
            reverse("quote_pay_complete", args=[_tok(lead)]), {"payment_intent_id": "pi_old"}
        )
    assert resp.status_code == 410
    assert resp.json()["ok"] is False
    assert "expired" in resp.json()["error"]
    record.assert_not_called()


def test_an_expired_terms_post_accepts_nothing(client):
    lead = _lead(days_ago=32)
    resp = client.post(reverse("quote_terms", args=[_tok(lead)]), {"accept": "on"})
    assert resp.status_code == 410
    lead.refresh_from_db()
    assert lead.accepted_terms_at is None


def test_an_expired_book_on_account_books_nothing(client):
    lead = _lead(days_ago=32, status=Lead.Status.QUOTED)
    resp = client.post(reverse("quote_book_on_account", args=[_tok(lead)]), {"accept": "on"})
    assert resp.status_code == 410
    lead.refresh_from_db()
    assert lead.status == Lead.Status.QUOTED


# --- a resend makes the same link work again --------------------------------------------


def _send_pay_link(lead):
    with patch("apps.integrations.podium.send_message", return_value={"uid": "m1"}):
        return payment_services.send_pay_link(lead, base_url=BASE_URL, sender_name="Sam")


def test_a_pay_link_resend_on_an_unpaid_expired_order_revives_the_same_link(client):
    lead = _lead(days_ago=40)
    token = _tok(lead)
    assert client.get(reverse("quote_pay", args=[token])).status_code == 410

    sent = timezone.now()
    _send_pay_link(lead)

    lead.refresh_from_db()
    assert sent + timedelta(days=31) <= lead.link_valid_until
    assert lead.link_valid_until <= timezone.now() + timedelta(days=31)
    assert client.get(reverse("quote_pay", args=[token])).status_code == 200
    with _at(sent + timedelta(days=30, hours=23)):
        assert client.get(reverse("quote_pay", args=[token])).status_code == 200
    with _at(sent + timedelta(days=31, minutes=1)):
        assert client.get(reverse("quote_pay", args=[token])).status_code == 410


def test_a_quote_resend_on_an_unpaid_expired_order_revives_the_same_link(client):
    lead = _lead(days_ago=40, status=Lead.Status.QUOTED)
    token = _tok(lead)
    with patch("apps.integrations.podium.send_message", return_value={}):
        result = services.send_quote(lead, base_url=BASE_URL)
    assert result.ok
    lead.refresh_from_db()
    assert lead.link_valid_until > timezone.now() + timedelta(days=30)
    assert client.get(reverse("quote_page", args=[token])).status_code == 200


def test_a_send_before_the_natural_expiry_leaves_the_field_alone_when_it_adds_nothing():
    lead = _lead(pickup_date=_today() + timedelta(days=20))
    _send_pay_link(lead)
    lead.refresh_from_db()
    assert lead.link_valid_until is None  # the trip's own 31 days already run past it


def test_a_send_after_the_last_trip_extends_past_the_natural_expiry():
    lead = _lead(days_ago=20)  # 11 days of the natural life left
    _send_pay_link(lead)
    lead.refresh_from_db()
    assert lead.link_valid_until > lead.link_natural_expiry


def test_a_failed_pay_link_send_extends_nothing():
    from apps.integrations.podium import PodiumAPIError

    lead = _lead(days_ago=40)
    lead.contact.email = ""
    lead.contact.save(update_fields=["email"])
    with (
        patch("apps.integrations.podium.send_message", side_effect=PodiumAPIError("no")),
        pytest.raises(payment_services.PayLinkNotSent),
    ):
        payment_services.send_pay_link(lead, base_url=BASE_URL, sender_name="Sam")
    lead.refresh_from_db()
    assert lead.link_valid_until is None


def test_a_paid_in_full_expired_order_cannot_be_sent_a_pay_link():
    lead = _lead(days_ago=40)
    _pay_in_full(lead)
    with (
        patch("apps.integrations.podium.send_message") as send,
        pytest.raises(payment_services.PaymentError, match="paid in full"),
    ):
        payment_services.send_pay_link(lead, base_url=BASE_URL, sender_name="Sam")
    send.assert_not_called()
    lead.refresh_from_db()
    assert lead.link_valid_until is None
    assert lead.payment.pay_link_sent_at is None


def test_a_paid_in_full_expired_order_cannot_be_sent_the_quote():
    lead = _lead(days_ago=40, status=Lead.Status.QUOTED)
    _pay_in_full(lead)
    with patch("apps.integrations.podium.send_message") as send:
        result = services.send_quote(lead, base_url=BASE_URL)
    assert not result.ok and result.http_status == 400
    assert "paid in full" in result.error
    send.assert_not_called()
    lead.refresh_from_db()
    assert lead.link_valid_until is None and lead.quote_sent_at is None


def test_a_history_order_still_refuses_every_send():
    lead = _lead(days_ago=40, imported_history=True)
    with patch("apps.integrations.podium.send_message") as send:
        result = services.send_quote(lead, base_url=BASE_URL)
        with pytest.raises(payment_services.PaymentError) as refused:
            payment_services.send_pay_link(lead, base_url=BASE_URL, sender_name="Sam")
    assert result.error == HISTORY_CLOSED and str(refused.value) == HISTORY_CLOSED
    send.assert_not_called()
    lead.refresh_from_db()
    assert lead.link_valid_until is None


def test_a_terms_link_send_on_an_expired_unpaid_order_revives_the_link(client):
    lead = _lead(days_ago=40)
    with patch("apps.integrations.podium.send_message", return_value={"uid": "m1"}):
        payment_services.send_terms_link(lead, base_url=BASE_URL, sender_name="Sam")
    assert client.get(reverse("quote_terms", args=[_tok(lead)])).status_code == 200


# --- staff can see it -------------------------------------------------------------------


def _staff(client):
    client.force_login(UserFactory(role=User.Role.OWNER_ADMIN))
    return client


def test_link_status_reads_the_expiry_day_in_the_trips_zone():
    lead = _lead(pickup_date=TRIP_DAY)
    with _at(FIRST_DEAD_MINUTE):
        status = services.link_status(lead)
    assert status.expired and status.can_resend
    assert status.line == "Customer link expired Mar 15, 2027"


def test_link_status_names_how_long_a_resent_link_is_good_for():
    lead = _lead(
        pickup_date=TRIP_DAY,
        link_valid_until=datetime(2027, 5, 2, 5, 0, tzinfo=UTC),  # still May 1 in LA
    )
    with _at(FIRST_DEAD_MINUTE):
        status = services.link_status(lead)
    assert not status.expired
    assert status.line == "Customer link valid until May 1, 2027"


def test_link_status_says_nothing_while_the_original_link_is_live():
    assert services.link_status(_lead(days_ago=3)).line == ""
    assert services.link_status(_lead()).line == ""


def test_a_paid_expired_order_shows_the_line_and_no_resend():
    lead = _lead(days_ago=40)
    _pay_in_full(lead)
    status = services.link_status(lead)
    assert status.expired and not status.can_resend


def test_a_history_order_gets_no_line_and_no_resend(client):
    lead = _lead(days_ago=40, imported_history=True)
    status = services.link_status(lead)
    assert status.line == "" and not status.can_resend
    body = _staff(client).get(reverse("lead_detail", args=[lead.pk])).content.decode()
    assert "Customer link expired" not in body
    assert "Send payment link" not in body


def test_the_workspace_shows_the_expired_line_and_the_resend(client):
    lead = _lead(days_ago=40)
    body = _staff(client).get(reverse("lead_detail", args=[lead.pk])).content.decode()
    assert "Customer link expired" in body
    assert "data-link-expiry" in body
    assert "Send quote" not in body and "Resend quote" not in body
    assert "Send payment link" in body


def test_the_workspace_shows_no_line_for_a_live_link(client):
    lead = _lead(days_ago=3)
    body = _staff(client).get(reverse("lead_detail", args=[lead.pk])).content.decode()
    assert "Customer link expired" not in body
    assert "Customer link valid until" not in body


def test_the_workspace_of_a_paid_expired_order_offers_no_send(client):
    lead = _lead(days_ago=40)
    _pay_in_full(lead)
    body = _staff(client).get(reverse("lead_detail", args=[lead.pk])).content.decode()
    assert "Customer link expired" in body
    assert "Send payment link" not in body
    assert "openSendQuoteModal()" not in body


def test_the_order_page_shows_the_expired_line(client):
    lead = _lead(days_ago=40)
    body = _staff(client).get(reverse("order_detail", args=[lead.pk])).content.decode()
    assert "Customer link expired" in body
    assert "Send payment link" in body


def test_the_pay_link_endpoint_answers_the_new_line(client):
    lead = _lead(days_ago=40)
    with patch("apps.integrations.podium.send_message", return_value={"uid": "m1"}):
        resp = _staff(client).post(reverse("order_send_pay_link", args=[lead.pk]))
    assert resp.status_code == 200
    assert resp.json()["link_line"].startswith("Customer link valid until ")
