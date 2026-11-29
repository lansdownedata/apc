"""Twilio Verify client — the HTTP boundary for sign-in texts.

Twilio generates the code, texts it, and checks what the user typed; this app never sees a
texted code. Two calls: `start` sends the text, `check` tests a typed code. A verification
lives 10 minutes; once it is approved, expired, or checked wrongly five times Twilio drops it
and a check answers 404. Mirrors aviationstack.py: module constants, one private `_request`,
typed public functions, one exception carrying enough to branch on. Nothing here logs or
raises with a request or response body, because both can hold a code. There is no sandbox:
every real `start` is a billed text. Always mock `requests` in tests.
"""

from __future__ import annotations

import requests
from django.conf import settings

TIMEOUT = 8  # seconds; under Heroku's 30 s router limit with room for the email backup
BASE_URL = "https://verify.twilio.com/v2/Services"
MAX_CHECKS_REACHED = 60202
# Verification statuses a 2xx check can carry besides approved/pending. Twilio's pages disagree
# on whether a closed verification answers 404 or 200 with one of these; both are handled.
_CLOSED = {
    "max_attempts_reached": "max_attempts",
    "expired": "gone",
    "canceled": "gone",
    "deleted": "gone",
    "failed": "gone",
}


class TwilioVerifyError(Exception):
    """A call that produced no usable answer. `code` is the branch key for callers:
    not_configured · transport · rate_limited · refused · server · bad_response.
    `twilio_code` is Twilio's own numeric error code, 0 when there was none."""

    def __init__(self, code: str, *, status: int = 0, twilio_code: int = 0) -> None:
        self.code = code
        self.status = status
        self.twilio_code = twilio_code
        super().__init__(f"twilio verify {code} (http {status}, twilio {twilio_code})")


def configured() -> bool:
    return bool(
        settings.TWILIO_API_KEY_SID
        and settings.TWILIO_API_KEY_SECRET
        and settings.TWILIO_VERIFY_SERVICE_SID
    )


def _request(path: str, data: dict[str, str], timeout: int) -> tuple[int, dict]:
    """POST one form to the Verify service. Returns the HTTP status and the JSON body ({} when
    the body is not a JSON object). Raises only for no keys and for transport failures."""
    if not configured():
        raise TwilioVerifyError("not_configured")
    url = f"{BASE_URL}/{settings.TWILIO_VERIFY_SERVICE_SID}/{path}"
    try:
        response = requests.post(
            url,
            data=data,
            auth=(settings.TWILIO_API_KEY_SID, settings.TWILIO_API_KEY_SECRET),
            timeout=timeout,
        )
    except requests.RequestException as exc:
        raise TwilioVerifyError("transport") from exc
    try:
        body = response.json()
    except ValueError:
        body = {}
    return response.status_code, body if isinstance(body, dict) else {}


def _twilio_code(body: dict) -> int:
    value = body.get("code")
    return value if isinstance(value, int) else 0


def _failure(status: int, body: dict) -> TwilioVerifyError:
    if status == 429:
        code = "rate_limited"
    elif status >= 500:
        code = "server"
    else:
        code = "refused"
    return TwilioVerifyError(code, status=status, twilio_code=_twilio_code(body))


def start(phone: str, *, timeout: int = TIMEOUT) -> str:
    """Text a sign-in code to `phone` (E.164). Returns the verification sid. Asking again while
    one is pending re-sends the same code."""
    status, body = _request("Verifications", {"To": phone, "Channel": "sms"}, timeout)
    if not 200 <= status < 300:
        raise _failure(status, body)
    sid = body.get("sid")
    if not sid or not isinstance(sid, str):
        raise TwilioVerifyError("bad_response", status=status)
    return sid


def check(phone: str, code: str, *, timeout: int = TIMEOUT) -> str:
    """Test a typed code. Returns "approved", "pending" (wrong code, verification still open),
    "gone" (expired, already used, or never started) or "max_attempts" (Twilio's five-check
    limit)."""
    status, body = _request("VerificationCheck", {"To": phone, "Code": code}, timeout)
    if status == 404:
        return "gone"
    if _twilio_code(body) == MAX_CHECKS_REACHED:
        return "max_attempts"
    if not 200 <= status < 300:
        raise _failure(status, body)
    state = body.get("status")
    if state == "approved":
        return "approved"
    return _CLOSED.get(state, "pending") if isinstance(state, str) else "pending"
