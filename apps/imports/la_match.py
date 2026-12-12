"""Matching LimoAnywhere's names to portal records for the trip backfill (APC-146).

Each distinct name is decided once, in the preview: the billing contact (customer), the
affiliate company (vendor), the vehicle type and the service type. The decisions live in a
plain JSON mapping on the run:

    {kind: {key: {"id", "name", "trips", "state", "choice", "options"}}}

`choice` is a record's pk as text, "new" (create one), "none" (leave it blank), "greeter"
(a vehicle name whose rows are greeters, not trips) or "" (undecided: the import waits).
`state` says how the default was reached, for the page: matched, suggested, several, new or
unmatched.
"""

from __future__ import annotations

import re
from collections import Counter

from apps.contacts.models import Contact
from apps.core.choices import Channel
from apps.leads.models import ServiceType, VehicleType
from apps.reservations.models import Reservation
from apps.vendors.models import Vendor

from .la_parse import RowError, norm_name

S = Reservation.TripStatus
KINDS = ("customers", "vendors", "vehicles", "services")
NEW, NONE = "new", "none"
# A vehicle choice: the rows are a greeter or coordinator, imported as a greeter on the
# order (spec 2026-12-11, "LimoAnywhere import"), never a trip.
GREETER = "greeter"
GREETER_LABEL = "Greeter (not a vehicle)"
GREETER_WORDS = ("greeter", "coordinator")
SURNAME_OPTIONS = 25

# LimoAnywhere's statuses, case-blind. None: a cancelled trip, which is not imported.
STATUSES: dict[str, str | None] = {
    "done": S.DONE,
    "late cancel": S.LATE_CANCEL,
    "no show": S.NO_SHOW,
    "unassigned": S.UNASSIGNED,
    "pending": S.PENDING,
    "assigned": S.ASSIGNED,
    "dispatched - driver assigned": S.DISPATCHED,
    "customer in car": S.CUSTOMER_IN_CAR,
    "arrived": S.ARRIVED,
    "affiliate is assigned": S.ASSIGNED,
    "cancelled": None,
    "covid-19 cancellation": None,
}
FINAL = frozenset({S.DONE, S.LATE_CANCEL, S.NO_SHOW})
TRANSFER_SERVICES = frozenset({"point-to-point", "from airport", "to airport", "transfer"})

# Words a company name carries that say nothing about which company it is.
_GENERIC = frozenset(
    {
        "inc",
        "llc",
        "ltd",
        "corp",
        "corporation",
        "co",
        "company",
        "the",
        "limousine",
        "limousines",
        "limo",
        "limos",
        "transportation",
        "transport",
        "service",
        "services",
        "worldwide",
        "group",
    }
)


def trip_status(text: str) -> str | None:
    """The portal status for LimoAnywhere's, None for a cancelled trip; RowError otherwise."""
    key = re.sub(r"\s+", " ", (text or "").strip()).casefold()
    if key not in STATUSES:
        raise RowError(f'Unknown status "{text}"')
    return STATUSES[key]


def trip_type(service: str) -> str:
    """Transfer for the point-to-point and airport services, hourly for everything else."""
    if norm_name(service) in TRANSFER_SERVICES:
        return Reservation.TripType.TRANSFER
    return Reservation.TripType.HOURLY


def core_name(name: str) -> str:
    """A company name with its punctuation, corporate suffixes and generic trade words gone:
    "A LA CARTE LIMOUSINE INC" and "A La Carte Transportation, Inc." both read "a la carte"."""
    words = re.sub(r"[^\w\s]", " ", norm_name(name)).split()
    return " ".join(w for w in words if w not in _GENERIC)


# ---- building the default mapping ----------------------------------------------------


def _contact_label(contact: Contact) -> str:
    detail = contact.email or contact.phone or f"#{contact.pk}"
    return f"{contact.name} · {detail}"


def _customers(trips: list[dict]) -> dict:
    counts = Counter(t["customer_key"] for t in trips)
    names = {t["customer_key"]: t["customer"] for t in trips}
    contacts = list(Contact.objects.only("pk", "name", "email", "phone", "channel"))
    by_name: dict[str, list[Contact]] = {}
    by_surname: dict[str, list[Contact]] = {}
    for contact in contacts:
        key = norm_name(contact.name)
        by_name.setdefault(key, []).append(contact)
        if key:
            by_surname.setdefault(key.split()[-1], []).append(contact)
    out = {}
    for key in sorted(counts, key=lambda k: names[k].casefold()):
        found = by_name.get(key, [])
        limo = [c for c in found if c.channel == Channel.LIMOANYWHERE]
        found = limo or found
        if len(found) == 1:
            state, choice = "matched", str(found[0].pk)
            options = [[str(found[0].pk), _contact_label(found[0])], [NEW, "Create new customer"]]
        elif found:
            state, choice = "several", ""
            options = [[str(c.pk), _contact_label(c)] for c in found]
            options.append([NEW, "Create new customer"])
        else:
            state, choice = NEW, NEW
            surname = key.split()[-1] if key else ""
            alike = by_surname.get(surname, [])[:SURNAME_OPTIONS]
            options = [[NEW, "Create new customer"]]
            options += [[str(c.pk), _contact_label(c)] for c in alike]
        out[key] = {"name": names[key], "trips": counts[key], "state": state, "choice": choice}
        out[key]["options"] = options
    return out


def _vendors(trips: list[dict]) -> dict:
    counts = Counter(norm_name(t["vendor"]) for t in trips if t["vendor"])
    names = {norm_name(t["vendor"]): t["vendor"] for t in trips if t["vendor"]}
    vendors = list(Vendor.objects.only("pk", "name").order_by("name"))
    options = [[str(v.pk), v.name] for v in vendors]
    options += [[NEW, "Create a vendor with this name"], [NONE, "No affiliate"]]
    out = {}
    for key in sorted(counts, key=lambda k: names[k].casefold()):
        exact = [v for v in vendors if norm_name(v.name) == key]
        core = core_name(names[key])
        alike = [v for v in vendors if core and core_name(v.name) == core]
        if len(exact) == 1:
            state, choice = "matched", str(exact[0].pk)
        elif exact:
            state, choice = "several", ""
        elif len(alike) == 1:
            state, choice = "suggested", str(alike[0].pk)
        else:
            state, choice = NEW, NEW
        out[key] = {
            "name": names[key],
            "trips": counts[key],
            "state": state,
            "choice": choice,
            "options": options,
        }
    return out


def _catalog(trips: list[dict], field: str, model, *, required: bool) -> dict:
    counts = Counter(norm_name(t[field]) for t in trips if required or t[field])
    names = {norm_name(t[field]): t[field] for t in trips}
    rows = list(model.objects.order_by("-active", "sort_order", "name"))
    known: dict[str, object] = {}
    for row in rows:
        known.setdefault(norm_name(row.name), row)
    options = [[str(r.pk), r.name if r.active else f"{r.name} (inactive)"] for r in rows]
    if not required:
        options.append([NONE, "No service type"])
    out = {}
    for key in sorted(counts, key=lambda k: names[k].casefold()):
        match = known.get(key)
        if match is not None:
            state, choice = "matched", str(match.pk)
        else:
            state, choice = "unmatched", "" if required else NONE
        out[key] = {
            "name": names[key] or "(blank)",
            "trips": counts[key],
            "state": state,
            "choice": choice,
            "options": options,
        }
    return out


def _vehicles(trips: list[dict]) -> dict:
    """The vehicle names, each also offered as a greeter; a name no vehicle type matches
    that reads as a greeter or coordinator is suggested as one."""
    out = _catalog(trips, "vehicle", VehicleType, required=True)
    for entry in out.values():
        entry["options"] = [*entry["options"], [GREETER, GREETER_LABEL]]
        name = entry["name"].casefold()
        if entry["state"] == "unmatched" and any(word in name for word in GREETER_WORDS):
            entry["state"], entry["choice"] = "suggested", GREETER
    return out


def _numbered(entries: dict) -> dict:
    """Undecided and unmatched names first, then by name; each gets a form id."""
    order = {"several": 0, "unmatched": 1, "new": 2, "suggested": 3, "matched": 4}
    ranked = sorted(
        entries.items(),
        key=lambda kv: (kv[1]["choice"] != "", order[kv[1]["state"]], kv[1]["name"].casefold()),
    )
    return {key: entry | {"id": i} for i, (key, entry) in enumerate(ranked)}


def default_mapping(trips: list[dict]) -> dict:
    """Every name the trips use, matched as the spec says; read once per preview."""
    return {
        "customers": _numbered(_customers(trips)),
        "vendors": _numbered(_vendors(trips)),
        "vehicles": _numbered(_vehicles(trips)),
        "services": _numbered(_catalog(trips, "service", ServiceType, required=False)),
    }


# ---- decisions -----------------------------------------------------------------------


def apply_choices(mapping: dict, data) -> dict:
    """The mapping with the form's choices (`<kind>-<id>`) applied; a value that is not one
    of that name's options is ignored."""
    for kind in KINDS:
        for entry in mapping[kind].values():
            value = data.get(f"{kind}-{entry['id']}")
            if value is not None and value in {v for v, _label in entry["options"]}:
                entry["choice"] = value
    return mapping


def unresolved(mapping: dict) -> list[str]:
    """What still has to be decided before the import can run, as sentences."""
    problems = []
    customers = sum(1 for e in mapping["customers"].values() if not e["choice"])
    if customers:
        problems.append(f"Pick the customer for {customers} name{'' if customers == 1 else 's'}.")
    vendors = sum(1 for e in mapping["vendors"].values() if not e["choice"])
    if vendors:
        problems.append(f"Pick the vendor for {vendors} affiliate{'' if vendors == 1 else 's'}.")
    vehicles = sum(1 for e in mapping["vehicles"].values() if not e["choice"])
    if vehicles:
        problems.append(f"Map {vehicles} vehicle type{'' if vehicles == 1 else 's'}.")
    return problems


def choice(mapping: dict, kind: str, name: str) -> str:
    """The decision for one trip's `name` under `kind` ("" when the name is blank)."""
    entry = mapping[kind].get(norm_name(name))
    return entry["choice"] if entry else ""


def is_greeter(mapping: dict, trip: dict) -> bool:
    """The row's vehicle is mapped to a greeter: it imports as a greeter, not a trip."""
    return choice(mapping, "vehicles", trip["vehicle"]) == GREETER
