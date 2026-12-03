from django.urls import path

from . import views

urlpatterns: list = [
    path("", views.reports_dashboard, name="reports_dashboard"),
    path("<slug:key>/", views.report_detail, name="report_detail"),
]
