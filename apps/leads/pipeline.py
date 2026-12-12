"""What the pipeline shows about an order: the facts on a board card and in a list row, the
list view's filters and sort, and its export.

The list (`/pipeline/?view=list`) holds every status, the ones with no lane on the board
(Duplicate, Expired) included."""

from __future__ import annotations

from collections import Counter
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import date, time
from urllib.parse import urlencode

from django.db.models import (
    Case,
    Count,
    F,
    IntegerField,
    OuterRef,
    Prefetch,
    QuerySet,
    Subquery,
    Value,
    When,
)
from django.utils import dateformat, timezone

from apps.core.clock import staff_clock
from apps.core.templatetags.phone_filters import phone_display
from apps.reservations.models import Reservation

from . import came_in as came_in_filter
from .models import Lead

S = Lead.Status

# The board's lanes, left to right, and the statuses each holds. Awaiting confirmation sits
# in Booked (client, 2026-12-12): the customer has said yes, APC confirms or cancels.
LANES: dict[str, tuple[str, ...]] = {
    S.NEW: (S.NEW,),
    S.QUOTED: (S.QUOTED,),
    S.BOOKED: (S.ENGAGED, S.BOOKED),
    S.LOST: (S.LOST,),
}
# The list's tabs: the lanes, then the statuses that have none.
GROUPS: dict[str, tuple[str, ...]] = {
    **LANES,
    S.DUPLICATE: (S.DUPLICATE,),
    S.EXPIRED: (S.EXPIRED,),
}
ALL = "all"


# --- one order's facts ---------------------------------------------------------------------


@dataclass(frozen=True)
class Facts:
    """An order as the pipeline reads it. Every value is ready to show, blank when unknown."""

    first_name: str
    last_name: str
    phone: str
    quote_status: str
    lead_date: str
    occasion: str
    service_type: str
    vehicles: str
    pickup: str  # "Sep 18, 2027 16:30", the next trip's, in its own zone
    window: str  # "Sep 18, 16:30 to 16:57"
    more_trips: int
    owner: str


def _unique(values) -> str:
    return ", ".join(dict.fromkeys(v for v in values if v))


def _next_trip(trips: list[Reservation], today: date) -> Reservation | None:
    """The trip that speaks for the order: the first still to come, else the first of the
    last day that ran. `_with_pickup` picks the same one in SQL."""
    dated = [t for t in trips if t.pickup_date]
    if not dated:
        return next(iter(trips), None)
    days = {t.pickup_date for t in dated}
    day = min((d for d in days if d >= today), default=max(days))
    return min(
        (t for t in dated if t.pickup_date == day), key=lambda t: (t.pickup_time or time.max, t.pk)
    )


def _clock(trip: Reservation) -> str:
    """The pickup time, to the drop-off when there is one, with the zone when it isn't ours:
    "16:30 to 16:57 PDT"."""
    if trip.pickup_time is None:
        return ""
    text = staff_clock(trip.pickup_time)
    if trip.dropoff_time is not None:
        text = f"{text} to {staff_clock(trip.dropoff_time)}"
    return f"{text} {trip.pickup_tz_abbrev}".strip()


def _vehicles(lead: Lead, trips: list[Reservation]) -> str:
    """Each vehicle type once, with how many run together ("55-Passenger Coach ×3"), then
    Greeter when the order has one."""
    together: dict[str, int] = {}
    for (_, name), n in Counter(
        (t.group_key or t.pk, t.vehicle.name) for t in trips if t.vehicle_id
    ).items():
        together[name] = max(together.get(name, 0), n)
    names = [name if n == 1 else f"{name} ×{n}" for name, n in together.items()]
    if any(g.cancelled_at is None for g in lead.greeters.all()):
        names.append("Greeter")
    return ", ".join(names)


def quote_status(lead: Lead) -> str:
    """Where the quote itself stands, beside the lead's own status."""
    if lead.status == S.ENGAGED:
        return "Accepted"
    if lead.quote_sent_at is None:
        return "Not sent"
    if lead.status == S.BOOKED:
        return "Accepted"
    if lead.quote_expired:
        return "Past valid date"
    return "Viewed" if lead.quote_viewed_at else "Sent"


def facts(lead: Lead, today: date) -> Facts:
    """Reads only what `with_facts` loaded. A cancelled trip is left out while another is
    live; a wholly cancelled order still says what it was."""
    every = list(lead.reservations.all())
    trips = [t for t in every if not t.is_cancelled] or every
    trip = _next_trip(trips, today)
    first, _, last = lead.contact.name.strip().partition(" ")
    pickup = window = ""
    if trip is not None and trip.pickup_date:
        start = (
            f"{staff_clock(trip.pickup_time)} {trip.pickup_tz_abbrev}" if trip.pickup_time else ""
        )
        pickup = f"{dateformat.format(trip.pickup_date, 'M j, Y')} {start}".strip()
        day = dateformat.format(
            trip.pickup_date, "M j" if trip.pickup_date.year == today.year else "M j, Y"
        )
        window = ", ".join(filter(None, (day, _clock(trip))))
    agent = lead.assigned_agent
    return Facts(
        first_name=first,
        last_name=last.strip(),
        phone=phone_display(lead.contact.phone),
        quote_status=quote_status(lead),
        lead_date=dateformat.format(timezone.localtime(lead.created_at), "M j, Y"),
        occasion=_unique(t.service_type.name for t in trips if t.service_type_id),
        service_type=_unique(t.get_trip_type_display() for t in trips),
        vehicles=_vehicles(lead, trips),
        pickup=pickup,
        window=window,
        more_trips=max(len(trips) - 1, 0),
        owner=(agent.get_full_name() or agent.username) if agent else "",
    )


def with_facts(leads: QuerySet[Lead]) -> QuerySet[Lead]:
    """Load what `facts` and `Lead.quote_total` read: a handful of queries, whatever the
    number of orders."""
    return leads.select_related("contact", "assigned_agent", "payment").prefetch_related(
        Prefetch(
            "reservations", queryset=Reservation.objects.select_related("service_type", "vehicle")
        ),
        "greeters",
    )


# --- the list view -------------------------------------------------------------------------


@dataclass(frozen=True)
class Column:
    key: str
    label: str
    sort: str = ""  # the annotation or field its heading sorts by


# The client's columns, in their order (2026-12-12).
COLUMNS: tuple[Column, ...] = (
    Column("id", "Id", "pk"),
    Column("status", "Lead status", "status"),
    Column("quote_status", "Quote status"),
    Column("lead_date", "Lead date", "created_at"),
    Column("first_name", "First name", "contact__name"),
    Column("last_name", "Last name"),
    Column("email", "Email", "contact__email"),
    Column("phone", "Phone"),
    Column("occasion", "Occasion"),
    Column("service_type", "Service type"),
    Column("vehicles", "Vehicles"),
    Column("pickup", "Pickup", "pickup_day"),
    Column("owner", "Owner", "assigned_agent__first_name"),
)
_SORTS = {c.key: c.sort for c in COLUMNS if c.sort}


@dataclass(frozen=True)
class ListQuery:
    """The list's state, read from and written back to its URL."""

    came_in: came_in_filter.CameIn = field(default_factory=came_in_filter.CameIn)
    status: str = ALL
    q: str = ""
    archive: bool = False
    sort: str = ""
    desc: bool = False

    @classmethod
    def from_params(cls, params: Mapping[str, str], today: date) -> ListQuery:
        """Anything unusable falls back to the default."""
        status, sort = params.get("status", ""), params.get("sort", "")
        return cls(
            came_in=came_in_filter.resolve(params, today),
            status=status if status in GROUPS else ALL,
            q=params.get("q", "").strip(),
            archive=params.get("archive") == "show",
            sort=sort if sort in _SORTS else "",
            desc=params.get("desc") == "1" and sort in _SORTS,
        )

    def params(self) -> dict[str, str]:
        out = dict(self.came_in.params)
        if self.status != ALL:
            out["status"] = str(self.status)
        if self.q:
            out["q"] = self.q
        if self.archive:
            out["archive"] = "show"
        if self.sort:
            out["sort"] = self.sort
            if self.desc:
                out["desc"] = "1"
        return out

    def url(self, path: str, **extra: str) -> str:
        params = {**self.params(), **extra}
        return f"{path}?{urlencode(params)}" if params else path

    # --- the rows ---

    def _narrowed(self) -> QuerySet[Lead]:
        """Every order the dates, search and archive choice leave, in any status."""
        leads = Lead.objects.real().came_in(self.came_in.start, self.came_in.end)
        if not self.archive:
            leads = leads.not_archived()
        return leads.search(self.q) if self.q else leads

    def counts(self) -> dict[str, int]:
        """How many orders each tab would show."""
        found = (
            self._narrowed().order_by().values_list("status").annotate(n=Count("pk", distinct=True))
        )
        by_status = dict(found)
        out = {key: sum(by_status.get(s, 0) for s in group) for key, group in GROUPS.items()}
        return {ALL: sum(out.values()), **out}

    def leads(self, today: date) -> QuerySet[Lead]:
        """The tab's orders. Unsorted, the ones waiting on us come first, then the newest."""
        leads = self._narrowed()
        if self.status != ALL:
            leads = leads.filter(status__in=GROUPS[self.status])
        if not self.sort:
            waiting = Case(When(status=S.ENGAGED, then=0), default=1, output_field=IntegerField())
            return leads.annotate(waiting=waiting).order_by("waiting", "-created_at", "-pk")
        if self.sort == "pickup":
            leads = _with_pickup(leads, today)
        keys = [_SORTS[self.sort]] + (["pickup_at_clock"] if self.sort == "pickup" else [])
        order = [
            F(k).desc(nulls_last=True) if self.desc else F(k).asc(nulls_last=True) for k in keys
        ]
        return leads.order_by(*order, "-created_at", "-pk")


def _with_pickup(leads: QuerySet[Lead], today: date) -> QuerySet[Lead]:
    """Annotate the date and time of the trip `_next_trip` picks, for sorting."""
    from apps.dispatch.selectors import CANCELLED_STATUSES

    trip = (
        Reservation.objects.filter(lead=OuterRef("pk"), pickup_date__isnull=False)
        .annotate(
            gone=Case(When(trip_status__in=CANCELLED_STATUSES, then=1), default=Value(0)),
            # Blank for a day that has passed, so those fall to the latest day instead.
            ahead=Case(When(pickup_date__gte=today, then=F("pickup_date"))),
        )
        .order_by(
            "gone",
            F("ahead").asc(nulls_last=True),
            "-pickup_date",
            F("pickup_time").asc(nulls_last=True),
            "pk",
        )
    )
    return leads.annotate(
        pickup_day=Subquery(trip.values("pickup_date")[:1]),
        pickup_at_clock=Subquery(trip.values("pickup_time")[:1]),
    )


def cells(lead: Lead, today: date) -> dict[str, str]:
    """One row's text by column key, as the export writes it."""
    row = facts(lead, today)
    return {
        "id": lead.quote_no,
        "status": lead.get_status_display(),
        "quote_status": row.quote_status,
        "lead_date": row.lead_date,
        "first_name": row.first_name,
        "last_name": row.last_name,
        "email": lead.contact.email or "",
        "phone": row.phone,
        "occasion": row.occasion,
        "service_type": row.service_type,
        "vehicles": row.vehicles,
        "pickup": row.pickup,
        "owner": row.owner,
    }
