"""URL configuration — All Pro Charter Lead Manager."""

from django.conf import settings
from django.contrib import admin
from django.contrib.sitemaps.views import sitemap
from django.http import JsonResponse
from django.templatetags.static import static
from django.urls import include, path, re_path
from django.views.generic import RedirectView, TemplateView

from apps.accounts.views import StaffLoginView, accept_invite, login_code, login_code_resend
from apps.core.cron import run_job
from apps.dispatch.driver_link_views import (
    driver_link_circling,
    driver_link_no_show,
    driver_link_page,
    driver_link_ping,
    driver_link_status,
)
from apps.integrations.views import (
    calendly_webhook,
    gnet_callback,
    gnet_farm_in,
    la_webhook,
    podium_webhook,
)
from apps.leads.views import (
    pipeline,
    pipeline_export,
    quote_book_on_account,
    quote_deposit_success,
    quote_page,
    quote_pay,
    quote_pay_complete,
    quote_pay_intent,
    quote_terms,
)
from apps.messaging.views import review_list
from apps.payments.views import stripe_webhook
from apps.public.sitemaps import StaticViewSitemap
from apps.reservations.public_views import (
    affiliate_trip_confirm,
    order_trip_confirm,
    trip_confirm,
    wedding_details,
)
from apps.tasks import views as task_views


def healthz(_request):
    return JsonResponse({"status": "ok", "service": "apc-lead-manager"})


staff_patterns = [
    path("", include("apps.portal.urls")),  # dashboard (name="dashboard")
    path("pipeline/", pipeline, name="pipeline"),
    path("pipeline/export/", pipeline_export, name="pipeline_export"),
    path("leads/", include("apps.leads.urls")),
    path("contacts/", include("apps.contacts.urls")),
    path("vendors/", include("apps.vendors.urls")),
    path("imports/", include("apps.imports.urls")),
    path("fleet/", include("apps.fleet.urls")),
    path("users/", include("apps.accounts.urls")),
    path("settings/", include("apps.settings.urls")),
    path("orders/", include("apps.payments.urls")),
    path("billing/", include("apps.billing.urls")),
    path("reports/", include("apps.reports.urls")),
    path("dispatch/", include("apps.dispatch.urls")),
    path("farm-in/", include("apps.dispatch.farm_in_urls")),
    path("reservations/", include("apps.reservations.urls")),
    path("", include("apps.reservations.greeter_urls")),  # /portal/orders/<id>/greeters/ …
    path("trip-review/", include("apps.reservations.review_urls")),
    path("processing/", include("apps.reservations.processing_urls")),
    path("billing/", include("apps.billing.invoice_urls")),
    path("inbox/", include("apps.messaging.urls")),
    path("reviews/", review_list, name="review_list"),
    path("tasks/", include("apps.tasks.urls")),
    path("exceptions/", task_views.exceptions_dashboard, name="exceptions"),
    path("history/", include("apps.audit.urls")),
]

urlpatterns = [
    # The admin has no sign-in form of its own: it would skip the code step.
    path("admin/login/", RedirectView.as_view(pattern_name="login", query_string=True)),
    path("admin/", admin.site.urls),
    path("healthz/", healthz, name="health"),
    # Staff sign-in with the texted code; above the stock auth urls so these win.
    path("portal/login/", StaffLoginView.as_view(), name="login"),
    path("portal/login/code/", login_code, name="login_code"),
    path("portal/login/code/resend/", login_code_resend, name="login_code_resend"),
    path("portal/", include("django.contrib.auth.urls")),  # /portal/login/, /portal/logout/, ...
    path("portal/", include(staff_patterns)),  # ← entire staff portal, auth-gated
    # public customer-facing quote page (token-keyed, no login) — unchanged
    # staff invite acceptance — unauthenticated by design; the signed token is the guard
    path("invite/<str:uidb64>/<str:token>/", accept_invite, name="accept_invite"),
    # wedding planner area (APC-66) — its own sign-in, never a staff session
    path("planner/", include("apps.planners.urls")),
    # customer portal: its own sign-in, never a staff session
    path("account/", include("apps.customers.urls")),
    path("quote/<str:token>/", quote_page, name="quote_page"),
    path("quote/<str:token>/pay/", quote_pay, name="quote_pay"),
    path("quote/<str:token>/terms/", quote_terms, name="quote_terms"),
    path(
        "quote/<str:token>/book-on-account/",
        quote_book_on_account,
        name="quote_book_on_account",
    ),
    path("quote/<str:token>/intent/", quote_pay_intent, name="quote_pay_intent"),
    path("quote/<str:token>/complete/", quote_pay_complete, name="quote_pay_complete"),
    # Where Stripe sends the customer back after a 3-D Secure challenge.
    path("quote/<str:token>/done/", quote_deposit_success, name="quote_deposit_success"),
    # reservation-lifecycle acknowledgement pages (token-keyed, no login) — APC-18/19/20
    # The driver's trip link: before `trip/<token>/` so "driver" is not read as a token.
    path("trip/driver/<str:token>/", driver_link_page, name="driver_link"),
    path("trip/driver/<str:token>/status/", driver_link_status, name="driver_link_status"),
    path("trip/driver/<str:token>/circling/", driver_link_circling, name="driver_link_circling"),
    path("trip/driver/<str:token>/no-show/", driver_link_no_show, name="driver_link_no_show"),
    path("trip/driver/<str:token>/ping/", driver_link_ping, name="driver_link_ping"),
    path("trip/<str:token>/", trip_confirm, name="trip_confirm"),
    path("trip/affiliate/<str:token>/", affiliate_trip_confirm, name="affiliate_trip_confirm"),
    path("trip/o/<str:token>/", order_trip_confirm, name="order_trip_confirm"),
    # The APC-94 wedding route: links already sent still open (same token, same page).
    path("trip/w/<str:token>/", order_trip_confirm, name="wedding_trip_confirm"),
    path("wedding/<str:token>/details/", wedding_details, name="wedding_details"),
    # integrations + webhooks + cron — unchanged
    path("integrations/", include("apps.integrations.urls")),
    path("webhooks/podium/", podium_webhook, name="podium_webhook"),
    path("webhooks/calendly/", calendly_webhook, name="calendly_webhook"),
    path("webhooks/limoanywhere/<str:token>/", la_webhook, name="la_webhook"),
    path("webhooks/stripe/", stripe_webhook, name="stripe_webhook"),
    # No trailing slash required: the gateway posts to /api/gnet/callback (APC-138).
    re_path(r"^api/gnet/callback/?$", gnet_callback, name="gnet_callback"),
    # No trailing slash is the gateway's spelling: APPEND_SLASH would 301 it and the
    # gateway's fetch would re-issue the POST as a GET (the probe), losing the booking.
    re_path(r"^api/gnet/farm-in/?$", gnet_farm_in, name="gnet_farm_in"),
    path("cron/<slug:job>/", run_job, name="cron_job"),
    # API routes are mounted here as apps expose routers, e.g.:
    # path("api/", include("config.api")),
    # SEO: sitemap.xml + robots.txt for the public marketing site
    path(
        "sitemap.xml",
        sitemap,
        {"sitemaps": {"static": StaticViewSitemap}},
        name="django.contrib.sitemaps.views.sitemap",
    ),
    path(
        "robots.txt",
        TemplateView.as_view(template_name="robots.txt", content_type="text/plain"),
        name="robots",
    ),
    # browsers request /favicon.ico on their own when a response carries no icon link
    path(
        "favicon.ico",
        RedirectView.as_view(url=static("brand/favicon-32.png"), permanent=True),
        name="favicon",
    ),
    # public marketing site at root — added in Task 2 (MUST stay last)
    path("", include("apps.public.urls")),  # public marketing site — keep last
]

# Uploaded media (vehicle-type photos). django.conf.urls.static.static() is a no-op when
# DEBUG is False, and WhiteNoise serves STATIC_ROOT only — so prod needs an explicit route or
# every photo 404s on the customer-facing quote page. prod.py sets SERVE_MEDIA; turn it off
# once a real file server or CDN fronts /media/.
if settings.DEBUG or getattr(settings, "SERVE_MEDIA", False):
    from django.views.static import serve as _serve_media

    urlpatterns += [
        re_path(
            rf"^{settings.MEDIA_URL.lstrip('/')}(?P<path>.*)$",
            _serve_media,
            {"document_root": settings.MEDIA_ROOT},
        )
    ]

if settings.DEBUG:
    try:
        import debug_toolbar  # noqa: F401

        urlpatterns += [path("__debug__/", include("debug_toolbar.urls"))]
    except ImportError:
        pass
