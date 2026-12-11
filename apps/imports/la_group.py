"""Which imported trips share an order (APC-146, the rule Moe approved 2026-12-09).

Wedding-service trips: all of one customer's wedding trips in one order, split where two
consecutive pickups are more than 7 days apart. Every other trip: same customer and same
booking day (`Date Time Created`), in pickup order; a trip joins the current order when its
pickup is within 2 days of the previous trip's and within 7 days of the order's first,
otherwise it starts a new one. Days are pickup dates. The customer is the normalised
billing-contact name, so the grouping never depends on the mapping decisions.
"""

from __future__ import annotations

from collections import defaultdict
from datetime import date

WEDDING = "wedding"
GAP_DAYS = 2
SPAN_DAYS = 7
WEDDING_GAP_DAYS = 7


def _day(trip: dict) -> date:
    return date.fromisoformat(trip["date"])


def _sort_key(trip: dict) -> tuple:
    return (trip["date"], trip["time"], trip["conf"])


def group(trips: list[dict]) -> list[list[dict]]:
    """The trips as orders, each in pickup order; orders by their first pickup."""
    weddings: dict[str, list[dict]] = defaultdict(list)
    others: dict[tuple[str, str], list[dict]] = defaultdict(list)
    for trip in trips:
        if trip["service"].strip().casefold() == WEDDING:
            weddings[trip["customer_key"]].append(trip)
        else:
            others[(trip["customer_key"], trip["created"][:10])].append(trip)
    orders: list[list[dict]] = []
    for bucket in weddings.values():
        bucket.sort(key=_sort_key)
        current = [bucket[0]]
        for trip in bucket[1:]:
            if (_day(trip) - _day(current[-1])).days > WEDDING_GAP_DAYS:
                orders.append(current)
                current = [trip]
            else:
                current.append(trip)
        orders.append(current)
    for bucket in others.values():
        bucket.sort(key=_sort_key)
        current = [bucket[0]]
        for trip in bucket[1:]:
            near = (_day(trip) - _day(current[-1])).days <= GAP_DAYS
            inside = (_day(trip) - _day(current[0])).days <= SPAN_DAYS
            if near and inside:
                current.append(trip)
            else:
                orders.append(current)
                current = [trip]
        orders.append(current)
    orders.sort(key=lambda order: _sort_key(order[0]))
    return orders
