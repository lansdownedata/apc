"""The Contacts directory's row set, shared by the list and its Excel export (APC-141), and
lifetime value, shared by the directory, the contact page and the company page."""

from decimal import Decimal

from django.db.models import (
    Case,
    DecimalField,
    Exists,
    ExpressionWrapper,
    F,
    OuterRef,
    QuerySet,
    Subquery,
    Sum,
    Value,
    When,
)
from django.db.models.expressions import CombinedExpression
from django.db.models.functions import Coalesce, Round

from apps.leads.models import Lead
from apps.reservations.models import Greeter, Reservation

from .models import Contact


def clean_scope(scope: str | None) -> str:
    """`all`, or `customers` for anything else (the directory's default)."""
    return "all" if scope == "all" else "customers"


def directory(scope: str, q: str) -> QuerySet[Contact]:
    """The contacts the directory lists for `scope` and search `q`. No annotations.

    `customers` keeps contacts with a lead: every stranger who texts the main business
    number becomes a Contact, and a contact with no lead has nothing the directory's
    columns are for. Exists, NOT .filter(leads__isnull=False) — the latter joins the leads
    table and lists a three-quote customer three times. A draft is not a lead yet, so a
    contact with only a draft stays out.
    """
    contacts = Contact.objects.all()
    if clean_scope(scope) != "all":
        contacts = contacts.filter(Exists(Lead.objects.real().filter(contact=OuterRef("pk"))))
    q = (q or "").strip()
    if q:
        # Same matching rule as the booking modal's type-ahead — see ContactManager.search.
        contacts = contacts.filter(pk__in=Contact.objects.search(q).values("pk"))
    return contacts


def lifetime_trips(**lead_filter) -> QuerySet[Reservation]:
    """The trips lifetime value adds up: every trip on a booked order, at its current price,
    unless its money went back (revenue Reversed). `lead_filter` says whose, e.g.
    `lead__contact=contact`."""
    return Reservation.objects.filter(lead__status=Lead.Status.BOOKED, **lead_filter).exclude(
        revenue_status=Reservation.RevenueStatus.REVERSED
    )


def lifetime_greeters(**lead_filter) -> QuerySet[Greeter]:
    """The order-level greeters lifetime value adds beside the trips, on the same rule: on a
    booked order, unless its money went back. A trip-level greeter is inside its trip's
    `price` already."""
    return Greeter.objects.filter(
        reservation__isnull=True, lead__status=Lead.Status.BOOKED, **lead_filter
    ).exclude(revenue_status=Reservation.RevenueStatus.REVERSED)


_MONEY = DecimalField(max_digits=12, decimal_places=2)
# `Greeter.total` in SQL: hourly is rate × hours to the cent (ROUND is half away from zero,
# which is half-up for these non-negative amounts), fixed is the amount.
_GREETER_TOTAL = Case(
    When(
        pricing=Greeter.Pricing.HOURLY,
        then=Round(ExpressionWrapper(F("rate") * F("hours"), output_field=_MONEY), precision=2),
    ),
    default=F("amount"),
    output_field=_MONEY,
)


def lifetime_value(**lead_filter) -> Decimal:
    trips = lifetime_trips(**lead_filter).aggregate(total=Sum("price"))["total"]
    greeters = lifetime_greeters(**lead_filter).aggregate(total=Sum(_GREETER_TOTAL))["total"]
    return (trips or Decimal("0.00")) + (greeters or Decimal("0.00"))


def _per_contact(rows: QuerySet, amount) -> Coalesce:
    sums = rows.order_by().values("lead__contact").annotate(total=Sum(amount)).values("total")
    return Coalesce(Subquery(sums, output_field=_MONEY), Value(Decimal("0.00"), _MONEY))


def lifetime_value_expr() -> CombinedExpression:
    """`lifetime_value` of each contact in a Contact queryset, to annotate it with. One
    subquery each for trips and order greeters, so no other join on the queryset can
    multiply the sum."""
    contact = OuterRef("pk")
    return _per_contact(lifetime_trips(lead__contact=contact), "price") + _per_contact(
        lifetime_greeters(lead__contact=contact), _GREETER_TOTAL
    )
