"""Whether the broker rejected the stored token while a session resume checks it.

A resume (``blueprints.auth._try_resume_broker_session``) asks the broker for
funds with the stored token. When the broker refuses the token, the stored
session is dead and must be revoked, or Select Broker keeps showing it as
logged in with no way to log in again. A timeout, a rate limit or a broker
outage is not a refusal: revoking then would sign a working session out.

Every broker plugin reaches the broker through the shared httpx client, whose
response hook (``note_broker_response``) reports a refusal here while a check
is running, so no plugin has to recognise its own broker's refusal. A plugin
may still report one itself with ``mark_broker_auth_rejected``.

The state is per thread: a green thread under eventlet, a real one under
gthread and on the development server. Outside a check nothing is recorded,
so ordinary broker traffic is untouched.
"""

from __future__ import annotations

import re
import threading
from typing import TYPE_CHECKING, Any

from utils.logging import get_logger

if TYPE_CHECKING:
    import httpx

logger = get_logger(__name__)

_check_state = threading.local()

_CONFIRMED_AUTH_ERROR_PATTERNS = (
    re.compile(r"\binvalid[_\s-]+auth(?:entication)?\b", re.IGNORECASE),
    re.compile(r"\binvalid[_\s-]+(?:access[_\s-]+)?token\b", re.IGNORECASE),
    re.compile(
        r"\b(?:access[_\s-]+)?token[_\s-]+(?:(?:is|has|was)[_\s-]+)?(?:expired|invalid|revoked)\b",
        re.IGNORECASE,
    ),
    re.compile(r"\bexpired[_\s-]+(?:access[_\s-]+)?token\b", re.IGNORECASE),
    re.compile(r"\bsession[_\s-]+(?:is[_\s-]+)?(?:expired|invalid|ended)\b", re.IGNORECASE),
    re.compile(r"\binvalid[_\s-]+session(?:\s+key)?\b", re.IGNORECASE),
    re.compile(r"\bnot\s+logged\s+in\b", re.IGNORECASE),
    re.compile(r"\binvalid\s+input\s*:\s*uid\b", re.IGNORECASE),
    re.compile(r"\bunauthorized\b", re.IGNORECASE),
    re.compile(r"\bcould not authenticate\b", re.IGNORECASE),
    re.compile(r"\bplease\s+(?:re-?)?login\b", re.IGNORECASE),
    re.compile(r"\bauthentication\s+failed\b", re.IGNORECASE),
)

_CONFIRMED_AUTH_ERROR_CODES = frozenset(
    {
        "invalid_authentication",
        "tokenexception",
        "dh-901",
        "dh-906",
        "ag8001",
        "ab1004",
        "mo8001",
        "mo8002",
        "-8",
        "-15",
        "-16",
        "-17",
    }
)

_TRANSIENT_WORDS = ("rate limit", "too many requests", "timed out", "timeout")

# How brokers flag a failed call in a 200 body: Noren's stat, Fyers' s, and
# the status or success fields most others use.
_FAILURE_FLAGS = {
    "status": {"error", "failed", "failure", "not_ok"},
    "stat": {"not_ok"},
    "s": {"error"},
}

_MESSAGE_KEYS = ("errorMessage", "message", "errors", "error", "emsg")


def begin_broker_auth_check() -> None:
    """Start recording whether the broker refuses the token on this thread."""
    _check_state.active = True
    _check_state.rejection_reason = None
    _check_state.token_accepted = False


def broker_auth_check_active() -> bool:
    """Whether a resume is checking a stored token on this thread now."""
    return bool(getattr(_check_state, "active", False))


def mark_broker_auth_rejected(reason: str | None = None) -> None:
    """Record that the broker refused the token, while a check is running.

    Ignored once the broker has accepted the token in this check: a funds call
    can make follow-up requests (Fyers reads positions after funds), and a
    refusal from one of those is about that endpoint, not the token.
    """
    if not broker_auth_check_active() or getattr(_check_state, "token_accepted", False):
        return
    if not getattr(_check_state, "rejection_reason", None):
        _check_state.rejection_reason = str(reason or "authentication rejected")


def consume_broker_auth_rejection(*, end: bool = False) -> str | None:
    """Return and clear the refusal recorded on this thread; end the check if asked."""
    reason: str | None = getattr(_check_state, "rejection_reason", None)
    _check_state.rejection_reason = None
    if end:
        _check_state.active = False
    return reason


def is_confirmed_auth_error(
    message: object = None,
    *,
    status_code: int | None = None,
    error_type: object = None,
    error_code: object = None,
) -> bool:
    """Whether a broker answer says unambiguously that the token was refused."""
    if status_code == 401:
        return True
    if status_code == 429:
        return False

    for token in (error_type, error_code):
        if token is not None and str(token).strip().lower() in _CONFIRMED_AUTH_ERROR_CODES:
            return True

    if message is None:
        return False
    text = str(message).strip()
    if not text:
        return False
    lowered = text.lower()
    if any(word in lowered for word in _TRANSIENT_WORDS):
        return False
    return any(pattern.search(text) for pattern in _CONFIRMED_AUTH_ERROR_PATTERNS)


def _json_body(response: httpx.Response) -> tuple[Any, str | None]:
    """The parsed body and, when it is not JSON, the start of its text."""
    try:
        return response.json(), None
    # AttributeError: plugins pass their own response-like objects, some without json().
    except (ValueError, AttributeError):
        text = getattr(response, "text", None)
        return None, text[:200] if isinstance(text, str) and text else None


def _error_type_and_code(body: dict[str, Any]) -> tuple[Any, Any]:
    """The error type and code a broker answer carries, under the names brokers use."""
    error_type = body.get("errorType") or body.get("error_type")
    error_code = body.get("errorCode") or body.get("errorcode") or body.get("code")
    return error_type, error_code


def maybe_mark_http_auth_rejection(
    response: Any = None,
    payload: object = None,
    *,
    broker_label: str = "",
) -> str | None:
    """Record a refusal read from a broker answer and return its reason, or None."""
    status_code = getattr(response, "status_code", None)
    raw_text = None
    if payload is None and response is not None:
        payload, raw_text = _json_body(response)

    body = payload if isinstance(payload, dict) else {}
    message = next((body[key] for key in _MESSAGE_KEYS if body.get(key)), None) or raw_text
    error_type, error_code = _error_type_and_code(body)

    if not is_confirmed_auth_error(
        message, status_code=status_code, error_type=error_type, error_code=error_code
    ):
        return None
    prefix = f"{broker_label} " if broker_label else ""
    reason = str(message or error_type or error_code or f"{prefix}HTTP {status_code}".strip())
    mark_broker_auth_rejected(reason)
    return reason


def _reports_failure(body: object) -> bool:
    """Whether a 200 body carries a broker's own failure flag or a refused-token code.

    The code counts on its own: some brokers send an auth error code in a 200
    with no failure flag beside it (Motilal's MO8001/MO8002 in ``errorcode``),
    and taking that answer for acceptance would ignore the refusal.
    """
    if not isinstance(body, dict):
        return False
    if body.get("success") is False:
        return True
    if any(
        str(body.get(key, "")).strip().lower() in values for key, values in _FAILURE_FLAGS.items()
    ):
        return True
    return any(
        token is not None and str(token).strip().lower() in _CONFIRMED_AUTH_ERROR_CODES
        for token in _error_type_and_code(body)
    )


def note_broker_response(response: httpx.Response) -> None:
    """Shared httpx response hook: record a refused token during a check.

    Does nothing outside a check. A successful answer is read only for a
    broker's failure flag, so a field that happens to mention a session in a
    good answer is never taken for a refusal; it marks the token accepted, and
    no later refusal in the same check counts.
    """
    if (
        not broker_auth_check_active()
        or getattr(_check_state, "rejection_reason", None)
        or getattr(_check_state, "token_accepted", False)
    ):
        return
    try:
        if response.status_code == 401:
            mark_broker_auth_rejected(f"HTTP 401 from {response.request.url.host}")
            return
        response.read()
        if response.status_code < 400:
            payload, _ = _json_body(response)
            if not _reports_failure(payload):
                _check_state.token_accepted = True
                return
            maybe_mark_http_auth_rejection(response, payload)
            return
        maybe_mark_http_auth_rejection(response)
    except Exception:
        # A response hook that raised would fail the broker call itself.
        logger.exception("Could not read a broker answer during the session check")
