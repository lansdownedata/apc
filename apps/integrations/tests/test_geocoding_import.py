"""The address lookups the trip import makes (APC-144). `requests.get` is mocked."""

from decimal import Decimal
from unittest.mock import MagicMock, patch

import pytest
import requests

from apps.integrations import geocoding


@pytest.fixture(autouse=True)
def liq_key(settings):
    settings.LOCATIONIQ_API_KEY = "liq-key"


def _response(status=200, json_data=None, text=""):
    resp = MagicMock()
    resp.status_code = status
    resp.json.return_value = json_data if json_data is not None else []
    resp.text = text
    return resp


def test_geocode_us_returns_coordinates_from_a_us_only_search():
    with patch.object(geocoding.requests, "get") as get:
        get.return_value = _response(json_data=[{"lat": "38.8977", "lon": "-77.0365"}])
        lat, lng = geocoding.geocode_us("1600 Pennsylvania Ave NW, Washington, DC 20500", timeout=5)
    assert (lat, lng) == (Decimal("38.8977"), Decimal("-77.0365"))
    params = get.call_args.kwargs["params"]
    assert params["countrycodes"] == "us"
    assert params["limit"] == 1
    assert get.call_args.kwargs["timeout"] == 5


@pytest.mark.parametrize("status,body", [(200, []), (404, {"error": "Unable to geocode"})])
def test_geocode_us_not_found(status, body):
    with patch.object(geocoding.requests, "get") as get:
        get.return_value = _response(status=status, json_data=body)
        with pytest.raises(geocoding.GeocodeError) as caught:
            geocoding.geocode_us("Nowhere Rd, Nowhere, ZZ")
    assert not isinstance(caught.value, geocoding.GeocodeUnavailable)


@pytest.mark.parametrize("status", [429, 500, 503])
def test_geocode_us_busy_is_unavailable(status):
    with patch.object(geocoding.requests, "get") as get:
        get.return_value = _response(status=status, text="Rate Limited")
        with pytest.raises(geocoding.GeocodeUnavailable):
            geocoding.geocode_us("1 Main St, Reston, VA")


def test_geocode_us_timeout_is_unavailable():
    with patch.object(geocoding.requests, "get", side_effect=requests.Timeout):
        with pytest.raises(geocoding.GeocodeUnavailable):
            geocoding.geocode_us("1 Main St, Reston, VA")


def test_geocode_us_without_a_key_is_an_error_not_unavailable(settings):
    settings.LOCATIONIQ_API_KEY = ""
    with patch.object(geocoding.requests, "get") as get:
        with pytest.raises(geocoding.GeocodeError) as caught:
            geocoding.geocode_us("1 Main St, Reston, VA")
    assert not isinstance(caught.value, geocoding.GeocodeUnavailable)
    get.assert_not_called()


def test_drive_seconds_takes_a_timeout():
    with patch.object(geocoding.requests, "get") as get:
        get.return_value = _response(json_data={"routes": [{"duration": 1800.4}]})
        assert geocoding.drive_seconds(38.9, -77.0, 38.95, -77.45, timeout=5) == 1800
    assert get.call_args.kwargs["timeout"] == 5


def test_remembered_drive_seconds_answer_without_a_request():
    geocoding.remember_drive_seconds(38.9, -77.0, 38.95, -77.45, 1500)
    geocoding.remember_drive_seconds(39.0, -77.0, 39.5, -77.5, None)
    with patch.object(geocoding.requests, "get") as get:
        assert geocoding.drive_seconds(38.9, -77.0, 38.95, -77.45) == 1500
        assert geocoding.drive_seconds(39.0, -77.0, 39.5, -77.5) is None
    get.assert_not_called()
