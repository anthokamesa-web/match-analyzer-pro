"""2026-12-V — "Connect Betway" live-view login flow.

Opens a Browserless remote-browser session, returns a short-lived
``liveURL`` for the frontend to iframe, and waits for the user to
pass Betway's Cloudflare Turnstile + sign in with their own
credentials.  When ``_probe_login_modal_state`` reports a
logged-in page, the remote context's ``storage_state`` is
encrypted + saved in ``betway_sessions`` (Mongo).  Autopilot
reuses the saved cookies until Betway logs them out — at which
point it short-circuits with ``stage="needs_reconnect"`` and the
Account page surfaces the "Reconnect Betway" button.

Endpoints
---------
* ``POST  /api/betway/connect/start``        → open session + live URL
* ``GET   /api/betway/connect/status/{id}``  → poll (connecting /
                                                 waiting_for_login /
                                                 connected / expired /
                                                 error)
* ``POST  /api/betway/connect/cancel/{id}``  → user bailed; close it
* ``GET   /api/betway/connect/state``        → high-level "do I need
                                                 to reconnect?"

The remote-browser handle, CDP session and Playwright objects
live in an in-process dict ``_SESSIONS`` keyed by a fresh UUID
(``session_id``).  Autopilot never touches this map — it reads
cookies + the ``connect_status`` field via ``betway_session``.
"""
from __future__ import annotations

import asyncio
import logging
import os
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Optional

from fastapi import APIRouter, Depends, HTTPException

import betway_session
from auth import build_auth_deps

logger = logging.getLogger(__name__)

# How long each live-view session stays open before auto-cancel.
# User picked 5 min in the ask_human flow.
SESSION_TTL_SECONDS = 5 * 60

# Betway's login modal takes 1-3 s to mount after clicking the
# header login button; we wait a bit longer to be safe.
LOGIN_MODAL_OPEN_TIMEOUT_MS = 10_000

# ───────────────────────────────────────────────────────────────
# In-process registry (one entry per active Connect-Betway session)
# ───────────────────────────────────────────────────────────────
#   session_id → {
#       "user_id":   str,
#       "username":  str,          # the Betway username (for save_state)
#       "pw":        AsyncContext, # playwright context manager
#       "browser":   Browser,
#       "context":   BrowserContext,
#       "page":      Page,
#       "cdp":       CDPSession,
#       "live_url":  str,
#       "live_id":   str,
#       "created_at": iso str,
#       "expires_at": iso str,
#       "state":     "connecting" | "waiting_for_login"
#                     | "connected" | "expired" | "error",
#       "message":   str,
#       "watchdog":  asyncio.Task, # TTL cancel task
#   }
_SESSIONS: Dict[str, Dict[str, Any]] = {}
_SESSIONS_LOCK = asyncio.Lock()


def _now_iso() -> str:
    return datetime.now(tz=timezone.utc).isoformat()


async def _close_session(session_id: str, final_state: str = "expired",
                         message: str = "") -> None:
    """Tear down one session's Playwright objects.  Idempotent."""
    s = _SESSIONS.get(session_id)
    if not s:
        return
    s["state"] = final_state
    if message:
        s["message"] = message
    for closer in ("cdp", "context", "browser", "pw"):
        obj = s.get(closer)
        if not obj:
            continue
        try:
            if closer == "cdp":
                try:
                    await obj.send("Browserless.closeLiveURL",
                                    {"liveURLId": s.get("live_id")})
                except Exception:
                    pass
                try:
                    await obj.detach()
                except Exception:
                    pass
            elif closer == "pw":
                await obj.stop()
            else:
                await obj.close()
        except Exception as e:
            logger.debug(f"[betway-connect] close {closer} failed: {e}")
        s[closer] = None


def build_betway_connect_router(db) -> APIRouter:
    router = APIRouter(prefix="/betway/connect", tags=["betway-connect"])
    get_current_user = build_auth_deps(db)

    async def _schedule_ttl_cancel(session_id: str) -> None:
        """Watchdog: auto-close after SESSION_TTL_SECONDS."""
        try:
            await asyncio.sleep(SESSION_TTL_SECONDS)
        except asyncio.CancelledError:
            return
        s = _SESSIONS.get(session_id)
        if s and s["state"] not in ("connected", "expired", "error"):
            logger.info(
                f"[betway-connect] TTL fired — closing session {session_id}"
            )
            await _close_session(session_id, final_state="expired",
                                  message="Session timed out after 5 minutes.")

    @router.post("/start")
    async def start_connect(user=Depends(get_current_user)) -> Dict[str, Any]:
        """Open a Browserless remote browser, navigate to Betway's
        login modal, return an interactable live-view URL."""
        # The user's own Betway credentials aren't required to drive
        # Connect Betway — they type them in manually inside the
        # live-view — but we DO need the stored username to key the
        # saved session.  Fall back to the user's Mongo id if no
        # betway_accounts row exists (this just means the saved
        # session will later be keyed under the account id rather
        # than the Betway username — either way, autopilot resolves
        # via the same account row).
        acct = await db.betway_accounts.find_one(
            {"user_id": user["id"]}, {"_id": 0},
        )
        username_for_save: Optional[str] = None
        if acct:
            try:
                from security_utils import decrypt_str
                username_for_save = decrypt_str(acct["enc_username"])
            except Exception:
                username_for_save = None
        if not username_for_save:
            raise HTTPException(
                400,
                "Save your Betway username + password on this page first "
                "(top of the Betway section) — the Connect flow needs them "
                "to key the saved session.",
            )

        # Reject if a live session is already running for this user.
        async with _SESSIONS_LOCK:
            for sid, s in list(_SESSIONS.items()):
                if s.get("user_id") == user["id"] and s["state"] not in (
                        "connected", "expired", "error"):
                    return {
                        "session_id": sid,
                        "live_url": s["live_url"],
                        "expires_at": s["expires_at"],
                        "state": s["state"],
                        "reused": True,
                    }

        remote_ws = os.environ.get("BROWSER_WS_ENDPOINT")
        if not remote_ws:
            raise HTTPException(
                503,
                "Remote browser isn't configured on this environment. "
                "Connect Betway needs BROWSER_WS_ENDPOINT to be set.",
            )

        # Stamp a timeout big enough for the full TTL + buffer so
        # Browserless doesn't drop us mid-login.
        try:
            from betway_automation import _with_browserless_timeout
            remote_ws = _with_browserless_timeout(
                remote_ws, timeout_ms=SESSION_TTL_SECONDS * 1000 + 30_000,
            )
        except Exception:
            pass

        from playwright.async_api import async_playwright
        session_id = str(uuid.uuid4())
        pw = await async_playwright().start()
        try:
            browser = await pw.chromium.connect_over_cdp(remote_ws)
            context = (
                browser.contexts[0] if browser.contexts
                else await browser.new_context()
            )
            page = (
                context.pages[0] if context.pages
                else await context.new_page()
            )
            # Betway landing + open the login modal so the user
            # lands on the exact form.
            try:
                betway_url = (
                    (acct or {}).get("betway_url") or "https://www.betway.com/"
                )
                await page.goto(betway_url, wait_until="domcontentloaded",
                                 timeout=30_000)
            except Exception as nav_err:
                logger.warning(
                    f"[betway-connect] initial navigation failed: {nav_err}"
                )
            try:
                # Click the header login button if present (it
                # stays rendered on the landing page); swallow any
                # error — the user can click it themselves in the
                # live view if the button moved.
                btn = await page.wait_for_selector(
                    "[data-testid='login-button'], [data-testid='header-login-button']",
                    timeout=LOGIN_MODAL_OPEN_TIMEOUT_MS, state="visible",
                )
                if btn:
                    await btn.click(timeout=3000)
            except Exception:
                pass

            cdp = await page.context.new_cdp_session(page)
            live_resp = await cdp.send(
                "Browserless.liveURL",
                {
                    "interactable": True,
                    "quality": 70,
                    "timeout": SESSION_TTL_SECONDS * 1000,
                    "instructions": {
                        "summary": (
                            "Sign in with your Betway details and complete "
                            "the 'Verify you are human' challenge. We'll "
                            "save the session automatically once you're in."
                        ),
                        "layout": "panel",
                    },
                },
            )
            live_url = live_resp.get("liveURL")
            live_id = live_resp.get("liveURLId")
            if not live_url:
                raise RuntimeError("Browserless did not return a liveURL")
        except Exception as e:
            # Hard fail — close whatever we opened and surface the error.
            try:
                await pw.stop()
            except Exception:
                pass
            logger.exception(f"[betway-connect] start failed: {e}")
            raise HTTPException(
                502,
                f"Failed to open Betway live view: {e}. "
                f"Try again in a minute, or use the 'Enter credentials' "
                f"flow instead of 'Connect Betway'.",
            )

        now = datetime.now(tz=timezone.utc)
        session = {
            "user_id":   user["id"],
            "username":  username_for_save,
            "pw":        pw,
            "browser":   browser,
            "context":   context,
            "page":      page,
            "cdp":       cdp,
            "live_url":  live_url,
            "live_id":   live_id,
            "created_at": now.isoformat(),
            "expires_at": (now + timedelta(seconds=SESSION_TTL_SECONDS)).isoformat(),
            "state":      "waiting_for_login",
            "message":    "Awaiting your login in the live view.",
        }
        _SESSIONS[session_id] = session
        session["watchdog"] = asyncio.create_task(
            _schedule_ttl_cancel(session_id)
        )
        logger.info(
            f"[betway-connect] opened session={session_id} user={user['id']} "
            f"live_id={live_id}"
        )
        return {
            "session_id": session_id,
            "live_url":   live_url,
            "expires_at": session["expires_at"],
            "state":      session["state"],
            "reused":     False,
        }

    @router.get("/status/{session_id}")
    async def status(
        session_id: str, user=Depends(get_current_user),
    ) -> Dict[str, Any]:
        s = _SESSIONS.get(session_id)
        if not s:
            raise HTTPException(404, "session not found or already closed")
        if s["user_id"] != user["id"]:
            raise HTTPException(404, "session not found")

        # Terminal states — just report; never probe again.
        if s["state"] in ("connected", "expired", "error"):
            return {
                "state":       s["state"],
                "message":     s.get("message") or "",
                "expires_at":  s["expires_at"],
            }

        # Probe the remote page.  ``_probe_login_modal_state`` is a
        # single DOM round-trip; we check: has the modal closed +
        # an auth widget appeared?  Those are the same signals the
        # live-tick post-submit check uses, so there's one truth.
        try:
            from betway_automation import _probe_login_modal_state
            probe = await _probe_login_modal_state(s["page"])
        except Exception as e:
            logger.warning(
                f"[betway-connect] probe failed session={session_id}: {e}"
            )
            return {
                "state":      s["state"],
                "message":    "Live view still open; waiting for login.",
                "expires_at": s["expires_at"],
            }

        auth_widget = (
            probe.get("balance")
            or probe.get("logout")
            or probe.get("my_account")
        )
        header_unauth = (
            probe.get("header_login_visible")
            or probe.get("header_signup_visible")
        )
        logged_in = (
            not probe.get("modal_open")
            and not header_unauth
            and auth_widget
        )

        if not logged_in:
            return {
                "state":      "waiting_for_login",
                "message":    "Awaiting login — sign in and pass the challenge.",
                "expires_at": s["expires_at"],
            }

        # SUCCESS — persist the remote context's storage_state and
        # tear everything down.  ``betway_session.save_state`` also
        # clears any old fresh-login cooldown.
        try:
            saved = await betway_session.save_state(
                s["context"], s["username"],
            )
        except Exception as save_err:
            logger.exception(
                f"[betway-connect] save_state failed session={session_id}: "
                f"{save_err}"
            )
            saved = False

        if saved:
            # Flip the user's connect status to active so autopilot
            # knows a fresh human-connected session exists.
            try:
                await betway_session.mark_connect_status(
                    s["username"], "active", source="connect_betway",
                )
            except Exception:
                pass
            await _close_session(
                session_id, final_state="connected",
                message="Logged in — session saved.",
            )
            return {
                "state":      "connected",
                "message":    "Logged in — session saved.",
                "expires_at": s["expires_at"],
            }

        await _close_session(
            session_id, final_state="error",
            message="Logged in, but we couldn't save the session. Try again.",
        )
        return {
            "state":      "error",
            "message":    "Logged in, but we couldn't save the session. Try again.",
            "expires_at": s["expires_at"],
        }

    @router.post("/cancel/{session_id}")
    async def cancel(
        session_id: str, user=Depends(get_current_user),
    ) -> Dict[str, Any]:
        s = _SESSIONS.get(session_id)
        if not s or s["user_id"] != user["id"]:
            return {"closed": False}
        w = s.get("watchdog")
        if w and not w.done():
            w.cancel()
        await _close_session(
            session_id, final_state="expired",
            message="You cancelled the connection.",
        )
        return {"closed": True}

    @router.get("/state")
    async def connect_state(user=Depends(get_current_user)) -> Dict[str, Any]:
        """High-level status the Account + Autopilot pages poll:
        whether a reconnect is required, and whether a saved
        session exists."""
        acct = await db.betway_accounts.find_one(
            {"user_id": user["id"]}, {"_id": 0},
        )
        if not acct:
            return {
                "has_credentials":    False,
                "connect_status":     "never",
                "needs_reconnect":    False,
                "has_saved_session":  False,
                "message":
                    "Save your Betway username and password first.",
            }
        try:
            from security_utils import decrypt_str
            username = decrypt_str(acct["enc_username"])
        except Exception:
            username = None
        if not username:
            return {
                "has_credentials":   True,
                "connect_status":    "never",
                "needs_reconnect":   False,
                "has_saved_session": False,
                "message":
                    "Stored credentials could not be read; re-save them.",
            }
        row = await betway_session.get_meta(username) or {}
        fresh = await betway_session.is_state_fresh(username)
        status_val = row.get("connect_status") or (
            "active" if fresh else "never"
        )
        needs_reconnect = (
            status_val == "needs_reconnect"
            or (status_val == "active" and not fresh)
        )
        return {
            "has_credentials":   True,
            "connect_status":    status_val,
            "needs_reconnect":   needs_reconnect,
            "has_saved_session": fresh,
            "last_connected_at": row.get("last_connected_at"),
            "last_failure_at":   row.get("last_failure_at"),
            "last_failure_reason": row.get("last_fail_reason"),
            "message": (
                "Click Reconnect Betway to open a new live login."
                if needs_reconnect else
                "Autopilot will reuse your saved Betway session."
            ),
        }

    return router
