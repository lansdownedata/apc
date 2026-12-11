from django.db import migrations

# The revenue reports (APC-145), added after whatever cards the dashboard already has.
REVENUE = ["sales-to-date", "sales-by-month", "sales-by-year", "affiliate-revenue"]


def seed(apps, schema_editor):
    DashboardCard = apps.get_model("reports", "DashboardCard")
    last = DashboardCard.objects.order_by("-position").values_list("position", flat=True).first()
    start = 0 if last is None else last + 1
    for offset, key in enumerate(REVENUE):
        DashboardCard.objects.get_or_create(
            report_key=key, defaults={"position": start + offset, "size": "L"}
        )


def unseed(apps, schema_editor):
    apps.get_model("reports", "DashboardCard").objects.filter(report_key__in=REVENUE).delete()


class Migration(migrations.Migration):
    dependencies = [
        ("reports", "0002_dashboard_card"),
    ]

    operations = [
        migrations.RunPython(seed, unseed),
    ]
