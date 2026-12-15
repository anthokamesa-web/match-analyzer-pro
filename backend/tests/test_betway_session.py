"""
Unit tests for ``betway_session.py`` (Betway storage-state persistence).

Sessions live in Mongo (``betway_sessions``) since 2026-12-IV, with an
in-memory fallback when ``init(db)`` was never called.  Every storage
function is async.  Mongo is mocked with mongomock_motor; no network.

Rewritten for ticket 335223: the previous version still tested the
retired on-disk ``.enc`` files and called the async API synchronously.
"""
from __future__ import annotations

import json
import os
import pathlib
import sys
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, MagicMock

import pytest

# Throwaway test key (same one the other backend tests use).
os.environ.setdefault("FERNET_KEY", "hcLrvIvJjGJNpbO9fRfu9mda-PtxsduDBpHWedmYhTQ=")
ROOT = pathlib.Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

mongomock_motor = pytest.importorskip("mongomock_motor")

import betway_session  # noqa: E402


@pytest.fixture
def bs(monkeypatch):
    """betway_session wired to a fresh mock Mongo for this test only
    (monkeypatch restores the module's real ``_db`` afterwards)."""
    db = mongomock_motor.AsyncMongoMockClient().test_db
    monkeypatch.setattr(betway_session, "_db", db)
    betway_session.test_db = db
    yield betway_session
    del betway_session.test_db


@pytest.fixture
def mem_bs(monkeypatch):
    """betway_session with no Mongo: uses the in-memory fallback."""
    monkeypatch.setattr(betway_session, "_db", None)
    monkeypatch.setattr(betway_session, "_MEM_STORE", {})
    return betway_session


def _ctx(state):
    ctx = MagicMock()
    ctx.storage_state = AsyncMock(return_value=state)
    return ctx


async def _row(bs, username):
    return await bs.test_db[bs._COLL_NAME].find_one(
        {"user_hash": bs._user_hash(username)}, {"_id": 0},
    )


async def _age_session(bs, username, hours):
    """Backdate both timestamps, as if the session was saved ``hours`` ago."""
    old = (datetime.now(timezone.utc) - timedelta(hours=hours)).isoformat()
    await bs.test_db[bs._COLL_NAME].update_one(
        {"user_hash": bs._user_hash(username)},
        {"$set": {"state_saved_at": old, "updated_at": old}},
    )


# --- state_path_for (kept for backwards compat) ------------------------------


def test_state_path_for_is_deterministic_and_hashed():
    p1 = betway_session.state_path_for("danielnzo")
    assert p1 == betway_session.state_path_for("danielnzo")
    assert "danielnzo" not in p1.name  # never the raw username
    assert p1.name.endswith(".enc")
    assert betway_session.state_path_for("alice") != betway_session.state_path_for("bob")


# --- is_state_fresh ---------------------------------------------------------


@pytest.mark.asyncio
async def test_is_state_fresh_false_when_nothing_saved(bs):
    assert await bs.is_state_fresh("never_saved_user") is False


@pytest.mark.asyncio
async def test_is_state_fresh_true_right_after_save(bs):
    assert await bs.save_state(_ctx({"cookies": [], "origins": []}), "user_a") is True
    assert await bs.is_state_fresh("user_a") is True


@pytest.mark.asyncio
async def test_is_state_fresh_false_for_old_session(bs):
    await bs.save_state(_ctx({"cookies": [], "origins": []}), "user_b")
    await _age_session(bs, "user_b", 24)  # default max age is 12h
    assert await bs.is_state_fresh("user_b") is False
    assert await bs.is_state_fresh("user_b", max_age_hours=48) is True


@pytest.mark.asyncio
async def test_other_writes_do_not_make_an_old_session_fresh(bs):
    """Ticket 335223 regression: a cooldown or connect-status write
    bumps the row's updated_at; it must not revive an expired session."""
    await bs.save_state(_ctx({"cookies": [], "origins": []}), "user_c")
    await _age_session(bs, "user_c", 13)
    await bs.block_fresh_logins_until("user_c", hours=4, reason="login failed")
    await bs.mark_connect_status("user_c", "needs_reconnect", source="test")
    assert await bs.is_state_fresh("user_c") is False


@pytest.mark.asyncio
async def test_legacy_row_without_saved_at_falls_back_to_updated_at(bs):
    """Rows written before state_saved_at existed still age correctly."""
    old = (datetime.now(timezone.utc) - timedelta(hours=24)).isoformat()
    await bs.test_db[bs._COLL_NAME].insert_one({
        "user_hash": bs._user_hash("legacy"),
        "state_enc": "x", "updated_at": old,
    })
    assert await bs.is_state_fresh("legacy") is False
    assert await bs.is_state_fresh("legacy", max_age_hours=48) is True


# --- save_state / load_state ------------------------------------------------


@pytest.mark.asyncio
async def test_save_and_load_state_round_trip(bs):
    state = {
        "cookies": [{"name": "session", "value": "abc123", "domain": "betway.com"}],
        "origins": [{"origin": "https://www.betway.com",
                     "localStorage": [{"name": "k", "value": "v"}]}],
    }
    ctx = _ctx(state)
    assert await bs.save_state(ctx, "round_trip_user") is True
    ctx.storage_state.assert_awaited_once()
    assert await bs.load_state("round_trip_user") == state


@pytest.mark.asyncio
async def test_load_state_returns_none_when_missing(bs):
    assert await bs.load_state("nobody") is None


@pytest.mark.asyncio
async def test_stored_blob_is_encrypted_and_keyed_by_hash(bs):
    """Cookie values must never be stored in plaintext, and the row is
    keyed by a hash, never the raw username."""
    await bs.save_state(
        _ctx({"cookies": [{"name": "session", "value": "PLAINTEXT_SECRET"}]}),
        "crypto_user",
    )
    row = await _row(bs, "crypto_user")
    assert "crypto_user" not in json.dumps(row)
    assert "PLAINTEXT_SECRET" not in row["state_enc"]
    with pytest.raises(Exception):
        json.loads(row["state_enc"])


@pytest.mark.asyncio
async def test_successful_save_clears_login_cooldown(bs):
    await bs.block_fresh_logins_until("cool_user", hours=4, reason="x")
    assert await bs.is_fresh_login_blocked("cool_user") is not None
    await bs.save_state(_ctx({"cookies": [], "origins": []}), "cool_user")
    assert await bs.is_fresh_login_blocked("cool_user") is None


# --- clear_state ------------------------------------------------------------


@pytest.mark.asyncio
async def test_clear_state_removes_session_but_keeps_cooldown(bs):
    await bs.save_state(_ctx({"cookies": [], "origins": []}), "clearable")
    await bs.block_fresh_logins_until("clearable", hours=4, reason="x")
    await bs.clear_state("clearable")
    assert await bs.load_state("clearable") is None
    assert await bs.is_state_fresh("clearable") is False
    row = await _row(bs, "clearable")
    assert "state_enc" not in row and "state_saved_at" not in row
    # Documented: the cooldown survives so fresh logins stay paused.
    assert await bs.is_fresh_login_blocked("clearable") is not None


@pytest.mark.asyncio
async def test_clear_state_is_idempotent_when_missing(bs):
    await bs.clear_state("never_existed")  # must not raise


# --- load_state robustness --------------------------------------------------


@pytest.mark.asyncio
async def test_load_state_returns_none_on_corrupted_blob(bs):
    await bs.test_db[bs._COLL_NAME].insert_one({
        "user_hash": bs._user_hash("corrupted_user"),
        "state_enc": "this is not a valid fernet token",
    })
    assert await bs.load_state("corrupted_user") is None


@pytest.mark.asyncio
async def test_load_state_returns_none_on_empty_blob(bs):
    await bs.test_db[bs._COLL_NAME].insert_one({
        "user_hash": bs._user_hash("empty_user"), "state_enc": "",
    })
    assert await bs.load_state("empty_user") is None


# --- in-memory fallback (no init(db)) ---------------------------------------


@pytest.mark.asyncio
async def test_in_memory_fallback_round_trip(mem_bs):
    state = {"cookies": [{"name": "m", "value": "1"}], "origins": []}
    assert await mem_bs.save_state(_ctx(state), "mem_user") is True
    assert await mem_bs.is_state_fresh("mem_user") is True
    assert await mem_bs.load_state("mem_user") == state
    await mem_bs.clear_state("mem_user")
    assert await mem_bs.load_state("mem_user") is None


# --- is_logged_in -----------------------------------------------------------


def _page(state=None, error=None):
    page = MagicMock()
    page.evaluate = AsyncMock(return_value=state, side_effect=error)
    return page


_OUT = {"login_visible": False, "signup_visible": False,
        "balance": False, "logout": False, "my_account": False}


@pytest.mark.asyncio
async def test_is_logged_in_true_when_balance_widget_present():
    assert await betway_session.is_logged_in(_page({**_OUT, "balance": True})) is True


@pytest.mark.asyncio
async def test_is_logged_in_false_when_login_button_still_present():
    page = _page({**_OUT, "login_visible": True, "signup_visible": True})
    assert await betway_session.is_logged_in(page) is False


@pytest.mark.asyncio
async def test_is_logged_in_false_when_no_auth_widget():
    """No Login button is not enough: a positive signed-in signal is required."""
    assert await betway_session.is_logged_in(_page(dict(_OUT))) is False


@pytest.mark.asyncio
async def test_is_logged_in_false_on_evaluate_error():
    page = _page(error=RuntimeError("page closed"))
    assert await betway_session.is_logged_in(page) is False
