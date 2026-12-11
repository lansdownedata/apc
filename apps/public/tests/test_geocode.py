from unittest.mock import patch

from django.core.cache import cache
from django.test import Client, override_settings
from django.urls import reverse


@override_settings(LOCATIONIQ_API_KEY="k")
def test_geocode_is_public_and_returns_results(db):
    # The suite blanks the real key (conftest); `degraded` is about a *configured* key.
    stub = [{"line1": "123 Main St"}]
    with patch("apps.public.views.merged_autocomplete", return_value=stub) as m:
        resp = Client().get(reverse("public:geocode"), {"q": "123 Main"})
    assert resp.status_code == 200
    body = resp.json()
    assert body["results"] == [{"line1": "123 Main St"}]
    assert body["degraded"] is False
    m.assert_called_once()


@override_settings(LOCATIONIQ_API_KEY="")
def test_geocode_degraded_when_key_missing(db):
    resp = Client().get(reverse("public:geocode"), {"q": "anything"})
    assert resp.status_code == 200
    assert resp.json() == {"results": [], "degraded": True}


def test_geocode_throttles_per_ip(db):
    from apps.public import views

    with patch("apps.public.views.merged_autocomplete", return_value=[]):
        with override_settings(LOCATIONIQ_API_KEY="x"):
            client = Client()
            over = None
            for _ in range(views.GEOCODE_THROTTLE_LIMIT + 1):
                over = client.get(reverse("public:geocode"), {"q": "a"})
    assert over.status_code == 429


def test_geocode_short_query_skips_api(db):
    cache.clear()
    with override_settings(LOCATIONIQ_API_KEY="x"):
        with patch("apps.public.views.merged_autocomplete", return_value=[]) as m:
            resp = Client().get(reverse("public:geocode"), {"q": "ab"})
    assert resp.status_code == 200
    assert resp.json() == {"results": [], "degraded": False}
    m.assert_not_called()


@override_settings(LOCATIONIQ_API_KEY="k")
def test_public_geocode_ignores_intl(db):
    with patch("apps.public.views.merged_autocomplete", return_value=[]) as m:
        Client().get(reverse("public:geocode"), {"q": "london intl", "intl": "1"})
    assert m.call_args.kwargs.get("international", False) is False
