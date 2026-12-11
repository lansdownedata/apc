from unittest import mock

import pytest
from django.urls import reverse

from apps.accounts.factories import UserFactory
from apps.integrations.geocoding import autocomplete

pytestmark = pytest.mark.django_db

POI = {
    "place_id": "123",
    "lat": "42.3656",
    "lon": "-71.0096",
    "display_name": "Logan International Airport, East Boston, MA, USA",
    "class": "aeroway",
    "type": "aerodrome",
    "address": {
        "name": "Logan International Airport",
        "city": "Boston",
        "state": "Massachusetts",
        "postcode": "02128",
        "country": "United States",
    },
}
STREET = {
    "place_id": "456",
    "lat": "42.3583",
    "lon": "-71.0603",
    "display_name": "14 Beacon Street, Boston, MA, USA",
    "class": "place",
    "type": "house",
    "address": {
        "house_number": "14",
        "road": "Beacon Street",
        "city": "Boston",
        "state": "Massachusetts",
        "postcode": "02108",
        "country": "United States",
    },
}


def test_autocomplete_decomposes_a_poi_to_landmark(settings):
    settings.LOCATIONIQ_API_KEY = "k"
    with mock.patch("apps.integrations.geocoding.requests.get") as g:
        g.return_value.status_code = 200
        g.return_value.json.return_value = [POI]
        results = autocomplete("logan")
    r = results[0]
    assert r["landmark_name"] == "Logan International Airport"
    assert r["city"] == "Boston" and r["state"] == "Massachusetts" and r["postal"] == "02128"
    assert r["place_type"] == "aerodrome" and r["place_class"] == "aeroway"
    assert str(r["latitude"]) == "42.3656" and r["place_id"] == "123"


def test_autocomplete_poi_has_empty_line1(settings):
    settings.LOCATIONIQ_API_KEY = "k"
    with mock.patch("apps.integrations.geocoding.requests.get") as g:
        g.return_value.status_code = 200
        g.return_value.json.return_value = [POI]
        r = autocomplete("logan")[0]
    assert r["line1"] == ""
    assert r["landmark_name"] == "Logan International Airport"


def test_autocomplete_decomposes_a_street_to_line1_no_landmark(settings):
    settings.LOCATIONIQ_API_KEY = "k"
    with mock.patch("apps.integrations.geocoding.requests.get") as g:
        g.return_value.status_code = 200
        g.return_value.json.return_value = [STREET]
        r = autocomplete("14 beacon")[0]
    assert r["landmark_name"] == ""
    assert r["line1"] == "14 Beacon Street"


def test_autocomplete_returns_empty_when_key_missing(settings):
    settings.LOCATIONIQ_API_KEY = ""
    assert autocomplete("anything") == []


def test_view_requires_login(client):
    resp = client.get(reverse("integrations:geocode_autocomplete"), {"q": "logan"})
    assert resp.status_code == 302


@pytest.fixture
def no_airports():
    """These two tests exercise the LocationIQ path with q="logan", which the seeded
    Boston Logan airport now matches. Empty the table so they keep testing LocationIQ."""
    from apps.addresses.models import Airport

    Airport.objects.all().delete()


def test_view_degraded_when_key_missing(client, settings, no_airports):
    settings.LOCATIONIQ_API_KEY = ""
    client.force_login(UserFactory())
    resp = client.get(reverse("integrations:geocode_autocomplete"), {"q": "logan"})
    assert resp.status_code == 200
    assert resp.json() == {"results": [], "degraded": True}


def test_view_returns_results(client, settings, no_airports):
    settings.LOCATIONIQ_API_KEY = "pk_live_SECRETKEY_ZZZ"
    client.force_login(UserFactory())
    with mock.patch("apps.integrations.geocoding.requests.get") as g:
        g.return_value.status_code = 200
        g.return_value.json.return_value = [POI]
        resp = client.get(reverse("integrations:geocode_autocomplete"), {"q": "logan"})
    body = resp.json()
    assert body["degraded"] is False
    assert body["results"][0]["landmark_name"] == "Logan International Airport"
    # the raw API key must never be echoed to the client
    assert "pk_live_SECRETKEY_ZZZ" not in resp.content.decode()


def test_autocomplete_returns_empty_on_non_list_body(settings):
    settings.LOCATIONIQ_API_KEY = "k"
    with mock.patch("apps.integrations.geocoding.requests.get") as g:
        g.return_value.status_code = 200
        g.return_value.json.return_value = {"error": "soft error"}  # object, not a list
        assert autocomplete("anything") == []


def test_autocomplete_skips_non_dict_items(settings):
    settings.LOCATIONIQ_API_KEY = "k"
    with mock.patch("apps.integrations.geocoding.requests.get") as g:
        g.return_value.status_code = 200
        g.return_value.json.return_value = ["junk", None]  # non-dict elements
        assert autocomplete("anything") == []


def _params_of(mock_get):
    return mock_get.call_args.kwargs["params"]


def test_autocomplete_adds_soft_viewbox_when_biased(settings):
    settings.LOCATIONIQ_API_KEY = "k"
    settings.ADDRESS_BIAS_RADIUS_DEG = 0.75
    with mock.patch("apps.integrations.geocoding.requests.get") as g:
        g.return_value.status_code = 200
        g.return_value.json.return_value = [POI]
        autocomplete("dulles", lat=38.95, lon=-77.45)
    p = _params_of(g)
    assert "viewbox" in p and "bounded" not in p
    # box built around the center: "<lon-R>,<lat+R>,<lon+R>,<lat-R>"
    assert p["viewbox"] == "-78.2,39.7,-76.7,38.2"
    assert p["limit"] == 20 and p["dedupe"] == 1 and p["normalizecity"] == 1
    assert "bounded" not in p  # a bias, never a restriction


def test_the_viewbox_ranks_nearby_results_first(settings):
    """A viewbox on its own changes nothing in LocationIQ's order: probed 2026-12-11,
    "Kennedy Center" listed Denver and Hiram, Ohio ahead of Washington with and without
    it. `importancesort=0` is what ranks by nearness to the box, and it still does not
    restrict: "Kennedy Center Denver" with the same box still answered Denver."""
    settings.LOCATIONIQ_API_KEY = "k"
    settings.ADDRESS_BIAS_NEAR_FIRST = True
    with mock.patch("apps.integrations.geocoding.requests.get") as g:
        g.return_value.status_code = 200
        g.return_value.json.return_value = [POI]
        autocomplete("kennedy center", lat=38.95, lon=-77.45)
    p = _params_of(g)
    assert p["importancesort"] == 0
    assert "viewbox" in p and "bounded" not in p


def test_near_first_can_be_switched_off(settings):
    settings.LOCATIONIQ_API_KEY = "k"
    settings.ADDRESS_BIAS_NEAR_FIRST = False
    with mock.patch("apps.integrations.geocoding.requests.get") as g:
        g.return_value.status_code = 200
        g.return_value.json.return_value = [POI]
        autocomplete("kennedy center off", lat=38.95, lon=-77.45)
    p = _params_of(g)
    assert "importancesort" not in p
    assert "viewbox" in p


def test_without_coords_the_service_area_is_the_bias(settings):
    """A caller that sends no position still searches from the service area, not from
    nowhere: the box is built around ADDRESS_BIAS_CENTER."""
    settings.LOCATIONIQ_API_KEY = "k"
    settings.ADDRESS_BIAS_CENTER = (38.95, -77.45)
    settings.ADDRESS_BIAS_RADIUS_DEG = 0.75
    with mock.patch("apps.integrations.geocoding.requests.get") as g:
        g.return_value.status_code = 200
        g.return_value.json.return_value = [POI]
        autocomplete("dulles")
    assert _params_of(g)["viewbox"] == "-78.2,39.7,-76.7,38.2"


def test_bad_coords_fall_back_to_the_service_area(settings):
    settings.LOCATIONIQ_API_KEY = "k"
    settings.ADDRESS_BIAS_CENTER = (38.95, -77.45)
    settings.ADDRESS_BIAS_RADIUS_DEG = 0.75
    with mock.patch("apps.integrations.geocoding.requests.get") as g:
        g.return_value.status_code = 200
        g.return_value.json.return_value = [POI]
        autocomplete("dulles", lat="abc", lon="def")  # never raises
    assert _params_of(g)["viewbox"] == "-78.2,39.7,-76.7,38.2"


def test_view_forwards_coords(client, settings):
    settings.LOCATIONIQ_API_KEY = "k"
    client.force_login(UserFactory())
    with mock.patch("apps.integrations.geocoding.requests.get") as g:
        g.return_value.status_code = 200
        g.return_value.json.return_value = [POI]
        client.get(
            reverse("integrations:geocode_autocomplete"),
            {"q": "dulles", "lat": "38.95", "lon": "-77.45"},
        )
    assert "viewbox" in g.call_args.kwargs["params"]


STREET_HW = {
    "place_id": "321234735530",
    "lat": "39.1034772",
    "lon": "-77.5218607",
    "class": "highway",
    "type": "residential",
    "display_name": (
        "Big Spruce Square, Spring Lake, Leesburg, Loudoun County, Virginia, 20176, USA"
    ),
    "address": {
        "name": "Big Spruce Square",
        "house_number": "42748",
        "road": "Big Spruce Square",
        "city": "Leesburg",
        "state": "Virginia",
        "state_code": "va",
        "postcode": "20176",
        "country": "United States of America",
        "country_code": "us",
    },
}


def _one(settings, fixture, q="x"):
    settings.LOCATIONIQ_API_KEY = "k"
    with mock.patch("apps.integrations.geocoding.requests.get") as g:
        g.return_value.status_code = 200
        g.return_value.json.return_value = [fixture]
        return autocomplete(q)[0]


def test_decompose_uses_state_and_country_codes(settings):
    r = _one(settings, STREET_HW)
    assert r["state"] == "VA"
    assert r["country"] == "US"


def test_decompose_landmark_blank_for_a_street(settings):
    r = _one(settings, STREET_HW)
    assert r["landmark_name"] == ""  # class=highway → not a POI
    assert r["line1"] == "42748 Big Spruce Square"  # street still lands in line1


def test_decompose_landmark_kept_for_a_poi(settings):
    r = _one(settings, POI)  # POI fixture is class=aeroway
    assert r["landmark_name"] == "Logan International Airport"


def test_decompose_falls_back_to_full_state_without_code(settings):
    item = {**STREET_HW, "address": {**STREET_HW["address"]}}
    del item["address"]["state_code"]
    del item["address"]["country_code"]
    r = _one(settings, item)
    assert r["state"] == "Virginia"  # no code → full name unchanged
    assert r["country"] == "United States of America"


def _search(**kwargs):
    with mock.patch("apps.integrations.geocoding.requests.get") as g:
        g.return_value.status_code = 200
        g.return_value.json.return_value = [POI]
        autocomplete("hilton paris", **kwargs)
    return _params_of(g)


def test_autocomplete_is_us_only_by_default(settings):
    settings.LOCATIONIQ_API_KEY = "k"
    p = _search(lat=38.95, lon=-77.45)
    assert p["countrycodes"] == "us"
    assert "viewbox" in p


def test_international_search_is_worldwide_and_unbiased(settings):
    settings.LOCATIONIQ_API_KEY = "k"
    p = _search(lat=38.95, lon=-77.45, international=True)
    assert "countrycodes" not in p
    assert "viewbox" not in p
    assert "importancesort" not in p


def test_us_only_and_worldwide_results_cache_separately(settings):
    settings.LOCATIONIQ_API_KEY = "k"
    with mock.patch("apps.integrations.geocoding.requests.get") as g:
        g.return_value.status_code = 200
        g.return_value.json.return_value = [POI]
        autocomplete("heathrow cache probe")
        autocomplete("heathrow cache probe", international=True)
    assert g.call_count == 2


def _view_params(client, **query):
    client.force_login(UserFactory())
    with mock.patch("apps.integrations.geocoding.requests.get") as g:
        g.return_value.status_code = 200
        g.return_value.json.return_value = [POI]
        client.get(reverse("integrations:geocode_autocomplete"), query)
    return _params_of(g)


def test_view_defaults_to_us_only(client, settings, no_airports):
    settings.LOCATIONIQ_API_KEY = "k"
    assert _view_params(client, q="paris view default")["countrycodes"] == "us"


def test_view_passes_intl_through(client, settings, no_airports):
    settings.LOCATIONIQ_API_KEY = "k"
    assert "countrycodes" not in _view_params(client, q="paris view intl", intl="1")


# --- fix wave C (M-5): a US result without a state code still gets the two letters ---------

DC_POI = {
    "place_id": "778",
    "lat": "38.9165",
    "lon": "-77.0453",
    "class": "tourism",
    "type": "hotel",
    "display_name": "Washington Hilton, 1919, Connecticut Avenue Northwest, Washington, "
    "District of Columbia, 20009, USA",
    "address": {
        "name": "Washington Hilton",
        "house_number": "1919",
        "road": "Connecticut Avenue Northwest",
        "city": "Washington",
        "state": "District of Columbia",
        "postcode": "20009",
        "country": "United States of America",
        "country_code": "us",
    },
}


def test_a_us_result_without_a_state_code_takes_it_from_the_state_name(settings):
    r = _one(settings, DC_POI)
    assert (r["city"], r["state"], r["postal"]) == ("Washington", "DC", "20009")
    item = {**STREET_HW, "address": {**STREET_HW["address"], "state": "massachusetts"}}
    del item["address"]["state_code"]
    assert _one(settings, item, q="beacon")["state"] == "MA"


def test_a_us_result_with_a_state_code_keeps_the_code(settings):
    item = {**DC_POI, "address": {**DC_POI["address"], "state_code": "dc"}}
    assert _one(settings, item)["state"] == "DC"
    assert _one(settings, STREET_HW, q="spruce")["state"] == "VA"


def test_a_result_outside_the_us_keeps_its_region_name(settings):
    london = {
        **DC_POI,
        "display_name": "The Savoy, Strand, London, England, WC2R 0EZ, United Kingdom",
        "address": {
            "name": "The Savoy",
            "road": "Strand",
            "city": "London",
            "state": "England",
            "postcode": "WC2R 0EZ",
            "country": "United Kingdom",
            "country_code": "gb",
        },
    }
    r = _one(settings, london)
    assert (r["state"], r["country"]) == ("England", "GB")
    georgia = {**london, "address": {**london["address"], "state": "Georgia"}}
    assert _one(settings, georgia, q="tbilisi")["state"] == "Georgia", "named like a US state"
