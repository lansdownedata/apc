"""Changing the customer on an untouched, staff-started order."""

from unittest import mock

import pytest
from django.urls import reverse
from django.utils import timezone

from apps.accounts.factories import UserFactory
from apps.contacts.factories import ContactFactory
from apps.contacts.models import Contact
from apps.leads import services
from apps.leads.factories import LeadFactory
from apps.leads.models import Lead, LeadContact
from apps.messaging import events
from apps.messaging.models import TouchPoint
from apps.payments import reports
from apps.payments.factories import ChargeFactory, PaymentPlanFactory
from apps.payments.models import PaymentPlan
from apps.reservations.factories import TransferReservationFactory

pytestmark = pytest.mark.django_db


@pytest.fixture
def staff_client(client):
    client.force_login(UserFactory())
    return client


def _order(**over):
    return LeadFactory(status="new", started_by=UserFactory(), **over)


def _url(lead) -> str:
    return reverse("lead_change_customer", args=[lead.pk])


def _queued_welcome(lead) -> int:
    return TouchPoint.objects.filter(
        lead=lead, status=TouchPoint.Status.SCHEDULED, kind=TouchPoint.Kind.TP1_WELCOME
    ).count()


def test_change_customer_moves_the_order_and_keeps_trips():
    lead = _order()
    reservation = TransferReservationFactory(lead=lead)
    total = reservation.line_total
    new = ContactFactory()

    services.change_customer(lead, new)

    lead.refresh_from_db()
    assert lead.contact == new
    assert lead.reservations.count() == 1
    assert lead.reservations.get().line_total == total


def test_change_customer_same_contact_is_a_noop():
    lead = _order()
    with mock.patch.object(events, "cancel") as cancel:
        services.change_customer(lead, lead.contact)
    cancel.assert_not_called()


def test_change_customer_refused_when_not_discardable():
    lead = LeadFactory(status="quoted", started_by=UserFactory())
    with pytest.raises(services.LeadStateError, match="can no longer be changed"):
        services.change_customer(lead, ContactFactory())


def test_queued_welcome_goes_to_the_new_customer_not_the_old():
    lead = _order()
    events.emit("lead_created", lead)
    assert _queued_welcome(lead) == 1
    old_rows = set(TouchPoint.objects.filter(lead=lead).values_list("pk", flat=True))

    services.change_customer(lead, ContactFactory())

    old = TouchPoint.objects.filter(pk__in=old_rows)
    assert not old.filter(status=TouchPoint.Status.SCHEDULED).exists()
    assert _queued_welcome(lead) == 1
    assert (
        TouchPoint.objects.filter(
            lead=lead, status=TouchPoint.Status.SCHEDULED, kind=TouchPoint.Kind.TP1_WELCOME
        )
        .exclude(pk__in=old_rows)
        .exists()
    )


def test_booking_intent_order_gets_no_welcome_after_change():
    lead = _order()
    services.change_customer(lead, ContactFactory())
    assert not TouchPoint.objects.filter(lead=lead).exists()


def test_booking_contact_follows_to_the_new_customer():
    lead = _order()
    old = lead.contact
    row = LeadContact.objects.create(lead=lead, contact=old, role=LeadContact.Role.COUPLE)
    other = LeadContact.objects.create(
        lead=lead, contact=ContactFactory(), role=LeadContact.Role.EMERGENCY
    )
    new = ContactFactory()

    services.change_customer(lead, new)

    row.refresh_from_db()
    other.refresh_from_db()
    assert row.contact == new
    assert other.contact != new


def test_view_does_not_edit_the_picked_customers_profile(staff_client):
    lead = _order()
    target = ContactFactory(name="Right Person", email="right@example.com")

    response = staff_client.post(
        _url(lead),
        {"contact_id": target.pk, "name": "Typo Name", "email": "other@example.com"},
    )

    assert response.status_code == 302
    target.refresh_from_db()
    lead.refresh_from_db()
    assert target.name == "Right Person" and target.email == "right@example.com"
    assert lead.contact == target


def test_view_creates_a_new_customer_when_none_picked(staff_client):
    lead = _order()
    staff_client.post(_url(lead), {"name": "Brand New", "email": "brand@example.com", "phone": ""})
    lead.refresh_from_db()
    assert lead.contact.name == "Brand New"
    assert lead.contact.email == "brand@example.com"


def test_view_bad_phone_shows_the_fields_label_in_the_error(staff_client):
    lead = _order()
    old = lead.contact
    response = staff_client.post(_url(lead), {"name": "X", "phone": "abc"}, follow=True)
    lead.refresh_from_db()
    assert lead.contact == old
    assert "Phone: Enter a valid phone number." in response.content.decode()


def test_view_refuses_an_order_that_cannot_be_changed(staff_client):
    lead = LeadFactory(status="quoted", started_by=UserFactory())
    old = lead.contact
    response = staff_client.post(_url(lead), {"name": "X"}, follow=True)
    lead.refresh_from_db()
    assert lead.contact == old
    assert "can no longer be changed" in response.content.decode()


def test_change_link_renders_only_when_discardable(staff_client):
    ok = _order()
    sent = LeadFactory(status="quoted", started_by=UserFactory())
    assert (
        "data-change-customer"
        in staff_client.get(reverse("lead_detail", args=[ok.pk])).content.decode()
    )
    assert (
        "data-change-customer"
        not in staff_client.get(reverse("lead_detail", args=[sent.pk])).content.decode()
    )


def test_new_lead_modal_still_renders_its_fields(staff_client):
    html = staff_client.get(reverse("lead_list")).content.decode()
    for ident in ("nl-search", "nl-name", "nl-email"):
        assert f'id="{ident}"' in html


def test_customer_picker_markup_is_balanced():
    from django.template.loader import render_to_string

    html = render_to_string("components/customer_picker.html", {"id_prefix": "zz"})
    assert html.count("<div") == html.count("</div>")


def test_channel_and_footer_sit_outside_the_picker_grid(staff_client):
    from html.parser import HTMLParser

    html = staff_client.get(reverse("lead_list")).content.decode()

    class Depth(HTMLParser):
        def __init__(self):
            super().__init__()
            self.stack, self.channel_stack = [], None

        def handle_starttag(self, tag, attrs):
            a = dict(attrs)
            if tag == "div":
                self.stack.append(a.get("class") or "")
            if a.get("id") == "nl-channel" or a.get("name") == "channel":
                self.channel_stack = list(self.stack)

        def handle_endtag(self, tag):
            if tag == "div" and self.stack:
                self.stack.pop()

    p = Depth()
    p.feed(html)
    form_depth = next(i for i, c in enumerate(p.channel_stack) if "grid-cols-1" in c)
    # channel's own grid is the one that holds only channel and agent
    assert sum("grid-cols-1" in c for c in p.channel_stack[form_depth:]) == 1


def test_welcome_already_sent_to_the_old_customer_is_refused_not_re_emitted():
    lead = _order()
    events.emit("lead_created", lead)
    TouchPoint.objects.filter(lead=lead).update(status=TouchPoint.Status.SENT)
    before = TouchPoint.objects.filter(lead=lead).count()

    with pytest.raises(services.LeadStateError):
        services.change_customer(lead, ContactFactory())

    assert TouchPoint.objects.filter(lead=lead).count() == before
    assert not TouchPoint.objects.filter(lead=lead, status=TouchPoint.Status.SCHEDULED).exists()


# --- the old customer's payment setup does not follow the order (final review C-1) -----


def _saved_card_plan(lead) -> PaymentPlan:
    """What "Use for this order" leaves on a New order: the old customer's Stripe customer
    and card on the plan, and no charge."""
    return PaymentPlanFactory(
        lead=lead,
        stripe_customer_id="cus_old",
        stripe_payment_method_id="pm_old",
        card_brand="visa",
        card_last4="4242",
    )


def _fresh(lead) -> Lead:
    return Lead.objects.select_related("payment", "billing_group").get(pk=lead.pk)


def test_change_customer_drops_the_old_customers_saved_card():
    lead = _order()
    _saved_card_plan(lead)
    assert reports.payment_summary(_fresh(lead))["payment_label"] == "Card on file"

    services.change_customer(lead, ContactFactory())

    assert not PaymentPlan.objects.filter(lead=lead).exists()
    assert reports.payment_summary(_fresh(lead)) == {
        "payment_label": "Payment not set",
        "payment_state": "unset",
    }


def test_change_customer_clears_waiting_on_billing_account():
    lead = _order(awaiting_billing_account=True)

    services.change_customer(lead, ContactFactory())

    assert _fresh(lead).awaiting_billing_account is False
    assert reports.payment_summary(_fresh(lead))["payment_state"] == "unset"


def test_change_customer_still_refused_with_a_charge_and_the_plan_stays():
    lead = _order()
    plan = _saved_card_plan(lead)
    ChargeFactory(plan=plan)
    old = lead.contact

    with pytest.raises(services.LeadStateError):
        services.change_customer(lead, ContactFactory())

    assert _fresh(lead).contact == old
    assert PaymentPlan.objects.get(lead=lead).stripe_payment_method_id == "pm_old"


def test_change_customer_still_refused_after_a_pay_link_and_the_plan_stays():
    lead = _order()
    PaymentPlanFactory(lead=lead, pay_link_sent_at=timezone.now())

    with pytest.raises(services.LeadStateError):
        services.change_customer(lead, ContactFactory())

    assert PaymentPlan.objects.filter(lead=lead).exists()


def test_view_refused_change_creates_no_contact(staff_client):
    """Final review M-4: the guard runs before the typed-in customer is matched or created."""
    lead = LeadFactory(status="quoted", started_by=UserFactory())
    before = Contact.objects.count()

    staff_client.post(_url(lead), {"name": "Never Made", "email": "never@example.com"})

    assert Contact.objects.count() == before
    assert not Contact.objects.filter(email="never@example.com").exists()
