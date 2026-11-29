from unittest.mock import MagicMock, patch

import pytest
import requests
from django.core.management import call_command
from django.core.management.base import CommandError

from apps.integrations import twilio_verify
from apps.integrations.twilio_verify import TwilioVerifyError

POST = "apps.integrations.twilio_verify.requests.post"
BASE = "https://verify.twilio.com/v2/Services/VAtest"
PHONE = "+15715550142"


@pytest.fixture
def keys(settings) -> None:
    settings.TWILIO_API_KEY_SID = "SKtest"
    settings.TWILIO_API_KEY_SECRET = "secret"
    settings.TWILIO_VERIFY_SERVICE_SID = "VAtest"


def _resp(status: int, body: object) -> MagicMock:
    resp = MagicMock(status_code=status)
    if isinstance(body, Exception):
        resp.json.side_effect = body
    else:
        resp.json.return_value = body
    return resp


@pytest.mark.parametrize(
    "blank", ["TWILIO_API_KEY_SID", "TWILIO_API_KEY_SECRET", "TWILIO_VERIFY_SERVICE_SID"]
)
def test_configured_needs_all_three_settings(keys, settings, blank):
    assert twilio_verify.configured() is True
    setattr(settings, blank, "")
    assert twilio_verify.configured() is False


def test_start_posts_to_and_channel_with_basic_auth(keys):
    with patch(POST, return_value=_resp(201, {"sid": "VE1", "status": "pending"})) as post:
        assert twilio_verify.start(PHONE) == "VE1"
    assert post.call_args.args[0] == f"{BASE}/Verifications"
    kw = post.call_args.kwargs
    assert kw["data"] == {"To": PHONE, "Channel": "sms"}
    assert kw["auth"] == ("SKtest", "secret")
    assert kw["timeout"] == 8


@pytest.mark.parametrize("status", ["approved", "pending"])
def test_check_returns_approved_and_pending(keys, status):
    with patch(POST, return_value=_resp(200, {"status": status})) as post:
        assert twilio_verify.check(PHONE, "123456") == status
    assert post.call_args.args[0] == f"{BASE}/VerificationCheck"
    assert post.call_args.kwargs["data"] == {"To": PHONE, "Code": "123456"}


@pytest.mark.parametrize(
    ("status", "expected"),
    [
        ("max_attempts_reached", "max_attempts"),
        ("expired", "gone"),
        ("canceled", "gone"),
        ("deleted", "gone"),
        ("failed", "gone"),
    ],
)
def test_check_reads_a_closed_verification_on_a_200(keys, status, expected):
    with patch(POST, return_value=_resp(200, {"status": status})):
        assert twilio_verify.check(PHONE, "123456") == expected


def test_check_404_is_gone(keys):
    with patch(POST, return_value=_resp(404, {"code": 20404, "status": 404})):
        assert twilio_verify.check(PHONE, "123456") == "gone"


def test_check_60202_is_max_attempts(keys):
    with patch(POST, return_value=_resp(429, {"code": 60202, "status": 429})):
        assert twilio_verify.check(PHONE, "123456") == "max_attempts"


def test_start_60203_raises_rate_limited(keys):
    with patch(POST, return_value=_resp(429, {"code": 60203, "status": 429})):
        with pytest.raises(TwilioVerifyError) as info:
            twilio_verify.start(PHONE)
    exc = info.value
    assert (exc.code, exc.twilio_code, exc.status) == ("rate_limited", 60203, 429)


def test_start_400_raises_refused(keys):
    with patch(POST, return_value=_resp(400, {"code": 60200, "status": 400})):
        with pytest.raises(TwilioVerifyError) as info:
            twilio_verify.start(PHONE)
    assert (info.value.code, info.value.twilio_code) == ("refused", 60200)


def test_start_404_raises_refused(keys):
    with patch(POST, return_value=_resp(404, {"code": 20404, "status": 404})):
        with pytest.raises(TwilioVerifyError) as info:
            twilio_verify.start(PHONE)
    assert info.value.code == "refused"


def test_500_raises_server(keys):
    with patch(POST, return_value=_resp(503, ValueError("not json"))):
        with pytest.raises(TwilioVerifyError) as info:
            twilio_verify.start(PHONE)
    assert (info.value.code, info.value.status, info.value.twilio_code) == ("server", 503, 0)


def test_timeout_raises_transport(keys):
    with patch(POST, side_effect=requests.Timeout()):
        with pytest.raises(TwilioVerifyError) as info:
            twilio_verify.check(PHONE, "123456")
    assert (info.value.code, info.value.status) == ("transport", 0)


def test_blank_keys_raise_not_configured_without_a_request(settings):
    settings.TWILIO_API_KEY_SID = ""
    settings.TWILIO_API_KEY_SECRET = ""
    settings.TWILIO_VERIFY_SERVICE_SID = ""
    with patch(POST) as post:
        with pytest.raises(TwilioVerifyError) as started:
            twilio_verify.start(PHONE)
        with pytest.raises(TwilioVerifyError) as checked:
            twilio_verify.check(PHONE, "123456")
    assert started.value.code == checked.value.code == "not_configured"
    post.assert_not_called()


def test_success_without_a_sid_is_bad_response(keys):
    with patch(POST, return_value=_resp(201, {})):
        with pytest.raises(TwilioVerifyError) as info:
            twilio_verify.start(PHONE)
    assert info.value.code == "bad_response"


def test_error_text_never_carries_the_code(keys):
    body = {"code": 20500, "message": "echo 654321", "status": 500}
    with patch(POST, return_value=_resp(500, body)):
        with pytest.raises(TwilioVerifyError) as info:
            twilio_verify.check(PHONE, "654321")
    assert "654321" not in str(info.value)
    assert "654321" not in repr(info.value.args)


def test_probe_starts_a_verification(keys, capsys):
    with patch("apps.integrations.twilio_verify.start", return_value="VE9") as start:
        call_command("twilio_verify_probe", "--to", PHONE)
    start.assert_called_once_with(PHONE)
    assert "VE9" in capsys.readouterr().out


def test_probe_checks_a_code(keys, capsys):
    with patch("apps.integrations.twilio_verify.check", return_value="approved") as check:
        call_command("twilio_verify_probe", "--to", PHONE, "--code", "123456")
    check.assert_called_once_with(PHONE, "123456")
    assert "approved" in capsys.readouterr().out


def test_probe_reports_a_failure_as_command_error(keys):
    err = TwilioVerifyError("refused", status=400, twilio_code=60200)
    with patch("apps.integrations.twilio_verify.start", side_effect=err):
        with pytest.raises(CommandError, match="refused.*60200"):
            call_command("twilio_verify_probe", "--to", PHONE)
