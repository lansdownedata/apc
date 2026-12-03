from django.urls import path

from . import views

urlpatterns: list = [
    path("", views.reports_dashboard, name="reports_dashboard"),
    path("layout/", views.reports_layout, name="reports_layout"),
    path("<slug:key>/card-range/", views.reports_card_range, name="reports_card_range"),
    path("<slug:key>/toggle/", views.reports_toggle, name="reports_toggle"),
    path("<slug:key>/export/", views.report_export, name="report_export"),
    path("<slug:key>/", views.report_detail, name="report_detail"),
]
