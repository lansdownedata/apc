"""HTTP-triggered scheduled jobs — cron-job.org POSTs here on a schedule.

Replaces Celery beat: each slug maps to a plain job function returning a
processed-count. Auth is the X-Cron-Key header vs settings.CRON_SECRET
(fail closed). See docs/specs/2026-07-05-http-cron-endpoints-design.md.
"""

import hmac
from collections.abc import Callable

from django.conf import settings
from django.http import HttpRequest, HttpResponse, JsonResponse
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_POST

from apps.dispatch import driver_link, farm_in_push, monitoring
from apps.imports import services as import_services
from apps.integrations import la_sync
from apps.leads import services as lead_services
from apps.messaging import sender
from apps.payments import holds, qbo_bills, tasks
from apps.reservations import tasks as reservation_tasks
from apps.tasks import jobs as task_jobs
from apps.tasks import reports as task_reports

JOBS: dict[str, Callable[[], int]] = {
    "charge-due-balances": tasks.charge_due_balances,
    "recognize-due-revenue": tasks.recognize_due_revenue,
    "retry-la-sync": la_sync.retry_failed_pushes,
    # APC-42 / APC-74: push billing accounts and groups, then vendors, affiliate bills and bill
    # payments to QuickBooks (hourly; needs a cron-job.org entry).
    "retry-qbo-sync": qbo_bills.run_hourly,
    "run-touchpoints": sender.run_touchpoints,
    "deposit-report": tasks.send_unpaid_deposit_report,
    "reconcile-payments": tasks.reconcile_payments,
    "monitor-dispatch": monitoring.run_dispatch_monitor,
    "run-tasks": task_jobs.run_tasks,
    # APC-135: deliver due GNet farm-in status pushes and expire stale requests.
    "gnet-farm-in": farm_in_push.run_cron,
    # Post-trip reports (2026-10-04): monthly, and daily. Each covers "since the last one".
    "review-report": task_reports.send_review_report,
    "complaint-report": task_reports.send_complaint_report,
    "unconfirmed-trips-report": reservation_tasks.send_unconfirmed_trip_report,
    # APC-95: place each held order's cleaning hold on its first held trip's day, and sweep
    # unused, expired and unbooked holds (hourly; needs a cron-job.org entry).
    "cleaning-holds": holds.run_cron,
    # APC-141: delete uploaded import workbooks after 3 days; run rows are kept (daily; needs a
    # cron-job.org entry).
    "purge-import-files": import_services.purge_files,
    # Driver trip link: delete location pings after 90 days (daily; needs a cron-job.org entry).
    "purge-driver-pings": driver_link.purge_driver_pings,
    # Delete empty drafts left for over 24 hours (daily; needs a cron-job.org entry).
    "discard-stale-drafts": lead_services.discard_stale_drafts,
    # Close unbooked quotes whose every pickup has passed (hourly; needs a cron-job.org entry).
    "expire-quotes": lead_services.expire_quotes,
}


@csrf_exempt
@require_POST
def run_job(request: HttpRequest, job: str) -> HttpResponse:
    secret = settings.CRON_SECRET
    provided = request.headers.get("X-Cron-Key", "")
    if not secret or not hmac.compare_digest(provided, secret):
        return HttpResponse(status=403)
    fn = JOBS.get(job)
    if fn is None:
        return HttpResponse(status=404)
    return JsonResponse({"job": job, "processed": fn()})
