"""Iter 230 → 2026-12-IV — Playwright ``storageState`` session
persistence for Betway, backed by MongoDB.

Why this exists
---------------
Betway's anti-bot caps fresh logins to roughly 5 sessions/day per
account before throwing the slip rail into a hydration-loop /
OneTrust overlay trap.  Once we trip that, every subsequent
``run_betway_parlay()`` call either times out at the wager-field
stage or silently logs the user back out mid-flow.

Solution: capture the authenticated browser context (cookies +
localStorage) after the FIRST successful login, encrypt it with
the existing ``FERNET_KEY``, and reuse it on subsequent runs.  The
bot only performs a fresh login if the saved state is stale
(>12h old), the ``is_logged_in`` probe fails, OR a cooldown is in
effect after a recent failed login.

Storage
-------
2026-12-IV — moved from on-disk encrypted files to MongoDB so a
working Betway session survives republishing (pods and ``/app``
disk are wiped between deploys; the file was lost every release).
Collection: ``betway_sessions``, keyed by the SHA-256 of the
Betway username (no plaintext usernames on disk OR in Mongo).

Document shape::

    {
      "user_hash":      "<sha256-hex>",
      "state_enc":      "<fernet-cipher of JSON storage_state>",
      "updated_at":     "<iso>",
      "block_until":    "<iso>"    # optional cooldown marker
      "last_fail_reason": "<str>"  # why the cooldown was set
    }

An in-memory dict is used as a fallback when ``init(db)`` was
never called — only hit by unit tests that don't boot the full
FastAPI app.

Public API (all async)
----------------------
    init(db)
    load_state(username)                 -> Optional[dict]
    save_state(context, username)        -> bool
    clear_state(username)
    is_state_fresh(username, ...)        -> bool
    is_logged_in(page)                   -> bool
    block_fresh_logins_until(username, hours=4, reason="")
    is_fresh_login_blocked(username)     -> Optional[datetime]
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, Optional

from security_utils import encrypt_str, decrypt_str

logger = logging.getLogger(__name__)

# 2026-12-IV — on-disk fallback kept ONLY for tests / local scripts
# that haven't called ``init(db)``.  The production path is Mongo.
_DEFAULT_STATE_DIR = Path(os.environ.get(
    "BETWAY_STATE_DIR", "/app/backend/.cache/betway"
))
try:
    _DEFAULT_STATE_DIR.mkdir(parents=True, exist_ok=True)
except Exception:
    pass  # read-only test env is fine — in-memory fallback will absorb it

# How long a saved session is considered "fresh" before we force a
# fresh login.  Betway cookies typically last ~24h; we go shorter
# to stay well clear of silent expiry mid-parlay.
DEFAULT_MAX_AGE_HOURS = 12
DEFAULT_FAILED_LOGIN_BLOCK_HOURS = 4

_COLL_NAME = "betway_sessions"

# Module-level Motor client set by ``init(db)``.  When None, every
# call uses the in-memory ``_MEM_STORE`` fallback (unit tests).
_db = None
_MEM_STORE: Dict[str, Dict[str, Any]] = {}


def init(db) -> None:
    """Wire the Motor database into this module.  Idempotent — the
    FastAPI app calls this once at startup."""
    global _db
    _db = db


def _user_hash(username: str) -> str:
    return hashlib.sha256(username.encode("utf-8")).hexdigest()[:32]


def _now_utc() -> datetime:
    return datetime.now(tz=timezone.utc)


def state_path_for(username: str) -> Path:
    """Kept for backwards compat: the on-disk fallback path.
    Never used when ``init(db)`` was called."""
    return _DEFAULT_STATE_DIR / f"{_user_hash(username)}.enc"


async def _fetch(username: str) -> Dict[str, Any]:
    """Fetch the raw Mongo row (or in-memory equivalent).  Returns
    an empty dict when nothing is stored."""
    key = _user_hash(username)
    if _db is not None:
        try:
            doc = await _db[_COLL_NAME].find_one({"user_hash": key}, {"_id": 0})
            return doc or {}
        except Exception as e:
            logger.warning(f"betway_session: mongo fetch failed — {e}")
            # Fall through to the in-memory store.
    return _MEM_STORE.get(key, {}).copy()


async def _upsert(username: str, patch: Dict[str, Any]) -> None:
    """Merge ``patch`` into the user's session row.  Writes to
    Mongo when configured, falls back to the in-memory store."""
    key = _user_hash(username)
    patch = {**patch, "user_hash": key, "updated_at": _now_utc().isoformat()}
    if _db is not None:
        try:
            await _db[_COLL_NAME].update_one(
                {"user_hash": key}, {"$set": patch}, upsert=True,
            )
            return
        except Exception as e:
            logger.warning(f"betway_session: mongo upsert failed — {e}")
    # In-memory fallback.
    _MEM_STORE.setdefault(key, {}).update(patch)


async def _delete_fields(username: str, fields: list[str]) -> None:
    """Narrow ``$unset`` of specific fields.  Used for clearing
    the session token and the cooldown marker — the document
    itself is kept so admin lookups by ``user_hash`` still work.
    """
    key = _user_hash(username)
    if _db is not None:
        try:
            await _db[_COLL_NAME].update_one(
                {"user_hash": key}, {"$unset": {f: "" for f in fields}},
            )
            return
        except Exception as e:
            logger.warning(f"betway_session: mongo unset failed — {e}")
    row = _MEM_STORE.get(key)
    if row:
        for f in fields:
            row.pop(f, None)


async def is_state_fresh(
    username: str, max_age_hours: int = DEFAULT_MAX_AGE_HOURS,
) -> bool:
    """True iff a saved state exists AND it was saved within
    ``max_age_hours`` of now.  Older rows are treated as stale and
    skipped (caller does a fresh login).

    Ticket 335223: age comes from ``state_saved_at``, not the row's
    ``updated_at``, because cooldown / connect-status writes bump
    ``updated_at`` and made an expired session look fresh again.
    Rows saved before that field existed fall back to ``updated_at``."""
    doc = await _fetch(username)
    if not doc or not doc.get("state_enc"):
        return False
    updated = doc.get("state_saved_at") or doc.get("updated_at")
    if not updated:
        return False
    try:
        dt = datetime.fromisoformat(updated)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        age_hours = (_now_utc() - dt).total_seconds() / 3600.0
        return age_hours <= max_age_hours
    except Exception:
        return False


async def load_state(username: str) -> Optional[dict]:
    """Decrypt + return the saved storage-state dict, or None if
    missing / unreadable / corrupted."""
    doc = await _fetch(username)
    token = (doc or {}).get("state_enc")
    if not token:
        return None
    try:
        decrypted = decrypt_str(token)
        return json.loads(decrypted)
    except Exception as e:
        logger.warning(f"betway_session: failed to load state — {e}")
        return None


async def save_state(context, username: str) -> bool:
    """Capture the BrowserContext's cookies + localStorage and
    persist an encrypted snapshot to Mongo (or the in-memory
    fallback).  Returns True on success."""
    try:
        state = await context.storage_state()
        encrypted = encrypt_str(json.dumps(state))
        await _upsert(username, {
            "state_enc": encrypted,
            "state_saved_at": _now_utc().isoformat(),
        })
        logger.info(
            f"betway_session: saved storage_state "
            f"({len(state.get('cookies', []))} cookies)"
        )
        # 2026-12-IV — successful login clears any prior cooldown.
        await _delete_fields(username, ["block_until", "last_fail_reason"])
        return True
    except Exception as e:
        logger.warning(f"betway_session: failed to save state — {e}")
        return False


async def clear_state(username: str) -> None:
    """Delete the saved-state record (e.g. after a login probe
    shows the cookies are stale or Betway rejected them).

    2026-12-IV — only the session token is cleared.  Any active
    cooldown marker survives so we don't accidentally re-enable
    fresh logins right after they just failed.
    """
    try:
        await _delete_fields(username, ["state_enc", "state_saved_at"])
        logger.info("betway_session: cleared stale storage_state")
    except Exception as e:
        logger.warning(f"betway_session: failed to clear state — {e}")


async def block_fresh_logins_until(
    username: str,
    hours: float = DEFAULT_FAILED_LOGIN_BLOCK_HOURS,
    reason: str = "",
) -> datetime:
    """Record a cooldown window during which ``run_betway_parlay``
    must NOT attempt another fresh login for this account.

    Returns the UTC datetime at which fresh logins become allowed
    again (so the caller can log it).
    """
    until = _now_utc() + timedelta(hours=hours)
    await _upsert(username, {
        "block_until": until.isoformat(),
        "last_fail_reason": (reason or "")[:300],
    })
    logger.info(
        f"betway_session: fresh-login block set until {until.isoformat()} "
        f"(reason: {reason[:80]!r})"
    )
    return until


async def is_fresh_login_blocked(username: str) -> Optional[datetime]:
    """Return the UTC datetime at which the cooldown ends, or
    ``None`` if there is no active cooldown.  An expired marker
    is treated as no block."""
    doc = await _fetch(username)
    until_str = (doc or {}).get("block_until")
    if not until_str:
        return None
    try:
        dt = datetime.fromisoformat(until_str)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
    except Exception:
        return None
    if dt <= _now_utc():
        # Expired — opportunistically clear so later reads are cheap.
        try:
            await _delete_fields(username, ["block_until", "last_fail_reason"])
        except Exception:
            pass
        return None
    return dt


# ───────────────────────────────────────────────────────────────
# 2026-12-V — "Connect Betway" bookkeeping
# ───────────────────────────────────────────────────────────────
# ``connect_status`` captures whether the user has ever used the
# live-view Connect Betway flow:
#   * ``never``            — no manual connect yet (legacy path).
#   * ``active``           — Connect Betway succeeded; state is good.
#   * ``needs_reconnect``  — the saved session was revoked / expired
#                            and Autopilot must short-circuit until
#                            the user clicks Reconnect.
# Used by ``/api/betway/connect/state`` on the Account page and by
# ``run_betway_parlay`` to pause the tick safely.


async def mark_connect_status(
    username: str, status: str, source: str = "",
) -> None:
    """Set / update ``connect_status`` for the user.  ``source``
    is a short free-text label logged for debugging
    (e.g. ``"connect_betway"``, ``"autopilot_tick_login_fail"``)."""
    valid = ("never", "active", "needs_reconnect")
    if status not in valid:
        raise ValueError(f"status must be one of {valid}, got {status!r}")
    patch: Dict[str, Any] = {
        "connect_status": status,
        "connect_status_source": source[:80],
    }
    if status == "active":
        patch["last_connected_at"] = _now_utc().isoformat()
    elif status == "needs_reconnect":
        patch["last_failure_at"] = _now_utc().isoformat()
    await _upsert(username, patch)


async def get_meta(username: str) -> Dict[str, Any]:
    """Return the raw stored metadata (minus the state blob) for
    display on the Account page.  Returns {} when nothing stored."""
    doc = await _fetch(username)
    if not doc:
        return {}
    # Strip the heavy encrypted blob — callers only need metadata.
    out = {k: v for k, v in doc.items() if k != "state_enc"}
    return out


async def is_logged_in(page) -> bool:
    """Probe the current page for definitive logged-in indicators.

    Mirrors the post-login verification block in
    ``betway_automation.run_betway_parlay``: a real authenticated
    session has the Login + Sign Up buttons removed from the
    header AND at least one of {balance widget, logout link,
    my-account menu} present.

    Returns False on any evaluation error (safe default — caller
    falls back to a fresh login)."""
    try:
        state = await page.evaluate(
            """() => ({
                login_visible:  !!document.querySelector("[data-testid='login-button']"),
                signup_visible: !!document.querySelector("[data-testid='sign-up-button']"),
                balance:        !!document.querySelector("[data-testid*='balance' i], [data-testid*='deposit' i]"),
                logout:         !!document.querySelector("[data-testid*='logout' i], [aria-label*='log out' i], [aria-label*='logout' i]"),
                my_account:     !!document.querySelector("[data-testid='my-account-button'], [data-testid='account-menu'], [aria-label*='my account' i]"),
            })"""
        )
    except Exception as e:
        logger.debug(f"betway_session: is_logged_in probe failed — {e}")
        return False

    return (
        not state["login_visible"]
        and not state["signup_visible"]
        and (state["balance"] or state["logout"] or state["my_account"])
    )
