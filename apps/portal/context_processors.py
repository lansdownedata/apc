"""Template context shared across every portal page (nav + notification bell)."""

from pathlib import Path

from django.conf import settings
from django.utils.functional import SimpleLazyObject

from apps.billing import invoices
from apps.core import outbound
from apps.core.us_states import US_STATES
from apps.dispatch import farm_in_drawer
from apps.messaging.models import Conversation, Message
from apps.notifications.models import Notification
from apps.tasks import queue as task_queue

# Screens lifted from the prototype that aren't wired up yet — shown dimmed.
NAV_SOON = []


def _asset_version() -> str:
    """Cache-busting stamp = newest mtime of the hand-maintained local assets.

    Dev serves static files at a stable URL, so a browser keeps serving a cached
    app.js/app.css after an edit — which reads as "my change didn't work" (a stale
    app.js missing a new Alpine component leaves x-cloak'd widgets blank). Appending
    ?v=<mtime> makes the URL change with the file. Prod's manifest storage already
    hashes names, so this is a harmless no-op there.
    """
    root = Path(settings.BASE_DIR) / "static"
    try:
        return str(
            int(
                max(
                    (root / "css" / "app.css").stat().st_mtime,
                    (root / "js" / "app.js").stat().st_mtime,
                )
            )
        )
    except OSError:
        return "0"


def _inbox_unread_count() -> int:
    """Open conversations with at least one unread inbound message.

    Archived threads are excluded: dismissing a wrong number should stop it nagging
    the bell, not just hide it from the list.
    """
    return (
        Conversation.objects.filter(
            status=Conversation.Status.OPEN,
            messages__direction=Message.Direction.IN,
            messages__read_at__isnull=True,
        )
        .distinct()
        .count()
    )


def _airline_options() -> list[tuple[int, str]]:
    """Active carriers for the airline pickers (reservation editor, booking widget).
    Lazy: only pages that render a picker pay for the query."""
    from apps.addresses.models import Airline

    return [(a.pk, a.label) for a in Airline.objects.filter(is_active=True)]


def _greeter_vendor_options() -> list[tuple[int, str]]:
    """Active vendors for the greeter form's "Paid to" picker (the trip editor and the order
    greeter form). Lazy, same as `_airline_options`."""
    from apps.vendors.models import Vendor

    return list(
        Vendor.objects.filter(status=Vendor.Status.ACTIVE)
        .order_by("name", "pk")
        .values_list("pk", "name")
    )


def _private_airline_id() -> int | None:
    """The seeded Private/tail-number carrier's pk (2026-08-29) — `quoteWorkspace()`'s
    client-side Verify gate needs it to recognise the row the same way
    `Stop.verify_available` does server-side; the airline picker's options alone only
    carry a label, not which one is Private. Lazy, same as `_airline_options`."""
    from apps.addresses.models import PRIVATE_AIRLINE_IATA, Airline

    return Airline.objects.filter(iata=PRIVATE_AIRLINE_IATA).values_list("pk", flat=True).first()


def _default_cost_ratio_pct() -> str:
    """PricingConfig's default vendor share, for the trip editor's cost calculator
    (spec 2026-09-05 §3.4). Lazy, same as `_airline_options` — only pages that render the
    editor pay for the query.

    Returned as a **string**, not the Decimal: the template drops it straight into a JS
    number literal in `quoteWorkspace({...})`, and Django localizes a Decimal on the way out
    — which crashes outright through SimpleLazyObject, and under a comma-decimal locale would
    emit `65,00` and break the whole Alpine component. A plain string skips localization.
    """
    from apps.reservations.models import PricingConfig

    return format(PricingConfig.load().default_cost_ratio_pct, "f")


def _qbo_connected() -> bool:
    from apps.integrations import qbo

    return qbo.is_connected()


def chrome(request):
    if not getattr(request, "user", None) or not request.user.is_authenticated:
        return {
            "nav_soon": NAV_SOON,
            "asset_version": _asset_version(),
            "address_bias_center": settings.ADDRESS_BIAS_CENTER,
            "us_states": US_STATES,
            "airline_options": SimpleLazyObject(_airline_options),
            "flight_verify_enabled": bool(settings.AVIATIONSTACK_API_KEY),
        }

    # The tray is per person (APC-77): their own notifications plus the shared alerts.
    unread = Notification.objects.unread_for(request.user).select_related(
        "lead", "lead__contact", "farm_in_request"
    )
    return {
        "nav_soon": NAV_SOON,
        "asset_version": _asset_version(),
        "address_bias_center": settings.ADDRESS_BIAS_CENTER,
        "us_states": US_STATES,
        "unread_notifications": list(unread.order_by("-created_at")[:8]),
        "unread_count": unread.count(),
        "inbox_unread": _inbox_unread_count(),
        # My overdue + due-today tasks (APC-53) — one COUNT, however many tasks exist.
        "task_badge": task_queue.badge_count(request.user),
        "airline_options": SimpleLazyObject(_airline_options),
        "private_airline_id": SimpleLazyObject(_private_airline_id),
        "greeter_vendor_options": SimpleLazyObject(_greeter_vendor_options),
        "flight_verify_enabled": bool(settings.AVIATIONSTACK_API_KEY),
        "default_cost_ratio_pct": SimpleLazyObject(_default_cost_ratio_pct),
        # The go-live switch (APC-90): off, the shell says so on every staff page.
        "outbound_enabled": outbound.enabled(),
        # A live QuickBooks connection (APC-41) — not merely keys in settings.
        "qbo_connected": SimpleLazyObject(_qbo_connected),
        # GNet requests awaiting a decision (APC-136): the header icon's badge, one COUNT.
        "farm_in_pending": SimpleLazyObject(farm_in_drawer.pending_count),
        # Processed trips on an account not yet on an invoice (APC-106): the Billing badge.
        # Billing is for people with payments access: without it the count is 0 (and the nav
        # entry is not drawn), and nothing is queried.
        "billing_ready": (
            SimpleLazyObject(invoices.ready_count) if request.user.has_payments_access else 0
        ),
    }
