"""A Draft (a staff-started booking with no trip yet) appears nowhere but its own page and
the Leads list's Drafts tab: no list, count, sum, report, cron job or customer surface."""

from datetime import date, timedelta
from decimal import Decimal
from unittest import mock

import pytest
from django.urls import reverse
from django.utils import timezone

from apps.accounts.factories import UserFactory
from apps.accounts.models import User
from apps.contacts.factories import CompanyFactory, ContactFactory
from apps.customers import selectors as customer_selectors
from apps.customers.factories import CustomerAccountFactory
from apps.leads.factories import LeadFactory
from apps.leads.models import Lead, LeadContact
from apps.messaging.factories import ConversationFactory, MessageFactory
from apps.payments.factories import PaymentPlanFactory
from apps.planners.services import visible_leads
from apps.reports import registry
from apps.reports.ranges import DateRange
from apps.reservations.factories import ReservationFactory
from apps.tasks.jobs import run_tasks
from apps.tasks.models import Task

pytestmark = pytest.mark.django_db


@pytest.fixture
def staff_client(client):
    client.force_login(UserFactory())
    return client


@pytest.fixture
def draft():
    """A draft on a contact that has no other lead, carrying the stale trip a draft can
    hold for a moment before `leave_draft` runs."""
    lead = LeadFactory(status=Lead.Status.DRAFT)
    ReservationFactory(lead=lead, rate=Decimal("700"), pickup_date=_soon())
    return lead


@pytest.fixture
def new_lead():
    lead = LeadFactory(status=Lead.Status.NEW)
    ReservationFactory(lead=lead, rate=Decimal("300"), pickup_date=_soon())
    return lead


def _soon() -> date:
    return timezone.localdate() + timedelta(days=5)


# --- staff portal ----------------------------------------------------------------------


def test_dashboard_counts_skip_drafts(staff_client, draft, new_lead):
    counts = staff_client.get(reverse("dashboard")).context["counts"]
    assert counts == {"new": 1, "quoted": 0, "booked": 0, "lost": 0}


def test_dashboard_recent_list_skips_drafts(staff_client, draft, new_lead):
    recent = list(staff_client.get(reverse("dashboard")).context["recent_leads"])
    assert recent == [new_lead]


def test_lead_list_default_hides_drafts(staff_client, draft, new_lead):
    resp = staff_client.get(reverse("lead_list"))
    html = resp.content.decode()
    assert draft.quote_no not in html
    assert new_lead.quote_no in html
    assert resp.context["counts"]["all"] == 1


def test_lead_list_search_hides_drafts(staff_client, draft, new_lead):
    resp = staff_client.get(reverse("lead_list"), {"q": draft.contact.name})
    assert list(resp.context["leads"]) == []


def test_lead_list_drafts_filter_shows_only_drafts(staff_client, draft, new_lead):
    resp = staff_client.get(reverse("lead_list"), {"status": "draft"})
    assert list(resp.context["leads"]) == [draft]
    assert resp.context["counts"]["draft"] == 1
    assert "Drafts" in resp.content.decode()


def test_lead_list_drafts_tab_only_when_there_are_drafts(staff_client, new_lead):
    resp = staff_client.get(reverse("lead_list"))
    assert resp.context["counts"]["draft"] == 0
    assert "Drafts" not in resp.content.decode()


def test_lead_list_query_count(staff_client, draft, new_lead, django_assert_num_queries):
    """Hiding drafts adds no query per row: the one Drafts-tab count only. (20 since the list
    paginates and stopped reading each row's company and service one by one; 21 with the
    Archived tab's count; 20 now that the Billing badge's count is skipped for a user
    without payments access, which this staff user is; 21 with the Engaged tab's count;
    23 with the order-level greeters prefetched for the page and the open-pipeline figure;
    18 now that the status tabs share one count.)"""
    for _ in range(3):
        ReservationFactory(lead=LeadFactory(status=Lead.Status.QUOTED))
    LeadFactory(status=Lead.Status.DRAFT)
    with django_assert_num_queries(18):
        staff_client.get(reverse("lead_list"))


def test_pipeline_has_no_draft_column(staff_client, draft, new_lead):
    columns = staff_client.get(reverse("pipeline")).context["columns"]
    assert "draft" not in [c["status"] for c in columns]
    assert all(draft not in c["leads"] for c in columns)


def test_open_pipeline_value_skips_drafts(draft, new_lead):
    assert Lead.objects.open_pipeline_value() == new_lead.quote_total


# --- contacts --------------------------------------------------------------------------


def test_contacts_directory_hides_draft_only_contact(staff_client, draft, new_lead):
    rows = staff_client.get(reverse("contact_list")).context["contacts"]
    assert [c.pk for c in rows] == [new_lead.contact_id]


def test_contacts_directory_query_count(staff_client, draft, new_lead, django_assert_num_queries):
    """The count before drafts, unchanged: the exclusion rides the existing join. (9, not 10:
    the Billing badge's count is skipped for a user without payments access.)"""
    for _ in range(3):
        LeadFactory(contact=LeadFactory(status=Lead.Status.NEW).contact, status=Lead.Status.DRAFT)
    with django_assert_num_queries(9):
        staff_client.get(reverse("contact_list"))


def test_contact_search_lead_count_skips_drafts(staff_client, draft):
    LeadFactory(contact=draft.contact, status=Lead.Status.NEW)
    body = staff_client.get(
        reverse("contact_search"), {"q": draft.contact.name, "phone": draft.contact.phone}
    ).json()
    assert [row["leads"] for row in body["results"]] == [1]
    assert body["match"]["leads"] == 1


def test_contact_ltv_and_trip_counts_skip_drafts(staff_client, draft):
    contact = draft.contact
    real = LeadFactory(contact=contact, status=Lead.Status.BOOKED)
    ReservationFactory(lead=real)
    PaymentPlanFactory(lead=real, quote_total=Decimal("400.00"))

    rows = staff_client.get(reverse("contact_list")).context["contacts"]
    row = next(c for c in rows if c.pk == contact.pk)
    assert row.trips == 1
    assert row.latest_lead_id == real.pk
    assert row.last_lead_at == real.updated_at

    profile = staff_client.get(reverse("contact_detail", args=[contact.pk])).context
    assert profile["leads"] == [real]
    assert profile["lead_total"] == 1
    assert profile["stats"]["trips"] == 1


def test_company_profile_skips_drafts(staff_client, draft):
    company = CompanyFactory()
    contact = draft.contact
    contact.company = company
    contact.save(update_fields=["company"])
    real = LeadFactory(contact=contact, status=Lead.Status.NEW)

    ctx = staff_client.get(reverse("company_detail", args=[company.pk])).context
    assert ctx["leads"] == [real]
    assert ctx["stats"]["trips"] == 0


def test_inbox_rail_skips_drafts(staff_client):
    contact = ContactFactory()
    MessageFactory(conversation=(convo := ConversationFactory(contact=contact)))
    real = LeadFactory(contact=contact, status=Lead.Status.NEW)
    LeadFactory(contact=contact, status=Lead.Status.DRAFT)

    ctx = staff_client.get(reverse("inbox"), {"conversation": convo.pk}).context
    assert list(ctx["leads"]) == [real]
    assert ctx["more_leads"] == 0


# --- customer and planner portals ------------------------------------------------------


def test_customer_order_history_skips_drafts(draft, new_lead):
    account = CustomerAccountFactory(contact=draft.contact)
    real = LeadFactory(contact=account.contact, status=Lead.Status.NEW)
    trip = ReservationFactory(lead=real)

    trips = set(customer_selectors.visible_trips(account).values_list("pk", flat=True))
    assert trips == {trip.pk}
    assert list(customer_selectors.orders_in_scope(account)) == [real]


def test_planner_sees_no_draft_wedding():
    planner = ContactFactory()
    draft = LeadFactory(status=Lead.Status.DRAFT)
    real = LeadFactory(status=Lead.Status.NEW)
    for lead in (draft, real):
        LeadContact.objects.create(lead=lead, contact=planner, role=LeadContact.Role.LEAD_PLANNER)

    assert list(visible_leads(planner.pk)) == [real]


# --- reports and cron jobs -------------------------------------------------------------


def test_reports_dashboard_skips_drafts(draft):
    import apps.reports.definitions  # noqa: F401  (registers the reports)

    PaymentPlanFactory(lead=draft, quote_total=Decimal("700.00"))
    admin = UserFactory(role=User.Role.OWNER_ADMIN)
    everything = DateRange(date.min, date.max, "custom", False)
    for report in registry.visible_to(admin):
        rows = report.rows(everything, timezone.now())
        assert all(draft.quote_no not in " ".join(row.cells.values()) for row in rows), report.key


def test_task_engine_creates_no_tasks_for_a_draft():
    lead = LeadFactory(status=Lead.Status.DRAFT)
    started = timezone.now() - timedelta(hours=5)
    ReservationFactory(
        lead=lead,
        pickup_date=timezone.localdate(started),
        pickup_time=timezone.localtime(started).time(),
        hours=Decimal("1"),
    )
    with mock.patch("apps.integrations.la_sync.push_lead_bookings"):
        run_tasks()
    assert not Task.objects.filter(lead=lead).exists()
