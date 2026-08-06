"""
Iter 230 — Playwright `storageState` session persistence for Betway.

Why this exists
---------------
Betway's anti-bot caps fresh logins to roughly 5 sessions/day per account
before throwing the slip rail into a hydration-loop / OneTrust overlay
trap.  Once we trip that, every subsequent `run_betway_parlay()` call
either times out at the wager-field stage or silently logs the user
back out mid-flow.

Solution: capture the authenticated browser context (cookies +
localStorage) after the FIRST successful login, encrypt it with the
existing FERNET_KEY, and reuse it on subsequent runs.  The bot only
performs a fresh login if the saved state is stale (>12h old) or
fails the post-navigate "still logged in?" probe.

Storage
-------
Encrypted state lives at `$STATE_DIR/<sha256(username)>.enc` (so the
filename never leaks the Betway username).  We deliberately do NOT
push this to Mongo — it's a short-lived, per-process artefact whose
loss is harmless (worst case: one extra fresh-login round-trip).

Public API
----------
    state_path_for(username)        -> Path
    load_state(username)            -> Optional[dict]
    save_state(context, username)   -> bool
    clear_state(username)
    is_state_fresh(username, ...)   -> bool
    is_logged_in(page)              -> awaitable bool
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

from security_utils import encrypt_str, decrypt_str

logger = logging.getLogger(__name__)

# Default location — overridable via env var for tests.
_DEFAULT_STATE_DIR = Path(os.environ.get("BETWAY_STATE_DIR", "/app/backend/.cache/betway"))
_DEFAULT_STATE_DIR.mkdir(parents=True, exist_ok=True)

# How long a saved session is considered "fresh" before we force a
# fresh login.  Betway cookies typically last ~24h; we go shorter to
# stay well clear of silent expiry mid-parlay.
DEFAULT_MAX_AGE_HOURS = 12


def state_path_for(username: str) -> Path:
    """Return the per-user encrypted-state filename.

    Uses SHA-256 of the username so the filename never leaks the
    real Betway username on disk.
    """
    h = hashlib.sha256(username.encode("utf-8")).hexdigest()[:32]
    return _DEFAULT_STATE_DIR / f"{h}.enc"


def is_state_fresh(username: str, max_age_hours: int = DEFAULT_MAX_AGE_HOURS) -> bool:
    """True iff a saved-state file exists AND its mtime is within
    `max_age_hours` of now.  Older files are treated as stale and
    skipped (caller does a fresh login)."""
    p = state_path_for(username)
    if not p.exists():
        return False
    try:
        mtime = datetime.fromtimestamp(p.stat().st_mtime, tz=timezone.utc)
        age_hours = (datetime.now(tz=timezone.utc) - mtime).total_seconds() / 3600.0
        return age_hours <= max_age_hours
    except Exception:
        return False


def load_state(username: str) -> Optional[dict]:
    """Decrypt + return the saved storage-state dict, or None if
    missing / unreadable / corrupted."""
    p = state_path_for(username)
    if not p.exists():
        return None
    try:
        token = p.read_text(encoding="utf-8").strip()
        if not token:
            return None
        decrypted = decrypt_str(token)
        return json.loads(decrypted)
    except Exception as e:
        logger.warning(f"betway_session: failed to load state for user — {e}")
        return None


async def save_state(context, username: str) -> bool:
    """Capture the BrowserContext's cookies + localStorage and write
    an encrypted snapshot to disk.  Returns True on success."""
    try:
        state = await context.storage_state()
        encrypted = encrypt_str(json.dumps(state))
        # Atomic write: temp file + rename so a crash mid-write
        # can't leave a half-encrypted file that breaks subsequent
        # decrypts.
        p = state_path_for(username)
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", delete=False, dir=str(p.parent), suffix=".tmp"
        ) as tmp:
            tmp.write(encrypted)
            tmp_path = tmp.name
        os.replace(tmp_path, p)
        logger.info(f"betway_session: saved storage_state ({len(state.get('cookies', []))} cookies)")
        return True
    except Exception as e:
        logger.warning(f"betway_session: failed to save state — {e}")
        return False


def clear_state(username: str) -> None:
    """Delete the saved-state file (e.g. after a login probe shows the
    cookies are stale or Betway rejected them)."""
    p = state_path_for(username)
    try:
        if p.exists():
            p.unlink()
            logger.info("betway_session: cleared stale storage_state")
    except Exception as e:
        logger.warning(f"betway_session: failed to clear state — {e}")


async def is_logged_in(page) -> bool:
    """Probe the current page for definitive logged-in indicators.

    Mirrors the post-login verification block in
    `betway_automation.run_betway_parlay`: a real authenticated session
    has the Login + Sign Up buttons removed from the header AND at
    least one of {balance widget, logout link, my-account menu}
    present.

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
