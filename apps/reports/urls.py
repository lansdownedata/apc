from django.urls import path

from . import views

urlpatterns: list = [
    path("", views.reports_dashboard, name="reports_dashboard"),
    path("<slug:key>/export/", views.report_export, name="report_export"),
    path("<slug:key>/", views.report_detail, name="report_detail"),
]
