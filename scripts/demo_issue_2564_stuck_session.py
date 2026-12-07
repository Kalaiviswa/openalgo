"""Show issue #2564: Select Broker stays "Active" after the broker ends the session.

Run it from the repository root:

    uv run python scripts/demo_issue_2564_stuck_session.py

What it does, with no real broker, no network and none of your data:

1. Builds a throwaway OpenAlgo database in a temporary folder.
2. Stores an Upstox session the way a morning login leaves it: a token, and a
   successful broker login recorded today.
3. Has the "broker" answer every request the way Upstox answers a token it has
   ended (HTTP 401, UDAPI100050). This is what a trader meets after logging out
   on the broker's own app, logging in elsewhere, or the broker expiring the
   token before OpenAlgo's 3 AM rollover.
4. Clicks Open Dashboard on the Select Broker card twice, through the real
   OpenAlgo code (``/auth/broker/resume``), and reports what the trader sees.

On main the stored session is never marked as ended, so the card stays Active,
Open Dashboard keeps failing with "That broker session has ended", and there is
no Login button: the trader is stuck until the next rollover. On a branch with
the fix the dead session is ended on the first click and the card offers Login.

Exit code: 1 when the issue is present, 0 when it is fixed.
"""

from __future__ import annotations

import logging
import os
import shutil
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
WORK = Path(tempfile.mkdtemp(prefix="openalgo-2564-"))
USERNAME = "trader"
BROKER = "upstox"

# Everything is pointed at the temporary folder before any OpenAlgo module is
# imported, and .env loading is switched off, so the operator's databases,
# keys and running instance are never touched.
os.environ.update(
    {
        "DATABASE_URL": f"sqlite:///{(WORK / 'openalgo.db').as_posix()}",
        "SANDBOX_DATABASE_URL": f"sqlite:///{(WORK / 'sandbox.db').as_posix()}",
        "LOGS_DATABASE_URL": f"sqlite:///{(WORK / 'logs.db').as_posix()}",
        "LATENCY_DATABASE_URL": f"sqlite:///{(WORK / 'latency.db').as_posix()}",
        "LOG_DIR": str(WORK / "log"),
        "API_KEY_PEPPER": "7" * 64,
        "APP_KEY": "demo-only-app-key",
        "ZMQ_PORT": "59999",
        "DISABLE_SESSION_EXPIRY": "false",
    }
)
sys.path.insert(0, str(ROOT))

import dotenv  # noqa: E402

dotenv.load_dotenv = lambda *args, **kwargs: False
dotenv.main.load_dotenv = dotenv.load_dotenv

import httpx  # noqa: E402
from flask import Flask, session  # noqa: E402

import database.cache_invalidation as cache_invalidation  # noqa: E402
import utils.broker_keys as broker_keys  # noqa: E402

# The demo's own .env, naming Upstox with placeholder keys.
ENV_FILE = WORK / ".env"
ENV_FILE.write_text(
    "BROKER_API_KEY='demo-key'\n"
    "BROKER_API_SECRET='demo-secret'\n"
    "REDIRECT_URL='http://127.0.0.1:5000/upstox/callback'\n",
    encoding="utf-8",
)
broker_keys.env_file_path = lambda: ENV_FILE
broker_keys._STARTUP_VALUES = dict.fromkeys(broker_keys.ENV_VARS.values())
# Never tell a real running OpenAlgo on this machine to drop its caches.
cache_invalidation.publish_all_cache_invalidation = lambda *args, **kwargs: True

import blueprints.auth as auth_blueprint  # noqa: E402
import broker.upstox.api.funds as upstox_funds  # noqa: E402
from database import auth_db  # noqa: E402
from utils.httpx_client import get_httpx_client  # noqa: E402

UPSTOX_ENDED_TOKEN = {
    "status": "error",
    "errors": [
        {
            "errorCode": "UDAPI100050",
            "message": "Invalid token used to access API",
        }
    ],
}

broker_calls: list[str] = []


def _upstox_has_ended_the_token(request: httpx.Request) -> httpx.Response:
    broker_calls.append(f"{request.method} {request.url.path}")
    return httpx.Response(401, json=UPSTOX_ENDED_TOKEN, request=request)


def _fake_broker_client() -> httpx.Client:
    # The shared client's own hooks are kept, so the demo runs the same code a
    # real request does, on main and on a branch that adds hooks.
    return httpx.Client(
        transport=httpx.MockTransport(_upstox_has_ended_the_token),
        event_hooks=get_httpx_client().event_hooks,
    )


def _store_morning_login() -> None:
    auth_db.init_db()
    auth_db.db_session.add(
        auth_db.Auth(
            name=USERNAME,
            auth=auth_db.encrypt_token("token-the-broker-has-ended"),
            broker=BROKER,
            user_id="DEMO01",
            is_revoked=False,
        )
    )
    auth_db.db_session.commit()
    auth_db.log_login_attempt(USERNAME, status="success", login_type="oauth", broker=BROKER)


def _stored_session() -> tuple[bool, str | None]:
    auth_db.db_session.remove()
    row = auth_db.Auth.query.filter_by(name=USERNAME).first()
    return bool(row and row.is_revoked), broker_keys.live_broker()


def _card(live: str | None) -> str:
    if live == BROKER:
        return "Upstox card: Active, button: Open Dashboard (no Login button)"
    return "Upstox card: Configured, button: Login with Upstox"


def _click_open_dashboard(app: Flask) -> tuple[int, str]:
    with app.test_request_context("/auth/broker/resume", method="POST"):
        session["user"] = USERNAME
        result = auth_blueprint._try_resume_broker_session(USERNAME)
        if result is None:
            # Exactly what the /auth/broker/resume route answers in this case.
            return 409, "That broker session has ended. Log in to the broker again."
        response, status = result
        return status, response.get_json().get("message", "")


def main() -> int:
    upstox_funds.get_httpx_client = _fake_broker_client
    _store_morning_login()
    app = Flask(__name__)
    app.secret_key = "demo-only"

    print("Issue #2564 demo: the broker has ended the session, OpenAlgo still shows it Active")
    print(f"Temporary database (deleted at the end): {WORK}")
    print()

    revoked, live = _stored_session()
    print("Before: trader logged in to Upstox this morning; Upstox has since ended the token.")
    print(f"  stored token marked ended: {revoked}")
    print(f"  {_card(live)}")
    print()

    for click in (1, 2):
        broker_calls.clear()
        status, message = _click_open_dashboard(app)
        revoked, live = _stored_session()
        print(f"Click {click} on Open Dashboard:")
        if broker_calls:
            print(f"  OpenAlgo asked the broker: {', '.join(broker_calls)}")
            print("  broker answered: 401 UDAPI100050 Invalid token used to access API")
        else:
            print("  OpenAlgo did not ask the broker: the session is already marked ended")
        print(f"  trader sees: HTTP {status} - {message}")
        print(f"  stored token marked ended: {revoked}")
        print(f"  {_card(live)}")
        print()

    if live == BROKER:
        print("RESULT: issue #2564 is PRESENT.")
        print("  The broker refused the token, but OpenAlgo never marks the stored session")
        print("  as ended. The card stays Active with only Open Dashboard, every click fails")
        print("  the same way, and there is no Login button until the next 3 AM rollover.")
        return 1
    print("RESULT: issue #2564 is FIXED.")
    print("  The refused token was marked ended, and the card offers Login with Upstox.")
    return 0


if __name__ == "__main__":
    try:
        code = main()
    finally:
        auth_db.db_session.remove()
        # The error log under WORK stays open until logging is shut down.
        logging.shutdown()
        shutil.rmtree(WORK, ignore_errors=True)
    sys.exit(code)
