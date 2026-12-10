"""What the business sold (spec 2026-12-09, Design): the one selector the revenue reports
read, so Sales to date, Sales by month and Sales by year can never disagree.

A sale is a trip on an order that booked (Booked, or Lost because a booked order was
cancelled), not reversed, priced at the figure staff and the customer see for it
(`customers.receipts.customer_total`): the trip's live total, overtime included, or on a
late cancel not yet processed the money kept. A plain cancellation counts nothing. Each
sale falls on the trip's own local pickup date, so no UTC maths happens here."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from decimal import ROUND_HALF_UP, Decimal

from django.urls import reverse

from apps.customers import selectors as customer_selectors
from apps.leads.models import Lead
from apps.reservations.models import Reservation

ZERO = Decimal("0.00")
# Orders whose trips were sold: Booked, or Lost by cancelling a booked order (a trip that
# ran before the cancel was still sold). `booked_total` set says the trip was on it then.
SOLD_STATUSES = (Lead.Status.BOOKED, Lead.Status.LOST)


@dataclass(frozen=True)
class SaleLine:
    trip_id: int
    lead_id: int
    day: date
    amount: Decimal
    customer_key: str
    customer: str
    customer_url: str


def _customer(lead: Lead) -> tuple[str, str, str]:
    """(key, name, url): the company, else the contact."""
    company = lead.contact.company
    if company is not None:
        url = reverse("company_detail", args=[company.pk])
        return f"company-{company.pk}", company.name, url
    contact = lead.contact
    return f"contact-{contact.pk}", contact.name, reverse("contact_detail", args=[contact.pk])


def sold_trips(start: date, end: date):
    """The trips that can be sales, pickup date from `start` to `end` inclusive. Some still
    come to $0 (`sale_lines` drops those)."""
    return (
        Reservation.objects.filter(
            lead__in=Lead.objects.real().filter(status__in=SOLD_STATUSES),
            booked_total__isnull=False,
            pickup_date__gte=start,
            pickup_date__lte=end,
        )
        .exclude(revenue_status=Reservation.RevenueStatus.REVERSED)
        .exclude(trip_status=Reservation.TripStatus.CANCELLED)
        .select_related("lead__contact__company", "review")
        .order_by("pickup_date", "pk")
    )


def sale_lines(start: date, end: date) -> list[SaleLine]:
    """One line per trip sold with a pickup date in the range, at most five queries: the
    trips, and the kept money of any late cancel among them."""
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
    return lines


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
