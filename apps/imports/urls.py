from django.urls import path

from . import views

urlpatterns = [
    path("", views.history, name="import_history"),
    # Trips into one order (APC-144); before the screen slugs, which "trips" would match.
    # LimoAnywhere trip backfill (APC-146).
    path("limoanywhere/", views.la_upload, name="la_import"),
    path("<int:pk>/la-mapping/", views.la_mapping, name="la_mapping"),
    path("<int:pk>/la-apply/", views.la_apply, name="la_apply"),
    path("<int:pk>/la-undo/", views.la_undo, name="la_undo"),
    path("orders/<int:lead_pk>/paid-outside/", views.la_paid_outside, name="la_paid_outside"),
    path("trips/template.xlsx", views.trips_template, name="import_trips_template"),
    path("trips/<int:lead_pk>/upload/", views.trips_upload, name="import_trips_upload"),
    path("<slug:screen>/template.xlsx", views.template, name="import_template"),
    path("<slug:screen>/export.xlsx", views.export, name="import_export"),
    path("<slug:screen>/upload/", views.upload, name="import_upload"),
    path("<int:pk>/", views.run_detail, name="import_run"),
    path("<int:pk>/confirm/", views.confirm, name="import_confirm"),
    path("<int:pk>/errors.xlsx", views.errors, name="import_errors"),
    path("<int:pk>/resolve/", views.trips_resolve, name="import_resolve"),
    path("<int:pk>/apply/", views.trips_apply, name="import_apply"),
]
