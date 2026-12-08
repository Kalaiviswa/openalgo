"""The shared httpx hook that tells a session resume the broker refused the token.

Every broker plugin reaches the broker through the shared client, so a refusal
seen there revokes a dead stored session for every broker, including the ones
whose funds call does not recognise the refusal itself.
"""

import atexit
import importlib
import os
import sys
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from flask import Flask, session

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
TEST_DB = Path(__file__).resolve().parents[1] / "tmp" / "test_broker_auth_probe.db"
TEST_DB.parent.mkdir(parents=True, exist_ok=True)
os.environ.setdefault("DATABASE_URL", f"sqlite:///{TEST_DB.as_posix()}")
os.environ.setdefault("API_KEY_PEPPER", "a" * 64)
atexit.register(lambda: TEST_DB.unlink(missing_ok=True))

import blueprints.auth as auth_bp_module  # noqa: E402
import database.auth_db as auth_db  # noqa: E402
import utils.auth_utils as auth_utils  # noqa: E402
from utils import broker_auth_probe as probe  # noqa: E402
from utils.httpx_client import get_httpx_client  # noqa: E402


@pytest.fixture(autouse=True)
def _token_is_from_today(monkeypatch):
    """The stored token is taken as signed in to today (see test_broker_keys.py)."""
    import utils.broker_keys as broker_keys_module

    monkeypatch.setattr(broker_keys_module, "broker_login_since_rollover", lambda *args: True)


@pytest.fixture(autouse=True)
def _no_check_left_running():
    probe.consume_broker_auth_rejection(end=True)
    yield
    probe.consume_broker_auth_rejection(end=True)


def _client(status, body=None, text=None):
    """A client answering every request with one response, with the shared hook."""

    def _answer(request):
        if body is not None:
            return httpx.Response(status, json=body)
        return httpx.Response(status, text=text or "")

    return httpx.Client(
        transport=httpx.MockTransport(_answer),
        event_hooks={"response": [probe.note_broker_response]},
    )


def _call(client):
    with client:
        return client.get("https://broker.example/funds")


def test_shared_client_carries_the_hook():
    assert probe.note_broker_response in get_httpx_client().event_hooks["response"]


def test_nothing_is_recorded_outside_a_check():
    _call(_client(401, {"message": "Invalid token"}))
    probe.begin_broker_auth_check()
    assert probe.consume_broker_auth_rejection() is None


@pytest.mark.parametrize(
    ("status", "body", "text"),
    [
        (401, {"code": -16, "message": "Could not authenticate the user", "s": "error"}, None),
        (401, None, "<html>Unauthorized</html>"),
        (200, {"stat": "Not_Ok", "emsg": "Session Expired :  Invalid Session Key"}, None),
        (200, {"success": False, "errorcode": "AG8001", "message": "Invalid Token"}, None),
        (400, {"status": "error", "message": "Your access token has expired"}, None),
    ],
)
def test_refused_token_is_recorded_during_a_check(status, body, text):
    probe.begin_broker_auth_check()
    _call(_client(status, body, text))
    assert probe.consume_broker_auth_rejection()


@pytest.mark.parametrize(
    ("status", "body", "text"),
    [
        (429, {"message": "Too many requests"}, None),
        (503, None, "Service Unavailable"),
        (403, None, "<html>403 Forbidden</html>"),
        (403, {"message": "Insufficient permissions for this segment"}, None),
        (500, {"status": "error", "message": "Request timed out, try again"}, None),
        (200, {"status": "success", "message": "Invalid session handling is documented"}, None),
        (200, {"s": "ok", "code": 200, "fund_limit": []}, None),
    ],
)
def test_answers_that_do_not_refuse_the_token_are_not_recorded(status, body, text):
    probe.begin_broker_auth_check()
    _call(_client(status, body, text))
    assert probe.consume_broker_auth_rejection() is None


def test_a_streamed_answer_can_still_be_read_after_the_hook():
    probe.begin_broker_auth_check()
    client = _client(200, {"stat": "Not_Ok", "emsg": "Session Expired"})
    with client, client.stream("GET", "https://broker.example/funds") as response:
        assert response.read()
    assert probe.consume_broker_auth_rejection()


@pytest.fixture()
def app_context(monkeypatch):
    monkeypatch.setattr(auth_utils, "begin_broker_login", lambda *args, **kwargs: None)
    monkeypatch.setattr(auth_bp_module, "_stored_session_unchanged", lambda *args: True)
    app = Flask(__name__)
    app.secret_key = "test-secret"
    with app.test_request_context("/auth/login", method="POST"):
        yield


def _resume_with_indmoney_answering(monkeypatch, status, body, *, may_resume=False):
    """Run a resume whose IndMoney funds call gets one broker answer.

    IndMoney's own funds code answers a failed call with zeros rather than an
    empty result, so only the shared hook can tell the resume the token is dead.
    """
    import broker.indmoney.api.funds as indmoney_funds

    session["user"] = "trader"
    revoked = []
    monkeypatch.setattr(
        auth_db,
        "get_auth_token_dbquery",
        lambda username: SimpleNamespace(
            auth="encrypted", feed_token=None, broker="indmoney", user_id="u1", is_revoked=False
        ),
    )
    monkeypatch.setattr(auth_db, "decrypt_token", lambda token: "dead-token")
    monkeypatch.setattr(indmoney_funds, "get_httpx_client", lambda: _client(status, body))
    real_import = importlib.import_module
    monkeypatch.setattr(
        importlib,
        "import_module",
        lambda name: indmoney_funds if name == "broker.indmoney.api.funds" else real_import(name),
    )
    monkeypatch.setattr(
        auth_db,
        "upsert_auth",
        lambda name, token, broker, **kwargs: revoked.append(kwargs.get("revoke")),
    )
    monkeypatch.setattr(
        auth_utils,
        "handle_auth_success",
        (lambda **kwargs: None)
        if may_resume
        else (lambda **kwargs: pytest.fail("a dead token must never be resumed")),
    )
    assert auth_bp_module._try_resume_broker_session("trader") is None
    return revoked


def test_resume_revokes_a_token_the_broker_refused_for_a_plugin_that_reports_zeros(
    monkeypatch, app_context
):
    revoked = _resume_with_indmoney_answering(monkeypatch, 401, {"message": "Unauthorized"})
    assert revoked == [True]
    assert probe.broker_auth_check_active() is False


def test_resume_keeps_the_session_when_the_broker_is_only_unavailable(monkeypatch, app_context):
    # An outage proves nothing about the token, so the session is kept.
    revoked = _resume_with_indmoney_answering(
        monkeypatch, 503, {"message": "Service unavailable"}, may_resume=True
    )
    assert revoked == []


def _routed_client(answers):
    """A client answering each path from `answers`, with the shared hook."""

    def _answer(request):
        status, body = answers[request.url.path]
        return httpx.Response(status, json=body)

    return httpx.Client(
        transport=httpx.MockTransport(_answer),
        event_hooks={"response": [probe.note_broker_response]},
    )


def test_a_refusal_after_the_token_was_accepted_is_not_recorded():
    probe.begin_broker_auth_check()
    client = _routed_client({"/funds": (200, {"s": "ok"}), "/positions": (401, {})})
    with client:
        client.get("https://broker.example/funds")
        client.get("https://broker.example/positions")
    probe.mark_broker_auth_rejected("a plugin saw a refusal on a later call")
    assert probe.consume_broker_auth_rejection() is None


def test_a_refusal_before_any_accepted_answer_is_recorded():
    probe.begin_broker_auth_check()
    client = _routed_client({"/funds": (401, {}), "/positions": (200, {"s": "ok"})})
    with client:
        client.get("https://broker.example/funds")
        client.get("https://broker.example/positions")
    assert probe.consume_broker_auth_rejection()


def test_a_new_check_forgets_that_the_last_one_accepted_the_token():
    probe.begin_broker_auth_check()
    _call(_client(200, {"s": "ok"}))
    probe.consume_broker_auth_rejection(end=True)
    probe.begin_broker_auth_check()
    _call(_client(401, {}))
    assert probe.consume_broker_auth_rejection()


def test_resume_keeps_a_fyers_session_whose_positions_call_is_refused(monkeypatch, app_context):
    """Fyers reads positions after funds; a refusal there says nothing about the token."""
    import broker.fyers.api.funds as fyers_funds
    import broker.fyers.api.order_api as fyers_orders

    session["user"] = "trader"
    revoked = []
    client = _routed_client(
        {
            "/api/v3/funds": (
                200,
                {
                    "s": "ok",
                    "code": 200,
                    "fund_limit": [
                        {"title": "Clear Balance", "equityAmount": 100, "commodityAmount": 0}
                    ],
                },
            ),
            "/api/v3/positions": (401, {"s": "error", "code": -16, "message": "Unauthorized"}),
        }
    )
    monkeypatch.setenv("BROKER_API_KEY", "APP-100")
    monkeypatch.setattr(fyers_funds, "_cache", {})
    monkeypatch.setattr(fyers_funds, "get_httpx_client", lambda: client)
    monkeypatch.setattr(fyers_orders, "get_httpx_client", lambda: client)
    monkeypatch.setattr(
        auth_db,
        "get_auth_token_dbquery",
        lambda username: SimpleNamespace(
            auth="encrypted", feed_token=None, broker="fyers", user_id="u1", is_revoked=False
        ),
    )
    monkeypatch.setattr(auth_db, "decrypt_token", lambda token: "live-token")
    real_import = importlib.import_module
    monkeypatch.setattr(
        importlib,
        "import_module",
        lambda name: fyers_funds if name == "broker.fyers.api.funds" else real_import(name),
    )
    monkeypatch.setattr(
        auth_db,
        "upsert_auth",
        lambda name, token, broker, **kwargs: revoked.append(kwargs.get("revoke")),
    )
    resumed = []
    monkeypatch.setattr(auth_utils, "handle_auth_success", lambda **kwargs: resumed.append(1))

    auth_bp_module._try_resume_broker_session("trader")

    assert revoked == []
    assert resumed == [1]


def test_an_auth_error_code_in_a_200_answer_is_a_refusal_not_an_acceptance():
    probe.begin_broker_auth_check()
    _call(_client(200, {"errorcode": "MO8001", "message": "Invalid Token"}))
    probe.mark_broker_auth_rejected("the plugin's own mark must still count")
    assert probe.consume_broker_auth_rejection()


def test_motilal_token_refused_in_a_200_with_only_an_error_code_is_recorded(monkeypatch):
    """Motilal names a dead token by errorcode alone (MO8002), in a 200."""
    import broker.motilal.api.funds as motilal_funds

    monkeypatch.setenv("BROKER_API_KEY", "key")
    monkeypatch.setattr(
        motilal_funds,
        "get_httpx_client",
        lambda: _client(200, {"errorcode": "MO8002", "message": "Token Expired"}),
    )
    probe.begin_broker_auth_check()
    assert motilal_funds.get_margin_data("dead-token") == {}
    assert probe.consume_broker_auth_rejection()
