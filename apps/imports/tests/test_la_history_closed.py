"""A LimoAnywhere history order is closed (APC-146): LimoAnywhere already took its money, so
nothing on the order page may ask for money, send a quote or a link, or add a trip. A live
imported order beside it keeps all of those."""

import json
from unittest.mock import patch

import pytest
from django.urls import reverse
from django.utils.html import escape

from apps.accounts.factories import UserFactory
from apps.accounts.models import User
from apps.imports import trips
from apps.imports.factories import ImportRunFactory
from apps.imports.models import ImportRun
from apps.leads import services as lead_services
from apps.leads.factories import VehicleTypeFactory
from apps.leads.models import HISTORY_CLOSED, Lead
from apps.payments import services as payment_services
from apps.payments.models import Charge, PaymentPlan

from .la_helpers import apply_all, preview, trip_pair

pytestmark = pytest.mark.django_db


@pytest.fixture
def orders():
    """(history, live): one past order and one future order from the same import."""
    VehicleTypeFactory(name="Luxury Sedans")
    user = UserFactory()
    apply_all(preview([trip_pair("50001", -3), trip_pair("50002", 10)], user=user), user)
    return (
        Lead.objects.get(imported_history=True),
        Lead.objects.get(imported_run__isnull=False, imported_history=False),
    )


@pytest.fixture
def history(orders):
    return orders[0]


@pytest.fixture
def staff(client):
    client.force_login(UserFactory(role=User.Role.OWNER_ADMIN))
    return client


@pytest.fixture
def outbound_on(settings):
    settings.OUTBOUND_ENABLED = True


# ---- money and messages ---------------------------------------------------------------


def test_send_quote_refuses_and_writes_nothing(history, outbound_on):
    result = lead_services.send_quote(history, base_url="https://portal.test")
    assert not result.ok
    assert result.error == HISTORY_CLOSED
    history.refresh_from_db()
    assert history.quote_sent_at is None
    assert history.status == Lead.Status.BOOKED
    assert not PaymentPlan.objects.filter(lead=history).exists()


def test_send_quote_view_says_why(staff, history, outbound_on):
    response = staff.post(reverse("lead_send_quote", args=[history.pk]))
    assert response.status_code == 400
    assert response.json()["error"] == HISTORY_CLOSED


def test_send_pay_link_refuses_and_makes_no_plan(history, outbound_on):
    with pytest.raises(payment_services.PaymentError, match="imported from LimoAnywhere"):
        payment_services.send_pay_link(history, base_url="https://portal.test", sender_name="Sam")
    assert not PaymentPlan.objects.filter(lead=history).exists()


def test_send_terms_link_refuses(history, outbound_on):
    with pytest.raises(payment_services.PaymentError, match="imported from LimoAnywhere"):
        payment_services.send_terms_link(history, base_url="https://portal.test", sender_name="Sam")


@pytest.mark.parametrize("name", ["order_send_pay_link", "order_send_terms_link"])
def test_link_views_say_why(staff, history, outbound_on, name):
    response = staff.post(reverse(name, args=[history.pk]))
    assert response.status_code == 400
    assert response.json()["error"] == HISTORY_CLOSED


@pytest.mark.parametrize(
    ("name", "data"),
    [
        ("order_admin_intent", {"amount": "10.00"}),
        ("order_save_card", {"payment_method_id": "pm_test"}),
    ],
)
def test_taking_a_card_refuses_before_any_plan(staff, history, name, data):
    response = staff.post(reverse(name, args=[history.pk]), data)
    assert response.status_code == 400
    assert response.json()["error"] == HISTORY_CLOSED
    assert not PaymentPlan.objects.filter(lead=history).exists()


def test_charging_the_card_on_file_refuses(staff, history):
    PaymentPlan.objects.create(
        lead=history, stripe_customer_id="cus_test", stripe_payment_method_id="pm_test"
    )
    with patch.object(payment_services.stripe.PaymentIntent, "create") as create:
        response = staff.post(reverse("order_charge_saved", args=[history.pk]), {"amount": "5"})
    assert response.status_code == 400
    assert response.json()["error"] == HISTORY_CLOSED
    create.assert_not_called()
    assert not Charge.objects.filter(plan__lead=history).exists()


def test_no_card_payment_opens_on_the_plan(history):
    plan = PaymentPlan.objects.create(lead=history)
    with pytest.raises(payment_services.PaymentError, match="imported from LimoAnywhere"):
        payment_services.open_intent_for(plan, kind=Charge.Kind.BALANCE, amount="5.00")
    with pytest.raises(payment_services.PaymentError, match="imported from LimoAnywhere"):
        payment_services.save_payment_method(plan, "pm_test")


def test_a_live_imported_order_still_takes_a_pay_link(orders, outbound_on):
    _, live = orders
    with patch("apps.payments.services._send_link", return_value="sms") as send:
        payment_services.send_pay_link(live, base_url="https://portal.test", sender_name="Sam")
    send.assert_called_once()


# ---- refunds, cancels and every other money door --------------------------------------


@pytest.fixture
def plan(history):
    """A plan on the history order, as a stray one would be: the doors must refuse it too."""
    return PaymentPlan.objects.create(
        lead=history,
        stripe_customer_id="cus_test",
        stripe_payment_method_id="pm_test",
        balance_status=PaymentPlan.BalanceStatus.FAILED,
        quote_total="20.00",
    )


@pytest.mark.parametrize(
    ("name", "data"),
    [
        ("order_refund", {"amount": "5.00"}),
        ("order_retry_balance", {}),
    ],
)
def test_order_console_forms_refuse(staff, history, plan, name, data):
    with (
        patch.object(payment_services.stripe.Refund, "create") as refund,
        patch.object(payment_services.stripe.PaymentIntent, "create") as intent,
    ):
        response = staff.post(reverse(name, args=[history.pk]), data, follow=True)
    assert escape(HISTORY_CLOSED) in response.content.decode()
    refund.assert_not_called()
    intent.assert_not_called()
    assert not Charge.objects.filter(plan__lead=history).exists()


def test_cancel_and_refund_refuses_and_cancels_nothing(staff, history):
    trip = history.reservations.get()
    response = staff.post(
        reverse("order_cancel_refund", args=[history.pk]),
        {"reason": "Customer asked", "trips": [trip.pk]},
        HTTP_ACCEPT="application/json",
    )
    assert response.status_code == 400
    assert response.json()["error"] == HISTORY_CLOSED
    trip.refresh_from_db()
    history.refresh_from_db()
    assert not trip.is_cancelled
    assert history.status == Lead.Status.BOOKED


@pytest.mark.parametrize(
    ("name", "data"),
    [
        ("order_admin_complete", {"payment_intent_id": "pi_test"}),
        ("order_confirm", {}),
        ("order_bill_to_card", {}),
    ],
)
def test_other_money_endpoints_refuse(staff, history, plan, name, data):
    response = staff.post(reverse(name, args=[history.pk]), data)
    assert response.status_code == 400
    assert response.json()["error"] == HISTORY_CLOSED


def test_money_services_refuse(history, plan):
    staff_user = UserFactory(role=User.Role.OWNER_ADMIN)
    with pytest.raises(payment_services.PaymentError, match="imported from LimoAnywhere"):
        payment_services.refund_payment(plan, "5.00")
    with pytest.raises(payment_services.PaymentError, match="imported from LimoAnywhere"):
        payment_services.charge_balance(plan)
    with pytest.raises(payment_services.PaymentError, match="imported from LimoAnywhere"):
        payment_services.cancel_trips(
            history, list(history.reservations.all()), user=staff_user, reason="Asked"
        )
    assert not Charge.objects.filter(plan=plan).exists()


def test_no_cleaning_hold_is_placed(history, plan):
    from apps.payments import holds

    assert holds.eligible(history, has_held_trip=True) is False
    with patch.object(payment_services.stripe.PaymentIntent, "create") as create:
        holds.place_hold(history)
    create.assert_not_called()
    assert not Charge.objects.filter(plan=plan, kind=Charge.Kind.HOLD).exists()


def test_trip_processing_money_refuses(staff, history):
    from apps.payments import trip_money
    from apps.reservations import processing

    trip = history.reservations.get()
    with pytest.raises(processing.ProcessingError, match="imported from LimoAnywhere"):
        processing.process(trip, user=UserFactory(), expected="0.00")
    with pytest.raises(processing.ProcessingError, match="imported from LimoAnywhere"):
        processing.add_charge(trip, user=UserFactory(), amount="5.00", label="Extra")
    with pytest.raises(payment_services.PaymentError, match="imported from LimoAnywhere"):
        trip_money.refund_trip(trip, "5.00", reason="Asked", method="check")
    for name, data in (
        ("processing_process", {"expected": "0.00"}),
        ("processing_add_charge", {"amount": "5.00", "label": "Extra"}),
        ("processing_refund", {"amount": "5.00", "reason": "Asked", "method": "check"}),
    ):
        response = staff.post(reverse(name, args=[trip.pk]), data)
        assert response.status_code == 400, name
        assert response.json()["error"] == HISTORY_CLOSED, name
    assert not Charge.objects.filter(reservation=trip).exists()


# ---- adding trips ---------------------------------------------------------------------


def test_adding_a_trip_by_hand_refuses(staff, history):
    response = staff.post(
        reverse("reservation_save"),
        data=json.dumps({"lead_id": history.pk}),
        content_type="application/json",
    )
    assert response.status_code == 400
    assert response.content.decode() == HISTORY_CLOSED
    assert history.reservations.count() == 1


def test_growing_a_trip_into_a_set_refuses(staff, history):
    trip = history.reservations.get()
    response = staff.post(
        reverse("reservation_save"),
        data=json.dumps({"lead_id": history.pk, "id": trip.pk, "quantity": 3}),
        content_type="application/json",
    )
    assert response.status_code == 400
    assert response.content.decode() == HISTORY_CLOSED
    assert history.reservations.count() == 1


@pytest.mark.parametrize(
    ("name", "data"),
    [
        ("reservation_duplicate", {"count": "2"}),
        ("reservation_return", {}),
    ],
)
def test_copying_a_trip_refuses(staff, history, name, data):
    trip = history.reservations.get()
    response = staff.post(reverse(name, args=[trip.pk]), data, follow=True)
    assert history.reservations.count() == 1
    assert escape(HISTORY_CLOSED) in response.content.decode()


def test_copying_to_dates_refuses(staff, history):
    trip = history.reservations.get()
    response = staff.post(
        reverse("reservation_copy_dates"),
        {"reservation": trip.pk, "dates": ["2030-01-02", "2030-01-03"]},
        follow=True,
    )
    assert history.reservations.count() == 1
    assert escape(HISTORY_CLOSED) in response.content.decode()


def test_trip_import_upload_refuses(staff, history):
    response = staff.post(reverse("import_trips_upload", args=[history.pk]))
    assert response.status_code == 400
    assert response.json()["error"] == HISTORY_CLOSED


def test_trip_import_apply_refuses(history):
    run = ImportRunFactory(
        screen=ImportRun.Screen.TRIPS, lead=history, status=ImportRun.Status.PREVIEWED, rows=[]
    )
    with pytest.raises(trips.ApplyRefused, match="imported from LimoAnywhere"):
        trips.apply_batch(run.pk, user=UserFactory())


# ---- the order page -------------------------------------------------------------------


def test_the_workspace_offers_no_money_message_or_trip_controls(staff, history):
    trip = history.reservations.get()
    page = staff.get(reverse("lead_detail", args=[history.pk])).content.decode()
    for gone in (
        "openSendQuoteModal()",
        "Send terms link",
        "No deposit requested yet",
        "Take payment",
        "Charge card",
        "data-payment-button",
        "$dispatch('reservation-new')",
        "Import trips",
        reverse("reservation_duplicate", args=[trip.pk]),
        reverse("reservation_return", args=[trip.pk]),
        "$dispatch('copy-dates-open'",
    ):
        assert gone not in page, gone
    assert "Paid in LimoAnywhere" in page
    assert "imported as history" in page


def test_the_order_page_offers_no_trip_controls(staff, history):
    page = staff.get(reverse("order_detail", args=[history.pk])).content.decode()
    assert "$dispatch('reservation-new')" not in page
    assert "Import trips" not in page
    assert "Take payment" not in page


@pytest.mark.parametrize("page_name", ["lead_detail", "order_detail"])
def test_no_money_action_shows(staff, history, plan, page_name):
    page = staff.get(reverse(page_name, args=[history.pk])).content.decode()
    for gone in (
        "Take payment",
        "Issue a refund?",
        "Cancel &amp; refund",
        "Retry balance",
        reverse("order_refund", args=[history.pk]),
        reverse("order_cancel_refund", args=[history.pk]),
        reverse("order_retry_balance", args=[history.pk]),
    ):
        assert gone not in page, gone


def test_a_live_imported_order_keeps_its_money_actions(staff, orders):
    _, live = orders
    page = staff.get(reverse("order_detail", args=[live.pk])).content.decode()
    assert reverse("order_refund", args=[live.pk]) in page
    assert reverse("order_cancel_refund", args=[live.pk]) in page


def test_a_live_imported_order_keeps_its_controls(staff, orders):
    _, live = orders
    page = staff.get(reverse("lead_detail", args=[live.pk])).content.decode()
    assert "openSendQuoteModal()" in page
    assert "$dispatch('reservation-new')" in page
    assert "Import trips" in page
    assert "data-payment-button" in page
    assert "imported as history" not in page
