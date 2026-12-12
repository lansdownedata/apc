"""Every planner-account write, and the one rule for which weddings a planner sees (APC-66).

Invites and password-reset links are customer mail: they send their message rows
(`planner_invite`, `planner_password_reset`) through the shared sender as planner mail, not
staff mail, so the go-live switch (APC-90) gates them like any other send. Invite and Resend
are refused outright while the switch is off — with the same sentence every other agent send
uses — rather than creating an account nobody was told about.
"""

from __future__ import annotations

import logging
from datetime import time, timedelta
from urllib.parse import urljoin

from django.conf import settings
from django.contrib.auth.hashers import make_password
from django.db import IntegrityError, transaction
from django.db.models import QuerySet
from django.urls import reverse
from django.utils import timezone
from django.utils.encoding import force_bytes
from django.utils.http import urlsafe_base64_encode

from apps.audit.context import audit_context
from apps.contacts.models import Contact
from apps.core import outbound, throttle
from apps.core.phone import to_e164
from apps.leads.models import Lead

from .models import PlannerAccount
from .tokens import planner_reset_token, planner_token

logger = logging.getLogger(__name__)


class PlannerError(Exception):
    """A refused planner-access action; the message is shown to staff."""


# --- links + mail ---------------------------------------------------------------------


def _link(name: str, account: PlannerAccount, generator=planner_token) -> str:
    path = reverse(
        name,
        kwargs={
            "uidb64": urlsafe_base64_encode(force_bytes(account.pk)),
            "token": generator.make_token(account),
        },
    )
    return urljoin(settings.PUBLIC_BASE_URL, path)


# Each message row, the label on its gold button, and its inbox preview line.
_INVITE = ("planner_invite", "Create your account")
_RESET = ("planner_password_reset", "Choose a new password")


def _mail(message: tuple[str, str], name: str, url: str) -> dict:
    """What a planner email's row is sent with: the greeting's name, the button, the
    preheader."""
    from apps.messaging import rendering

    key, label = message
    return {
        "extra_ctx": {"account_name": name or "there"},
        "blocks": {"account_button": rendering.block("link_button", {"label": label, "url": url})},
        "preheader": rendering.preheader(key, {}),
    }


def _planner(name: str, email: str, contact_id: int | None):
    from apps.messaging.recipients import Recipient

    return Recipient(
        name=name,
        label=f"{name or email} (planner)",
        phone="",
        email=email,
        contact_id=contact_id,
        channels=("email",),
    )


def _send(message: tuple[str, str], account: PlannerAccount, url: str) -> bool:
    from apps.messaging import sender

    name = account.contact.name
    person = _planner(name, account.email, account.contact_id)
    return sender.send_now(message[0], to=[person], **_mail(message, name, url)).sent


def _send_invite(account: PlannerAccount) -> bool:
    return _send(_INVITE, account, _link("planners:register", account))


def _assert_outbound() -> None:
    """Refuse a planner send before anything changes: while the go-live switch is off, or
    while PUBLIC_BASE_URL is blank (the link in the mail would be relative, and dead)."""
    if not outbound.enabled():
        raise PlannerError(outbound.OFF_MESSAGE)
    if not settings.PUBLIC_BASE_URL:
        raise PlannerError(
            "PUBLIC_BASE_URL isn't set, so the invite link wouldn't work. "
            "Set it in the app's config, then send the invite."
        )


# --- staff actions ---------------------------------------------------------------------


def invite(contact: Contact, *, actor) -> tuple[PlannerAccount, bool]:
    """Give `contact` a pending planner account and email the registration link.

    A revoked account is re-opened: a fresh invite, a fresh password set by the planner.
    Returns (account, email_sent); the account is kept when delivery fails so staff can
    use Resend.
    """
    _assert_outbound()
    email = (contact.email or "").strip().lower()
    if not email:
        raise PlannerError(f"Add an email address for {contact.name} before inviting them.")
    phone = to_e164(contact.phone)
    if phone is None:
        raise PlannerError(f"Add a mobile number for {contact.name} before inviting them.")
    account = PlannerAccount.objects.filter(contact=contact).first()
    if account is not None and account.status == PlannerAccount.Status.REGISTERED:
        raise PlannerError(f"{contact.name} already has planner access.")
    if account is not None and account.status == PlannerAccount.Status.INVITED:
        raise PlannerError(f"{contact.name} is already invited. Use Resend to send a new link.")
    account = account or PlannerAccount(contact=contact)
    account.email = email
    account.phone = phone
    account.set_unusable_password()
    account.invited_at = timezone.now()
    account.invited_by = actor
    account.registered_at = None
    account.revoked_at = None
    account.revoked_by = None
    try:
        with transaction.atomic():
            account.save()
    except IntegrityError:
        raise PlannerError(f"{email} already signs in as another planner.") from None
    return account, _send_invite(account)


def resend(account: PlannerAccount) -> bool:
    """A new registration link. The previous one stops working (the token covers
    `invited_at`)."""
    _assert_outbound()
    if account.status != PlannerAccount.Status.INVITED:
        raise PlannerError("Only a pending invite can be resent.")
    account.invited_at = timezone.now()
    account.save(update_fields=["invited_at", "updated_at"])
    return _send_invite(account)


def update_sign_in_phone(account: PlannerAccount, *, actor) -> PlannerAccount:
    """Copy the contact's current mobile onto the account: the number sign-in codes go to."""
    phone = to_e164(account.contact.phone)
    if phone is None:
        raise PlannerError(
            f"{account.contact.name}'s number is not a valid mobile. Fix it on the contact first."
        )
    account.phone = phone
    with audit_context(actor=actor, source="planner sign-in number"):
        account.save(update_fields=["phone", "updated_at"])
    return account


def revoke(account: PlannerAccount, *, actor) -> None:
    """End access now: the sign-in, every open session and every outstanding link."""
    if account.status == PlannerAccount.Status.REVOKED:
        return
    account.revoked_at = timezone.now()
    account.revoked_by = actor
    account.set_unusable_password()
    account.save(update_fields=["revoked_at", "revoked_by", "password", "updated_at"])


# --- the planner's own actions ---------------------------------------------------------


LOCKOUT_FAILURES = 10
LOCKOUT_FOR = timedelta(minutes=15)


def register(account: PlannerAccount, password: str) -> PlannerAccount:
    """Set the password. The first time, this is registration. Clears any sign-in lock:
    whoever holds a valid link has proved they own the address."""
    account.set_password(password)
    account.failed_logins = 0
    account.locked_until = None
    fields = ["password", "failed_logins", "locked_until", "updated_at"]
    if account.registered_at is None:
        account.registered_at = timezone.now()
        fields.append("registered_at")
    account.save(update_fields=fields)
    return account


def _record_failure(account: PlannerAccount, now) -> None:
    """Count one wrong password, and lock the account at the tenth. The count is read
    under a row lock, not off `account`: wrong guesses sent side by side each hold a copy
    read before the others were counted, and would otherwise all write the same number."""
    with transaction.atomic():
        row = PlannerAccount.objects.select_for_update().get(pk=account.pk)
        row.failed_logins += 1
        if row.failed_logins >= LOCKOUT_FAILURES:
            row.failed_logins, row.locked_until = 0, now + LOCKOUT_FOR
        row.save(update_fields=["failed_logins", "locked_until"])
    account.failed_logins, account.locked_until = row.failed_logins, row.locked_until


def authenticate(email: str, password: str) -> PlannerAccount | None:
    """The account these credentials open, or None — the same None, in about the same
    time, for an unknown email, a pending invite, a revoked or locked account and a wrong
    password. Like Django's ModelBackend, the hasher runs exactly once on every path, so
    response time doesn't say whether an address has an account."""
    email = (email or "").strip().lower()
    if not email or not password:
        return None
    now = timezone.now()
    account = PlannerAccount.objects.select_related("contact").filter(email=email).first()
    locked = account is not None and account.locked_until is not None and account.locked_until > now
    if account is None or not account.can_sign_in or locked:
        make_password(password)  # the same hashing cost as checking a real password
        return None
    if not account.check_password(password):
        _record_failure(account, now)
        return None
    if account.failed_logins or account.locked_until:
        account.failed_logins, account.locked_until = 0, None
        account.save(update_fields=["failed_logins", "locked_until"])
    return account


RESET_PER_EMAIL = 3  # reset mails per address per hour, refused silently past it
RESET_EMAIL_WINDOW = timedelta(hours=1)


def _reset_allowed(email: str) -> bool:
    """Count one more reset mail to `email`; False past `RESET_PER_EMAIL` in the hour.
    Counted in the database (`core.throttle`), so the cap is the same on every worker."""
    return throttle.hit("planner-reset-email", email, RESET_EMAIL_WINDOW) <= RESET_PER_EMAIL


def send_password_reset(email: str) -> bool:
    """Email a set-password link to a planner who can sign in. Silent otherwise: the page
    says the same thing either way, so it never confirms who has an account. A pending
    invite gets nothing (the page tells them to ask for their invitation again).

    Timing: an address with no account still renders the reset's message row, its button
    and its preview line, the same templates a real reset renders, so the template work
    matches. What can't be matched cheaply is the mail provider's own latency on a real
    send (and the send's own trail rows); the per-IP and per-address caps are what keep
    that from being worth probing.
    """
    email = (email or "").strip().lower()
    if not email or not _reset_allowed(email):
        return False
    account = PlannerAccount.objects.select_related("contact").filter(email=email).first()
    if account is None or not account.can_sign_in:
        _render_reset_for_no_one()
        return False
    if not settings.PUBLIC_BASE_URL:
        logger.warning("planner reset for %s not sent: PUBLIC_BASE_URL is blank", email)
        return False
    return _send(_RESET, account, _link("planners:set_password", account, planner_reset_token))


def _render_reset_for_no_one() -> None:
    """Render the reset's message row as a real reset renders it (`sender.context`, the
    same values, button and preview line), sending nothing. Never raises: the page must
    answer an address with no account exactly as it answers one with an account."""
    from apps.messaging import rendering, sender
    from apps.messaging.models import MessageTemplate, TouchPoint

    try:
        mail = _mail(_RESET, "", "")
        row = MessageTemplate.objects.get(key=_RESET[0])
        tp = TouchPoint(message=row, kind=row.key)
        context = sender.context(tp, row, _planner("", "", None), mail["extra_ctx"])
        rendering.render_email(row, context, mail["blocks"], preheader=mail["preheader"])
    except Exception:  # noqa: BLE001 - a failed decoy must never show on the page
        logger.exception("planner reset decoy failed to render")


# --- what a planner sees ----------------------------------------------------------------


def first_trip_passed(lead: Lead, *, now=None) -> bool:
    """True once the order's first live trip's pickup date is behind us, read in that
    trip's own pickup timezone (a trip at 11:30 PM ET is still "today" after UTC midnight).
    An order with no dated trips never counts as passed."""
    from zoneinfo import ZoneInfo

    from django.conf import settings

    dated = [t for t in lead.reservations.all() if not t.is_cancelled and t.pickup_date]
    if not dated:
        return False
    first = min(dated, key=lambda t: (t.pickup_date, t.pickup_time or time.min, t.pk))
    zone = ZoneInfo(first.pickup_timezone or settings.TIME_ZONE)
    return first.pickup_date < (now or timezone.now()).astimezone(zone).date()


def visible_leads(contact_id: int, *, now=None) -> QuerySet[Lead]:
    """The orders a planner (by contact) sees (Moe, 2026-10-25): every order they hold any
    `LeadContact` role on, except closed ones and drafts — and a not-yet-booked quote drops
    off once its first trip's date has passed. Booked weddings stay, past ones as the
    archive.

    Derived from the roles on every call — adding a role adds the wedding, removing it
    takes it away — never stored on the account. The staff access card counts this too.
    """
    base = (
        Lead.objects.real()
        .filter(people__contact_id=contact_id)
        .exclude(status__in=Lead.CLOSED_STATUSES)
        .distinct()
    )
    quotes = base.exclude(status=Lead.Status.BOOKED).prefetch_related("reservations")
    expired = [lead.pk for lead in quotes if first_trip_passed(lead, now=now)]
    return base.exclude(pk__in=expired).order_by("pk")


def weddings_for(account: PlannerAccount) -> QuerySet[Lead]:
    """What this planner sees: `visible_leads` for their contact."""
    return visible_leads(account.contact_id)


def archive_grace() -> timedelta:
    """How long past a trip's scheduled end before it counts as done with no status."""
    from apps.tasks.models import TaskConfig

    return timedelta(hours=TaskConfig.load().post_trip_grace_hours)


def is_archived(trips, *, now=None, grace: timedelta | None = None) -> bool:
    """A wedding is archived once its last live trip is done: marked Done, or its scheduled
    end is past by the post-trip grace (statuses can be missing while LA runs in parallel).
    An order with no live trips yet is not archived — it is still being planned. Pass
    `grace` (from `archive_grace`) when checking many weddings, so it's read once."""
    from apps.tasks.post_trip import order_finished_at

    grace = archive_grace() if grace is None else grace
    return order_finished_at(list(trips), now=now or timezone.now(), grace=grace) is not None


# --- request a change (APC-68) --------------------------------------------------------

REQUEST_LIMIT = 10  # per planner account, per rolling hour
REQUEST_WINDOW = timedelta(hours=1)
MAX_REQUEST_LENGTH = 2000
# The same words from the same planner about the same wedding inside this window are a
# double tap on Send, not a second request.
DUPLICATE_WINDOW = timedelta(seconds=30)


class RequestRefused(Exception):
    """A change request that can't be taken; `reason` picks the page state."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


def over_limit(account: PlannerAccount) -> bool:
    since = timezone.now() - REQUEST_WINDOW
    return account.requests.filter(created_at__gte=since).count() >= REQUEST_LIMIT


def request_change(account: PlannerAccount, lead: Lead, *, about: str, body: str):
    """Record a planner's request as an inbound message in their own conversation and open
    a Customer Service task for it. The caller has already checked the planner holds a
    role on `lead` and that the wedding isn't archived.

    The message names the wedding and what it's about, so it reads on its own in the
    Inbox. An archived conversation stays archived (archive never reopens) — the message
    is still recorded and the task still opens, so the request can't be lost.
    """
    from apps.messaging import services as messaging
    from apps.messaging.models import Message
    from apps.tasks import services as tasks

    from .models import PlannerRequest

    text = (body or "").strip()
    if not text:
        raise RequestRefused("blank")
    if len(text) > MAX_REQUEST_LENGTH:
        raise RequestRefused("too_long")
    title = lead.wedding_name.strip() or lead.contact.name
    about_line = about or "the whole day"
    composed = f"Planner request · {title} ({lead.quote_no})\nAbout: {about_line}\n\n{text}"
    with transaction.atomic():
        # Serialise one planner's submissions, so a double tap can't slip two rows past
        # the duplicate check or the limit.
        PlannerAccount.objects.select_for_update().filter(pk=account.pk).first()
        duplicate = (
            account.requests.filter(
                lead=lead,
                message__body=composed,
                created_at__gte=timezone.now() - DUPLICATE_WINDOW,
            )
            .order_by("-created_at")
            .first()
        )
        if duplicate is not None:
            return duplicate
        if over_limit(account):
            raise RequestRefused("limited")
        conversation = messaging.conversation_for(account.contact)
        message = messaging.record_inbound(
            conversation,
            channel=Message.Channel.PORTAL,
            body=composed,
            sender_name=account.contact.name,
        )
        task = tasks.open_request_task(lead, "planner_change_request")
        return PlannerRequest.objects.create(
            account=account, lead=lead, message=message, task=task, about=about[:255]
        )
