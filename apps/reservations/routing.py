"""Reversing a saved itinerary end-for-end (APC-16).

`reverse_route` rewrites `Stop.sequence` in place — no clone, no new reservation. It is
the shared helper the "Create Return Trip" flow (APC-15) builds on: clone first, then
reverse the copy.
"""

from __future__ import annotations

from django.db import transaction

from apps.audit.children import track_children

from .models import STOP_DIRECTION_DEFAULT, FlightDirection, Reservation, Stop

_REVERSED_TYPE = {
    Stop.StopType.PICKUP: Stop.StopType.DROPOFF,
    Stop.StopType.DROPOFF: Stop.StopType.PICKUP,
    Stop.StopType.STOP: Stop.StopType.STOP,
}


@transaction.atomic
def reverse_route(reservation: Reservation, *, propagate: bool = False) -> Reservation:
    """Flip `reservation`'s stops end-for-end: the pickup becomes the drop-off and back.

    - `Stop.sequence` is reversed; every other column stays with its stop.
    - Flight direction is re-derived for the two new endpoints (a pickup meets an
      *arrival*, a drop-off catches a *departure* — `drafts._apply_flight_directions`);
      a middle airport stop on its old type's default side takes the new type's default,
      and one the agent set against its type keeps that side.
    - A flight cache row on a stop whose direction flipped is dropped — it answered a
      question ("UA 123 arriving at IAD") that no longer applies.
    - Types swap with the direction of travel (APC-143): a pickup becomes a drop-off and
      back, a plain stop stays a stop, so the new first stop is the Pickup and the new
      last the Drop-off.
    - Intermediate `scheduled_time`s are cleared (they would otherwise run backwards);
      the endpoints take the trip's own pickup / drop-off time, matching
      `drafts._derive_endpoint_stop_times`.

    `propagate=True` fans the reversed route onto the rest of a linked set (APC-14) so a
    "×4" coach group stays four identical trips.
    """
    with track_children(reservation, route=True):
        stops = list(reservation.stops.order_by("sequence"))
        last = len(stops) - 1
        for i, stop in enumerate(stops):
            stop.sequence = last - i

        for stop in stops:
            old_type = stop.stop_type
            stop.stop_type = _REVERSED_TYPE[old_type]
            before = stop.flight_direction
            if stop.airport_id is None:
                stop.flight_direction = ""
            elif stop.sequence == 0:
                stop.flight_direction = FlightDirection.ARRIVAL
            elif stop.sequence == last:
                stop.flight_direction = FlightDirection.DEPARTURE
            elif before and before == STOP_DIRECTION_DEFAULT[old_type]:
                # a middle airport stop on its old type's side moves to the new type's
                stop.flight_direction = STOP_DIRECTION_DEFAULT[stop.stop_type]
            # otherwise a middle airport stop keeps the side the agent chose
            if stop.flight_direction != before:
                stop.flight_id = None

            if stop.sequence == 0:
                stop.scheduled_time = reservation.pickup_time
            elif stop.sequence == last:
                stop.scheduled_time = reservation.dropoff_time
            else:
                stop.scheduled_time = None

        Stop.objects.bulk_update(
            stops, ["sequence", "stop_type", "flight_direction", "flight_id", "scheduled_time"]
        )
    reservation.refresh_pickup_timezone()

    if propagate and reservation.group_key is not None:
        from . import groups

        groups.apply_to_group(reservation)

    return reservation


@transaction.atomic
def create_return_trip(source: Reservation) -> Reservation:
    """Clone `source`, reverse the copy, and blank its schedule (APC-15).

    The dispatcher then enters only the return date and pickup time. The return keeps the
    outbound's vehicle and pricing — it is the same job coming back — and starts life
    unsynced, unbooked and with deferred revenue (`groups.clone_reservation` resets all
    of that).

    Deliberately **unlinked** (`group_key=None`): a return is not an identical sibling of
    the outbound, so `apply_to_group` must never fan an edit between them. A grouped "×N"
    outbound still produces a single standalone return; the dispatcher raises its quantity
    from the editor if the whole set is coming back.
    """
    from . import groups

    last = source.lead.reservations.order_by("-sort_order").first()
    next_order = (last.sort_order + 1) if last else 0
    ret = groups.clone_reservation(source, next_order)
    ret.pickup_date = None
    ret.pickup_time = None
    ret.dropoff_date = None
    ret.dropoff_time = None
    ret.save(update_fields=["pickup_date", "pickup_time", "dropoff_date", "dropoff_time"])
    reverse_route(ret)
    return ret
