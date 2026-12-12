"""The LimoAnywhere trip backfill (APC-146): preview, apply in batches, undo.

Upload reads both exports (`la_parse`), joins them on Conf#, drops cancelled trips, groups
the rest into orders (`la_group`) and works out each name's default match (`la_match`).
Only the joined, trimmed trips are kept on the run (`rows`), with the orders in
`lookups["orders"]` and the decisions in `filters["mapping"]`; nothing else is saved until
staff press Import. `apply_batch` then creates whole orders for about a time budget per
call, so the run page drives it under Heroku's 30 s limit. No network call anywhere: the
trip's timezone comes from its airport, else its coordinates, else its state.

Past orders come in as history (`Lead.imported_history`): closed as paid in LimoAnywhere on
both the customer and the vendor side, and never acted on. Future orders are live booked
orders from the moment of import, with no event message; any time-based message already
past its send time is skipped, never sent late.

A row whose vehicle is mapped to "greeter" is an order-level `Greeter`, not a trip (spec
2026-12-11, "LimoAnywhere import"): on the new order when its group has trips, else attached
to the customer's nearest imported order already in the portal (`_attach_target`).
"""

from __future__ import annotations

import logging
import time
from datetime import date, datetime, timedelta
from datetime import time as clock
from decimal import Decimal
from zoneinfo import ZoneInfo

from django.conf import settings
from django.db import DatabaseError, transaction
from django.db.models import Q
from django.utils import timezone

from apps.addresses.models import Airline, Airport
from apps.audit.children import track_children
from apps.audit.context import audit_context
from apps.contacts.models import Contact
from apps.core.choices import Channel
from apps.core.phone import to_e164
from apps.dispatch.models import Assignment
from apps.dispatch.selectors import CANCELLED_STATUSES
from apps.leads.models import Lead, ServiceType, VehicleType
from apps.payments.models import AffiliatePayable, JournalEntry
from apps.reservations import timezones
from apps.reservations.drafts import FLIGHT_RE
from apps.reservations.models import (
    FlightDirection,
    Greeter,
    Passenger,
    PricingConfig,
    Reservation,
    Stop,
    TripExtra,
)
from apps.vendors.models import Vendor

from . import la_group, la_match, la_parse
from .models import ImportRun
from .services import ALREADY_APPLIED, EXPIRED, NOT_APPLICABLE, ApplyRefused

logger = logging.getLogger(__name__)

SOURCE = "LimoAnywhere"
EXTRA_LABEL = "Trip total (LimoAnywhere)"
BUDGET_SECONDS = 15.0
MAX_TRIPS = 200
LARGEST = 5
ZERO = Decimal("0.00")
SKIPPED_LATE = "Imported from LimoAnywhere after its send time"
NOT_READY = "Some names still need a decision. Choose them above, then import."
NEED_BOTH = "Upload both exports: the trip report and the address report."
NO_ORDER = "No order to attach this greeter to"
NO_HISTORY = "The matching order is closed history, so this greeter can't be added to it."
NOT_SAVED_GREETER = "This greeter couldn't be saved."
# How far from an imported trip of the same customer a greeter row may be to attach to its
# order: the grouping rule's gap (`la_group`), a wedding's own.
ATTACH_DAYS = la_group.GAP_DAYS
WEDDING_ATTACH_DAYS = la_group.WEDDING_GAP_DAYS

# The IANA zone for a US state code; a state split across zones takes its most populous.
STATE_ZONES = {
    "AL": "America/Chicago",
    "AK": "America/Anchorage",
    "AZ": "America/Phoenix",
    "AR": "America/Chicago",
    "CA": "America/Los_Angeles",
    "CO": "America/Denver",
    "CT": "America/New_York",
    "DC": "America/New_York",
    "DE": "America/New_York",
    "FL": "America/New_York",
    "GA": "America/New_York",
    "HI": "Pacific/Honolulu",
    "ID": "America/Boise",
    "IL": "America/Chicago",
    "IN": "America/Indiana/Indianapolis",
    "IA": "America/Chicago",
    "KS": "America/Chicago",
    "KY": "America/New_York",
    "LA": "America/Chicago",
    "ME": "America/New_York",
    "MD": "America/New_York",
    "MA": "America/New_York",
    "MI": "America/Detroit",
    "MN": "America/Chicago",
    "MS": "America/Chicago",
    "MO": "America/Chicago",
    "MT": "America/Denver",
    "NE": "America/Chicago",
    "NV": "America/Los_Angeles",
    "NH": "America/New_York",
    "NJ": "America/New_York",
    "NM": "America/Denver",
    "NY": "America/New_York",
    "NC": "America/New_York",
    "ND": "America/Chicago",
    "OH": "America/New_York",
    "OK": "America/Chicago",
    "OR": "America/Los_Angeles",
    "PA": "America/New_York",
    "PR": "America/Puerto_Rico",
    "RI": "America/New_York",
    "SC": "America/New_York",
    "SD": "America/Chicago",
    "TN": "America/Chicago",
    "TX": "America/Chicago",
    "UT": "America/Denver",
    "VT": "America/New_York",
    "VA": "America/New_York",
    "WA": "America/Los_Angeles",
    "WV": "America/New_York",
    "WI": "America/Chicago",
    "WY": "America/Denver",
}


# ---- places and time -------------------------------------------------------------------


def _airports(trips: list[dict]) -> dict[str, Airport]:
    codes = {end["airport"] for t in trips for end in t["ends"] if end["airport"]}
    codes |= {code for t in trips for end in t["ends"] if (code := _address_code(end))}
    found: dict[str, Airport] = {}
    rows = Airport.objects.filter(is_active=True, serves_ground_transport=True, iata__in=codes)
    # Large airports first, so a code two rows share resolves to the one people fly into.
    for airport in rows.order_by("size", "pk"):
        found.setdefault(airport.iata.upper(), airport)
    return found


def _address_code(end: dict) -> str:
    """ "IAD Washington Dulles International Airport" -> "IAD"."""
    words = end["address"].split(maxsplit=1)
    if len(words) == 2 and len(words[0]) == 3 and words[0].isalpha() and words[0].isupper():
        if "airport" in words[1].casefold():
            return words[0]
    return ""


def end_airport(end: dict, airports: dict[str, Airport]) -> Airport | None:
    return airports.get(end["airport"]) or airports.get(_address_code(end))


def trip_zone(trip: dict, airports: dict[str, Airport]) -> str:
    """The pickup's airport zone, else its coordinates', else its state's, else the app's."""
    pickup = trip["ends"][0]
    airport = end_airport(pickup, airports)
    if airport is not None and airport.timezone:
        return airport.timezone
    if pickup["lat"] and pickup["lng"]:
        found = timezones.timezone_at(pickup["lat"], pickup["lng"])
        if found:
            return found
    return STATE_ZONES.get(pickup["state"], settings.TIME_ZONE)


def is_past(trip: dict, now: datetime | None = None) -> bool:
    """The pickup's date is before today, both in the trip's own zone."""
    today = (now or timezone.now()).astimezone(ZoneInfo(trip["zone"])).date()
    return date.fromisoformat(trip["date"]) < today


# ---- preview ---------------------------------------------------------------------------


def _fail(run: ImportRun, error: str) -> None:
    run.status = ImportRun.Status.FAILED
    run.error = error
    run.save(update_fields=["status", "error", "updated_at"])


def start_preview(run: ImportRun, c_content: bytes, b_content: bytes) -> None:
    """Read both exports into the run's rows, orders and default decisions. A file problem
    fails the run with its sentence."""
    try:
        c_records, c_errors = la_parse.read_c(c_content)
        b_records, b_errors = la_parse.read_b(b_content)
    except la_parse.FileProblem as problem:
        return _fail(run, str(problem))
    trips, errors = la_parse.join(c_records, b_records)
    rows = [e | {"outcome": "error"} for e in c_errors + b_errors + errors]
    airports = _airports(trips)
    existing = _imported([t["conf"] for t in trips])
    candidates = []
    for trip in trips:
        try:
            status = la_match.trip_status(trip["status"])
        except la_parse.RowError as error:
            rows.append(trip | {"outcome": "error", "reason": str(error)})
            continue
        trip["zone"] = trip_zone(trip, airports)
        if trip["conf"] in existing:
            rows.append(trip | {"outcome": "already"})
            continue
        trip["portal_status"] = status
        candidates.append(trip)
    # Grouped with the cancelled trips, as they were booked; cancelled ones then drop out.
    orders = []
    for order in la_group.group(candidates):
        kept = [t for t in order if t["portal_status"] is not None]
        for trip in order:
            if trip["portal_status"] is None:
                rows.append(trip | {"outcome": "cancelled"})
        if kept:
            orders.append(kept)
    order_list = []
    for number, order in enumerate(orders):
        for trip in order:
            rows.append(trip | {"outcome": "new", "order": number})
        order_list.append({"confs": [t["conf"] for t in order], "lead": None})
    run.rows = sorted(rows, key=lambda r: (r.get("row", 0), r.get("conf", "")))
    run.lookups = {"orders": order_list, "created": {"customers": {}, "vendors": {}}}
    run.filters = {"mapping": la_match.default_mapping([t for o in orders for t in o])}
    run.preview_counts = summary(run)
    run.status = ImportRun.Status.PREVIEWED
    run.error = ""
    run.save(update_fields=["rows", "lookups", "filters", "preview_counts", "status", "error"])


def _imported(confs: list[str]) -> set[str]:
    """The Conf#s already in the portal, as a trip or as a greeter."""
    trips = Reservation.objects.filter(la_confirmation__in=confs).values_list(
        "la_confirmation", flat=True
    )
    greeters = Greeter.objects.filter(la_confirmation__in=confs).values_list(
        "la_confirmation", flat=True
    )
    return set(trips) | set(greeters)


def _money(value) -> str:
    return str(Decimal(value).quantize(Decimal("0.01")))


def summary(run: ImportRun, now: datetime | None = None) -> dict:
    """The preview's numbers and the lists staff read before importing. Orders and trips
    count vehicle rows only; greeter rows are counted apart. A group with no trip attaches
    its greeters to orders already there, so each is matched now (`_preview_targets`): one
    with no order is listed in `greeter_errors` and left out of the counts. An order is
    history only when every row on it, its greeters included, is past (`_create_order`)."""
    mapping = run.filters["mapping"]
    by_conf = {r["conf"]: r for r in run.rows if r["outcome"] in ("new", "added")}
    groups = [[by_conf[c] for c in o["confs"] if c in by_conf] for o in run.lookups["orders"]]
    targets = _preview_targets(run, groups, now)
    unmatched = {conf for conf, (order, _reason) in targets.items() if order is None}
    greeter_errors = [
        {
            "row": r.get("row", 0),
            "conf": r["conf"],
            "customer": r["customer"],
            "reason": targets[r["conf"]][1],
        }
        for g in groups
        for r in g
        if r["conf"] in unmatched
    ]
    groups = [[r for r in g if r["conf"] not in unmatched] for g in groups]
    orders = [[t for t in g if not la_match.is_greeter(mapping, t)] for g in groups]
    greeters = [t for g in groups for t in g if la_match.is_greeter(mapping, t)]
    attached = sum(len(g) - len(o) for g, o in zip(groups, orders, strict=True) if not o)
    history = sum(
        1 for g, o in zip(groups, orders, strict=True) if o and all(is_past(t, now) for t in g)
    )
    orders = [o for o in orders if o]
    sizes = [len(o) for o in orders]
    trips = [t for o in orders for t in o]
    rows = trips + greeters
    largest = sorted(orders, key=len, reverse=True)[:LARGEST]
    tally = {
        outcome: sum(1 for r in run.rows if r["outcome"] == outcome)
        for outcome in ("new", "added", "cancelled", "already", "error")
    }
    return {
        "trips": len(trips),
        "orders": len(orders),
        "single": sizes.count(1),
        "two_to_five": sum(1 for s in sizes if 2 <= s <= 5),
        "six_plus": sum(1 for s in sizes if s >= 6),
        "history_orders": history,
        "live_orders": len(orders) - history,
        "past_trips": sum(1 for t in trips if is_past(t, now)),
        "future_trips": sum(1 for t in trips if not is_past(t, now)),
        "greeters": len(greeters),
        "greeters_attached": attached,
        "greeter_errors": greeter_errors,
        "largest": [
            {
                "customer": o[0]["customer"],
                "trips": len(o),
                "first": o[0]["date"],
                "last": o[-1]["date"],
            }
            for o in largest
            if o
        ],
        "unpaid_past": [
            {
                "conf": t["conf"],
                "customer": t["customer"],
                "date": t["date"],
                "status": t["payment_status"],
                "total": t["total"],
            }
            for t in rows
            if is_past(t, now) and t["payment_status"] in ("UNPAID", "BILLED")
        ],
        "pay_no_vendor": [
            {
                "conf": t["conf"],
                "customer": t["customer"],
                "date": t["date"],
                "net_pay": t["net_pay"],
            }
            for t in rows
            if not t["vendor"] and Decimal(t["net_pay"]) > 0
        ],
        "payment_needed": [
            {
                "conf": t["conf"],
                "customer": t["customer"],
                "date": t["date"],
                "status": t["payment_status"],
                "owed": _money(_owed(t)),
                "invoice": t["invoice"],
            }
            for t in rows
            if not is_past(t, now) and _owed(t) > 0
        ],
    } | tally


# ---- money -----------------------------------------------------------------------------


def _owed(trip: dict) -> Decimal:
    """What a future trip still needs paid: none when LimoAnywhere says PAID, else the total
    less what was paid on it."""
    if trip["payment_status"] == "PAID":
        return ZERO
    return max(Decimal(trip["total"]) - Decimal(trip["paid"]), ZERO)


def _paid_outside(trip: dict, past: bool) -> Decimal:
    """A past trip, and a future trip LimoAnywhere has PAID, is paid outside in full; any
    other future trip for what was already paid on it."""
    total = Decimal(trip["total"])
    if past or trip["payment_status"] == "PAID":
        return total
    return min(Decimal(trip["paid"]), total)


# ---- applying --------------------------------------------------------------------------


class _Context:
    """What one apply call resolves once: the mapping's records and the run's creations."""

    def __init__(self, run: ImportRun, now: datetime) -> None:
        self.run = run
        self.now = now
        self.mapping = run.filters["mapping"]
        self.created = run.lookups.setdefault("created", {"customers": {}, "vendors": {}})
        trips = [r for r in run.rows if r["outcome"] == "new"]
        self.airports = _airports(trips)
        codes = {e["airline"] for t in trips for e in t["ends"] if e["airline"]}
        self.airlines = {
            a.iata.upper(): a for a in Airline.objects.filter(is_active=True, iata__in=codes)
        }
        self.vehicles = {str(v.pk): v for v in VehicleType.objects.all()}
        self.services = {str(s.pk): s for s in ServiceType.objects.all()}
        self.ratio = PricingConfig.load().default_cost_ratio_pct
        self.filled: set[int] = set()

    def contact(self, trip: dict) -> Contact:
        key = trip["customer_key"]
        decided = la_match.choice(self.mapping, "customers", trip["customer"])
        if decided and decided != la_match.NEW:
            return Contact.objects.get(pk=decided)
        made = self.created["customers"].get(key)
        if made:
            return Contact.objects.get(pk=made)
        contact = Contact(name=trip["customer"], channel=Channel.LIMOANYWHERE)
        contact.save()
        self.created["customers"][key] = contact.pk
        return contact

    def existing_contact(self, trip: dict) -> int | None:
        """The pk of the contact `trip` maps to when it is already in the portal (picked, or
        made earlier in this run); None when it would be created. Never creates one."""
        decided = la_match.choice(self.mapping, "customers", trip["customer"])
        if decided and decided != la_match.NEW:
            return int(decided)
        return self.created["customers"].get(trip["customer_key"])

    def vendor(self, trip: dict) -> Vendor | None:
        if not trip["vendor"]:
            return None
        decided = la_match.choice(self.mapping, "vendors", trip["vendor"])
        if decided == la_match.NONE or not decided:
            return None
        if decided != la_match.NEW:
            return Vendor.objects.get(pk=decided)
        key = la_parse.norm_name(trip["vendor"])
        made = self.created["vendors"].get(key)
        if made:
            return Vendor.objects.get(pk=made)
        vendor = Vendor(name=trip["vendor"][:200])
        vendor.save()
        self.created["vendors"][key] = vendor.pk
        return vendor


def _aware(day: date, at: clock, zone: str) -> datetime:
    return datetime.combine(day, at, ZoneInfo(zone))


def _fill_contact(ctx: _Context, contact: Contact, trip: dict) -> None:
    """The passenger is the billing contact: give the contact the passenger's email and
    phone where it has none (an email another contact holds is left alone)."""
    if contact.pk in ctx.filled or la_parse.norm_name(trip["passenger"]) != trip["customer_key"]:
        return
    changed = []
    email = trip["passenger_email"].strip().lower()
    if email and not contact.email and "@" in email and len(email) <= 254:
        if not Contact.objects.filter(email__iexact=email).exists():
            contact.email = email
            changed.append("email")
    phone = to_e164(trip["passenger_phone"]) or ""
    if phone and not contact.phone:
        contact.phone = phone
        changed.append("phone")
    if changed:
        contact.save(update_fields=[*changed, "updated_at"])
        ctx.filled.add(contact.pk)


def _stop(ctx: _Context, trip_row: Reservation, end: dict, sequence: int) -> Stop:
    first = sequence == 0
    airport = end_airport(end, ctx.airports)
    airline = ctx.airlines.get(end["airline"]) if airport else None
    flight = end["flight"] if airline and FLIGHT_RE.match(end["flight"] or "") else ""
    return Stop(
        reservation=trip_row,
        sequence=sequence,
        stop_type=Stop.StopType.PICKUP if first else Stop.StopType.DROPOFF,
        address=end["address"],
        name=end["name"],
        latitude=Decimal(end["lat"]) if end["lat"] else None,
        longitude=Decimal(end["lng"]) if end["lng"] else None,
        airport=airport,
        airline=airline,
        flight_number=flight,
        flight_direction=(
            (FlightDirection.ARRIVAL if first else FlightDirection.DEPARTURE) if airport else ""
        ),
    )


def _trip(ctx: _Context, lead: Lead, trip: dict, index: int, past: bool) -> Reservation:
    status = trip["portal_status"]
    if past and status not in la_match.FINAL:
        status = Reservation.TripStatus.DONE
    service = ctx.services.get(la_match.choice(ctx.mapping, "services", trip["service"]))
    vehicle = ctx.vehicles[la_match.choice(ctx.mapping, "vehicles", trip["vehicle"])]
    total = Decimal(trip["total"])
    vendor = ctx.vendor(trip)
    net_pay = Decimal(trip["net_pay"])
    trip_type = la_match.trip_type(trip["service"])
    # LimoAnywhere's Duration as the hourly trip's hours. The rate stays 0, so the price is
    # still only the one extra below; the hours are what the trip line, receipts and the
    # overtime review read. A run previewed before rows carried "hours" has none.
    hours = trip.get("hours") if trip_type == Reservation.TripType.HOURLY else ""
    row = Reservation(
        lead=lead,
        vehicle=vehicle,
        trip_type=trip_type,
        service_type=service,
        pickup_date=date.fromisoformat(trip["date"]),
        pickup_time=clock.fromisoformat(trip["time"]),
        pickup_timezone=trip["zone"],
        passengers=trip["pax"],
        hours=Decimal(hours or 0),
        dropoff_date=date.fromisoformat(trip["drop_date"]) if trip["drop_date"] else None,
        dropoff_time=clock.fromisoformat(trip["drop_time"]) if trip["drop_time"] else None,
        la_confirmation=trip["conf"],
        customer_reference=trip["po"],
        trip_status=status,
        imported_run=ctx.run,
        paid_outside_amount=_paid_outside(trip, past),
        booked_total=total,
        extras_total=total,
        affiliate_cost=net_pay if vendor else ZERO,
        cost_ratio_pct=ctx.ratio,
        sort_order=index,
    )
    row.save()
    if total > 0:
        TripExtra(reservation=row, kind=TripExtra.Kind.OTHER, label=EXTRA_LABEL, amount=total).save(
            skip_refresh=True
        )
    with track_children(row, route=True, passengers=True):
        for sequence, end in enumerate(trip["ends"]):
            _stop(ctx, row, end, sequence).save()
        mobile = to_e164(trip["passenger_phone"]) or ""
        if trip["passenger"] or mobile:
            Passenger(
                reservation=row, name=trip["passenger"], mobile=mobile, is_lead=bool(mobile)
            ).save()
    if vendor is not None:
        assignment = Assignment(
            reservation=row,
            vendor=vendor,
            status=Assignment.Status.CONFIRMED,
            payout=net_pay,
            note="Imported from LimoAnywhere",
            resolved_at=ctx.now,
        )
        assignment.save()
        if past:
            AffiliatePayable(
                assignment=assignment,
                expected_amount=net_pay,
                status=AffiliatePayable.Status.PAID,
                paid_at=_aware(row.pickup_date, clock(0, 0), trip["zone"]),
                paid_method=AffiliatePayable.Method.OTHER,
                paid_reference=SOURCE,
            ).save()
    return row


def _greeter(ctx: _Context, lead: Lead, row: dict, past: bool, paid_outside: Decimal) -> Greeter:
    """An order-level greeter from a greeter row: fixed at the row's total, meeting at its
    date, time and zone, nobody named yet. Its vendor and pay are settled as a trip's are
    (`_trip`): a past one's payable is made paid in LimoAnywhere, a future one's is made
    when its date passes (`payables.ensure_greeter_payables`)."""
    total = Decimal(row["total"])
    vendor = ctx.vendor(row)
    net_pay = Decimal(row["net_pay"])
    greeter = Greeter(
        lead=lead,
        pricing=Greeter.Pricing.FIXED,
        amount=total,
        vendor=vendor,
        pay_amount=net_pay if vendor else ZERO,
        service_date=date.fromisoformat(row["date"]),
        start_time=clock.fromisoformat(row["time"]),
        timezone=row["zone"],
        booked_total=total,
        paid_outside_amount=paid_outside,
        imported_run=ctx.run,
        la_confirmation=row["conf"],
    )
    greeter.save()
    if vendor is not None and past:
        AffiliatePayable(
            greeter=greeter,
            expected_amount=net_pay,
            status=AffiliatePayable.Status.PAID,
            paid_at=_aware(greeter.service_date, clock(0, 0), row["zone"]),
            paid_method=AffiliatePayable.Method.OTHER,
            paid_reference=SOURCE,
        ).save()
    return greeter


def _create_order(ctx: _Context, trips: list[dict], greeters: list[dict]) -> Lead:
    """One order with its trips and greeters, in one savepoint. Each trip and greeter
    carries its own row's LimoAnywhere money; the order's figure is their sum."""
    contact = ctx.contact(trips[0])
    rows = [*trips, *greeters]
    past = [is_past(t, ctx.now) for t in rows]
    outside = sum((_paid_outside(t, p) for t, p in zip(rows, past, strict=True)), ZERO)
    live = [t for t, p in zip(rows, past, strict=True) if not p]
    invoices = list(dict.fromkeys(t["invoice"] for t in live if t["invoice"] and _owed(t) > 0))
    confs = ", ".join(t["conf"] for t in rows)
    lead = Lead(
        contact=contact,
        status=Lead.Status.BOOKED,
        channel=Channel.LIMOANYWHERE,
        notes=f"Imported from LimoAnywhere (Conf. {confs})",
        imported_run=ctx.run,
        imported_history=all(past),
        paid_outside_amount=outside,
        paid_outside_source=SOURCE if outside else "",
        paid_outside_at=ctx.now if outside else None,
        outside_invoice_number=", ".join(invoices)[:64],
        awaiting_billing_account=any(_owed(t) > 0 for t in live),
    )
    lead.save()
    earliest = min(datetime.fromisoformat(t["created"]) for t in rows)
    # `created_at` is never audited; a queryset update keeps the booking time LA recorded.
    Lead.objects.filter(pk=lead.pk).update(
        created_at=earliest.replace(tzinfo=ZoneInfo(settings.TIME_ZONE))
    )
    for index, (trip, was_past) in enumerate(zip(trips, past[: len(trips)], strict=True)):
        _trip(ctx, lead, trip, index, was_past)
        _fill_contact(ctx, contact, trip)
    for row, was_past in zip(greeters, past[len(trips) :], strict=True):
        _greeter(ctx, lead, row, was_past, _paid_outside(row, was_past))
    if not lead.imported_history:
        _skip_late_messages(lead, ctx.now)
    return lead


def _claimants(lead: Lead) -> list:
    """The order's trips and its own greeters in date order (a trip before a greeter at the
    same moment): the order money paid in LimoAnywhere fills them in."""

    def key(row) -> tuple:
        if isinstance(row, Greeter):
            return (row.service_date or date.max, row.start_time or clock.min, 1, row.pk)
        return (row.pickup_date or date.max, row.pickup_time or clock.min, 0, row.pk)

    rows = [*lead.reservations.all(), *lead.greeters.filter(reservation__isnull=True)]
    return sorted(rows, key=key)


def set_paid_outside(lead: Lead, amount: Decimal) -> None:
    """Correct what an order paid in LimoAnywhere: the order's figure, and each trip's and
    order greeter's share of it, filled in date order up to each one's booked total. Every
    row is saved, so the change is audited."""
    lead.paid_outside_amount = amount
    lead.paid_outside_source = SOURCE if amount else ""
    lead.paid_outside_at = timezone.now() if amount else None
    lead.save(
        update_fields=[
            "paid_outside_amount",
            "paid_outside_source",
            "paid_outside_at",
            "updated_at",
        ]
    )
    left = amount
    for row in _claimants(lead):
        share = min(left, Decimal(row.booked_total or 0))
        left -= share
        if row.paid_outside_amount != share:
            row.paid_outside_amount = share
            row.save(update_fields=["paid_outside_amount", "updated_at"])


def _skip_late_messages(lead: Lead, now: datetime) -> None:
    """A live order runs its time-based messages from now on: those whose moment has passed
    are skipped, never sent late. No event message fires on import."""
    from apps.messaging import events
    from apps.messaging.models import TouchPoint

    # Made even with the master switch off, so a later reschedule finds them closed rather
    # than making them afresh and sending them late.
    events.schedule_dates(lead, send_inline=False, master=True)
    TouchPoint.objects.filter(
        lead=lead, status=TouchPoint.Status.SCHEDULED, scheduled_for__lte=now
    ).update(status=TouchPoint.Status.SKIPPED, error=SKIPPED_LATE)


ANOTHER_RUNNING = "Another LimoAnywhere import is running. Let it finish, then import this one."


def _lock_la_runs(run_pk: int) -> ImportRun:
    """Lock every LimoAnywhere run, always in the same order, and return `run_pk`'s. Two
    runs of the same files can then never create orders at the same moment: the second
    waits, and then finds the Conf#s the first made."""
    runs = list(
        ImportRun.objects.select_for_update()
        .filter(screen=ImportRun.Screen.LA_TRIPS)
        .order_by("pk")
        .only("pk")
    )
    if not any(r.pk == run_pk for r in runs):
        runs.append(ImportRun.objects.select_for_update().get(pk=run_pk))
    return ImportRun.objects.get(pk=run_pk)


def _another_busy(run: ImportRun) -> bool:
    busy = (ImportRun.Status.APPLYING, ImportRun.Status.UNDOING)
    return (
        ImportRun.objects.filter(screen=ImportRun.Screen.LA_TRIPS, status__in=busy)
        .exclude(pk=run.pk)
        .exists()
    )


def apply_batch(
    run_pk: int, *, user, budget: float = BUDGET_SECONDS, max_trips: int = MAX_TRIPS
) -> dict:
    """Create whole orders for about `budget` seconds and at most `max_trips` trips (at least
    one order per call). Each call holds the run's row lock, so a second tab waits and then
    finds the orders made. Every write is credited to `user` under cid "import-<run id>"."""
    started = time.monotonic()
    with transaction.atomic():
        run = _lock_la_runs(run_pk)
        if run.screen != ImportRun.Screen.LA_TRIPS:
            raise ApplyRefused(NOT_APPLICABLE)
        if run.status == ImportRun.Status.PREVIEWED and _another_busy(run):
            raise ApplyRefused(ANOTHER_RUNNING)
        if run.status == ImportRun.Status.APPLIED:
            raise ApplyRefused(ALREADY_APPLIED)
        if run.status not in (ImportRun.Status.PREVIEWED, ImportRun.Status.APPLYING):
            raise ApplyRefused(NOT_APPLICABLE)
        if run.status == ImportRun.Status.PREVIEWED:
            if run.is_expired:
                raise ApplyRefused(EXPIRED)
            if la_match.unresolved(run.filters["mapping"]):
                raise ApplyRefused(NOT_READY)
            run.status = ImportRun.Status.APPLYING
            run.applied_by = user
        ctx = _Context(run, timezone.now())
        rows = {r["conf"]: r for r in run.rows if r["outcome"] == "new"}
        done = 0
        # Groups with a trip first, so a greeter can attach to an order this run makes.
        ordered = sorted(run.lookups["orders"], key=lambda o: not _has_trip(ctx, o, rows))
        with audit_context(actor=user, source=f"import: {run.filename}", cid=f"import-{run.pk}"):
            for order in ordered:
                if order["lead"] is not None or order.get("failed"):
                    continue
                trips = [rows[c] for c in order["confs"] if c in rows]
                if done and (done + len(trips) > max_trips or time.monotonic() - started >= budget):
                    break
                _apply_order(ctx, order, trips)
                done += len(trips) or 1
        remaining = sum(
            1 for o in run.lookups["orders"] if o["lead"] is None and not o.get("failed")
        )
        if remaining == 0:
            run.status = ImportRun.Status.APPLIED
            run.applied_at = timezone.now()
            run.counts = summary(run, ctx.now) | {
                "orders_created": sum(
                    1 for o in run.lookups["orders"] if o["lead"] and not o.get("attached")
                ),
                "contacts_created": len(ctx.created["customers"]),
                "vendors_created": len(ctx.created["vendors"]),
            }
        run.save(
            update_fields=[
                "rows",
                "lookups",
                "counts",
                "status",
                "applied_by",
                "applied_at",
                "updated_at",
            ]
        )
    added = sum(1 for r in run.rows if r["outcome"] == "added")
    return {"done": remaining == 0, "applied": added, "remaining": remaining}


def _has_trip(ctx: _Context, order: dict, rows: dict) -> bool:
    return any(c in rows and not la_match.is_greeter(ctx.mapping, rows[c]) for c in order["confs"])


def _apply_order(ctx: _Context, order: dict, trips: list[dict]) -> None:
    """One order, or its trips marked as errors; Conf#s that reached the portal since the
    preview are skipped, never doubled. A group left with only greeters attaches them to
    orders already in the portal (`_attach_greeters`)."""
    already = _imported([t["conf"] for t in trips])
    for trip in trips:
        if trip["conf"] in already:
            trip["outcome"] = "already"
    rows = [t for t in trips if t["outcome"] == "new"]
    if not rows:
        order["failed"] = True
        return
    greeters = [t for t in rows if la_match.is_greeter(ctx.mapping, t)]
    trips = [t for t in rows if not la_match.is_greeter(ctx.mapping, t)]
    if not trips:
        _attach_greeters(ctx, order, greeters)
        return
    before = {kind: dict(made) for kind, made in ctx.created.items()}
    try:
        with transaction.atomic():
            lead = _create_order(ctx, trips, greeters)
    except (DatabaseError, Contact.DoesNotExist, Vendor.DoesNotExist, KeyError):
        logger.exception("LimoAnywhere import: order %s could not be saved", order["confs"])
        # A contact or vendor made inside the rolled-back savepoint no longer exists.
        ctx.created.update(before)
        order["failed"] = True
        for trip in rows:
            trip.update(outcome="error", reason="This order couldn't be saved.")
        return
    order["lead"] = lead.pk
    for trip in rows:
        trip["outcome"] = "added"


def _reach(row: dict) -> int:
    wedding = row["service"].strip().casefold() == la_group.WEDDING
    return WEDDING_ATTACH_DAYS if wedding else ATTACH_DAYS


def _db_candidates(contact_ids, rows: list[dict]) -> dict:
    """{contact pk: [candidate]}: the booked orders' live imported trips near `rows`, each as
    a candidate `_pick` reads (its day, real moment, order pk, history flag, tie-break)."""
    if not rows or not contact_ids:
        return {}
    days = [date.fromisoformat(r["date"]) for r in rows]
    reach = timedelta(days=WEDDING_ATTACH_DAYS)
    trips = (
        Reservation.objects.filter(
            lead__in=Lead.objects.real().filter(
                contact_id__in=contact_ids, status=Lead.Status.BOOKED
            ),
            pickup_date__range=(min(days) - reach, max(days) + reach),
        )
        .exclude(la_confirmation="")
        .exclude(trip_status__in=CANCELLED_STATUSES)
        .select_related("lead")
    )
    out: dict = {}
    for trip in trips:
        out.setdefault(trip.lead.contact_id, []).append(
            {
                "day": trip.pickup_date,
                "at": _aware(trip.pickup_date, trip.pickup_time or clock.min, trip.pickup_timezone),
                "order": trip.lead_id,
                "history": trip.lead.imported_history,
                "tie": (0, trip.pk),
            }
        )
    return out


def _pick(row: dict, candidates: list[dict], now: datetime | None) -> tuple[object, str]:
    """(the order a greeter-only row attaches to, "") or (None, why not): the candidate trip
    nearest the row's pickup, within 2 days (7 for a wedding), nearest day, then nearest
    real moment (each in its own zone), then the order made first. A future row never goes
    to a closed history order."""
    day = date.fromisoformat(row["date"])
    at = _aware(day, clock.fromisoformat(row["time"]), row["zone"])
    near = [c for c in candidates if abs((c["day"] - day).days) <= _reach(row)]
    if not near:
        return None, NO_ORDER
    best = min(near, key=lambda c: (abs((c["day"] - day).days), abs(c["at"] - at), c["tie"]))
    if best["history"] and not is_past(row, now):
        return None, NO_HISTORY
    return best["order"], ""


def _preview_targets(run: ImportRun, groups: list[list[dict]], now: datetime | None) -> dict:
    """{conf: (order, reason)} for the new greeter rows of groups with no trip, read before
    Import: against the orders in the portal and the orders this run will make (with the
    customer as the mapping decides it). Apply decides again, against what is saved."""
    mapping = run.filters["mapping"]

    def who(row: dict):
        decided = la_match.choice(mapping, "customers", row["customer"])
        if decided == la_match.NEW:
            return ("new", row["customer_key"])
        return ("pk", int(decided)) if decided else None

    def greeter(row: dict) -> bool:
        return la_match.is_greeter(mapping, row)

    lonely = [
        r for g in groups if not any(not greeter(t) for t in g) for r in g if r["outcome"] == "new"
    ]
    if not lonely:
        return {}
    candidates: dict = {}
    pks = {w[1] for r in lonely if (w := who(r)) and w[0] == "pk"}
    for contact_id, found in _db_candidates(pks, lonely).items():
        candidates[("pk", contact_id)] = found
    for index, group in enumerate(groups):
        trips = [t for t in group if not greeter(t) and t["outcome"] == "new"]
        if not trips:
            continue
        rows = [t for t in group if t["outcome"] == "new"]
        history = all(is_past(t, now) for t in rows)
        for position, trip in enumerate(trips):
            candidates.setdefault(who(trips[0]), []).append(
                {
                    "day": date.fromisoformat(trip["date"]),
                    "at": _aware(
                        date.fromisoformat(trip["date"]),
                        clock.fromisoformat(trip["time"]),
                        trip["zone"],
                    ),
                    "order": ("run", index),
                    "history": history,
                    "tie": (1, index, position),
                }
            )
    out = {}
    for row in lonely:
        identity = who(row)
        if identity is None:
            continue
        out[row["conf"]] = _pick(row, candidates.get(identity, []), now)
    return out


def _attach_target(contact_id: int, row: dict, now: datetime) -> tuple[int | None, str]:
    """(the pk of the order a greeter-only row attaches to, "") or (None, why not)."""
    found = _db_candidates([contact_id], [row]).get(contact_id, [])
    return _pick(row, found, now)


def _claimant_key(row) -> str:
    return f"g{row.pk}" if isinstance(row, Greeter) else f"r{row.pk}"


def _snapshot(run: ImportRun, lead: Lead) -> dict:
    """The order as it stood before `run` first attached to it: its LimoAnywhere figure,
    each trip's and greeter's share, and its billing flags before any run attached to it
    (`base`, carried from an earlier attaching run still on it)."""
    earlier = (
        Greeter.objects.filter(lead=lead, imported_run__isnull=False)
        .exclude(imported_run=lead.imported_run)
        .exclude(imported_run=run)
        .order_by("imported_run_id")
        .values_list("imported_run_id", flat=True)
        .first()
    )
    base = None
    if earlier is not None:
        prior = ImportRun.objects.get(pk=earlier).lookups.get("attached", {})
        base = prior.get("orders", {}).get(str(lead.pk), {}).get("base")
    return {
        "base": base
        or {"awaiting": lead.awaiting_billing_account, "invoice": lead.outside_invoice_number},
        "figure": str(lead.paid_outside_amount),
        "shares": {_claimant_key(r): str(r.paid_outside_amount) for r in _claimants(lead)},
    }


def _attach(ctx: _Context, row: dict) -> tuple[Lead, Greeter, dict, dict] | str:
    """Attach one greeter row to its order: the greeter, the row's LimoAnywhere money added
    to the order's figure and spread again, and the order waiting on a billing account when
    the row is still owed. Returns (order, greeter, what Undo needs of the greeter, the
    order before), or the reason it can't attach."""
    contact_id = ctx.existing_contact(row)
    if not contact_id:
        return NO_ORDER
    lead_id, reason = _attach_target(contact_id, row, ctx.now)
    if lead_id is None:
        return reason
    lead = Lead.objects.select_for_update().get(pk=lead_id)
    before = _snapshot(ctx.run, lead)
    past = is_past(row, ctx.now)
    paid = _paid_outside(row, past)
    owed = not past and _owed(row) > 0
    greeter = _greeter(ctx, lead, row, past, ZERO)
    if owed:
        invoices = [i for i in lead.outside_invoice_number.split(", ") if i]
        if row["invoice"] and row["invoice"] not in invoices:
            invoices.append(row["invoice"])
        lead.awaiting_billing_account = True
        lead.outside_invoice_number = ", ".join(invoices)[:64]
        lead.save(
            update_fields=["awaiting_billing_account", "outside_invoice_number", "updated_at"]
        )
    set_paid_outside(lead, lead.paid_outside_amount + paid)
    kept = {
        "lead": lead.pk,
        "paid": str(paid),
        "owed": owed,
        "invoice": row["invoice"] if owed else "",
    }
    return lead, greeter, kept, before


def _attach_greeters(ctx: _Context, order: dict, rows: list[dict]) -> None:
    """A group with no trip: each greeter row attaches to the order `_attach_target` finds,
    or is a row error. The run keeps, for Undo (`_detach_greeters`), what each greeter
    added and each order as it stood before the run first attached to it."""
    attached = ctx.run.lookups.setdefault("attached", {"greeters": {}, "orders": {}})
    order["attached"] = True
    for row in rows:
        before = {kind: dict(made) for kind, made in ctx.created.items()}
        try:
            with transaction.atomic():
                done = _attach(ctx, row)
        except (DatabaseError, Vendor.DoesNotExist, KeyError):
            logger.exception("LimoAnywhere import: greeter %s could not be saved", row["conf"])
            ctx.created.update(before)
            row.update(outcome="error", reason=NOT_SAVED_GREETER)
            continue
        if isinstance(done, str):
            row.update(outcome="error", reason=done)
            continue
        lead, greeter, kept, snapshot = done
        attached["greeters"][str(greeter.pk)] = kept
        attached["orders"].setdefault(str(lead.pk), snapshot)
        row.update(outcome="added", lead=lead.pk)
        order["lead"] = order["lead"] or lead.pk
    if order["lead"] is None:
        order["failed"] = True


# ---- undo ------------------------------------------------------------------------------

UNDO_NOT_APPLIED = "Only an import that ran can be undone."
UNDO_PAID = "An order from this import has a payment, so it can't be undone."
UNDO_INVOICED = "A trip or greeter from this import is on an invoice, so it can't be undone."
UNDO_PROCESSED = "A trip from this import has been processed, so it can't be undone."
UNDO_MESSAGED = "A message went out for an order from this import, so it can't be undone."
UNDO_CHANGED = "An order from this import was changed since, so it can't be undone."
UNDO_ATTACHED_PAID = "An order this import added a greeter to has a payment, so it can't be undone."
UNDO_LATER_IMPORT = "Undo the later import first."
UNDO_CHANGED_BY_HAND = (
    "This order was changed after this import, so the import can't be undone. "
    "Cancel the greeter on the order instead."
)
UNDO_GREETER_CHANGED = "A greeter from this import was changed since, so it can't be undone."
UNDO_GREETER_BOOKED = "A greeter from this import has its revenue booked, so it can't be undone."
UNDO_GREETER_BILLED = "A greeter from this import is on a vendor bill, so it can't be undone."


def _la_cids() -> list[str]:
    """Every LimoAnywhere run's audit id. A run only ever writes to another run's orders by
    attaching greeters (or taking them off), so those writes are never a change to refuse."""
    runs = ImportRun.objects.filter(screen=ImportRun.Screen.LA_TRIPS).values_list("pk", flat=True)
    return [f"import-{pk}" for pk in runs]


def _attached(run: ImportRun, lead_ids: list[int]):
    """The greeters `run` attached to orders another run made."""
    return Greeter.objects.filter(imported_run=run).exclude(lead_id__in=lead_ids)


def _attached_orders(run: ImportRun, lead_ids: list[int]) -> list[Lead]:
    """The orders `run` attached greeters to that still exist (not its own), locked."""
    snapshots = run.lookups.get("attached", {}).get("orders", {})
    return list(
        Lead.objects.select_for_update()
        .filter(pk__in=[int(pk) for pk in snapshots])
        .exclude(pk__in=lead_ids)
        .order_by("pk")
    )


def _claimants_refusal(run: ImportRun, lead: Lead) -> str:
    """Undo only ever puts an order back exactly as it was, so its trips and greeters must
    be the ones it had then plus this run's. Extra greeters that all come from later LA
    imports still applied: undo those first. Anything else added, removed or replaced: the
    order was changed by hand and this run can't come off it."""
    attached = run.lookups["attached"]
    expected = set(attached["orders"][str(lead.pk)]["shares"])
    expected |= {f"g{pk}" for pk, kept in attached["greeters"].items() if kept["lead"] == lead.pk}
    now = {_claimant_key(r) for r in _claimants(lead)}
    extra, missing = now - expected, expected - now
    if not extra and not missing:
        return ""
    later = (
        Greeter.objects.filter(
            pk__in=[int(key[1:]) for key in extra if key.startswith("g")],
            imported_run__isnull=False,
            imported_run__screen=ImportRun.Screen.LA_TRIPS,
            imported_run__status__in=(ImportRun.Status.APPLIED, ImportRun.Status.APPLYING),
        )
        .exclude(imported_run=run)
        .count()
    )
    if not missing and later == len(extra):
        return UNDO_LATER_IMPORT
    return UNDO_CHANGED_BY_HAND


def _attach_refusal(run: ImportRun, lead_ids: list[int]) -> str:
    """Why the greeters `run` attached to other orders can't come off again: their order
    took a payment (it may have paid for them); its trips and greeters are no longer the
    ones it had plus this run's (`_claimants_refusal`), so its LimoAnywhere shares can't go
    back exactly; they or the order's figure changed since; their revenue was booked; or
    one has a vendor bill of its own beyond the one the import closed as paid. The orders
    are locked first, so the checks and the detach that follows read the same rows."""
    from django.contrib.contenttypes.models import ContentType

    from apps.audit.models import AuditEntry
    from apps.payments.models import Charge, PaymentPlan

    orders = _attached_orders(run, lead_ids)
    if not orders:
        return ""
    order_ids = [lead.pk for lead in orders]
    greeters = _attached(run, lead_ids)
    greeter_ids = list(greeters.values_list("pk", flat=True))
    if (
        PaymentPlan.objects.filter(lead_id__in=order_ids).exists()
        or Charge.objects.filter(reservation__lead_id__in=order_ids).exists()
    ):
        return UNDO_ATTACHED_PAID
    for lead in orders:
        refusal = _claimants_refusal(run, lead)
        if refusal:
            return refusal
    others = AuditEntry.objects.exclude(cid__in=_la_cids())
    if (
        others.filter(
            content_type=ContentType.objects.get_for_model(Greeter), object_id__in=greeter_ids
        ).exists()
        or others.filter(
            content_type=ContentType.objects.get_for_model(Lead),
            object_id__in=order_ids,
            changes__has_key="paid_outside_amount",
            timestamp__gte=run.applied_at or run.created_at,
        ).exists()
    ):
        return UNDO_GREETER_CHANGED
    booked = greeters.exclude(revenue_status=Reservation.RevenueStatus.DEFERRED)
    if booked.exists() or JournalEntry.objects.filter(greeter_id__in=greeter_ids).exists():
        return UNDO_GREETER_BOOKED
    bills = AffiliatePayable.objects.filter(greeter_id__in=greeter_ids).exclude(
        status=AffiliatePayable.Status.PAID, paid_reference=SOURCE
    )
    if bills.exists():
        return UNDO_GREETER_BILLED
    return ""


def _undo_refusal(run: ImportRun, lead_ids: list[int], trip_ids: list[int]) -> str:
    from apps.audit.models import AuditEntry
    from apps.billing.models import InvoiceLine
    from apps.messaging.models import TouchPoint
    from apps.payments.models import Charge, PaymentPlan
    from apps.reservations.models import TripReview

    if (
        PaymentPlan.objects.filter(lead_id__in=lead_ids).exists()
        or Charge.objects.filter(reservation_id__in=trip_ids).exists()
    ):
        return UNDO_PAID
    # Its trips, its orders' greeters, and the greeters it attached to other orders.
    if InvoiceLine.objects.filter(
        Q(reservation_id__in=trip_ids)
        | Q(greeter__lead_id__in=lead_ids)
        | Q(greeter__imported_run=run)
    ).exists():
        return UNDO_INVOICED
    if TripReview.objects.filter(reservation_id__in=trip_ids, processed_at__isnull=False).exists():
        return UNDO_PROCESSED
    if TouchPoint.objects.filter(
        lead_id__in=lead_ids, status__in=(TouchPoint.Status.SENT, TouchPoint.Status.FAILED)
    ).exists():
        return UNDO_MESSAGED
    added = Reservation.objects.filter(lead_id__in=lead_ids).exclude(imported_run=run)
    # A later run's greeters attached to these orders go with them (`_la_cids`).
    outside = AuditEntry.objects.filter(order_id__in=lead_ids).exclude(cid__in=_la_cids())
    if added.exists() or outside.exists():
        return UNDO_CHANGED
    # An undo that stopped part way has already taken its greeters off other orders.
    if run.status == ImportRun.Status.UNDOING:
        return ""
    return _attach_refusal(run, lead_ids)


UNDO_ORDERS_PER_STEP = 25


def _unused(obj, ignore: tuple = ()) -> bool:
    """Nothing else points at `obj`: deleting it would take, empty or block nothing but the
    `ignore` models' rows (a contact's own phone row, made with it)."""
    from django.db import router
    from django.db.models.deletion import Collector, ProtectedError, RestrictedError

    collector = Collector(using=router.db_for_write(type(obj)))
    try:
        collector.collect([obj])
    except (ProtectedError, RestrictedError):
        return False
    # Rows another table would have emptied (SET_NULL): querysets, possibly empty.
    for batches in collector.field_updates.values():
        for rows in batches:
            if rows.exists() if hasattr(rows, "exists") else rows:
                return False
    skip = (type(obj), *ignore)
    if any(instances for model, instances in collector.data.items() if model not in skip):
        return False
    return not any(qs.exists() for qs in collector.fast_deletes if qs.model not in skip)


def _delete_orders(lead_ids: list[int]) -> None:
    trip_ids = list(Reservation.objects.filter(lead_id__in=lead_ids).values_list("pk", flat=True))
    # Queryset deletes send each row's delete signal, so every one is logged.
    AffiliatePayable.objects.filter(assignment__reservation_id__in=trip_ids).delete()
    AffiliatePayable.objects.filter(greeter__lead_id__in=lead_ids).delete()
    Assignment.objects.filter(reservation_id__in=trip_ids).delete()
    Lead.objects.filter(pk__in=lead_ids).delete()


def _put_back(lead: Lead, snapshot: dict) -> None:
    """The order's LimoAnywhere money exactly as it stood before the run attached to it: its
    figure and each trip's and greeter's share. `_attach_refusal` has made sure its trips
    and greeters are the ones it had then."""
    rows = _claimants(lead)
    shares = snapshot["shares"]
    figure = Decimal(snapshot["figure"])
    lead.paid_outside_amount = figure
    lead.paid_outside_source = SOURCE if figure else ""
    lead.paid_outside_at = timezone.now() if figure else None
    lead.save(
        update_fields=[
            "paid_outside_amount",
            "paid_outside_source",
            "paid_outside_at",
            "updated_at",
        ]
    )
    for row in rows:
        share = Decimal(shares[_claimant_key(row)])
        if row.paid_outside_amount != share:
            row.paid_outside_amount = share
            row.save(update_fields=["paid_outside_amount", "updated_at"])


def _billing_flags(lead: Lead, base: dict) -> None:
    """Waiting on a billing account, and the LimoAnywhere invoice numbers, from what still
    owes on the order: its flags before any run attached to it, and each greeter an
    attaching run left on it that was still owed in LimoAnywhere. An order billed to an
    account since keeps its flags: they are the account's now."""
    if lead.on_account:
        return
    awaiting = base["awaiting"]
    invoices = [i for i in base["invoice"].split(", ") if i]
    greeters = (
        Greeter.objects.filter(lead=lead, imported_run__isnull=False)
        .exclude(imported_run=lead.imported_run)
        .exclude(revenue_status=Reservation.RevenueStatus.REVERSED)
        .select_related("imported_run")
        .order_by("pk")
    )
    for greeter in greeters:
        kept = greeter.imported_run.lookups.get("attached", {}).get("greeters", {})
        kept = kept.get(str(greeter.pk), {})
        if kept.get("owed"):
            awaiting = True
            if kept["invoice"] and kept["invoice"] not in invoices:
                invoices.append(kept["invoice"])
    lead.awaiting_billing_account = awaiting
    lead.outside_invoice_number = ", ".join(invoices)[:64]
    lead.save(update_fields=["awaiting_billing_account", "outside_invoice_number", "updated_at"])


def _detach_greeters(run: ImportRun, lead_ids: list[int]) -> None:
    """Take the greeters `run` attached to other orders off them: each greeter (and the
    payable the import closed as paid) goes, its order's LimoAnywhere money goes back as it
    was (`_put_back`), and its billing flags follow what still owes (`_billing_flags`)."""
    orders = _attached_orders(run, lead_ids)
    if not orders:
        return
    attached = run.lookups["attached"]
    for greeter in _attached(run, lead_ids):
        AffiliatePayable.objects.filter(greeter=greeter).delete()
        greeter.delete()
    for lead in orders:
        snapshot = attached["orders"][str(lead.pk)]
        _put_back(lead, snapshot)
        _billing_flags(lead, snapshot["base"])


def _delete_created(run: ImportRun) -> None:
    """The contacts and vendors the run made, where nothing else has come to use them."""
    from apps.contacts.models import ContactPhone

    created = run.lookups.get("created", {})
    for contact in Contact.objects.filter(pk__in=created.get("customers", {}).values()):
        if _unused(contact, ignore=(ContactPhone,)):
            contact.delete()
    for vendor in Vendor.objects.filter(pk__in=created.get("vendors", {}).values()):
        if _unused(vendor):
            vendor.delete()


def undo_batch(run_pk: int, *, user, budget: float = BUDGET_SECONDS, max_orders: int = 400) -> dict:
    """Delete the run's orders (with their trips, greeters, coverage and vendor payables) for
    about `budget` seconds, at least one step per call; the page calls it until done. The
    first call takes off the greeters the run attached to other orders (`_detach_greeters`).
    The last call deletes the contacts and vendors the run made that nothing else uses.
    Refused (ApplyRefused, with the reason) while any order left took a payment, an
    invoice, processing, a message, or a change made outside the import, or an attached
    greeter was changed, booked or billed since."""
    started = time.monotonic()
    with transaction.atomic():
        run = _lock_la_runs(run_pk)
        if run.screen != ImportRun.Screen.LA_TRIPS or run.status not in (
            ImportRun.Status.APPLIED,
            ImportRun.Status.APPLYING,
            ImportRun.Status.UNDOING,
        ):
            raise ApplyRefused(UNDO_NOT_APPLIED)
        lead_ids = list(
            Lead.objects.filter(imported_run=run).order_by("pk").values_list("pk", flat=True)
        )
        trip_ids = list(
            Reservation.objects.filter(lead_id__in=lead_ids).values_list("pk", flat=True)
        )
        refusal = _undo_refusal(run, lead_ids, trip_ids)
        if refusal:
            raise ApplyRefused(refusal)
        resuming = run.status == ImportRun.Status.UNDOING
        run.status = ImportRun.Status.UNDOING
        done = 0
        with audit_context(
            actor=user, source=f"undo import: {run.filename}", cid=f"import-{run.pk}"
        ):
            if not resuming:
                _detach_greeters(run, lead_ids)
            while lead_ids and done < max_orders:
                if done and time.monotonic() - started >= budget:
                    break
                step = lead_ids[: min(UNDO_ORDERS_PER_STEP, max_orders - done)]
                _delete_orders(step)
                lead_ids = lead_ids[len(step) :]
                done += len(step)
            if not lead_ids:
                _delete_created(run)
                run.status = ImportRun.Status.UNDONE
                run.counts = run.counts | {
                    "undone_at": timezone.now().isoformat(),
                    "undone_by": user.pk,
                }
        run.save(update_fields=["status", "counts", "updated_at"])
    return {"done": not lead_ids, "applied": done, "remaining": len(lead_ids)}


def undo(run_pk: int, *, user) -> None:
    """The whole undo in one go (tests, the shell); the page steps through `undo_batch`."""
    while not undo_batch(run_pk, user=user)["done"]:
        pass
