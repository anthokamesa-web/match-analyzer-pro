"""
Iter 230 — Unit tests for `betway_session.py` (storageState persistence).

Covers:
  • state_path_for() produces deterministic, username-hashed paths
  • is_state_fresh() returns False on missing file, False on stale file,
    True on recent file
  • save_state() -> load_state() round-trip preserves cookies+localStorage
  • Encrypted blob on disk is NOT readable as plain JSON (Fernet)
  • clear_state() removes the file
  • is_logged_in() returns True/False based on probed DOM state

No Playwright network calls — everything is mocked.
"""
from __future__ import annotations

import json
import os
import pathlib
import sys
import tempfile
import time
from unittest.mock import AsyncMock, MagicMock

import pytest
from dotenv import load_dotenv

# Make /app/backend importable when running pytest from /app or /app/backend.
ROOT = pathlib.Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

# Load FERNET_KEY (and other secrets) so security_utils import doesn't fail.
load_dotenv(ROOT / ".env")


@pytest.fixture
def temp_state_dir(monkeypatch, tmp_path):
    """Redirect betway_session's state dir to a per-test tmp_path so
    tests don't collide with the real /app/backend/.cache/betway."""
    monkeypatch.setenv("BETWAY_STATE_DIR", str(tmp_path))
    # Force fresh module import so the new env var takes effect.
    if "betway_session" in sys.modules:
        del sys.modules["betway_session"]
    import betway_session as bs  # noqa: WPS433
    return bs


# --- state_path_for ---------------------------------------------------------


def test_state_path_for_is_deterministic_and_hashed(temp_state_dir):
    bs = temp_state_dir
    p1 = bs.state_path_for("danielnzo")
    p2 = bs.state_path_for("danielnzo")
    assert p1 == p2
    # Filename must NOT contain the raw username (privacy)
    assert "danielnzo" not in p1.name
    assert p1.name.endswith(".enc")
    # Different usernames → different files
    assert bs.state_path_for("alice") != bs.state_path_for("bob")


# --- is_state_fresh ---------------------------------------------------------


def test_is_state_fresh_returns_false_when_no_file(temp_state_dir):
    assert temp_state_dir.is_state_fresh("never_saved_user") is False


def test_is_state_fresh_true_for_recent_file(temp_state_dir):
    bs = temp_state_dir
    p = bs.state_path_for("user_a")
    p.write_text("doesn't matter", encoding="utf-8")
    assert bs.is_state_fresh("user_a") is True


def test_is_state_fresh_false_for_old_file(temp_state_dir):
    bs = temp_state_dir
    p = bs.state_path_for("user_b")
    p.write_text("doesn't matter", encoding="utf-8")
    # Backdate mtime by 24 hours (default max_age=12h)
    twenty_four_hours_ago = time.time() - 24 * 3600
    os.utime(p, (twenty_four_hours_ago, twenty_four_hours_ago))
    assert bs.is_state_fresh("user_b") is False
    assert bs.is_state_fresh("user_b", max_age_hours=48) is True


# --- save_state / load_state round-trip -------------------------------------


@pytest.mark.asyncio
async def test_save_and_load_state_round_trip(temp_state_dir):
    bs = temp_state_dir
    fake_state = {
        "cookies": [{"name": "session", "value": "abc123", "domain": "betway.com"}],
        "origins": [{"origin": "https://www.betway.com", "localStorage": [{"name": "k", "value": "v"}]}],
    }
    fake_ctx = MagicMock()
    fake_ctx.storage_state = AsyncMock(return_value=fake_state)

    ok = await bs.save_state(fake_ctx, "round_trip_user")
    assert ok is True
    fake_ctx.storage_state.assert_awaited_once()

    loaded = bs.load_state("round_trip_user")
    assert loaded == fake_state


def test_load_state_returns_none_when_missing(temp_state_dir):
    assert temp_state_dir.load_state("nobody") is None


def test_on_disk_blob_is_not_plain_json(temp_state_dir):
    """The state file must be Fernet-encrypted — readers without the
    FERNET_KEY should not see cookie values in plaintext."""
    bs = temp_state_dir
    p = bs.state_path_for("crypto_user")

    # Manually save via the public API.
    import asyncio
    fake_state = {"cookies": [{"name": "session", "value": "PLAINTEXT_SECRET"}]}
    fake_ctx = MagicMock()
    fake_ctx.storage_state = AsyncMock(return_value=fake_state)
    asyncio.run(bs.save_state(fake_ctx, "crypto_user"))

    raw = p.read_text(encoding="utf-8")
    assert "PLAINTEXT_SECRET" not in raw
    with pytest.raises(Exception):
        json.loads(raw)


# --- clear_state ------------------------------------------------------------


def test_clear_state_removes_file(temp_state_dir, tmp_path):
    bs = temp_state_dir
    p = bs.state_path_for("clearable")
    p.write_text("some encrypted blob", encoding="utf-8")
    assert p.exists()
    bs.clear_state("clearable")
    assert not p.exists()


def test_clear_state_is_idempotent_when_missing(temp_state_dir):
    # Should not raise even though file doesn't exist
    temp_state_dir.clear_state("never_existed")


# --- is_logged_in -----------------------------------------------------------


@pytest.mark.asyncio
async def test_is_logged_in_true_when_balance_widget_present(temp_state_dir):
    bs = temp_state_dir
    fake_page = MagicMock()
    fake_page.evaluate = AsyncMock(
        return_value={
            "login_visible": False,
            "signup_visible": False,
            "balance": True,
            "logout": False,
            "my_account": False,
        }
    )
    assert await bs.is_logged_in(fake_page) is True


@pytest.mark.asyncio
async def test_is_logged_in_false_when_login_button_still_visible(temp_state_dir):
    bs = temp_state_dir
    fake_page = MagicMock()
    fake_page.evaluate = AsyncMock(
        return_value={
            "login_visible": True,
            "signup_visible": True,
            "balance": False,
            "logout": False,
            "my_account": False,
        }
    )
    assert await bs.is_logged_in(fake_page) is False


@pytest.mark.asyncio
async def test_is_logged_in_false_when_no_auth_widget(temp_state_dir):
    """Even with no Login button, we require a positive auth widget
    signal before declaring a session reusable."""
    bs = temp_state_dir
    fake_page = MagicMock()
    fake_page.evaluate = AsyncMock(
        return_value={
            "login_visible": False,
            "signup_visible": False,
            "balance": False,
            "logout": False,
            "my_account": False,
        }
    )
    assert await bs.is_logged_in(fake_page) is False


@pytest.mark.asyncio
async def test_is_logged_in_false_on_evaluate_error(temp_state_dir):
    bs = temp_state_dir
    fake_page = MagicMock()
    fake_page.evaluate = AsyncMock(side_effect=RuntimeError("page closed"))
    # Safe default — caller falls back to fresh login
    assert await bs.is_logged_in(fake_page) is False


# --- load_state robustness --------------------------------------------------


def test_load_state_returns_none_on_corrupted_file(temp_state_dir):
    bs = temp_state_dir
    p = bs.state_path_for("corrupted_user")
    p.write_text("this is not valid fernet token", encoding="utf-8")
    assert bs.load_state("corrupted_user") is None


def test_load_state_returns_none_on_empty_file(temp_state_dir):
    bs = temp_state_dir
    p = bs.state_path_for("empty_user")
    p.write_text("", encoding="utf-8")
    assert bs.load_state("empty_user") is None
