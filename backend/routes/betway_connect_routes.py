"""2026-12-V/VI — "Connect Betway" live-view login flow
(multi-replica safe).

Opens a Browserless remote-browser session, returns a short-lived
``liveURL`` for the frontend to iframe, and waits for the user to
pass Betway's Cloudflare Turnstile + sign in with their own
credentials.  When ``_probe_login_modal_state`` reports a
logged-in page, the remote context's ``storage_state`` is
encrypted + saved in ``betway_sessions`` (Mongo).  Autopilot
reuses the saved cookies until Betway logs them out — at which
point it short-circuits with ``stage="needs_reconnect"`` and the
Account page surfaces the "Reconnect Betway" button.

Multi-replica design (2026-12-VI)
---------------------------------
Production runs more than one backend replica, so the in-process
Playwright/CDP handles in ``_SESSIONS`` only exist on the replica
that opened the session.  Every ``/start`` ALSO writes a row to
``betway_connect_sessions`` (Mongo) keyed by ``session_id``,
carrying ``owner_pod=HOSTNAME`` + the current ``state``.  The
owner replica runs a background task that:

  * polls ``_probe_login_modal_state`` every 2 s,
  * on login, calls ``betway_session.save_state`` and flips the
    DB state to ``connected``,
  * on TTL expiry OR a cross-replica cancel (``state=expired``
    written by the other replica) tears everything down.

``/status`` and ``/cancel`` on any replica consult Mongo when the
session isn't in local memory — they MUST NOT 404 while the row
is alive (expires_at in the future, state not terminal).

Endpoints
---------
* ``POST  /api/betway/connect/start``        → open session + live URL
* ``GET   /api/betway/connect/status/{id}``  → poll (waiting_for_login /
                                                 connected / expired /
                                                 error)
* ``POST  /api/betway/connect/cancel/{id}``  → user bailed; close it
* ``GET   /api/betway/connect/state``        → high-level "do I need
                                                 to reconnect?"
"""
from __future__ import annotations

import asyncio
import logging
import os
import socket
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Optional

from fastapi import APIRouter, Depends, HTTPException

import betway_session
from auth import build_auth_deps

logger = logging.getLogger(__name__)

# How long each live-view session stays open before auto-cancel.
# User picked 5 min in the ask_human flow.
SESSION_TTL_SECONDS = 10 * 60

# Betway's login modal takes 1-3 s to mount after clicking the
# header login button; we wait a bit longer to be safe.
LOGIN_MODAL_OPEN_TIMEOUT_MS = 10_000

# How often the owner replica probes the remote page for login.
# 2 s matches what ConnectBetwayCard.js polls from the frontend
# so there's no useful win in going faster.
POLL_INTERVAL_SEC = 2.0

CONNECT_COL = "betway_connect_sessions"

# Stable pod identifier — used to answer "do I own this session?"
# across replicas.  ``HOSTNAME`` is set per-pod by Kubernetes.
POD_ID = (
    os.environ.get("HOSTNAME")
    or socket.gethostname()
    or "unknown"
)

TERMINAL_STATES = {"connected", "expired", "error"}

# ───────────────────────────────────────────────────────────────
# In-process registry (one entry per active Connect-Betway session
# OWNED by this replica; other replicas may have their own rows).
# ───────────────────────────────────────────────────────────────
#   session_id → {
#       "user_id":   str,
#       "username":  str,          # the Betway username (for save_state)
#       "pw":        Playwright,
#       "browser":   Browser,
#       "context":   BrowserContext,
#       "page":      Page,
#       "cdp":       CDPSession,
#       "live_url":  str,
#       "live_id":   str,
#       "created_at": iso str,
#       "expires_at": iso str,
#       "state":     one of {waiting_for_login, connected, expired, error},
#       "poller":    asyncio.Task,  # owner-side login-detection loop
#   }
_SESSIONS: Dict[str, Dict[str, Any]] = {}
_SESSIONS_LOCK = asyncio.Lock()


def _now_utc() -> datetime:
    return datetime.now(tz=timezone.utc)


def _now_iso() -> str:
    return _now_utc().isoformat()


def _parse_iso(iso: Optional[str]) -> Optional[datetime]:
    if not iso:
        return None
    try:
        dt = datetime.fromisoformat(iso)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt
    except Exception:
        return None


# ───────────────────────────────────────────────────────────────
# Mongo helpers (shared cross-replica state)
# ───────────────────────────────────────────────────────────────


async def _db_upsert(db, session_id: str, patch: Dict[str, Any]) -> None:
    """Narrow ``$set`` on the connect-session row.  Never deletes."""
    try:
        await db[CONNECT_COL].update_one(
            {"session_id": session_id},
            {"$set": {**patch, "updated_at": _now_iso()}},
            upsert=True,
        )
    except Exception as e:
        logger.warning(f"[betway-connect] mongo upsert failed sid={session_id}: {e}")


async def _db_fetch(db, session_id: str) -> Dict[str, Any]:
    try:
        return (
            await db[CONNECT_COL].find_one(
                {"session_id": session_id}, {"_id": 0},
            )
            or {}
        )
    except Exception as e:
        logger.warning(f"[betway-connect] mongo fetch failed sid={session_id}: {e}")
        return {}


async def _db_set_state(
    db, session_id: str, state: str, message: str = "",
) -> None:
    """Flip the shared state field.  No-op if the session isn't in
    Mongo (defensive — callers may invoke after teardown)."""
    patch: Dict[str, Any] = {"state": state}
    if message:
        patch["message"] = message[:400]
    if state in TERMINAL_STATES:
        patch["closed_at"] = _now_iso()
    await _db_upsert(db, session_id, patch)


async def _local_close(
    db, session_id: str, final_state: str = "expired", message: str = "",
) -> None:
    """Tear down one session's Playwright objects AND mirror the
    terminal state to Mongo.  Idempotent — callable from the
    poller, from ``/cancel`` and from the TTL watchdog.

    Flips the shared row FIRST so a second replica polling at the
    same instant sees the terminal state immediately."""
    await _db_set_state(db, session_id, final_state, message=message)
    s = _SESSIONS.pop(session_id, None)
    if not s:
        return
    s["state"] = final_state
    if message:
        s["message"] = message
    poller = s.get("poller")
    if poller and not poller.done():
        poller.cancel()
    for closer in ("cdp", "context", "browser", "pw"):
        obj = s.get(closer)
        if not obj:
            continue
        try:
            if closer == "cdp":
                try:
                    await obj.send(
                        "Browserless.closeLiveURL",
                        {"liveURLId": s.get("live_id")},
                    )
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


# ───────────────────────────────────────────────────────────────
# Owner-side login-detection + TTL loop
# ───────────────────────────────────────────────────────────────


def _is_logged_in(probe: Dict[str, Any]) -> bool:
    """Same rule as ``/status`` + ``run_betway_parlay`` post-submit:
    modal closed AND no visible header login/sign-up AND at least
    one auth widget (balance / logout / my_account) rendered."""
    auth_widget = (
        probe.get("balance")
        or probe.get("logout")
        or probe.get("my_account")
    )
    header_unauth = (
        probe.get("header_login_visible")
        or probe.get("header_signup_visible")
    )
    return (
        not probe.get("modal_open")
        and not header_unauth
        and bool(auth_widget)
    )


async def _owner_poller(
    db, session_id: str, username: str, expires_at_iso: str,
) -> None:
    """Runs on the replica that opened the Browserless session.
    Probes the remote page every ``POLL_INTERVAL_SEC`` seconds.
    Exits by calling ``_local_close`` on any terminal condition
    (success / TTL / cross-replica cancel / browser crash)."""
    from betway_automation import _probe_login_modal_state
    expires_at = _parse_iso(expires_at_iso) or (_now_utc() + timedelta(
        seconds=SESSION_TTL_SECONDS
    ))
    while True:
        try:
            await asyncio.sleep(POLL_INTERVAL_SEC)
        except asyncio.CancelledError:
            return
        s = _SESSIONS.get(session_id)
        if not s:
            return   # already torn down from another path
        # 1) TTL check.
        if _now_utc() >= expires_at:
            _msg = "Session timed out after 10 minutes."
            try:
                _tok = await s["page"].evaluate(
                    "() => { const i = document.querySelector("
                    "\"input[name='cf-turnstile-response']\"); "
                    "return i ? (i.value || '').length : -1; }"
                )
                if _tok == 0:
                    _msg = (
                        "Betway did not accept the verification from this "
                        "connection (token stayed empty). Use booking code "
                        "placement instead."
                    )
            except Exception:
                pass
            await _local_close(
                db, session_id, final_state="expired", message=_msg,
            )
            return
        # 2) Cross-replica cancel — the OTHER server marked the row
        # expired/error.  Tear down locally.
        row = await _db_fetch(db, session_id)
        row_state = row.get("state") if row else None
        if row_state in TERMINAL_STATES and row_state != s.get("state"):
            await _local_close(
                db, session_id,
                final_state=row_state,
                message=row.get("message") or "Session closed by another request.",
            )
            return
        # 3) Probe the remote page for a logged-in state.
        try:
            probe = await _probe_login_modal_state(s["page"])
        except Exception as e:
            # Browser / connection hiccup — tolerate once; a
            # persistent failure crashes the task which asyncio
            # swallows, and the TTL eventually catches up.
            logger.debug(
                f"[betway-connect] probe transient error "
                f"sid={session_id}: {e}"
            )
            continue
        if not _is_logged_in(probe):
            continue
        # 4) Success — save the session and mark connected.
        saved = False
        try:
            saved = await betway_session.save_state(s["context"], username)
            if saved:
                await betway_session.mark_connect_status(
                    username, "active", source="connect_betway",
                )
        except Exception as e:
            logger.exception(
                f"[betway-connect] save_state failed sid={session_id}: {e}"
            )
        if saved:
            await _local_close(
                db, session_id, final_state="connected",
                message="Logged in — session saved.",
            )
        else:
            await _local_close(
                db, session_id, final_state="error",
                message="Logged in, but we couldn't save the session.",
            )
        return


# ───────────────────────────────────────────────────────────────
# Router factory
# ───────────────────────────────────────────────────────────────


def build_betway_connect_router(db) -> APIRouter:
    router = APIRouter(prefix="/betway/connect", tags=["betway-connect"])
    get_current_user = build_auth_deps(db)

    @router.post("/start")
    async def start_connect(
        user=Depends(get_current_user),
        mobile: bool = False,
    ) -> Dict[str, Any]:
        """Open a Browserless remote browser, navigate to Betway's
        login modal, return an interactable live-view URL."""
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
        # Checks Mongo (not just local memory) so the other replica's
        # active session also deduplicates correctly.
        try:
            row = await db[CONNECT_COL].find_one({
                "user_id": user["id"],
                "state": {"$nin": list(TERMINAL_STATES)},
                "expires_at": {"$gt": _now_iso()},
            }, {"_id": 0})
        except Exception:
            row = None
        if row:
            return {
                "session_id": row["session_id"],
                "live_url":   row.get("live_url"),
                "expires_at": row.get("expires_at"),
                "state":      row.get("state"),
                "reused":     True,
            }

        remote_ws = os.environ.get("BROWSER_WS_ENDPOINT")
        if not remote_ws:
            raise HTTPException(
                503,
                "Remote browser isn't configured on this environment. "
                "Connect Betway needs BROWSER_WS_ENDPOINT to be set.",
            )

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
            # 2026-12-XIII (#335223) - open the live view in its OWN
            # context configured like the placement flow
            # (betway_automation.py): Canadian proxy, en-CA locale,
            # Toronto timezone/geolocation, desktop-size viewport.
            # Before, Connect Betway used Browserless' default context
            # = a bare US data-centre browser, so Betway's Cloudflare
            # check never cleared even after a human tick.
            # Nothing here clicks or solves the verification.
            import betway_automation as _ba
            ctx_kwargs: Dict[str, Any] = dict(
                # Ticket 335223 — phone-size only on phones; computers
                # keep the desktop window (both >= 390x844 so the
                # Turnstile widget is never clipped).
                viewport=(
                    {"width": 390, "height": 844} if mobile
                    else {"width": 1280, "height": 900}
                ),
                locale="en-CA",
                timezone_id="America/Toronto",
                geolocation={"latitude": 43.6532, "longitude": -79.3832},
                permissions=["geolocation"],
                extra_http_headers={"accept-language": "en-CA,en;q=0.9,en-US;q=0.8"},
            )
            if _ba.BETWAY_PROXY_SERVER:
                _pu, _pp = _ba._build_proxy_credentials()
                _proxy = {"server": _ba.BETWAY_PROXY_SERVER}
                if _pu:
                    _proxy["username"] = _pu
                if _pp:
                    _proxy["password"] = _pp
                ctx_kwargs["proxy"] = _proxy
                logger.info("[betway-connect] using Canadian proxy for live view")
            else:
                logger.warning(
                    "[betway-connect] BETWAY_PROXY_SERVER not set - live view "
                    "runs without the Canadian proxy; Betway's check may not clear"
                )
            context = await browser.new_context(**ctx_kwargs)
            page = await context.new_page()
            # 2026-12-VII — set the viewport explicitly on the page too,
            # so the Cloudflare Turnstile widget (300x65) is never clipped
            # even on remote browsers that ignore ``new_context(viewport=)``.
            # A flaky remote may reject this call (test
            # ``test_start_tolerates_viewport_error_and_still_returns_live_url``)
            # — we swallow the error and keep the live URL flowing.
            try:
                await page.set_viewport_size(ctx_kwargs["viewport"])
            except Exception as vp_err:
                logger.warning(
                    f"[betway-connect] set_viewport_size rejected: {vp_err}"
                )
            betway_url = (
                (acct or {}).get("betway_url") or "https://www.betway.com/"
            )
            try:
                await page.goto(betway_url, wait_until="domcontentloaded",
                                 timeout=30_000)
            except Exception as nav_err:
                logger.warning(
                    f"[betway-connect] initial navigation failed: {nav_err}"
                )
            try:
                btn = await page.wait_for_selector(
                    "[data-testid='login-button'], [data-testid='header-login-button'], "
                    "a:text-is('Login'), button:text-is('Login')",
                    timeout=LOGIN_MODAL_OPEN_TIMEOUT_MS, state="visible",
                )
                if btn:
                    await btn.click(timeout=3000)
            except Exception:
                pass

            cdp = await page.context.new_cdp_session(page)
            # 2026-12-VII — no ``instructions`` / ``layout:'panel'``
            # here.  The old panel sat on top of the page, which
            # could occlude the Cloudflare challenge box on
            # smaller embeds.  All on-screen guidance now lives in
            # the Account card (desktop) or outside the iframe
            # entirely (mobile full-screen).  The live view itself
            # stays fully unobstructed — nothing of ours ever
            # overlays Betway's "Verify you are human" widget.
            live_resp = await cdp.send(
                "Browserless.liveURL",
                {
                    "interactable": True,
                    "quality": 70,
                    "timeout": SESSION_TTL_SECONDS * 1000,
                },
            )
            live_url = live_resp.get("liveURL")
            live_id = live_resp.get("liveURLId")
            if not live_url:
                raise RuntimeError("Browserless did not return a liveURL")
        except Exception as e:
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

        now = _now_utc()
        expires_at_iso = (
            now + timedelta(seconds=SESSION_TTL_SECONDS)
        ).isoformat()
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
            "expires_at": expires_at_iso,
            "state":      "waiting_for_login",
            "message":    "Awaiting your login in the live view.",
        }
        _SESSIONS[session_id] = session

        # 2026-12-VI — mirror the session to Mongo so the OTHER
        # replica's ``/status`` and ``/cancel`` calls can see it.
        # ``owner_pod`` is the HOSTNAME env var (set per pod by K8s)
        # so support can tell which replica actually owns the
        # Playwright handle.
        await _db_upsert(db, session_id, {
            "session_id": session_id,
            "user_id":    user["id"],
            "state":      "waiting_for_login",
            "message":    session["message"],
            "live_url":   live_url,
            "live_id":    live_id,
            "owner_pod":  POD_ID,
            "created_at": session["created_at"],
            "expires_at": expires_at_iso,
        })

        session["poller"] = asyncio.create_task(
            _owner_poller(db, session_id, username_for_save, expires_at_iso)
        )
        logger.info(
            f"[betway-connect] opened session={session_id} user={user['id']} "
            f"live_id={live_id} owner_pod={POD_ID}"
        )
        return {
            "session_id": session_id,
            "live_url":   live_url,
            "expires_at": expires_at_iso,
            "state":      "waiting_for_login",
            "reused":     False,
        }

    @router.get("/status/{session_id}")
    async def status(
        session_id: str, user=Depends(get_current_user),
    ) -> Dict[str, Any]:
        """Return the session's current state.

        2026-12-VI — ALWAYS consults Mongo as the source of truth
        so a poll routed to the non-owning replica returns the
        real state rather than a bogus 404.  The 404 case is now
        restricted to: no local entry AND no Mongo row at all
        (i.e. the session really never existed, or it was
        completed + garbage-collected by a background job).
        """
        s = _SESSIONS.get(session_id)
        if s and s["user_id"] != user["id"]:
            # Same replica, wrong user — behave as if it doesn't exist.
            s = None
        if s:
            # Owning replica — the in-memory state reflects the
            # poller's view AND is mirrored to Mongo on every
            # transition.  Return it directly.
            return {
                "state":       s["state"],
                "message":     s.get("message") or "",
                "expires_at":  s["expires_at"],
                "owner_pod":   POD_ID,
            }
        # Not-owning replica: fall back to Mongo.
        row = await _db_fetch(db, session_id)
        if not row:
            raise HTTPException(404, "session not found")
        if row.get("user_id") != user["id"]:
            raise HTTPException(404, "session not found")
        # A row with a future ``expires_at`` must NEVER 404 — it
        # MIGHT still be running on the other replica.  Only 404s
        # kick in when the row itself is absent (handled above).
        return {
            "state":       row.get("state") or "waiting_for_login",
            "message":     row.get("message") or "",
            "expires_at":  row.get("expires_at"),
            "owner_pod":   row.get("owner_pod"),
        }

    @router.post("/cancel/{session_id}")
    async def cancel(
        session_id: str, user=Depends(get_current_user),
    ) -> Dict[str, Any]:
        """User-initiated teardown.  On the owning replica it tears
        down the Playwright handles directly; on the non-owning
        replica it sets ``state=expired`` in Mongo and the owning
        replica's poller tears down on its next tick (≤ 2 s)."""
        s = _SESSIONS.get(session_id)
        if s and s["user_id"] == user["id"]:
            await _local_close(
                db, session_id, final_state="expired",
                message="You cancelled the connection.",
            )
            return {"closed": True, "owner": True}
        row = await _db_fetch(db, session_id)
        if not row or row.get("user_id") != user["id"]:
            return {"closed": False}
        if row.get("state") in TERMINAL_STATES:
            return {"closed": True, "owner": False}
        await _db_set_state(
            db, session_id, "expired",
            message="You cancelled the connection.",
        )
        logger.info(
            f"[betway-connect] cross-replica cancel sid={session_id} "
            f"on pod={POD_ID}; owner={row.get('owner_pod')} will tear down"
        )
        return {"closed": True, "owner": False}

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
