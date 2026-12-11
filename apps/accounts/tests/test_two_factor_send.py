import re
from datetime import timedelta
from unittest.mock import MagicMock, patch

import pytest
import requests
from django.utils import timezone

from apps.accounts import two_factor
from apps.accounts.factories import SignInCodeFactory, UserFactory
from apps.accounts.models import SignInCode
from apps.accounts.two_factor import Delivery, ResendLimited, Subject
from apps.integrations.twilio_verify import TwilioVerifyError

pytestmark = pytest.mark.django_db

START = "apps.integrations.twilio_verify.start"
CHECK = "apps.integrations.twilio_verify.check"
POST = "apps.integrations.twilio_verify.requests.post"
SERVER_DOWN = TwilioVerifyError("server", status=500)


@pytest.fixture(autouse=True)
def twilio_keys(settings):
    """Texting is set up, as in production, and no request can leave the machine: a test that
    does not stand in for Twilio itself gets a dead line."""
    settings.TWILIO_API_KEY_SID = "SKtest"
    settings.TWILIO_API_KEY_SECRET = "secret"
    settings.TWILIO_VERIFY_SERVICE_SID = "VAtest"
    with patch(POST, side_effect=requests.ConnectionError()):
        yield


@pytest.fixture
def no_twilio(settings) -> None:
    """Blank keys: the local mode where every code goes by email."""
    settings.TWILIO_VERIFY_SERVICE_SID = ""


@pytest.fixture
def subject() -> Subject:
    user = UserFactory(phone="+15715550142", first_name="Tarrick", email="t@example.com")
    return two_factor.staff_subject(user)


def _emailed_code(mail) -> str:
    return "".join(re.search(r"(\d{3}) (\d{3})", mail.body).groups())


def test_sms_goes_through_twilio(subject, mailoutbox):
    with patch(START, return_value="VE1") as start:
        d = two_factor.send_code(subject)
    assert d == Delivery(channel="sms", fell_back=False)
    assert d.sent
    start.assert_called_once_with("+15715550142", timeout=two_factor.SMS_TIMEOUT)
    assert two_factor.SMS_TIMEOUT == 8
    row = SignInCode.objects.get()
    assert (row.channel, row.twilio_sid) == ("sms", "VE1")
    assert mailoutbox == []


def test_a_refused_text_is_never_emailed_to_someone_with_a_phone(subject, mailoutbox):
    err = TwilioVerifyError("refused", status=400, twilio_code=60200)
    with patch(START, side_effect=err):
        d = two_factor.send_code(subject)
    assert d == Delivery(channel="", fell_back=False)
    assert not d.sent
    assert mailoutbox == []
    # The code nobody received is dead, so it cannot be guessed either.
    assert SignInCode.objects.get().consumed_at is not None
    with patch(CHECK) as check:
        assert two_factor.verify(subject, "123456") is two_factor.Verdict.MISSING
    check.assert_not_called()


@pytest.mark.parametrize(
    "error",
    [TimeoutError(), TwilioVerifyError("rate_limited", status=429), SERVER_DOWN],
)
def test_no_failed_text_falls_back_to_email(subject, mailoutbox, error):
    with patch(START, side_effect=error):
        d = two_factor.send_code(subject)
    assert d == Delivery(channel="", fell_back=False)
    assert mailoutbox == []


def test_asking_for_email_is_not_honoured_for_someone_with_a_phone(subject, mailoutbox):
    with patch(START, return_value="VE1") as start:
        d = two_factor.send_code(subject, prefer="email")
    assert d == Delivery(channel="sms", fell_back=False)
    start.assert_called_once()
    assert mailoutbox == []
    assert SignInCode.objects.get().channel == "sms"


def test_text_only_needs_a_phone_and_twilio(subject, settings):
    assert two_factor.text_only(subject)
    assert not two_factor.text_only(two_factor.staff_subject(UserFactory(phone="")))
    settings.TWILIO_API_KEY_SECRET = ""
    assert not two_factor.text_only(subject)


def test_without_twilio_a_phone_user_is_emailed(subject, mailoutbox, no_twilio):
    d = two_factor.send_code(subject)
    assert d == Delivery(channel="email", fell_back=True)
    assert len(mailoutbox) == 1
    mail = mailoutbox[0]
    assert mail.subject == "Your All Pro Charter sign-in code"
    assert mail.to == ["t@example.com"]
    row = SignInCode.objects.get()
    assert (row.channel, row.twilio_sid) == ("email", "")
    with patch(CHECK) as check:
        assert two_factor.verify(subject, _emailed_code(mail)) is two_factor.Verdict.OK
    check.assert_not_called()


def test_without_twilio_asking_for_email_is_honoured(subject, mailoutbox, no_twilio):
    d = two_factor.send_code(subject, prefer="email")
    assert d == Delivery(channel="email", fell_back=False)
    assert len(mailoutbox) == 1


def test_blank_twilio_keys_fall_back_to_email(subject, mailoutbox, no_twilio):
    with patch(POST) as post:
        d = two_factor.send_code(subject)
    post.assert_not_called()
    assert d == Delivery(channel="email", fell_back=True)
    assert len(mailoutbox) == 1


def test_no_phone_goes_straight_to_email(mailoutbox):
    s = two_factor.staff_subject(UserFactory(phone="", email="n@example.com"))
    with patch(START) as start:
        d = two_factor.send_code(s)
    start.assert_not_called()
    assert d == Delivery(channel="email", fell_back=False)
    assert len(mailoutbox) == 1


def test_both_failing_reports_nothing_sent(subject, no_twilio):
    with patch("apps.accounts.two_factor.send_html_email", return_value=False):
        d = two_factor.send_code(subject)
    assert d == Delivery(channel="", fell_back=True)
    assert not d.sent


def test_email_request_counts_toward_the_hourly_limit(mailoutbox):
    subject = two_factor.staff_subject(UserFactory(phone="", email="n@example.com"))
    base = timezone.now()
    for i in range(two_factor.RESEND_PER_HOUR):
        with patch("django.utils.timezone.now", return_value=base + timedelta(seconds=61 * i)):
            two_factor.send_code(subject)
    with (
        patch(
            "django.utils.timezone.now",
            return_value=base + timedelta(seconds=61 * two_factor.RESEND_PER_HOUR),
        ),
        pytest.raises(ResendLimited),
    ):
        two_factor.send_code(subject)


def test_send_goes_while_outbound_is_off(subject, settings, mailoutbox):
    settings.OUTBOUND_ENABLED = False
    settings.TWILIO_API_KEY_SID = "SKtest"
    settings.TWILIO_API_KEY_SECRET = "secret"
    settings.TWILIO_VERIFY_SERVICE_SID = "VAtest"
    response = MagicMock(status_code=201)
    response.json.return_value = {"sid": "VE4", "status": "pending"}
    with patch(POST, return_value=response) as post:
        d = two_factor.send_code(subject)
    assert d.channel == "sms"
    post.assert_called_once()
    s2 = two_factor.staff_subject(UserFactory(phone="", email="x@example.com"))
    two_factor.send_code(s2)
    assert len(mailoutbox) == 1


def test_email_html_shows_spaced_code_and_reason(subject, mailoutbox, no_twilio):
    two_factor.send_code(subject)
    html = mailoutbox[0].alternatives[0][0]
    assert re.search(r"\d{3}&nbsp;\d{3}", html)
    assert "ending in 0142" in html
    assert "Hi Tarrick," in html
    assert "someone has your password" in html


def test_mask_phone_and_email():
    assert two_factor.mask_phone("+15715550142") == "0142"
    assert two_factor.mask_email("moe@example.com") == "m•••@example.com"


def test_is_code_echo_by_uid_and_by_body(subject):
    SignInCodeFactory(user_id=subject.pk, podium_message_uid="m-5")
    assert two_factor.is_code_echo("m-5", "anything")
    assert two_factor.is_code_echo("other", "X: your sign-in code is 123456. It expires")
    assert not two_factor.is_code_echo("", "On our way!")
    assert not two_factor.is_code_echo("", "")


def test_the_failure_log_never_carries_a_code(subject, caplog):
    err = TwilioVerifyError("rate_limited", status=429, twilio_code=60203)
    with patch(START, side_effect=err), caplog.at_level("DEBUG"):
        two_factor.send_code(subject)
    text = " ".join(r.getMessage() for r in caplog.records)
    assert "TwilioVerifyError" in text
    assert "rate_limited 60203" in text
    assert "...0142" in text
    assert not re.search(r"\b\d{6}\b", text)


def _lock_the_texted_code(subject) -> None:
    with patch(START, return_value="VE1"):
        two_factor.send_code(subject)
    with patch(CHECK, return_value="pending"):
        verdicts = [two_factor.verify(subject, "000000") for _ in range(5)]
    assert verdicts[-1] is two_factor.Verdict.LOCKED


def test_after_a_texted_code_locks_nothing_goes_until_it_expires(subject, mailoutbox):
    base = timezone.now()
    _lock_the_texted_code(subject)
    with (
        patch("django.utils.timezone.now", return_value=base + timedelta(seconds=61)),
        patch(START) as start,
    ):
        d = two_factor.send_code(subject)
    assert d == Delivery(channel="", fell_back=False)
    start.assert_not_called()
    assert mailoutbox == []


def test_texts_resume_once_the_locked_code_has_expired(subject, mailoutbox):
    base = timezone.now()
    _lock_the_texted_code(subject)
    later = base + two_factor.CODE_TTL + timedelta(seconds=5)
    with patch("django.utils.timezone.now", return_value=later), patch(START) as start:
        start.return_value = "VE2"
        d = two_factor.send_code(subject)
    assert d == Delivery(channel="sms", fell_back=False)
    start.assert_called_once()
    assert mailoutbox == []


def test_a_locked_emailed_code_does_not_stop_the_next_text(subject, mailoutbox, settings):
    base = timezone.now()
    settings.TWILIO_VERIFY_SERVICE_SID = ""
    two_factor.send_code(subject)
    assert [two_factor.verify(subject, "x") for _ in range(5)][-1] is two_factor.Verdict.LOCKED
    settings.TWILIO_VERIFY_SERVICE_SID = "VAtest"
    with (
        patch("django.utils.timezone.now", return_value=base + timedelta(seconds=61)),
        patch(START, return_value="VE1") as start,
    ):
        d = two_factor.send_code(subject)
    assert d == Delivery(channel="sms", fell_back=False)
    start.assert_called_once()
