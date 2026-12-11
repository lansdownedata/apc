"""Matching LimoAnywhere names to portal records, decided once per name (APC-146)."""

import pytest
from django.http import QueryDict

from apps.contacts.factories import ContactFactory
from apps.core.choices import Channel
from apps.imports import la_match
from apps.leads.factories import ServiceTypeFactory, VehicleTypeFactory
from apps.reservations.models import Reservation
from apps.vendors.factories import VendorFactory

pytestmark = pytest.mark.django_db

S = Reservation.TripStatus


@pytest.fixture(autouse=True)
def sedan():
    return VehicleTypeFactory(name="Executive Sedan")


def _trip(**over):
    base = {
        "customer": "Jordan Example",
        "customer_key": "jordan example",
        "vendor": "",
        "vehicle": "Executive Sedan",
        "service": "",
    }
    return base | over


def _entry(mapping, kind, name):
    return next(e for e in mapping[kind].values() if e["name"] == name)


# ---- customers -----------------------------------------------------------------------


def test_one_exact_customer_match_is_used_whatever_the_case_dots_and_spaces():
    contact = ContactFactory(name="Dr. Jordan  EXAMPLE")
    mapping = la_match.default_mapping(
        [_trip(customer="dr jordan example", customer_key="dr jordan example")]
    )
    entry = _entry(mapping, "customers", "dr jordan example")
    assert entry["state"] == "matched"
    assert entry["choice"] == str(contact.pk)
    assert entry["trips"] == 1


def test_a_limo_anywhere_contact_wins_over_others_of_the_same_name():
    ContactFactory(name="Jordan Example", channel=Channel.WEBSITE)
    la = ContactFactory(name="Jordan Example", channel=Channel.LIMOANYWHERE)
    entry = _entry(la_match.default_mapping([_trip()]), "customers", "Jordan Example")
    assert entry["state"] == "matched"
    assert entry["choice"] == str(la.pk)


def test_several_matches_wait_for_staff_to_pick():
    first = ContactFactory(name="Jordan Example")
    second = ContactFactory(name="Jordan Example")
    mapping = la_match.default_mapping([_trip()])
    entry = _entry(mapping, "customers", "Jordan Example")
    assert entry["state"] == "several"
    assert entry["choice"] == ""
    values = [value for value, _label in entry["options"]]
    assert str(first.pk) in values and str(second.pk) in values and "new" in values
    assert la_match.unresolved(mapping) == ["Pick the customer for 1 name."]


def test_no_match_defaults_to_create_new_and_offers_people_with_the_same_surname():
    cousin = ContactFactory(name="Riley Example")
    ContactFactory(name="Riley Other")
    entry = _entry(la_match.default_mapping([_trip()]), "customers", "Jordan Example")
    assert entry["state"] == "new"
    assert entry["choice"] == "new"
    assert [v for v, _ in entry["options"]] == ["new", str(cousin.pk)]


# ---- vendors -------------------------------------------------------------------------


def test_vendor_matches_the_company_name_exactly():
    vendor = VendorFactory(name="Example Coach, Inc.")
    mapping = la_match.default_mapping([_trip(vendor="EXAMPLE COACH, INC")])
    entry = _entry(mapping, "vendors", "EXAMPLE COACH, INC")
    assert (entry["state"], entry["choice"]) == ("matched", str(vendor.pk))


def test_a_vendor_sharing_the_core_name_is_suggested():
    vendor = VendorFactory(name="A La Carte Transportation, Inc.")
    VendorFactory(name="A1 Limo & Tours LLC")
    mapping = la_match.default_mapping([_trip(vendor="A LA CARTE LIMOUSINE INC")])
    entry = _entry(mapping, "vendors", "A LA CARTE LIMOUSINE INC")
    assert (entry["state"], entry["choice"]) == ("suggested", str(vendor.pk))
    assert la_match.unresolved(mapping) == []


def test_an_unknown_vendor_defaults_to_create_new_and_offers_none():
    mapping = la_match.default_mapping([_trip(vendor="Brand New Coaches LLC")])
    entry = _entry(mapping, "vendors", "Brand New Coaches LLC")
    assert (entry["state"], entry["choice"]) == ("new", "new")
    assert {"new", "none"} <= {v for v, _ in entry["options"]}


def test_a_blank_company_is_no_affiliate_and_needs_no_decision():
    mapping = la_match.default_mapping([_trip(vendor="")])
    assert mapping["vendors"] == {}


def test_core_name_drops_corporate_suffixes_and_generic_words():
    assert la_match.core_name("A LA CARTE LIMOUSINE INC") == "a la carte"
    assert la_match.core_name("A La Carte Transportation, Inc.") == "a la carte"
    assert la_match.core_name("Limousine Inc") == ""


# ---- vehicles and services -----------------------------------------------------------


def test_an_unknown_vehicle_type_blocks_until_mapped(sedan):
    mapping = la_match.default_mapping([_trip(), _trip(vehicle="Party Bus 40")])
    assert _entry(mapping, "vehicles", "Executive Sedan")["choice"] == str(sedan.pk)
    party = _entry(mapping, "vehicles", "Party Bus 40")
    assert (party["state"], party["choice"]) == ("unmatched", "")
    assert la_match.unresolved(mapping) == ["Map 1 vehicle type."]


def test_an_unknown_service_type_defaults_to_none():
    wedding = ServiceTypeFactory(name="Wedding Day")
    mapping = la_match.default_mapping([_trip(service="wedding day"), _trip(service="Charter")])
    assert _entry(mapping, "services", "wedding day")["choice"] == str(wedding.pk)
    charter = _entry(mapping, "services", "Charter")
    assert (charter["state"], charter["choice"]) == ("unmatched", "none")
    assert la_match.unresolved(mapping) == []


def test_choices_from_the_form_replace_defaults_and_ignore_unknown_values(sedan):
    ContactFactory(name="Jordan Example")
    chosen = ContactFactory(name="Jordan Example")
    mapping = la_match.default_mapping([_trip(vehicle="Party Bus 40")])
    customer = _entry(mapping, "customers", "Jordan Example")
    vehicle = _entry(mapping, "vehicles", "Party Bus 40")
    post = QueryDict(mutable=True)
    post[f"customers-{customer['id']}"] = str(chosen.pk)
    post[f"vehicles-{vehicle['id']}"] = str(sedan.pk)
    post["vehicles-999"] = "1"
    mapping = la_match.apply_choices(mapping, post)
    assert _entry(mapping, "customers", "Jordan Example")["choice"] == str(chosen.pk)
    assert _entry(mapping, "vehicles", "Party Bus 40")["choice"] == str(sedan.pk)
    assert la_match.unresolved(mapping) == []
    post[f"customers-{customer['id']}"] = "not-an-option"
    mapping = la_match.apply_choices(mapping, post)
    assert _entry(mapping, "customers", "Jordan Example")["choice"] == str(chosen.pk)


def test_trip_type_by_service():
    assert la_match.trip_type("Hourly/As Directed") == Reservation.TripType.HOURLY
    assert la_match.trip_type("Wedding") == Reservation.TripType.HOURLY
    assert la_match.trip_type("Greeter/Coordinator") == Reservation.TripType.HOURLY
    assert la_match.trip_type("From Airport") == Reservation.TripType.TRANSFER
    assert la_match.trip_type("point-to-point") == Reservation.TripType.TRANSFER
    assert la_match.trip_type("") == Reservation.TripType.HOURLY


@pytest.mark.parametrize(
    ("la", "portal"),
    [
        ("Done", S.DONE),
        ("Late Cancel", S.LATE_CANCEL),
        ("No Show", S.NO_SHOW),
        ("Unassigned", S.UNASSIGNED),
        ("Pending", S.PENDING),
        ("Assigned", S.ASSIGNED),
        ("Dispatched - Driver Assigned", S.DISPATCHED),
        ("Customer In Car", S.CUSTOMER_IN_CAR),
        ("Arrived", S.ARRIVED),
        ("Affiliate is Assigned", S.ASSIGNED),
        ("Cancelled", None),
        ("COVID-19 Cancellation", None),
    ],
)
def test_status_map(la, portal):
    assert la_match.trip_status(la) == portal


def test_an_unknown_status_is_refused():
    with pytest.raises(la_match.RowError, match='Unknown status "Teleported"'):
        la_match.trip_status("Teleported")
