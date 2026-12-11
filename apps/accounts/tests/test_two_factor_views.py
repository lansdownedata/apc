import html
import re
from datetime import timedelta
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

import pytest
from django.core.management import call_command
from django.core.management.base import SystemCheckError
from django.urls import reverse
from django.utils import timezone

from apps.accounts import two_factor
from apps.accounts.factories import UserFactory
from apps.accounts.models import SignInCode
from apps.integrations.twilio_verify import TwilioVerifyError

pytestmark = pytest.mark.django_db

PW = "a-long-test-password-1"
NOW = "django.utils.timezone.now"
START = "apps.integrations.twilio_verify.start"
CHECK = "apps.integrations.twilio_verify.check"
MAIL_CODE = re.compile(r"\b(\d{3}) (\d{3})\b")
DEVICE_COOKIE = two_factor.COOKIES["staff"][0]


def _code_for(phone: str) -> str:
    """The code the stand-in Twilio texts to a number: fixed per number, as Twilio's own is
    while a verification is pending."""
    return "9" + phone[-5:]


@pytest.fixture(autouse=True)
def texts(settings):
    """Every number Twilio would have texted. Nothing leaves the machine. Texting is set up,
    as in production."""
    settings.TWILIO_API_KEY_SID = "SKtest"
    settings.TWILIO_API_KEY_SECRET = "secret"
    settings.TWILIO_VERIFY_SERVICE_SID = "VAtest"
    phones: list[str] = []

    def start(phone: str, *, timeout: int = 8) -> str:
        phones.append(phone)
        return f"VE{len(phones)}"

    def check(phone: str, code: str, *, timeout: int = 8) -> str:
        return "approved" if phone in phones and code == _code_for(phone) else "pending"

    with patch(START, side_effect=start), patch(CHECK, side_effect=check):
        yield phones


@pytest.fixture
def no_twilio(settings):
    """Blank keys, the local mode: no text can go, so every code is emailed."""
    settings.TWILIO_VERIFY_SERVICE_SID = ""
    with patch(START, side_effect=TwilioVerifyError("not_configured")):
        yield


@pytest.fixture
def staff():
    user = UserFactory(
        username="tarrick@allprocharter.com",
        email="tarrick@allprocharter.com",
        first_name="Tarrick",
        phone="+15715550142",
    )
    user.set_password(PW)
    user.save()
    return user


def _password(client, user, next_url: str = ""):
    url = reverse("login") + (f"?next={next_url}" if next_url else "")
    return client.post(url, {"username": user.username, "password": PW})


def _last_text_code(phones: list[str]) -> str:
    return _code_for(phones[-1])


@pytest.fixture
def sent_code(client, staff, texts):
    """Pass the password step and hand back the code that was texted."""

    def go(next_url: str = "") -> str:
        response = _password(client, staff, next_url)
        assert response.status_code == 302 and response.url == reverse("login_code")
        return _last_text_code(texts)

    return go


def _page(response) -> str:
    """The page text as a reader sees it (apostrophes unescaped)."""
    return html.unescape(response.content.decode())


def _signed_in(client) -> bool:
    return "_auth_user_id" in client.session


def test_correct_password_alone_gives_no_session(client, staff):
    r = client.post(reverse("login"), {"username": staff.username, "password": PW})
    assert r.status_code == 302 and r.url == reverse("login_code")
    assert "_auth_user_id" not in client.session
    assert client.get(reverse("dashboard")).status_code == 302


def test_wrong_password_shows_the_login_form_again(client, staff, texts):
    r = client.post(reverse("login"), {"username": staff.username, "password": "nope"})
    assert r.status_code == 200
    assert texts == []
    assert not SignInCode.objects.exists()


def test_code_page_says_where_the_text_went(client, staff, sent_code):
    sent_code()
    page = _page(client.get(reverse("login_code")))
    assert "Enter your sign-in code" in page
    assert "We texted a 6-digit code to the number ending in 0142." in page
    assert 'autocomplete="one-time-code"' in page and 'inputmode="numeric"' in page
    assert "Remember this device for 30 days" in page
    assert "Resend code" in page
    assert "Email me a code instead" not in page
    assert 'value="email"' not in page
    assert "+15715550142" not in page


def test_correct_code_signs_in_and_honours_next(client, staff, sent_code):
    code = sent_code("/portal/leads/")
    r = client.post(reverse("login_code"), {"code": code, "remember": "1"})
    assert r.status_code == 302 and r.url == "/portal/leads/"
    assert int(client.session["_auth_user_id"]) == staff.pk
    assert two_factor.pending(_FakeRequest(client), "staff") is None


def test_code_with_a_space_is_accepted(client, staff, sent_code):
    code = sent_code()
    r = client.post(reverse("login_code"), {"code": f"{code[:3]} {code[3:]}"})
    assert r.status_code == 302 and _signed_in(client)


def test_external_next_is_ignored(client, staff, sent_code):
    code = sent_code("https://evil.test/")
    r = client.post(reverse("login_code"), {"code": code})
    assert r.status_code == 302 and r.url == reverse("dashboard")


def test_wrong_code_shows_error_and_no_session(client, staff, sent_code):
    code = sent_code()
    wrong = "000000" if code != "000000" else "111111"
    r = client.post(reverse("login_code"), {"code": wrong})
    assert r.status_code == 200
    page = _page(r)
    assert "That code isn't right. Check it and try again." in page
    assert 'role="alert"' in page
    assert not _signed_in(client)


def test_twilio_outage_at_the_code_step_says_so_and_keeps_the_try(client, staff, sent_code):
    code = sent_code()
    with patch(CHECK, side_effect=TwilioVerifyError("transport")):
        r = client.post(reverse("login_code"), {"code": code})
    assert r.status_code == 200
    assert "We couldn't check that code just now. Try again in a moment." in _page(r)
    assert not _signed_in(client)
    r = client.post(reverse("login_code"), {"code": code})
    assert r.status_code == 302 and _signed_in(client)


def test_five_wrong_codes_lock_it(client, staff, sent_code):
    code = sent_code()
    wrong = "000000" if code != "000000" else "111111"
    for _ in range(5):
        r = client.post(reverse("login_code"), {"code": wrong})
    assert "Too many tries. Request a new code." in _page(r)
    r = client.post(reverse("login_code"), {"code": code})
    assert "Too many tries. Request a new code." in _page(r)
    assert not _signed_in(client)


def test_expired_code_says_so(client, staff, sent_code):
    code = sent_code()
    row = SignInCode.objects.get()
    row.expires_at = timezone.now() - timedelta(seconds=1)
    row.save(update_fields=["expires_at"])
    r = client.post(reverse("login_code"), {"code": code})
    assert "That code has expired. Request a new one." in _page(r)
    assert not _signed_in(client)


def test_remember_ticked_sets_cookie_and_skips_code_next_time(client, staff, sent_code, texts):
    code = sent_code()
    r = client.post(reverse("login_code"), {"code": code, "remember": "1"})
    cookie = r.cookies[DEVICE_COOKIE]
    assert cookie["httponly"] and cookie["samesite"] == "Lax"
    client.logout()
    client.cookies[DEVICE_COOKIE] = cookie.value
    sent = len(texts)
    r = _password(client, staff)
    assert r.status_code == 302 and r.url == reverse("dashboard")
    assert _signed_in(client)
    assert len(texts) == sent


def test_remember_unticked_sets_no_cookie(client, staff, sent_code):
    code = sent_code()
    r = client.post(reverse("login_code"), {"code": code})
    assert DEVICE_COOKIE not in r.cookies
    assert _signed_in(client)


def test_remembered_cookie_dies_with_a_password_change(client, staff, sent_code):
    code = sent_code()
    r = client.post(reverse("login_code"), {"code": code, "remember": "1"})
    client.logout()
    client.cookies[DEVICE_COOKIE] = r.cookies[DEVICE_COOKIE].value
    staff.set_password(PW + "x")
    staff.save()
    r = client.post(reverse("login"), {"username": staff.username, "password": PW + "x"})
    assert r.url == reverse("login_code")
    assert not _signed_in(client)


def test_code_page_without_pending_redirects_to_login(client):
    r = client.get(reverse("login_code"))
    assert r.status_code == 302 and r.url == reverse("login")
    r = client.post(reverse("login_code"), {"code": "123456"})
    assert r.status_code == 302 and r.url == reverse("login")
    r = client.post(reverse("login_code_resend"), {"channel": "sms"})
    assert r.status_code == 302 and r.url == reverse("login")


def test_signed_in_user_on_the_code_page_goes_to_the_dashboard(client, staff):
    client.force_login(staff)
    r = client.get(reverse("login_code"))
    assert r.status_code == 302 and r.url == reverse("dashboard")


def test_pending_older_than_ten_minutes_redirects_to_login(client, staff, texts):
    _password(client, staff)
    code = _last_text_code(texts)
    later = timezone.now() + timedelta(seconds=two_factor.PENDING_TTL + 1)
    with patch(NOW, return_value=later):
        r = client.post(reverse("login_code"), {"code": code})
    assert r.status_code == 302 and r.url == reverse("login")
    assert not _signed_in(client)


def test_deactivated_mid_flow_is_refused(client, staff, sent_code):
    code = sent_code()
    staff.is_active = False
    staff.save(update_fields=["is_active"])
    r = client.post(reverse("login_code"), {"code": code})
    assert r.status_code == 302 and r.url == reverse("login")
    assert not _signed_in(client)
    assert two_factor.pending(_FakeRequest(client), "staff") is None
    page = _page(client.get(r.url))
    assert re.search(
        r'role="alert"[^>]*>\s*<span[^>]*>.*?</span>\s*<span>That username', page, re.S
    )


def test_staff_code_page_is_never_cached(client, staff, sent_code):
    sent_code()
    r = client.get(reverse("login_code"))
    assert "no-cache" in r["Cache-Control"] or "max-age=0" in r["Cache-Control"]
    assert "no-cache" in client.post(reverse("login_code_resend"), {})["Cache-Control"]


def test_a_timed_out_sign_in_says_so(client, staff, sent_code):
    sent_code()
    later = timezone.now() + timedelta(seconds=two_factor.PENDING_TTL + 1)
    with patch(NOW, return_value=later):
        r = client.get(reverse("login_code"))
        assert r.status_code == 302 and r.url == reverse("login")
        page = _page(client.get(r.url))
    assert "Your sign-in timed out. Enter your password again." in page
    assert 'role="alert"' in page
    assert "timed out" not in _page(client.get(reverse("login")))


def test_a_timed_out_resend_says_so_and_never_started_is_silent(client, staff, sent_code):
    assert "timed out" not in _page(client.get(client.get(reverse("login_code")).url))
    sent_code()
    later = timezone.now() + timedelta(seconds=two_factor.PENDING_TTL + 1)
    with patch(NOW, return_value=later):
        r = client.post(reverse("login_code_resend"), {"channel": "sms"})
        assert "Your sign-in timed out." in _page(client.get(r.url))


def test_resend_texts_again_and_reports_the_limit(client, staff, texts):
    _password(client, staff)
    first = _last_text_code(texts)
    r = client.post(reverse("login_code_resend"), {"channel": "sms"}, follow=True)
    assert "You can request another code in 60 seconds." in _page(r)
    assert len(texts) == 1

    later = timezone.now() + timedelta(seconds=61)
    with patch(NOW, return_value=later):
        r = client.post(reverse("login_code_resend"), {"channel": "sms"})
        assert r.status_code == 302 and r.url == reverse("login_code")
        assert len(texts) == 2
        second = _last_text_code(texts)
        if first != second:
            assert client.post(reverse("login_code"), {"code": first}).status_code == 200
        r = client.post(reverse("login_code"), {"code": second})
    assert r.status_code == 302 and _signed_in(client)


def test_asking_for_an_emailed_code_is_refused_for_a_phone_user(client, staff, texts, mailoutbox):
    _password(client, staff)
    first = _last_text_code(texts)
    later = timezone.now() + timedelta(seconds=61)
    with patch(NOW, return_value=later):
        r = client.post(reverse("login_code_resend"), {"channel": "email"})
        assert r.status_code == 302 and r.url == reverse("login_code")
        page = _page(client.get(reverse("login_code")))
        assert "Codes for this account are sent by text only." in page
        assert "emailed" not in page
        assert mailoutbox == [] and len(texts) == 1
        assert SignInCode.objects.count() == 1
        assert not _signed_in(client)
        # The texted code is untouched and still the only way in.
        r = client.post(reverse("login_code"), {"code": first})
    assert r.status_code == 302 and _signed_in(client)


def test_email_me_a_code_instead_without_twilio(client, staff, mailoutbox, no_twilio):
    _password(client, staff)
    page = _page(client.get(reverse("login_code")))
    assert "The text didn't go through, so we emailed the code to t•••@allprocharter.com." in page
    assert "Email me a code instead" in page
    later = timezone.now() + timedelta(seconds=61)
    with patch(NOW, return_value=later):
        client.post(reverse("login_code_resend"), {"channel": "email"})
        page = _page(client.get(reverse("login_code")))
        assert "We emailed a 6-digit code to t•••@allprocharter.com." in page
        assert len(mailoutbox) == 2
        code = "".join(MAIL_CODE.search(mailoutbox[-1].body).groups())
        r = client.post(reverse("login_code"), {"code": code})
    assert r.status_code == 302 and _signed_in(client)


def test_staff_without_phone_gets_email_code(client, mailoutbox, texts):
    user = UserFactory(username="nophone", email="nobody@allprocharter.com", phone="")
    user.set_password(PW)
    user.save()
    r = _password(client, user)
    assert r.url == reverse("login_code")
    assert texts == [] and len(mailoutbox) == 1
    page = _page(client.get(reverse("login_code")))
    assert "We emailed a 6-digit code to n•••@allprocharter.com." in page
    assert "Email me a code instead" not in page


@pytest.mark.parametrize(
    "error",
    [TwilioVerifyError("server", status=500), TwilioVerifyError("rate_limited", status=429)],
)
def test_a_failed_text_is_not_emailed_and_the_page_says_so(client, staff, mailoutbox, error):
    with patch(START, side_effect=error):
        r = _password(client, staff)
    assert r.url == reverse("login_code")
    page = _page(client.get(reverse("login_code")))
    assert "We couldn't text your code. Try again shortly, or ask an Admin." in page
    assert "We texted" not in page and "emailed" not in page
    assert "Email me a code instead" not in page
    assert mailoutbox == []
    assert not _signed_in(client)


def test_a_resend_that_cannot_be_texted_is_not_emailed(client, staff, texts, mailoutbox):
    _password(client, staff)
    later = timezone.now() + timedelta(seconds=61)
    with patch(NOW, return_value=later), patch(START, side_effect=TimeoutError()):
        client.post(reverse("login_code_resend"), {"channel": "sms"})
        page = _page(client.get(reverse("login_code")))
    assert "We couldn't text your code. Try again shortly, or ask an Admin." in page
    assert mailoutbox == []


def test_password_reset_by_email_still_needs_the_texted_code(client, staff, texts, mailoutbox):
    """Owning the mailbox is not enough: a reset password opens only the code step, and the
    code goes to the phone."""
    client.post(reverse("password_reset"), {"email": staff.email})
    assert len(mailoutbox) == 1
    link = re.search(r"https?://[^/]+(/\S+)", mailoutbox[0].body).group(1)
    hop = client.get(link)
    assert hop.status_code == 302
    new = "a-brand-new-password-2"
    r = client.post(hop.url, {"new_password1": new, "new_password2": new})
    assert r.status_code == 302
    assert not _signed_in(client)

    r = client.post(reverse("login"), {"username": staff.username, "password": new})
    assert r.status_code == 302 and r.url == reverse("login_code")
    assert not _signed_in(client)
    assert texts == [staff.phone]
    assert len(mailoutbox) == 1  # the reset link only; no code went by email
    later = timezone.now() + timedelta(seconds=61)
    with patch(NOW, return_value=later):
        client.post(reverse("login_code_resend"), {"channel": "email"})
    assert len(mailoutbox) == 1
    assert not _signed_in(client)
    assert client.get(reverse("dashboard")).status_code == 302


def test_text_failure_falls_back_to_email_without_twilio(client, staff, mailoutbox, no_twilio):
    _password(client, staff)
    page = _page(client.get(reverse("login_code")))
    assert "The text didn't go through, so we emailed the code to t•••@allprocharter.com." in page
    assert len(mailoutbox) == 1


def test_nothing_sent_is_reported(client, staff, no_twilio):
    with patch("apps.accounts.two_factor.send_html_email", return_value=False):
        r = _password(client, staff)
    assert r.url == reverse("login_code")
    assert not _signed_in(client)
    page = _page(client.get(reverse("login_code")))
    assert "We couldn't send your code. Try again in a moment." in page


def test_an_admin_can_rescue_a_locked_out_user_by_changing_their_phone(client, staff, texts):
    admin = UserFactory(role="owner_admin", phone="+15715550100")
    admin_client = client.__class__()
    admin_client.force_login(admin)
    r = admin_client.post(
        reverse("user_detail", args=[staff.pk]), {"phone_form": "1", "phone": "(571) 555-0177"}
    )
    assert r.status_code == 302
    staff.refresh_from_db()
    assert staff.phone == "+15715550177"
    _password(client, staff)
    assert texts == ["+15715550177"]
    r = client.post(reverse("login_code"), {"code": _last_text_code(texts)})
    assert r.status_code == 302 and _signed_in(client)


def test_a_quick_second_password_hits_the_resend_limit_without_crashing(client, staff, texts):
    _password(client, staff)
    first = _last_text_code(texts)
    r = _password(client, staff)
    assert r.status_code == 302 and r.url == reverse("login_code")
    assert not _signed_in(client)
    page = _page(client.get(reverse("login_code")))
    assert "You can request another code in 60 seconds." in page
    assert len(texts) == 1
    # The first code is still the live one and still works.
    r = client.post(reverse("login_code"), {"code": first})
    assert r.status_code == 302 and _signed_in(client)


def test_admin_login_redirects_to_portal_login(client):
    r = client.get("/admin/login/?next=/admin/")
    assert r.status_code == 302 and r.url.startswith(reverse("login"))
    assert parse_qs(urlsplit(r.url).query)["next"] == ["/admin/"]


def test_admin_index_signed_out_lands_on_portal_login(client):
    r = client.get("/admin/", follow=True)
    assert r.redirect_chain[-1][0].startswith(reverse("login"))
    assert r.status_code == 200


def test_admin_still_opens_for_a_signed_in_superuser(client):
    client.force_login(UserFactory(is_staff=True, is_superuser=True))
    assert client.get("/admin/").status_code == 200


def test_switch_off_logs_in_with_password_only(client, staff, two_factor_off, texts):
    r = _password(client, staff, "/portal/leads/")
    assert r.status_code == 302 and r.url == "/portal/leads/"
    assert _signed_in(client)
    assert texts == []


def test_deploy_check_fires_when_off_in_prod(settings):
    settings.TWO_FACTOR_ENABLED = False
    settings.DEBUG = False
    from apps.accounts.checks import two_factor_on_in_production

    errors = two_factor_on_in_production(None)
    assert [e.id for e in errors] == ["accounts.E001"]
    with pytest.raises(SystemCheckError, match="accounts.E001"):
        call_command("check", "--deploy", "--tag", "security")


def test_deploy_check_quiet_when_on_or_debug(settings):
    from apps.accounts.checks import two_factor_on_in_production

    settings.DEBUG = False
    settings.TWO_FACTOR_ENABLED = True
    assert two_factor_on_in_production(None) == []
    settings.DEBUG = True
    settings.TWO_FACTOR_ENABLED = False
    assert two_factor_on_in_production(None) == []


@pytest.fixture
def twilio_keys(settings) -> None:
    settings.TWILIO_API_KEY_SID = "SKtest"
    settings.TWILIO_API_KEY_SECRET = "secret"
    settings.TWILIO_VERIFY_SERVICE_SID = "VAtest"


@pytest.mark.parametrize(
    "blank", ["TWILIO_API_KEY_SID", "TWILIO_API_KEY_SECRET", "TWILIO_VERIFY_SERVICE_SID"]
)
def test_deploy_check_fires_when_codes_are_on_and_a_twilio_key_is_blank(
    settings, twilio_keys, blank
):
    from apps.accounts.checks import sign_in_texts_configured

    settings.DEBUG = False
    settings.TWO_FACTOR_ENABLED = True
    setattr(settings, blank, "")
    assert [e.id for e in sign_in_texts_configured(None)] == ["accounts.E002"]
    with pytest.raises(SystemCheckError, match="accounts.E002"):
        call_command("check", "--deploy", "--tag", "security")


def test_twilio_deploy_check_quiet_when_configured_debug_or_codes_off(settings, twilio_keys):
    from apps.accounts.checks import sign_in_texts_configured

    settings.DEBUG = False
    settings.TWO_FACTOR_ENABLED = True
    assert sign_in_texts_configured(None) == []
    settings.TWILIO_API_KEY_SID = ""
    settings.DEBUG = True
    assert sign_in_texts_configured(None) == []
    settings.DEBUG = False
    settings.TWO_FACTOR_ENABLED = False
    assert sign_in_texts_configured(None) == []


def test_code_view_query_count(client, staff, sent_code, django_assert_max_num_queries):
    sent_code()
    with django_assert_max_num_queries(2):
        client.get(reverse("login_code"))


def test_login_view_query_count(client, staff, django_assert_max_num_queries):
    with django_assert_max_num_queries(12):
        _password(client, staff)


class _FakeRequest:
    """Just enough of a request for `two_factor.pending` to read the test client's session."""

    def __init__(self, client) -> None:
        self.session = client.session
