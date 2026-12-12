"""The Contacts directory's row set, shared by the list and its Excel export (APC-141), and
lifetime value, shared by the directory, the contact page and the company page."""

from decimal import Decimal

from django.db.models import DecimalField, Exists, OuterRef, QuerySet, Subquery, Sum, Value
from django.db.models.functions import Coalesce

from apps.leads.models import Lead
from apps.reservations.models import Reservation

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


def lifetime_value(**lead_filter) -> Decimal:
    total = lifetime_trips(**lead_filter).aggregate(total=Sum("price"))["total"]
    return total or Decimal("0.00")


def lifetime_value_expr() -> Coalesce:
    """`lifetime_value` of each contact in a Contact queryset, to annotate it with. A
    subquery, so no other join on the queryset can multiply the sum."""
    money = DecimalField(max_digits=12, decimal_places=2)
    per_contact = (
        lifetime_trips(lead__contact=OuterRef("pk"))
        .order_by()
        .values("lead__contact")
        .annotate(total=Sum("price"))
        .values("total")
    )
    return Coalesce(Subquery(per_contact, output_field=money), Value(Decimal("0.00"), money))
