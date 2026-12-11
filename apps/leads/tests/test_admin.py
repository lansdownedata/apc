import pytest
from django.urls import reverse

pytestmark = pytest.mark.django_db


def test_lead_admin_search_by_company_does_not_crash(client, django_user_model):
    admin = django_user_model.objects.create_superuser(username="root", password="pw", email="")
    client.force_login(admin)
    # Searching by company must not raise FieldError now that company is an FK.
    resp = client.get(reverse("admin:leads_lead_changelist"), {"q": "Acme"})
    assert resp.status_code == 200


def test_lead_admin_filters_by_draft_and_shows_started_by_read_only(client, django_user_model):
    from apps.leads.admin import LeadAdmin
    from apps.leads.factories import LeadFactory
    from apps.leads.models import Lead

    admin = django_user_model.objects.create_superuser(username="root", password="pw", email="")
    client.force_login(admin)
    draft = LeadFactory(status=Lead.Status.DRAFT, started_by=admin)
    LeadFactory(status=Lead.Status.NEW)

    url = reverse("admin:leads_lead_changelist")
    resp = client.get(url, {"status__exact": "draft"})
    assert resp.status_code == 200
    assert [lead.pk for lead in resp.context["cl"].result_list] == [draft.pk]

    assert "started_by" in LeadAdmin.readonly_fields
    detail = client.get(reverse("admin:leads_lead_change", args=[draft.pk]))
    assert detail.status_code == 200
    form = detail.context["adminform"].form
    assert "started_by" not in form.fields
    assert "awaiting_billing_account" in form.fields
