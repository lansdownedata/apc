"""What the business sold (spec 2026-12-09, Design): the one selector the revenue reports
read, so Sales to date, Sales by month and Sales by year can never disagree.

A sale is a trip on an order that booked (Booked, or Lost because a booked order was
cancelled), not reversed, priced at the figure staff and the customer see for it
(`customers.receipts.customer_total`): the trip's live total, overtime included, or on a
cancellation (or a late cancel not yet processed) the money kept, which is $0 when the
customer got it all back. Each
sale falls on the trip's own local pickup date, so no UTC maths happens here.

An order-level greeter (spec 2026-12-11) is a sale of its own, on its own `service_date` (a
date in its own zone): its total while it is in the order's total (`Lead.quote_total`: live,
or cancelled with its money kept), nothing once refunded (Reversed). A trip-level greeter is
inside its trip's total already, so it is never a line."""

from __future__ import annotations

from bisect import bisect_left, bisect_right
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import date
from decimal import ROUND_HALF_UP, Decimal
from operator import attrgetter

from django.db.models import Exists, OuterRef, Q
from django.urls import reverse

from apps.customers import selectors as customer_selectors
from apps.leads.models import Lead
from apps.reservations.models import Greeter, Reservation

ZERO = Decimal("0.00")
# Orders whose trips were sold: Booked, or Lost by cancelling a booked order (a trip that
# ran before the cancel was still sold). `booked_total` set says the trip was on it then.
SOLD_STATUSES = (Lead.Status.BOOKED, Lead.Status.LOST)


@dataclass(frozen=True)
class SaleLine:
    """A trip sold (`trip_id`), or an order-level greeter sold (`greeter_id`)."""

    trip_id: int | None
    lead_id: int
    day: date
    amount: Decimal
    customer_key: str
    customer: str
    customer_url: str
    greeter_id: int | None = None


def _customer(lead: Lead) -> tuple[str, str, str]:
    """(key, name, url): the company, else the contact."""
    company = lead.contact.company
    if company is not None:
        url = reverse("company_detail", args=[company.pk])
        return f"company-{company.pk}", company.name, url
    contact = lead.contact
    return f"contact-{contact.pk}", contact.name, reverse("contact_detail", args=[contact.pk])


def sold_trips(start: date | None, end: date | None):
    """The trips that can be sales, pickup date from `start` to `end` inclusive (None: no
    bound, but always dated). Some still come to $0 (`sale_lines` drops those)."""
    dates = {"pickup_date__isnull": False}
    if start is not None:
        dates["pickup_date__gte"] = start
    if end is not None:
        dates["pickup_date__lte"] = end
    return (
        Reservation.objects.filter(
            lead__in=Lead.objects.real().filter(status__in=SOLD_STATUSES),
            booked_total__isnull=False,
            **dates,
        )
        .exclude(revenue_status=Reservation.RevenueStatus.REVERSED)
        .select_related("lead__contact__company", "review")
        .order_by("pickup_date", "pk")
    )


def sold_greeters(start: date | None, end: date | None):
    """The order-level greeters that can be sales, `service_date` from `start` to `end`
    inclusive (None: no bound, but always dated), refunded ones left out. On the trips' rule
    (`sold_trips`): a Booked order's, or a Lost one's that booked. A greeter's own
    `booked_total` can't say so (it is 0 when frozen nowhere, as on one added after booking),
    so a Lost order counts as booked when any trip on it carries a booked total."""
    dates = {"service_date__isnull": False}
    if start is not None:
        dates["service_date__gte"] = start
    if end is not None:
        dates["service_date__lte"] = end
    was_booked = Exists(
        Reservation.objects.filter(lead_id=OuterRef("pk"), booked_total__isnull=False)
    )
    sold = Lead.objects.real().filter(
        Q(status=Lead.Status.BOOKED) | Q(was_booked, status=Lead.Status.LOST)
    )
    return (
        Greeter.objects.filter(lead__in=sold, reservation__isnull=True, **dates)
        .exclude(revenue_status=Reservation.RevenueStatus.REVERSED)
        .select_related("lead__contact__company")
        .order_by("service_date", "pk")
    )


# Inside `one_pass()`: every sale, read once, in pickup-date order.
_PASS: ContextVar[dict | None] = ContextVar("reports_sales_pass", default=None)
_DAY = attrgetter("day")


@contextmanager
def one_pass() -> Iterator[None]:
    """Read the sales once for everything inside: a page with several sales cards (the
    dashboard: Sales to date and last year's same dates, the months, the years, the
    affiliates) slices one read instead of reading per card and per comparison.

    The figure is `customer_total`, per trip, in Python: its cent rounding (each part
    rounded half-even, then floored) and the kept money on a cancellation (prepaid money
    allocated across the order's trips) can't be matched exactly in SQL, so the years and
    months are summed from that one read rather than grouped in the database."""
    token = _PASS.set({})
    try:
        yield
    finally:
        _PASS.reset(token)


def sale_lines(start: date, end: date) -> list[SaleLine]:
    """One line per trip sold with a pickup date in the range, and per order-level greeter
    sold with its date in it, in date order. Outside `one_pass()`, at most six queries: the
    trips, the kept money of any cancellation among them, and the order greeters."""
    shared = _PASS.get()
    if shared is None:
        return _read(start, end)
    if "all" not in shared:
        shared["all"] = _read(None, None)
    everything = shared["all"]
    return everything[
        bisect_left(everything, start, key=_DAY) : bisect_right(everything, end, key=_DAY)
    ]


def _read(start: date | None, end: date | None) -> list[SaleLine]:
    """The trips' lines, then the order greeters', merged by day (a trip first on a tie)."""
    trips = list(sold_trips(start, end))
    kept = customer_selectors.kept_amounts(trips)
    lines = []
    for trip in trips:
        amount = customer_selectors.total_for(trip, kept)
        if not amount or amount <= ZERO:
            continue
        key, name, url = _customer(trip.lead)
        lines.append(
            SaleLine(
                trip_id=trip.pk,
                lead_id=trip.lead_id,
                day=trip.pickup_date,
                amount=Decimal(amount),
                customer_key=key,
                customer=name,
                customer_url=url,
            )
        )
    for greeter in sold_greeters(start, end):
        if greeter.total <= ZERO:
            continue
        key, name, url = _customer(greeter.lead)
        lines.append(
            SaleLine(
                trip_id=None,
                greeter_id=greeter.pk,
                lead_id=greeter.lead_id,
                day=greeter.service_date,
                amount=greeter.total,
                customer_key=key,
                customer=name,
                customer_url=url,
            )
        )
    return sorted(lines, key=_DAY)


def trip_count(lines: list[SaleLine]) -> int:
    """How many of `lines` are trips: a greeter's money counts in a total, never as a trip."""
    return sum(1 for line in lines if line.trip_id is not None)


def trip_total(lines: list[SaleLine]) -> Decimal:
    """The trips' money alone: what a per-trip figure divides, so a greeter's money is never
    spread over the trips."""
    return sum((line.amount for line in lines if line.trip_id is not None), ZERO)


def total(lines: list[SaleLine]) -> Decimal:
    return sum((line.amount for line in lines), ZERO)


def change(current: Decimal, prior: Decimal) -> Decimal | None:
    """`current` against `prior` as a percent, one decimal; None with no prior to compare."""
    if not prior or prior <= 0:
        return None
    pct = (Decimal(current) - Decimal(prior)) / Decimal(prior) * 100
    return pct.quantize(Decimal("0.1"), rounding=ROUND_HALF_UP)


def change_text(current: Decimal, prior: Decimal) -> str:
    """ "+12.5%", "−8%", "0%"; "New" when there was nothing before; "" when neither has
    anything."""
    pct = change(current, prior)
    if pct is None:
        return "New" if current and current > 0 else ""
    text = f"{abs(pct):f}".rstrip("0").rstrip(".")
    if pct > 0:
        return f"+{text}%"
    return f"−{text}%" if pct < 0 else "0%"
