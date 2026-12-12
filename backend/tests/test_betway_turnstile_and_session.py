"""2026-12-IV — Betway login Turnstile + session-persistence regression.

Covers:
  * ``SELECTORS["captcha_iframe"]`` contains the three Turnstile
    detectors (iframe, wrapper div, hidden input).
  * ``_wait_for_turnstile_and_button`` returns the final probe
    when the gate never clears (used to emit stage=turnstile_challenge).
  * ``betway_session`` MongoDB-backed round-trip:
      - save → is_state_fresh → load → clear → re-load returns None;
      - block_fresh_logins_until + is_fresh_login_blocked;
      - fresh-login cooldown is cleared on a successful save_state.
  * In-memory fallback when ``init(db)`` was never called.
"""
from __future__ import annotations

import asyncio
import os
import pathlib
import sys
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, MagicMock

os.environ.setdefault("FERNET_KEY", "hcLrvIvJjGJNpbO9fRfu9mda-PtxsduDBpHWedmYhTQ=")

BACKEND = pathlib.Path(__file__).resolve().parents[1]
if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))

import pytest

try:
    from mongomock_motor import AsyncMongoMockClient
    _HAS_MOCK = True
except ImportError:
    _HAS_MOCK = False
    AsyncMongoMockClient = None  # noqa: N816

_skip_no_mock = pytest.mark.skipif(not _HAS_MOCK,
                                    reason="mongomock_motor not installed")


def _run(coro):
    return asyncio.new_event_loop().run_until_complete(coro)


# ── Selector additions ────────────────────────────────────────


def test_captcha_iframe_selectors_cover_turnstile():
    from betway_automation import SELECTORS
    sel = SELECTORS["captcha_iframe"]
    # All three Turnstile forms must be detectable so the pre-submit
    # gate recognises the challenge regardless of which rail Betway
    # renders this page-load.
    assert "iframe[src*='challenges.cloudflare.com']" in sel
    assert "div.cf-turnstile" in sel
    assert "input[name='cf-turnstile-response']" in sel


# ── _wait_for_turnstile_and_button behaviour ──────────────────


def _mk_fake_page(probe_sequence):
    """Build a fake Playwright-like page whose ``evaluate`` returns
    the next dict in ``probe_sequence`` on each call.  When the
    sequence is exhausted the LAST value is returned repeatedly
    (simulates the gate never clearing)."""
    seq = list(probe_sequence)

    async def evaluate(_script):
        if len(seq) > 1:
            return seq.pop(0)
        return seq[0]

    page = MagicMock()
    page.evaluate = evaluate
    return page


def test_wait_for_turnstile_returns_when_token_arrives_and_button_enables():
    from betway_automation import _wait_for_turnstile_and_button

    page = _mk_fake_page([
        # First poll: button disabled, no token.
        {"turnstile_present": True, "turnstile_token": "",
         "turnstile_token_length": 0,
         "submit_button_visible": True, "submit_button_disabled": True,
         "modal_open": True,
         "header_login_visible": False, "header_signup_visible": False,
         "balance": False, "logout": False, "my_account": False},
        # Second poll: token arrived AND button enabled.
        {"turnstile_present": True, "turnstile_token": "ok",
         "turnstile_token_length": 2,
         "submit_button_visible": True, "submit_button_disabled": False,
         "modal_open": True,
         "header_login_visible": False, "header_signup_visible": False,
         "balance": False, "logout": False, "my_account": False},
    ])
    out = _run(_wait_for_turnstile_and_button(page, timeout_sec=2))
    assert out["submit_button_disabled"] is False
    assert out["turnstile_token_length"] == 2


def test_wait_for_turnstile_times_out_when_button_stays_disabled():
    from betway_automation import _wait_for_turnstile_and_button

    page = _mk_fake_page([
        {"turnstile_present": True, "turnstile_token": "",
         "turnstile_token_length": 0,
         "submit_button_visible": True, "submit_button_disabled": True,
         "modal_open": True,
         "header_login_visible": False, "header_signup_visible": False,
         "balance": False, "logout": False, "my_account": False},
    ])
    # Short timeout so the test stays fast — gate never clears.
    out = _run(_wait_for_turnstile_and_button(page, timeout_sec=1))
    assert out["submit_button_disabled"] is True
    assert out["turnstile_token_length"] == 0


def test_wait_for_turnstile_passes_when_no_challenge_rendered():
    """Regions without Turnstile — button should be enabled
    immediately and the helper must succeed."""
    from betway_automation import _wait_for_turnstile_and_button

    page = _mk_fake_page([
        {"turnstile_present": False, "turnstile_token": "",
         "turnstile_token_length": 0,
         "submit_button_visible": True, "submit_button_disabled": False,
         "modal_open": True,
         "header_login_visible": False, "header_signup_visible": False,
         "balance": False, "logout": False, "my_account": False},
    ])
    out = _run(_wait_for_turnstile_and_button(page, timeout_sec=1))
    assert out["submit_button_disabled"] is False
    assert out["turnstile_present"] is False


# ── Session persistence (MongoDB) ────────────────────────────


class _FakeContext:
    """Minimal Playwright-context stub that returns a predictable
    storage_state dict."""
    def __init__(self, cookies):
        self._state = {"cookies": cookies, "origins": []}

    async def storage_state(self):
        return self._state


@_skip_no_mock
def test_session_round_trip_mongo_backed():
    async def _main():
        import betway_session
        db = AsyncMongoMockClient().test_db
        betway_session.init(db)
        user = "alice@example.com"

        # Nothing saved yet → every read is empty.
        assert await betway_session.is_state_fresh(user) is False
        assert await betway_session.load_state(user) is None
        assert await betway_session.is_fresh_login_blocked(user) is None

        # Save a session → round-trip + freshness ok.
        ctx = _FakeContext(cookies=[{"name": "sb", "value": "x"}])
        saved = await betway_session.save_state(ctx, user)
        assert saved is True
        assert await betway_session.is_state_fresh(user) is True
        loaded = await betway_session.load_state(user)
        assert loaded["cookies"][0]["value"] == "x"

        # Stored in Mongo under the hash-key, not plaintext.
        row = await db.betway_sessions.find_one(
            {"user_hash": betway_session._user_hash(user)},
            {"_id": 0, "state_enc": 1},
        )
        assert row and row.get("state_enc")
        # Plaintext username NEVER appears in the saved document.
        assert user not in row["state_enc"]

        # clear_state drops only the state blob; the document stays.
        await betway_session.clear_state(user)
        assert await betway_session.load_state(user) is None

    _run(_main())


@_skip_no_mock
def test_fresh_login_cooldown_lifecycle():
    async def _main():
        import betway_session
        db = AsyncMongoMockClient().test_db
        betway_session.init(db)
        user = "bob@example.com"

        # No block yet.
        assert await betway_session.is_fresh_login_blocked(user) is None

        # Set a 2-hour cooldown.
        until = await betway_session.block_fresh_logins_until(
            user, hours=2, reason="turnstile_challenge: proved stuck",
        )
        assert isinstance(until, datetime)
        active = await betway_session.is_fresh_login_blocked(user)
        assert active is not None and active == until

        # A successful save clears the cooldown (so the next
        # placement doesn't needlessly pause the account).
        ctx = _FakeContext(cookies=[])
        await betway_session.save_state(ctx, user)
        assert await betway_session.is_fresh_login_blocked(user) is None

    _run(_main())


@_skip_no_mock
def test_fresh_login_cooldown_expiry_self_clears():
    async def _main():
        import betway_session
        db = AsyncMongoMockClient().test_db
        betway_session.init(db)
        user = "carol@example.com"

        # Hand-write an EXPIRED block_until timestamp so the "self
        # clean up" path is exercised.
        past = (datetime.now(tz=timezone.utc) - timedelta(minutes=5)).isoformat()
        await db.betway_sessions.insert_one({
            "user_hash": betway_session._user_hash(user),
            "block_until": past,
            "last_fail_reason": "old test",
            "updated_at": past,
        })
        assert await betway_session.is_fresh_login_blocked(user) is None
        # And the stale block_until was removed opportunistically.
        row = await db.betway_sessions.find_one(
            {"user_hash": betway_session._user_hash(user)}, {"_id": 0},
        )
        assert row is not None
        assert "block_until" not in row

    _run(_main())


def test_session_in_memory_fallback_when_db_not_initialised():
    """When no FastAPI lifespan has called ``init(db)`` the module
    still works — used by local scripts and this test harness."""
    import betway_session

    async def _main():
        betway_session.init(None)   # explicitly reset
        user = "mem@example.com"
        ctx = _FakeContext(cookies=[{"name": "k", "value": "v"}])
        assert await betway_session.save_state(ctx, user) is True
        assert await betway_session.is_state_fresh(user) is True
        loaded = await betway_session.load_state(user)
        assert loaded and loaded["cookies"][0]["value"] == "v"

        # Cooldown + expiry round-trip through the fallback too.
        until = await betway_session.block_fresh_logins_until(
            user, hours=1, reason="mem test",
        )
        active = await betway_session.is_fresh_login_blocked(user)
        assert active == until

        # Successful save_state clears the cooldown even in memory.
        await betway_session.save_state(ctx, user)
        assert await betway_session.is_fresh_login_blocked(user) is None

        await betway_session.clear_state(user)
        assert await betway_session.load_state(user) is None

    _run(_main())
