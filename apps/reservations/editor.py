"""Read side of the trip editor: what one screen has to hand it to open.

The write side is `drafts.py` (parse a posted draft, save it). This is its inverse plus
the pickers the modal needs, in one place because three screens now open the same editor —
the quote workspace, the order page, and the dispatch drawer next. Building that context
per view is how they drift into offering different vehicles or a different set of stops.
"""

from __future__ import annotations

from apps.core.templatetags.phone_filters import phone_display
from apps.leads.models import Lead, VehicleType

from . import groups


def greeter_draft(g) -> dict:
    """One greeter as the editor's row holds it, with who is paid and how much. Vendor pay
    is shown to every staff user (as the trip's own vendor pay is), so greeter pay is too.
    `billed`: it has a vendor bill, so its vendor is fixed; `payLocked`: that bill is
    approved, so its pay is fixed too (`greeters.pay_refusal`)."""
    from apps.payments.models import AffiliatePayable

    from .greeters import bill_of

    bill = bill_of(g)
    return {
        "id": g.pk,
        "pricing": g.pricing,
        "amount": float(g.amount),
        "rate": float(g.rate),
        "hours": float(g.hours),
        "firstName": g.first_name,
        "lastName": g.last_name,
        "email": g.email,
        "mobile": phone_display(g.mobile),
        "notes": g.notes,
        "vendor": g.vendor_id or "",
        "vendorName": g.vendor.name if g.vendor_id else "",
        "payAmount": float(g.pay_amount),
        "billed": bill is not None,
        "payLocked": bill is not None and bill.status != AffiliatePayable.Status.DRAFT,
    }


def reservation_draft(r, *, quantity: int = 1) -> dict:
    """The editor's view of one saved trip. `quantity` is the size of the linked set it
    belongs to (APC-14) — 1 for a trip that stands alone."""
    stops = list(r.stops.all())
    return {
        "id": r.pk,
        "quantity": quantity,
        "tripType": r.trip_type,
        "serviceType": r.service_type_id or "",
        "date": r.pickup_date.isoformat() if r.pickup_date else "",
        "time": r.pickup_time.strftime("%H:%M") if r.pickup_time else "",
        "vehicle": r.vehicle_id or "",
        "pax": r.passengers,
        "rate": float(r.rate),
        "hours": float(r.hours),
        "minHours": float(r.min_hours),
        "travelHours": float(r.travel_hours),
        "garageHours": float(r.garage_hours),
        "gratuityPct": float(r.gratuity_pct),
        "gratuityFlat": float(r.gratuity_flat),
        "discountPct": float(r.discount_pct),
        "discountFlat": float(r.discount_flat),
        "overtimeHours": float(r.overtime_hours),
        "extras": [
            {"id": e.pk, "kind": e.kind, "label": e.label, "amount": float(e.amount)}
            for e in r.extras.all()
        ],
        "greeters": [greeter_draft(g) for g in r.greeters.all()],
        "affiliateCost": float(r.affiliate_cost),
        "costRatioPct": float(r.cost_ratio_pct),
        "dropoffDate": r.dropoff_date.isoformat() if r.dropoff_date else "",
        "dropoffTime": r.dropoff_time.strftime("%H:%M") if r.dropoff_time else "",
        "international": r.international,
        # Named people for the trip's messages (spec C §1). Mobiles are shown formatted; the
        # parser takes either form back.
        "passengerList": [
            {"name": p.name, "mobile": phone_display(p.mobile), "lead": p.is_lead}
            for p in r.named_passengers.all()
        ],
        "stops": [
            {
                "type": s.stop_type,
                "address": s.address,
                "note": s.note,
                "name": s.name,
                "time": s.scheduled_time.strftime("%H:%M") if s.scheduled_time else "",
                # Round-tripped so the delete-and-recreate in save_reservation_from_draft
                # doesn't drop coordinates the user already picked.
                "lat": str(s.latitude) if s.latitude is not None else "",
                "lng": str(s.longitude) if s.longitude is not None else "",
                "airport": s.airport_id or "",
                "airportCode": s.airport.iata if s.airport_id else "",
                # Gates the editor's Verify button (spec 2026-08-29 finding 2) — a stop's
                # airport can have a real IATA code and still have no scheduled service
                # (Andrews, Manassas, ...).
                "hasScheduledService": bool(s.airport_id and s.airport.has_scheduled_service),
                "airline": s.airline_id or "",
                "flight": s.flight_number,
                "direction": s.flight_direction,
                # Pre-rendered pill for a stop already linked to a cached flight, so the
                # editor opens with the check shown, warning included, worded for what
                # the stop is. Client-only; the parser ignores it.
                "pill": s.flight.pill(position=s.stop_type) if s.flight_id else None,
            }
            for s in stops
        ],
    }


def open_editor_id(request, reservations) -> int | None:
    """The `?edit=<pk>` trip to reopen the editor on, if it names a real trip on this
    quote — a redirect from Create Return Trip (APC-15) uses it. Anything else is None."""
    raw = request.GET.get("edit", "")
    if not raw.isdigit():
        return None
    pk = int(raw)
    return pk if any(r.pk == pk for r in reservations) else None


def editor_context(request, lead: Lead | None, reservations, *, trip_defaults=None) -> dict:
    """Everything `leads/_reservation_editor.html` needs, for any screen that includes it.

    `reservations` must already be the page's prefetched list — the drafts read each
    trip's stops, so re-querying here would cost one round trip per row. Pass an empty one
    (and no lead) for a screen that spans several customers: the dispatch board hands the
    editor nothing up front and lets it fetch the trip being opened.
    """
    from apps.leads import services as lead_services

    vehicles = list(
        VehicleType.objects.filter(active=True).values(
            "id",
            "name",
            "rate",
            "hourly_min_hours",
            "transfer_min_hours",
            "travel_hours",
            "garage_hours",
            "cleaning_fee",
        )
    )
    sizes = {m.pk: line.size for line in groups.as_lines(reservations) for m in line.members}
    return {
        # Who passenger texts fall back to when nobody on the trip has a mobile.
        "booking_contact_name": lead.contact.name if lead is not None else "",
        "open_editor_id": open_editor_id(request, reservations),
        # What a new trip starts with. Only a wedding sets any — see leads.views.
        "trip_defaults": trip_defaults or {},
        "duplicate_max": groups.DUPLICATE_MAX,
        "reservations_json": [
            reservation_draft(r, quantity=sizes.get(r.pk, 1)) for r in reservations
        ],
        "vehicles_json": [
            {
                "id": v["id"],
                "name": v["name"],
                "rate": float(v["rate"]),
                "hourlyMin": float(v["hourly_min_hours"]),
                "transferMin": float(v["transfer_min_hours"]),
                # Copied onto a trip with the rate and minimum (APC-142).
                "travelHours": float(v["travel_hours"]),
                "garageHours": float(v["garage_hours"]),
                # "+ Cleaning fee" pre-fills the trip's vehicle type fee (APC-95).
                "cleaningFee": float(v["cleaning_fee"]),
            }
            for v in vehicles
        ],
        "vehicle_options": [(v["id"], v["name"]) for v in vehicles],
        "service_type_options": lead_services.service_type_options(lead),
    }
