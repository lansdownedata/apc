import pytest

from apps.accounts.factories import UserFactory
from apps.accounts.models import User
from apps.reports import registry
from apps.reports.registry import Report


@pytest.fixture(autouse=True)
def clean_registry():
    saved = dict(registry._REPORTS)
    yield
    registry._REPORTS.clear()
    registry._REPORTS.update(saved)


def make(key: str, **kw) -> Report:
    fields = {
        "title": key,
        "group": "Money",
        "question": "q",
        "description": "d",
        "default_preset": "n30",
        "filters": (),
        "columns": (),
        "rows": lambda rng, now: [],
        "card": lambda rows, rng, now: None,
    }
    return Report(key=key, **{**fields, **kw})


def test_register_and_get():
    report = make("x-one")
    registry.register(report)
    assert registry.get("x-one") is report
    assert registry.get("nope") is None


def test_register_rejects_duplicates():
    registry.register(make("x-dup"))
    with pytest.raises(ValueError):
        registry.register(make("x-dup"))


def test_register_rejects_an_unknown_default_preset():
    with pytest.raises(ValueError, match="n90"):
        registry.register(make("x-preset", default_preset="n90"))
    assert registry.get("x-preset") is None


@pytest.mark.django_db
def test_visible_to_hides_reports_from_non_admins():
    registry.register(make("x-a"))
    registry.register(make("x-b"))
    admin = UserFactory(role=User.Role.OWNER_ADMIN)
    agent = UserFactory(role=User.Role.AGENT)
    keys = [r.key for r in registry.visible_to(admin)]
    assert keys[-2:] == ["x-a", "x-b"]
    assert registry.visible_to(agent) == []


@pytest.mark.django_db
def test_visible_to_honours_custom_allowed():
    registry.register(make("x-open", allowed=lambda u: True))
    agent = UserFactory(role=User.Role.AGENT)
    assert [r.key for r in registry.visible_to(agent)] == ["x-open"]


def test_register_rejects_a_default_outside_the_reports_presets():
    with pytest.raises(ValueError, match="ytd"):
        registry.register(make("x-outside", default_preset="ytd"))
    registry.register(make("x-inside", default_preset="ytd", presets=("ytd", "all")))
    assert registry.get("x-inside").presets == ("ytd", "all")
