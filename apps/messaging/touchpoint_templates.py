"""Client-approved touch-point copy + rendering context.

Source: docs/touchpoints/'Touch Points & Communicationsv2.pdf' (LQC program TP1-TP8).
Copy is verbatim client copy — do not rewrite; %TOKENS% became {format} keys.
"""

import string
from dataclasses import dataclass
from datetime import timedelta
from decimal import Decimal

from django.conf import settings

from apps.core.templatetags.phone_filters import phone_display
from apps.reservations.greeters import order_greeters_shown


@dataclass(frozen=True)
class TouchPointTemplate:
    kind: str
    # lead_created | quote_sent | quote_viewed | quote_expires | trips_done |
    # balance_due | reservation_pickup | triggered
    anchor: str
    offset: timedelta
    channels: tuple[str, ...]
    subject: str = ""
    email_body: str = ""
    sms_body: str = ""
    # Who the message goes to. "customer" -> lead.contact; "affiliate" -> the confirmed
    # Assignment's vendor. Only the reservation-anchored kinds use "affiliate".
    audience: str = "customer"


_THANK_YOU_EMAIL_TAIL = (
    "If something wasn't right, please tell us. Reply to this email or call "
    "{company_phone} and you'll reach a person.\n\n"
    "If you have a minute, you can rate the trip here: {confirm_link}\n\n"
    "{company_name}\n"
    "{company_phone}"
)
_THANK_YOU_SMS_TAIL = (
    "If anything wasn't right, reply here and tell us. If you have a minute, you can rate "
    "the trip: {confirm_link}"
)

TEMPLATES: dict[str, TouchPointTemplate] = {
    "tp1_welcome": TouchPointTemplate(
        kind="tp1_welcome",
        anchor="lead_created",
        offset=timedelta(minutes=30),
        channels=("email", "sms"),
        subject="Thank you for your interest in {company_name}",
        email_body=(
            "{first_name},\n"
            "Thank you for taking the time to visit our website and providing details "
            "about your upcoming transportation needs. We are very excited to earn your "
            "business.\n\n"
            "Pick-up: {pickup_address} {pickup_time} {pickup_date}\n"
            "Drop-off: {dropoff_address}\n\n"
            "{quote_breakdown}\n\n"
            "If you haven't received a quote from us via email, then we need additional "
            "information from you to properly provide a quote. Please reach out to us at "
            "{company_phone} when convenient for you.\n\n"
            "We can discuss your trip details to make sure we fully understand your needs "
            "and help you select the best options.\n\n"
            "We look forward to serving you and hope you have a wonderful day!"
        ),
        sms_body=(
            "{first_name}, it's {company_name}. Thank you for taking the time to visit "
            "our website and providing details about your upcoming transportation needs. "
            "We are very excited to earn your business.\n\n"
            "Pick-up: {pickup_address} {pickup_time} {pickup_date}\n\n"
            "If you haven't received a quote from us via email, then we need additional "
            "information from you to properly provide a quote. Please reach out to us at "
            "{company_phone} when convenient for you."
        ),
    ),
    "tp2_lead_followup": TouchPointTemplate(
        kind="tp2_lead_followup",
        anchor="lead_created",
        offset=timedelta(hours=2),
        channels=("email",),
        subject="Any questions about your transportation request?",
        email_body=(
            "{first_name},\n"
            "Do you have any questions about your request for transportation from "
            "{pickup_address} at {pickup_time}?\n\n"
            "As a reminder we've included a breakdown:\n{quote_breakdown}\n\n"
            "Please feel free to reach out to us should you need any assistance.\n\n"
            "{company_name}\n{company_phone}\n{company_email}"
        ),
    ),
    "tp3_quote_sent_sms": TouchPointTemplate(
        kind="tp3_quote_sent_sms",
        anchor="quote_sent",
        offset=timedelta(minutes=3),
        channels=("sms",),
        sms_body=(
            "Hey, {first_name}! This is {agent_first} with {company_name}. We just "
            "emailed you the quote you requested for {pickup_date}. It should be in your "
            "inbox at any moment. If you'd prefer to book now, you can do so right here: "
            "{quote_link} Please let me know if you have any questions."
        ),
    ),
    "tp4_viewed_sms": TouchPointTemplate(
        kind="tp4_viewed_sms",
        anchor="quote_viewed",
        offset=timedelta(minutes=20),
        channels=("sms",),
        sms_body=(
            "{first_name}, do you have any questions about your quote? {quote_link} "
            "Please give us a call at {company_phone} or send us an email at "
            "{company_email} if so.\n\nBest wishes, {company_name}"
        ),
    ),
    "tp5_viewed_email": TouchPointTemplate(
        kind="tp5_viewed_email",
        anchor="quote_viewed",
        offset=timedelta(hours=2),
        channels=("email",),
        subject="We have noticed you haven't booked your quote",
        email_body=(
            "Do you have any questions about your request for transportation from "
            "{pickup_address} at {pickup_time}?\n\n"
            "As a reminder we've included a breakdown:\n{quote_breakdown}\n\n"
            "Book your quote here: {quote_link}"
        ),
    ),
    "tp6_quote_followup": TouchPointTemplate(
        kind="tp6_quote_followup",
        anchor="quote_sent",
        offset=timedelta(hours=24),
        channels=("email",),
        subject="Following up on your {company_name} quote",
        email_body=(
            "{first_name}, We wanted to follow up on the quote that we sent you "
            "yesterday. If you have any questions or would like to discuss trip details, "
            "please reply to this email.\n\n"
            "{quote_breakdown}\n\n"
            "Book now: {quote_link}\n\n"
            "{company_name}\n{company_phone}\n{company_email}"
        ),
    ),
    "tp7_expiring": TouchPointTemplate(
        kind="tp7_expiring",
        anchor="quote_expires",
        offset=timedelta(hours=-24),
        channels=("email", "sms"),
        subject="Your quote is expiring tomorrow",
        email_body=(
            "{first_name},\n"
            "We hope you're doing well! We wanted to let you know that your quote is "
            "scheduled to expire tomorrow if it hasn't been reserved yet.\n\n"
            "If you have any questions, need additional information, or would like "
            "assistance moving forward, please feel free to reach out. We're always "
            "happy to help.\n\n"
            "If you like, I can:\n"
            "- Update any details or adjust the scope to better fit your needs\n"
            "- Answer any questions you have about the pricing, options or timeline.\n\n"
            "Book here before it expires: {quote_link}\n\n"
            "{company_name} {company_phone}"
        ),
        sms_body=(
            "Hi, {first_name}, I wanted to give you a heads up that your quote is "
            "expiring tomorrow. Please review the email we just sent you for more "
            "information and options.\n\nRegards, {company_name} {company_phone}"
        ),
    ),
    "tp8_expired": TouchPointTemplate(
        kind="tp8_expired",
        anchor="quote_expires",
        offset=timedelta(hours=24),
        channels=("sms",),
        sms_body=(
            "{first_name}, We just wanted to check in with you to see if you still need "
            "transportation for {pickup_date}. If you'd like a fresh quote, reply here "
            "or call us at {company_phone} and we'll get one right over: {quote_link}"
        ),
    ),
    "review_request": TouchPointTemplate(
        kind="review_request",
        anchor="trips_done",
        # The day after the thank-you (APC-62), so a complaint or a low rating has had
        # the chance to hold it.
        offset=timedelta(days=1),
        channels=("sms",),
        sms_body=(
            "{first_name}, it's {company_name}. If the trip went well, would you leave us "
            "a short review? It helps more than you'd think. {review_link}"
        ),
    ),
    # APC-62. Our own wording, not client-verbatim (the touch-points PDF has no post-trip
    # message). `{confirm_link}` is the trip page, which now shows the rating form.
    "thank_you": TouchPointTemplate(
        kind="thank_you",
        anchor="trips_done",
        offset=timedelta(hours=2),
        channels=("sms", "email"),
        subject="Thank you from {company_name}",
        email_body=(
            "{first_name},\n\n"
            "Thank you for booking with us for {pickup_date}. We hope the trip went the way "
            "you planned it.\n\n" + _THANK_YOU_EMAIL_TAIL
        ),
        sms_body=(
            "{first_name}, it's {company_name}. Thank you for trusting us with your trip on "
            "{pickup_date}. " + _THANK_YOU_SMS_TAIL
        ),
    ),
    # DRAFT COPY — awaiting client sign-off. Unlike TP1–TP8 this is NOT client-verbatim
    # (the touch-points PDF has no payment-reminder message). Do not treat as approved.
    "payment_reminder": TouchPointTemplate(
        kind="payment_reminder",
        anchor="balance_due",  # midnight on PaymentPlan.balance_due_date
        offset=timedelta(hours=-72),
        channels=("sms", "email"),
        subject="Your remaining balance for reservation {quote_no}",
        email_body=(
            "{first_name},\n\n"
            "This is a friendly reminder that the remaining balance of {balance_amount} for "
            "reservation {quote_no} is scheduled to be charged on {balance_due_date} to the "
            "card ending {card_last4}.\n\n"
            "No action is needed — we'll take care of it automatically. If anything has "
            "changed, or you'd like to use a different card, reply here or call us at "
            "{company_phone}.\n\n"
            "You can review your reservation and payment here: {pay_link}\n\n"
            "Thank you for choosing {company_name}."
        ),
        sms_body=(
            "{first_name}, it's {company_name}. The remaining balance of {balance_amount} for "
            "reservation {quote_no} will be charged on {balance_due_date} to the card ending "
            "{card_last4}. Nothing to do — reply here if anything's changed. {pay_link}"
        ),
    ),
    # ---------------------------------------------------------------------------------
    # Reservation-lifecycle messaging (APC-18-22). Every body below is DRAFT starting
    # copy from docs/touchpoints/2026-09-04-APC-18-22-draft-copy.md, NOT client-verbatim.
    # CLIENT COPY PENDING (APC-27) — the client's final wording replaces each of these
    # before anything ships. Tests assert structure / variables, never the wording.
    # ---------------------------------------------------------------------------------
    "wed_final_details": TouchPointTemplate(
        kind="wed_final_details",
        anchor="reservation_pickup",
        offset=timedelta(days=-7),
        channels=("email", "sms"),
        subject="Final details for your {company_name} wedding transportation",
        email_body=(
            "{first_name},\n\n"
            "Your wedding transportation is booked for {trip_pickup_date} — we're looking "
            "forward to it.\n\n"
            "About a week out, we ask every couple for two last things so the day runs "
            "smoothly:\n\n"
            "  1. Your day-of point of contact — the name and cell number of whoever we "
            "should call if plans shift on the day (often a planner or a member of the "
            "wedding party, not the couple).\n"
            "  2. The wedding name as you'd like it to appear on our dispatch and driver "
            "notes.\n\n"
            "Please send those here: {confirm_link}\n\n"
            "If anything about the schedule has changed, this is the perfect time to tell "
            "us.\n\n"
            "{company_name}\n{company_phone}"
        ),
        sms_body=(
            "{first_name}, it's {company_name}. Your wedding transportation is "
            "{trip_pickup_date}. We need two last details: your day-of point of contact "
            "(name + cell) and the wedding name for our notes. Send them here: {confirm_link}"
        ),
    ),
    "trip_confirm_customer": TouchPointTemplate(
        kind="trip_confirm_customer",
        anchor="reservation_pickup",
        offset=timedelta(hours=-72),
        channels=("email", "sms"),
        subject="Please confirm your trip — {company_name} {quote_no}",
        email_body=(
            "{first_name},\n\n"
            "Your travel with us is coming up. Please take a moment to confirm the details "
            "below are correct.\n\n"
            "{trip_sheet}\n\n"
            "  We'll reach you at: {contact_on_file}\n\n"
            "Confirm: {confirm_link}\n\n"
            "If anything is wrong, or your plans have changed, reply to this email or call "
            "us right away at {company_phone} — the sooner we know, the better we can "
            "adjust.\n\n"
            "{company_name}"
        ),
        sms_body=(
            "{first_name}, it's {company_name}. {trips_coming_up}. Please confirm the "
            "details and let us know of any changes: {confirm_link}"
        ),
    ),
    # Second wave of the same acknowledgement. Sent only when the day is still
    # unconfirmed; at T-24h an unconfirmed day moves to the daily office report instead
    # (APC-19), so this is the last thing the customer is asked automatically.
    "trip_confirm_customer_2": TouchPointTemplate(
        kind="trip_confirm_customer_2",
        anchor="reservation_pickup",
        offset=timedelta(hours=-48),
        channels=("email", "sms"),
        subject="Still need your confirmation — {company_name} {quote_no}",
        email_body=(
            "{first_name},\n\n"
            "We haven't heard back on the details for your upcoming travel, and we'd rather "
            "check than assume. Please take a moment to confirm:\n\n"
            "{trip_sheet}\n\n"
            "  We'll reach you at: {contact_on_file}\n\n"
            "Confirm: {confirm_link}\n\n"
            "If anything is wrong, or your plans have changed, reply to this email or call "
            "us right away at {company_phone}.\n\n"
            "{company_name}"
        ),
        sms_body=(
            "{first_name}, it's {company_name}. We still need your confirmation for your "
            "travel on {trip_pickup_when}. Please take a look: {confirm_link}"
        ),
    ),
    "trip_confirm_affiliate": TouchPointTemplate(
        kind="trip_confirm_affiliate",
        anchor="reservation_pickup",
        offset=timedelta(hours=-48),
        channels=("email",),
        audience="affiliate",
        subject="Confirm coverage — {company_name} trip {trip_pickup_date}",
        email_body=(
            "{vendor_name},\n\n"
            "Please confirm you're covering this trip for {company_name}.\n\n"
            "{trip_sheet}\n\n"
            "Payout: {payout}\n\n"
            "Confirm here: {ack_link}\n\n"
            "If you can no longer cover this trip, tell us now by replying or calling "
            "{company_phone} so we can arrange a backup.\n\n"
            "{company_name}\n{company_phone}"
        ),
    ),
    "driver_released": TouchPointTemplate(
        kind="driver_released",
        anchor="dispatched_pickup",
        offset=-timedelta(hours=12),
        channels=("email", "sms"),
        subject="Your driver for {trip_pickup_date} — {company_name}",
        email_body=(
            "{first_name},\n\n"
            "Your trip on {trip_pickup_when} is confirmed and your driver is assigned:\n\n"
            "  Driver:     {driver_name}\n"
            "  Cell:       {driver_cell}\n"
            "  Vehicle:    {vehicle_description}\n"
            "  Vehicle #:  {vehicle_number}\n\n"
            "Your driver will contact you as pickup approaches. If you need anything before "
            "then, call us at {company_phone}.\n\n"
            "{company_name}"
        ),
        sms_body=(
            "{first_name}, it's {company_name}. Your trip on {trip_pickup_when} is confirmed. "
            "Your driver:\n"
            "{driver_name}\n"
            "Cell {driver_cell}\n"
            "{vehicle_description}\n"
            "Vehicle #{vehicle_number}\n"
            "They'll reach out as pickup nears."
        ),
    ),
    "driver_updated": TouchPointTemplate(
        kind="driver_updated",
        anchor="triggered",
        offset=timedelta(0),
        channels=("email", "sms"),
        subject="Updated driver details for {trip_pickup_date}",
        email_body=(
            "{first_name},\n\n"
            "Your driver details have changed:\n\n"
            "  Driver:     {driver_name}\n"
            "  Cell:       {driver_cell}\n"
            "  Vehicle:    {vehicle_description}\n"
            "  Vehicle #:  {vehicle_number}\n\n"
            "Your driver will contact you as pickup approaches. If you need anything before "
            "then, call us at {company_phone}.\n\n"
            "{company_name}"
        ),
        sms_body=(
            "{first_name}, it's {company_name}. Your driver details have changed:\n"
            "{driver_name}\n"
            "Cell {driver_cell}\n"
            "{vehicle_description}\n"
            "Vehicle #{vehicle_number}\n"
            "They'll reach out as pickup nears."
        ),
    ),
    "status_dispatched": TouchPointTemplate(
        kind="status_dispatched",
        anchor="triggered",
        offset=timedelta(0),
        channels=("email", "sms"),
        subject="Your trip is confirmed and assigned — {company_name}",
        email_body=(
            "{first_name},\n\n"
            "Your trip is confirmed and assigned for {trip_pickup_when}.\n\n"
            "  Driver:     {driver_name}\n"
            "  Cell:       {driver_cell}\n"
            "  Vehicle:    {vehicle_description}\n"
            "  Vehicle #:  {vehicle_number}\n\n"
            "Full details: {confirm_link}\n\n"
            "{company_name}"
        ),
        sms_body=(
            "{first_name}, it's {company_name}. Your trip is confirmed and assigned for "
            "{trip_pickup_when}.\n"
            "Driver: {driver_name}.\n"
            "{vehicle_description}\n"
            "Full details: {confirm_link}"
        ),
    ),
    "status_on_the_way": TouchPointTemplate(
        kind="status_on_the_way",
        anchor="triggered",
        offset=timedelta(0),
        channels=("sms",),
        sms_body=(
            "{first_name}, your {company_name} driver is on the way to your "
            "{trip_pickup_time} pickup."
        ),
    ),
    "status_arrived": TouchPointTemplate(
        kind="status_arrived",
        anchor="triggered",
        offset=timedelta(0),
        channels=("sms",),
        sms_body=("{first_name}, your {company_name} driver has arrived at the pickup location."),
    ),
    # CLIENT COPY PENDING (APC-27). The one message here that has to do real work: the
    # customer believes they paid days ago. It has to say plainly that nothing was taken,
    # why, and what to do — apologetically, without inviting a chargeback dispute over a
    # charge that never existed.
    "order_auth_expired": TouchPointTemplate(
        kind="order_auth_expired",
        anchor="triggered",
        offset=timedelta(0),
        channels=("email", "sms"),
        subject="Your {company_name} booking needs a new payment authorization",
        email_body=(
            "{first_name},\n\n"
            "We're sorry — we weren't able to confirm your trip in time, and your bank has "
            "now released the hold on your card.\n\n"
            "**No money was taken.** The hold has come off your account, and there is "
            "nothing for you to cancel or dispute.\n\n"
            "Your quote {quote_no} is still good and we'd still like to take the trip. To "
            "book it, please authorize again here: {pay_link}\n\n"
            "If anything about your plans has changed, or you'd rather talk it through, "
            "call us at {company_phone} — we'd rather hear from you than lose the booking.\n\n"
            "{company_name}"
        ),
        sms_body=(
            "{first_name}, it's {company_name}. We couldn't confirm your trip in time and "
            "your bank released the hold on your card — no money was taken. Your quote "
            "{quote_no} is still good; you can authorize again here: {pay_link} Or call "
            "us at {company_phone}."
        ),
    ),
    # CLIENT COPY PENDING (APC-27). The message the whole flow has been waiting to send —
    # step 9's "order confirmation". This is the first moment the customer is genuinely
    # booked, so it is the first time we're allowed to use the word.
    "order_confirmed": TouchPointTemplate(
        kind="order_confirmed",
        anchor="triggered",
        offset=timedelta(0),
        channels=("email", "sms"),
        subject="You're booked — {company_name} {quote_no}",
        email_body=(
            "{first_name},\n\n"
            "Good news — we've confirmed your transportation and your booking is set.\n\n"
            "{quote_breakdown}\n\n"
            "Your deposit has now been charged. We'll be in touch before the day with your "
            "final details, and the remaining balance is charged closer to the trip.\n\n"
            "You can review everything here: {quote_link}\n\n"
            "Thank you for choosing {company_name}.\n{company_phone}"
        ),
        sms_body=(
            "{first_name}, it's {company_name}. You're booked — we've confirmed your "
            "transportation for {pickup_date} and charged your deposit. Details: "
            "{quote_link}"
        ),
    ),
    # CLIENT COPY PENDING (APC-27). Built from the confirmation, as the client asked. The
    # hard part is the money: `{payment_status}` says what became of it (a released hold,
    # a refund, nothing ever taken), from the order's own charges, before they go looking
    # for a charge to dispute.
    "order_cancelled": TouchPointTemplate(
        kind="order_cancelled",
        anchor="triggered",
        offset=timedelta(0),
        channels=("email", "sms"),
        subject="We couldn't confirm your {company_name} trip — {quote_no}",
        email_body=(
            "{first_name},\n\n"
            "I'm sorry — after checking availability we aren't able to cover your trip on "
            "{pickup_date}, so we've had to release your booking.\n\n"
            "{payment_status}\n\n"
            "If your plans are flexible on timing or vehicle, we'd genuinely like another "
            "go at it — call us at {company_phone} and we'll see what we can do.\n\n"
            "With apologies,\n{company_name}"
        ),
        sms_body=(
            "{first_name}, it's {company_name}. We're sorry — we couldn't cover your trip "
            "on {pickup_date} and have released the booking. {payment_status} "
            "Call {company_phone} if you'd like us to look at other options."
        ),
    ),
    # DRAFT COPY (go-live fix round, 2026-12-11) until the client signs it off; the rows
    # ship switched off. Money moved while the customer wasn't there to see it: a card
    # charge with no processing receipt of its own (the balance run, Charge card, a restore),
    # a refund from the order console, one trip of a larger order cancelled. The amount, the
    # card and the date come from the event (`TouchPoint.values`); the trip's money sentence
    # from the trip's own cancellation refund (`rules.trip_payment_status`).
    "card_payment_receipt": TouchPointTemplate(
        kind="card_payment_receipt",
        anchor="triggered",
        offset=timedelta(0),
        channels=("email", "sms"),
        subject="Your {company_name} payment — {quote_no}",
        email_body=(
            "{first_name},\n\n"
            "We charged {amount_charged} to your {card_label} on {charged_on} for "
            "{payment_for}. There's nothing you need to do.\n\n"
            "If you have a question about this charge, call us at {company_phone}.\n\n"
            "{company_name}"
        ),
        sms_body=(
            "{first_name}, it's {company_name}. We charged {amount_charged} to your "
            "{card_label} on {charged_on} for {payment_for}. Questions? Call {company_phone}."
        ),
    ),
    "refund_notice": TouchPointTemplate(
        kind="refund_notice",
        anchor="triggered",
        offset=timedelta(0),
        channels=("email", "sms"),
        subject="Your {company_name} refund — {quote_no}",
        email_body=(
            "{first_name},\n\n"
            "We've refunded {amount_refunded} to your {card_label} for reservation "
            "{quote_no}. Please allow 5–10 business days for it to appear on your "
            "statement.\n\n"
            "If you have a question about this refund, call us at {company_phone}.\n\n"
            "{company_name}"
        ),
        sms_body=(
            "{first_name}, it's {company_name}. We've refunded {amount_refunded} to your "
            "{card_label} for reservation {quote_no}. Please allow 5–10 business days for it "
            "to appear on your statement. Questions? Call {company_phone}."
        ),
    ),
    "trip_cancelled_customer": TouchPointTemplate(
        kind="trip_cancelled_customer",
        anchor="triggered",
        offset=timedelta(0),
        channels=("email", "sms"),
        subject="Your trip on {trip_pickup_date} was cancelled — {quote_no}",
        email_body=(
            "{first_name},\n\n"
            "Your trip on {trip_pickup_when} has been cancelled. The rest of your booking "
            "{quote_no} is unchanged.\n\n"
            "{trip_payment_status}\n\n"
            "If you have a question, call us at {company_phone}.\n\n"
            "{company_name}"
        ),
        sms_body=(
            "{first_name}, it's {company_name}. Your trip on {trip_pickup_when} has been "
            "cancelled; the rest of your booking {quote_no} is unchanged. "
            "{trip_payment_status} Questions? Call {company_phone}."
        ),
    ),
    # DRAFT COPY (greeter add-on, 2026-12-12) until the client supplies the wording; the row
    # ships switched off. `{greeter_info}` is the greeter who triggered it, name and mobile
    # (`TouchPoint.values`).
    "greeter_assigned": TouchPointTemplate(
        kind="greeter_assigned",
        anchor="triggered",
        offset=timedelta(0),
        channels=("email", "sms"),
        subject="Your greeter — {quote_no}",
        email_body=(
            "{first_name},\n\n"
            "Your greeter for reservation {quote_no} is {greeter_info}.\n\n"
            "If you have a question, call us at {company_phone}.\n\n"
            "{company_name}"
        ),
        sms_body=(
            "{first_name}, it's {company_name}. Your greeter for reservation {quote_no} is "
            "{greeter_info}. Questions? Call {company_phone}."
        ),
    ),
}


# The thank-you a wedding order gets instead (APC-62). Not a kind of its own — the sender
# swaps it in. Worded for whoever booked, who is often a parent or a planner, not the couple.
THANK_YOU_WEDDING = TouchPointTemplate(
    kind="thank_you",
    anchor="trips_done",
    offset=timedelta(hours=2),
    channels=("sms", "email"),
    subject="Thank you from {company_name}",
    email_body=(
        "{first_name},\n\n"
        "Congratulations on the wedding, and thank you for letting us be part of the day. "
        "We hope everything went the way you planned it.\n\n" + _THANK_YOU_EMAIL_TAIL
    ),
    sms_body=(
        "{first_name}, it's {company_name}. Congratulations on the wedding, and thank you "
        "for letting us be part of the day. " + _THANK_YOU_SMS_TAIL
    ),
)


def _clock(reservation) -> str:
    """The trip's pickup time with its zone's abbreviation, per CLAUDE.md: a customer or
    affiliate outside the trip's own zone must never see a bare clock time and have to guess
    which zone it's in. Blank without a pickup time."""
    pickup_at = reservation.pickup_at
    if pickup_at is None or reservation.pickup_time is None:
        return ""
    return f"{pickup_at:%-I:%M %p} {reservation.pickup_tz_label}".strip()


def _and(items: list[str]) -> str:
    return items[0] if len(items) == 1 else f"{', '.join(items[:-1])} and {items[-1]}"


def day_when(trips: list) -> dict[str, str]:
    """`trip_pickup_when` and `trips_coming_up` for the trips one message covers, all on one
    day (a combined send lists the person's whole day, APC-123): every pickup time, each in
    its own trip's zone, and the sentence in the singular or plural to match. A trip with no
    time drops the "at" clause rather than leave it dangling."""
    first = trips[0].pickup_at if trips else None
    if first is None:
        return {"trip_pickup_when": "", "trips_coming_up": "Your trip is coming up"}
    when = f"{first:%b %-d, %Y}"
    clocks = [c for c in (_clock(t) for t in trips) if c]
    if clocks:
        when = f"{when} at {_and(clocks)}"
    if len(trips) == 1:
        coming_up = f"Your trip on {when} is coming up"
    else:
        coming_up = f"Your trips on {when} are coming up"
    return {"trip_pickup_when": when, "trips_coming_up": coming_up}


def _trip_context(reservation) -> dict[str, str]:
    """Per-trip vars for the reservation-anchored kinds (APC-18-22).

    Always returns every key; blank when there's no reservation or the datum is missing.
    Times render in the trip's own timezone with its abbreviation (CLAUDE.md rules) — never
    the viewer's.
    """
    keys = (
        "trip_ref",
        "trip_pickup_date",
        "trip_pickup_time",
        "trip_pickup_tz",
        "trip_pickup_when",
        "trips_coming_up",
        "trip_routing",
        "trip_passengers",
        "trip_passenger_names",
        "trip_vehicle",
        "trip_sheet",
        "trip_sheet_drivers",
        "contact_on_file",
        "vendor_name",
        "payout",
        "driver_name",
        "driver_cell",
        "vehicle_description",
        "vehicle_number",
    )
    ctx = dict.fromkeys(keys, "")
    if reservation is None:
        return ctx

    ctx["trip_ref"] = reservation.reference
    pickup_at = reservation.pickup_at
    if pickup_at is not None:
        ctx["trip_pickup_date"] = f"{pickup_at:%b %-d, %Y}"
        if reservation.pickup_time is not None:
            ctx["trip_pickup_tz"] = reservation.pickup_tz_label
            ctx["trip_pickup_time"] = _clock(reservation)
    ctx.update(day_when([reservation]))

    # `.stops.all()` (not `.ordered_stops`, which always re-queries — see the repo's
    # `pickup`/`dropoff` gotcha) so a caller that prefetched "reservation__stops" (e.g.
    # `run_touchpoints`) pays no extra query here. `Stop.Meta.ordering` is already
    # sequence, so the prefetched cache comes back in the right order.
    stops = list(reservation.stops.all())
    from apps.reservations.services import route_text

    ctx["trip_routing"] = " → ".join(route_text(stops))
    ctx["trip_passengers"] = str(reservation.passengers)
    ctx["trip_passenger_names"] = reservation.passenger_name_list
    ctx["trip_vehicle"] = (reservation.vehicle.name if reservation.vehicle else "") or (
        reservation.service_type.name if reservation.service_type else ""
    )

    lead = reservation.lead
    contact = lead.contact
    phone = phone_display((contact.phone or "").strip())
    ctx["contact_on_file"] = f"{contact.name} · {phone}".strip(" ·") if contact.name else phone

    from apps.dispatch.selectors import confirmed_assignment

    confirmed = confirmed_assignment(reservation)
    if confirmed is not None:
        if confirmed.vendor_id:
            ctx["vendor_name"] = confirmed.vendor.contact_name or confirmed.vendor.name
        ctx["payout"] = f"${confirmed.payout:,.2f}"
        info = confirmed.driver_info
        if info:
            ctx["driver_name"] = info["name"] or ""
            ctx["driver_cell"] = phone_display(info["cell"])
            ctx["vehicle_description"] = info["vehicle_desc"] or ""
            ctx["vehicle_number"] = info["vehicle_number"] or ""

    from apps.reservations.services import trip_sheet_text

    from . import rules

    ctx["trip_sheet"] = trip_sheet_text(reservation)
    ctx["trip_sheet_drivers"] = rules.driver_sheet(reservation)
    return ctx


def _balance_figure(plan) -> Decimal:
    """`{balance_amount}`: what the balance run will collect while it is still to run (the
    money card's BALANCE figure, `payments.services.scheduled_balance`), what the plan froze
    once it is paid."""
    from apps.payments.models import PaymentPlan
    from apps.payments.services import scheduled_balance

    if plan.balance_status == PaymentPlan.BalanceStatus.PAID:
        return plan.balance_amount
    return scheduled_balance(plan)


def build_context(lead, reservation=None) -> dict[str, str]:
    """Build rendering context from a lead and its relationships.

    All keys are always present; missing values are empty strings. Pass ``reservation``
    for the per-trip kinds (APC-18-22) to fill the ``trip_*`` / driver / affiliate vars.
    """
    contact = lead.contact
    first = (contact.name or "").split(" ")[0] or "there"
    agent = lead.assigned_agent
    agent_first = (
        (agent.get_full_name() or agent.get_username()).split(" ")[0] if agent else "the team"
    )
    reservations = list(lead.reservations.all())
    # The order-level trip is the earliest pickup that still runs (PROC-13): a thank-you must
    # not name a cancelled trip's day, and reordering the quote's lines must not change it.
    # Pickups compare as instants across zones; undated trips go last. When every trip is
    # cancelled (a release or a whole-order cancel), the earliest of them is still the booking.
    live = [r for r in reservations if not r.is_cancelled]
    candidates = live or reservations
    dated = [r for r in candidates if r.pickup_at is not None]
    if dated:
        first_res = min(dated, key=lambda r: r.pickup_at)
    else:
        first_res = candidates[0] if candidates else None
    stops = list(first_res.stops.all()) if first_res else []

    def format_breakdown(r):
        """One line per trip, itemised only when the price is more than a base fare.

        Reads `price_lines()` so this and the quote page describe the money the same way —
        a customer holding both shouldn't have to reconcile them (spec 2026-09-05 §4.3).
        """
        vehicle = r.vehicle.name if r.vehicle else "Vehicle TBD"
        passengers = f"{r.passengers} passengers"
        total = f"${r.line_total:,.2f}"
        if r.pickup_date and r.pickup_time:
            # The clock carries its trip's zone (`_clock`): one order can span zones.
            head = f"{r.pickup_date:%b %-d} · {_clock(r)} · {vehicle} · {passengers} · {total}"
        else:
            head = f"{vehicle} · {passengers} · {total}"
        if not r.has_extras:
            return head
        extras = "\n".join(
            f"    {line.label}: {'-' if line.is_credit else ''}${line.abs_amount:,.2f}"
            for line in r.price_lines()
        )
        return f"{head}\n{extras}"

    def format_greeter(g) -> str:
        """An order's own greeter after the trips, in its own zone, so the lines add up to
        the quote total. Never the person: that is `{greeter_info}`."""
        when = [f"{g.service_date:%b %-d}"] if g.service_date else []
        if g.customer_clock:
            when.append(g.customer_clock)
        label = "Greeter (cancelled)" if g.cancelled_at else "Greeter"
        return " · ".join([*when, label, f"${g.total:,.2f}"])

    breakdown = "\n".join(
        [
            *(format_breakdown(r) for r in reservations),
            *(format_greeter(g) for g in order_greeters_shown(lead)),
        ]
    )
    pickup_date = (
        f"{first_res.pickup_date:%b %-d, %Y}" if first_res and first_res.pickup_date else ""
    )
    pickup_time = _clock(first_res) if first_res else ""
    plan = getattr(lead, "payment", None)
    balance_due = plan.balance_due_date if plan else None
    if balance_due:
        # The stored date floors at the deposit's capture day; once that day has passed the
        # balance goes on the next run, so a message never states a day already gone.
        balance_due = max(balance_due, plan._today())
    return {
        "first_name": first,
        "agent_first": agent_first,
        "company_name": settings.COMPANY_NAME,
        "company_phone": phone_display(settings.COMPANY_PHONE),
        "company_email": settings.COMPANY_EMAIL,
        "pickup_date": pickup_date,
        "pickup_time": pickup_time,
        "pickup_address": stops[0].address if stops else "",
        "dropoff_address": stops[-1].address if len(stops) > 1 else "",
        "quote_no": lead.quote_no,
        "quote_breakdown": breakdown,
        "quote_link": "",  # filled by callers that have request/base-url context
        "pay_link": "",  # filled by the payment_reminder sender
        "review_link": "",  # filled by the review_request sender
        "confirm_link": "",  # filled by the reservation-anchored senders
        "ack_link": "",  # filled by the affiliate-confirmation sender
        "driver_link": "",  # filled by the driver-link sends and the affiliate confirmation
        "balance_amount": f"${_balance_figure(plan):,.2f}" if plan else "",
        "balance_due_date": f"{balance_due:%b %-d, %Y}" if balance_due else "",
        "card_last4": plan.card_last4 if plan else "",
        "payment_status": "",  # filled for a message that uses it (`rules.fill_payment_status`)
        # Filled from the queued row's event values (`TouchPoint.values`).
        **dict.fromkeys(_EVENT_KEYS, ""),
        # Filled for a message that uses it (`rules.fill_trip_payment_status`).
        "trip_payment_status": "",
        **_trip_context(reservation),
        # Filled by a staff click's caller (`sender.send_now`), on its own trigger only.
        **dict.fromkeys(_CLICK_KEYS, ""),
    }


# The values a money event hands over (`fields._EVENT_GROUPS`), kept on its queued row.
_EVENT_KEYS = ("card_label", "amount_charged", "charged_on", "amount_refunded", "greeter_info")


# The values and generated parts a staff click hands over (`fields._GROUPS`, the click
# groups); a test keeps the two in step.
_CLICK_KEYS = (
    "contact_name",
    "quote_total",
    "deposit_pct",
    "deposit_amount",
    "quote_valid_through",
    "quote_summary",
    "button",
    "payment_for",
    "terms_link",
    "receipt_name",
    "receipt_intro",
    "receipt_lines",
    "receipt_explanation",
    "receipt_kind",
    "trip_day",
    "cancelled_trip_sheet",
    "account_name",
    "account_first_name",
    "account_button",
    "role_label",
    "access_level",
    "form_name",
    "wedding_details",
    "resume_button",
    "report_date",
    "report_time",
    "period_start",
    "period_end",
    "orders",
    "booked_orders",
    "window_days",
    "customers",
    "trips",
    "trip_count",
    "asked_count",
    "held_count",
    "reviewed_count",
    "trip_page_ratings",
    "new_complaints",
    "overdue_tasks",
    "tasks",
    "critical_mark",
    "alert_summary",
    "exceptions",
    "critical_note",
    "report_table",
)


# The context's values that read differently by channel: {channel: {field: value}}, laid
# over the context for that channel's wording (`for_channel`); never a placeholder.
BY_CHANNEL = "_by_channel"


def for_channel(ctx: dict, channel: str) -> dict:
    """The context as one channel's wording reads it."""
    own = ctx.get(BY_CHANNEL, {}).get(channel)
    return {**ctx, **own} if own else ctx


def render(text: str, ctx: dict[str, str]) -> str:
    """Render a template with str.format, dropping lines whose fields are all blank.

    A line is omitted only if it has at least one placeholder and every placeholder renders
    to an empty string (after strip). Lines with fixed text only, and blank lines, are kept,
    except that dropping lines from between two blank lines leaves one blank line, not two.
    """
    formatter = string.Formatter()
    kept = []
    dropped = False
    for line in text.split("\n"):
        fields = [f for f in formatter.parse(line) if f[1] is not None]
        rendered = line.format(**ctx)
        if fields and all(not _render_field(f, ctx).strip() for f in fields):
            dropped = True
            continue
        if dropped and not rendered.strip() and kept and not kept[-1].strip():
            dropped = False
            continue
        dropped = False
        kept.append(rendered)
    return "\n".join(kept)


def _render_field(field: tuple, ctx: dict[str, str]) -> str:
    """Render one parsed placeholder (name, conversion, spec) on its own."""
    _, name, spec, conversion = field
    spec_part = f":{spec}" if spec else ""
    conv_part = f"!{conversion}" if conversion else ""
    return ("{" + name + conv_part + spec_part + "}").format(**ctx)
