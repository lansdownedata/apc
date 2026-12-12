"""The message history on an order: what was sent, what is waiting, and why.

One row per Delivery, plus one per TouchPoint that has none (scheduled, waiting, skipped
for lack of a recipient, cancelled). Spec §9. With them, the customer's own conversation from
the Inbox: what they wrote and what staff wrote (client, 2026-12-12).
"""

from dataclasses import dataclass
from datetime import datetime
from zoneinfo import ZoneInfo

from django.conf import settings

from apps.core.clock import staff_datetime
from apps.integrations.podium import describe_error

from .models import Delivery, Message, TouchPoint
from .sender import MISSING, NO_RECIPIENT

_PROBLEM, _UPCOMING, _DONE, _CANCELLED = 0, 1, 2, 3
# A skip someone has to fix (nobody to send to, an address missing). Every other skip is the
# rules working ("Already sent for Nov 14", "day already confirmed", "Switched off").
_PROBLEM_SKIPS = frozenset({NO_RECIPIENT, *MISSING.values()})

# The most Inbox messages shown on an order, newest first; the Inbox holds the rest.
_THREAD_LIMIT = 200

_DELIVERY_STATUS = {
    Delivery.Status.SENT: "Sent",
    Delivery.Status.FAILED: "Failed",
    Delivery.Status.SKIPPED: "Skipped",
    Delivery.Status.QUEUED: "Waiting",
}


@dataclass(frozen=True)
class HistoryRow:
    name: str
    when: datetime
    trip_label: str
    to: str
    status: str
    reason: str
    when_display: str = ""
    group: int = _DONE
    wording: str = ""
    inbound: bool = False


def _when_display(when: datetime, zone_name: str) -> str:
    local = when.astimezone(ZoneInfo(zone_name or settings.TIME_ZONE))
    return f"{staff_datetime(local)} {local.tzname()}"


def _trip_label(res) -> str:
    if res is None:
        return ""
    day = f"{res.pickup_date:%b} {res.pickup_date.day}" if res.pickup_date else ""
    return f"{res.service_label} · {day}" if day else res.service_label


def _group(status: str, reason: str) -> int:
    if status in ("Failed", "Waiting") or (status == "Skipped" and reason in _PROBLEM_SKIPS):
        return _PROBLEM
    if status == "Cancelled":
        return _CANCELLED
    return _UPCOMING if status == "Scheduled" else _DONE


def _tp_status(tp: TouchPoint) -> tuple[str, str]:
    S = TouchPoint.Status
    if tp.status == S.SCHEDULED:
        return ("Waiting", tp.error) if tp.error else ("Scheduled", "")
    if tp.status == S.SKIPPED:
        return "Skipped", tp.error or "No recipient"
    if tp.status == S.CANCELLED:
        return "Cancelled", tp.error
    return ("Failed" if tp.status == S.FAILED else "Sent"), tp.error


def _thread(lead) -> list[Message]:
    """The customer's Inbox messages, newest first."""
    thread = Message.objects.filter(conversation__contact_id=lead.contact_id)
    return list(thread.order_by("-created_at", "-id")[:_THREAD_LIMIT])


def _others(lead) -> set[str]:
    """What identifies the automated messages this customer had about their other orders:
    the Inbox mirrors those too, and they belong on those orders."""
    sent = Delivery.objects.filter(
        touchpoint__lead__contact_id=lead.contact_id, status=Delivery.Status.SENT
    ).exclude(touchpoint__lead=lead)
    return {v for pair in sent.values_list("provider_id", "wording") for v in pair if v}


def _thread_row(message: Message) -> HistoryRow:
    who = message.sender_name
    channel = message.get_channel_display()
    if message.is_inbound:
        name, to, status = f"From {who or 'the customer'}", channel, "Received"
    else:
        name, to = f"From {who or 'us'}", f"Customer · {channel}"
        failed = message.delivery_status == Message.DeliveryStatus.FAILED
        status = "Failed" if failed else "Sent"
    when = message.sent_at or message.created_at
    return HistoryRow(
        name,
        when,
        "",
        to,
        status,
        describe_error(message.failure_reason),
        _when_display(when, ""),
        wording=message.body,
        inbound=message.is_inbound,
    )


def for_lead(lead) -> list[HistoryRow]:
    """History rows for an order: problems, then upcoming by time, then everything sent and
    received, newest first."""
    thread = _thread(lead)
    # The Inbox mirrors our automated texts (by Podium's id) and the links a click sends (by
    # wording): the Delivery is the row, and an older one borrows the mirror's wording.
    by_uid = {m.podium_message_uid: m for m in thread if m.podium_message_uid}
    shown: set[str] = set()
    touchpoints = (
        lead.touchpoints.select_related("message", "reservation__service_type")
        .prefetch_related("deliveries")
        .order_by("id")
    )
    rows: list[tuple[datetime, HistoryRow]] = []
    for tp in touchpoints:
        res = tp.reservation
        zone = res.pickup_timezone if res is not None else ""
        name = tp.message.name if tp.message_id else tp.kind
        label = _trip_label(res)
        deliveries = list(tp.deliveries.all())
        if not deliveries:
            status, reason = _tp_status(tp)
            when = tp.sent_at or tp.scheduled_for or tp.created_at
            group = _group(status, reason)
            row = HistoryRow(
                name,
                when,
                label,
                "",
                status,
                describe_error(reason),
                _when_display(when, zone),
                group,
            )
            # A cancelled send sorts by when it was cancelled, not by the time it was due.
            rows.append((tp.updated_at if status == "Cancelled" else when, row))
            continue
        for d in deliveries:
            status = _DELIVERY_STATUS.get(d.status, d.get_status_display())
            reason = d.reason
            if d.status == Delivery.Status.QUEUED and tp.status != TouchPoint.Status.SCHEDULED:
                # A text held for quiet hours whose send closed before it went (its pickup
                # moved, the order was lost): the line says how it closed, not "Waiting".
                status, reason = _tp_status(tp)
                when = tp.updated_at
            elif d.status in (
                Delivery.Status.SENT,
                Delivery.Status.FAILED,
                Delivery.Status.SKIPPED,
            ):
                # Its own time: an email that went at night keeps it after the text it was
                # sent with waited for the morning.
                when = d.updated_at
            else:
                when = tp.scheduled_for or d.created_at
            mirror = by_uid.get(d.provider_id)
            wording = d.wording or (mirror.body if mirror else "")
            if d.status == Delivery.Status.SENT:
                shown |= {v for v in (d.provider_id, wording) if v}
            who = d.recipient_label or d.get_channel_display()
            to = f"{who} · {d.get_channel_display()}" if d.recipient_label else who
            group = _group(status, reason)
            row = HistoryRow(
                name,
                when,
                label,
                to,
                status,
                describe_error(reason),
                _when_display(when, zone),
                group,
                wording,
            )
            rows.append((when, row))
    if thread:
        shown |= _others(lead)
    for message in thread:
        if (message.podium_message_uid or message.body) in shown:
            continue
        row = _thread_row(message)
        rows.append((row.when, row))
    # Problems and upcoming sends oldest first; sent, then cancelled, newest first.
    rows.sort(key=lambda r: (r[1].group, r[0].timestamp() * (-1 if r[1].group >= _DONE else 1)))
    return [row for _, row in rows]
