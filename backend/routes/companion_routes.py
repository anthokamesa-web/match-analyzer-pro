"""2026-12-VIII — Local Companion routes.

Three concerns:
  1. HTTP endpoints for pairing + status + unpair (/api/companion/*).
  2. Companion WebSocket ``/api/companion/ws`` — the outbound link
     from the user's computer.  Authenticated by a one-time pairing
     code or (after first success) a long-lived token stored
     encrypted in Mongo.
  3. CDP tunnel endpoint ``/api/companion/cdp/{user_id}?pod_secret=…``
     — INTERNAL.  Playwright on this backend connects to it via
     ``connect_over_cdp``; frames are then relayed to the companion
     WebSocket that this same pod owns.

Mongo collections
-----------------
``betway_companions``  (one doc per user)::
    {
      user_id, enc_token, token_hash,
      status            : 'offline' | 'online' | 'signed_in' | 'signed_out',
      owner_pod         : str | null,   # pod currently holding the ws
      last_seen_at      : iso str,
      signed_in_at      : iso str | null,
      signed_out_at     : iso str | null,
    }

``betway_companion_pairs``  (ephemeral, TTL 5 min)::
    { code, user_id, created_at, expires_at }

Boundaries
----------
* No Betway cookies ever leave the companion.  ``storage_state`` is
  never serialised into Mongo or any log line here.
* Pairing codes + tokens are hashed with ``sha256`` before storing
  (only the companion holds the plaintext); the token is written to
  Mongo encrypted with ``security_utils`` as a defence-in-depth.
* No collection drops; teardown is narrow ``$set``.
"""
from __future__ import annotations

import asyncio
import hashlib
import logging
import os
import secrets
import socket
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Optional

from fastapi import (
    APIRouter, Depends, HTTPException, Query, WebSocket,
    WebSocketDisconnect,
)
from starlette.websockets import WebSocketState

from auth import build_auth_deps
from security_utils import encrypt_str, decrypt_str

logger = logging.getLogger(__name__)

COMPANIONS_COL = "betway_companions"
PAIRS_COL      = "betway_companion_pairs"

PAIRING_TTL_SEC = 5 * 60
HEARTBEAT_SEC   = 30

POD_ID = (
    os.environ.get("HOSTNAME")
    or socket.gethostname()
    or "unknown-pod"
)

# Internal secret: Playwright on this pod connects to its own
# CDP tunnel endpoint using this guard.  Not user-facing.
_POD_SECRET = os.environ.get(
    "COMPANION_POD_SECRET"
) or secrets.token_urlsafe(32)

# ``user_id → asyncio.Queue`` fanout for CDP tunneling between
# Playwright (server side) and the companion WebSocket on this pod.
# The Playwright side reads from one queue, writes to the other.
_LIVE_COMPANIONS: Dict[str, Dict[str, Any]] = {}
_LIVE_LOCK = asyncio.Lock()


def _now() -> datetime:
    return datetime.now(tz=timezone.utc)


def _now_iso() -> str:
    return _now().isoformat()


def _hash(s: str) -> str:
    return hashlib.sha256(s.encode("utf-8")).hexdigest()


def _rand_code(length: int = 6) -> str:
    # Uppercase alphanumeric, no visually ambiguous chars (0/O, 1/I).
    alpha = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
    return "".join(secrets.choice(alpha) for _ in range(length))


def _rand_token() -> str:
    return secrets.token_urlsafe(32)


def build_companion_router(db) -> APIRouter:
    router = APIRouter(prefix="/companion", tags=["companion"])
    get_current_user = build_auth_deps(db)

    # ─── HTTP: pair ──────────────────────────────────────────

    @router.post("/pair")
    async def create_pair(user=Depends(get_current_user)) -> Dict[str, Any]:
        """Create a one-time pairing code (5 min TTL).  Invalidates
        any previous code for the same user."""
        code = _rand_code()
        now = _now()
        expires = now + timedelta(seconds=PAIRING_TTL_SEC)
        await db[PAIRS_COL].update_one(
            {"user_id": user["id"]},
            {"$set": {
                "code_hash": _hash(code),
                "user_id":   user["id"],
                "created_at": now.isoformat(),
                "expires_at": expires.isoformat(),
            }},
            upsert=True,
        )
        return {
            "code": code,
            "expires_at": expires.isoformat(),
            "ttl_seconds": PAIRING_TTL_SEC,
        }

    @router.get("/status")
    async def companion_status(
        user=Depends(get_current_user),
    ) -> Dict[str, Any]:
        """Account + Autopilot pages poll this to render the status
        card and the Reconnect banner."""
        row = await db[COMPANIONS_COL].find_one(
            {"user_id": user["id"]},
            {"_id": 0, "enc_token": 0, "token_hash": 0},
        )
        if not row:
            return {
                "paired":    False,
                "status":    "not_paired",
                "online":    False,
                "signed_in": False,
            }
        status_val = row.get("status") or "offline"
        return {
            "paired":    True,
            "status":    status_val,
            "online":    status_val in ("online", "signed_in"),
            "signed_in": status_val == "signed_in",
            "owner_pod": row.get("owner_pod"),
            "last_seen_at":   row.get("last_seen_at"),
            "signed_in_at":   row.get("signed_in_at"),
            "signed_out_at":  row.get("signed_out_at"),
        }

    @router.delete("/unpair")
    async def unpair(user=Depends(get_current_user)) -> Dict[str, Any]:
        """Revoke the companion.  Narrow ``$set`` (no document
        deletion) so support can still see history."""
        await db[COMPANIONS_COL].update_one(
            {"user_id": user["id"]},
            {"$set": {
                "status": "unpaired",
                "unpaired_at": _now_iso(),
            }, "$unset": {
                "enc_token": "", "token_hash": "",
            }},
        )
        # Drop the live WS if any.
        async with _LIVE_LOCK:
            live = _LIVE_COMPANIONS.pop(user["id"], None)
        if live and live.get("ws"):
            try:
                await live["ws"].close(code=1000, reason="unpaired")
            except Exception:
                pass
        return {"unpaired": True}

    # ─── WebSocket: companion link ───────────────────────────

    @router.websocket("/ws")
    async def companion_ws(
        websocket: WebSocket,
        pair_code: Optional[str] = Query(default=None),
        token: Optional[str] = Query(default=None),
    ) -> None:
        """Companion's outbound link.  Authenticated by either a
        one-time pair code (first connect) or a long-lived token.

        Frames received over this WS that start with the
        ``__companion`` envelope are CONTROL messages (ping / pong /
        status).  All other frames are CDP payload bound to/from
        the server-side CDP tunnel endpoint."""
        await websocket.accept()
        user_id: Optional[str] = None
        try:
            if pair_code:
                pair_row = await db[PAIRS_COL].find_one({
                    "code_hash": _hash(pair_code.upper()),
                }, {"_id": 0})
                if not pair_row or pair_row.get("expires_at", "") < _now_iso():
                    await websocket.send_json({
                        "ok": False, "error": "invalid or expired pairing code",
                    })
                    await websocket.close(code=4401)
                    return
                user_id = pair_row["user_id"]
                new_token = _rand_token()
                await db[COMPANIONS_COL].update_one(
                    {"user_id": user_id},
                    {"$set": {
                        "user_id":    user_id,
                        "enc_token":  encrypt_str(new_token),
                        "token_hash": _hash(new_token),
                        "status":     "online",
                        "owner_pod":  POD_ID,
                        "last_seen_at": _now_iso(),
                        "paired_at":  _now_iso(),
                    }, "$unset": {
                        "unpaired_at": "",
                    }},
                    upsert=True,
                )
                # One-time code: consume it now.
                await db[PAIRS_COL].update_one(
                    {"user_id": user_id},
                    {"$set": {"expires_at": _now_iso(), "consumed_at": _now_iso()}},
                )
                await websocket.send_json({
                    "ok": True, "token": new_token, "pod": POD_ID,
                })
            elif token:
                row = await db[COMPANIONS_COL].find_one({
                    "token_hash": _hash(token),
                    "status":     {"$ne": "unpaired"},
                }, {"_id": 0})
                if not row:
                    await websocket.send_json({
                        "ok": False, "error": "invalid token",
                    })
                    await websocket.close(code=4401)
                    return
                user_id = row["user_id"]
                await db[COMPANIONS_COL].update_one(
                    {"user_id": user_id},
                    {"$set": {
                        "status":       "online",
                        "owner_pod":    POD_ID,
                        "last_seen_at": _now_iso(),
                    }},
                )
                await websocket.send_json({"ok": True, "pod": POD_ID})
            else:
                await websocket.send_json({
                    "ok": False, "error": "pair_code or token required",
                })
                await websocket.close(code=4400)
                return

            # Register as live on this pod so the CDP tunnel can find it.
            cdp_from_companion: asyncio.Queue = asyncio.Queue()
            async with _LIVE_LOCK:
                _LIVE_COMPANIONS[user_id] = {
                    "ws":   websocket,
                    "recv_queue": cdp_from_companion,
                    "attached_at": _now_iso(),
                }

            async def heartbeat() -> None:
                try:
                    while websocket.application_state == WebSocketState.CONNECTED:
                        await asyncio.sleep(HEARTBEAT_SEC)
                        try:
                            await websocket.send_json({"__companion": "ping"})
                        except Exception:
                            return
                except asyncio.CancelledError:
                    return

            hb_task = asyncio.create_task(heartbeat())

            # Relay loop: every frame received from the companion
            # goes onto cdp_from_companion.  The CDP tunnel endpoint
            # drains that queue.
            try:
                while True:
                    try:
                        msg = await websocket.receive()
                    except WebSocketDisconnect:
                        break
                    if msg.get("type") == "websocket.disconnect":
                        break
                    payload = msg.get("text") or msg.get("bytes")
                    if payload is None:
                        continue
                    # Control envelope?
                    if isinstance(payload, str) and payload.startswith(
                            '{"__companion"'):
                        continue
                    await cdp_from_companion.put(payload)
            finally:
                hb_task.cancel()
        except Exception as e:
            logger.exception(f"[companion-ws] fatal: {e}")
        finally:
            if user_id:
                async with _LIVE_LOCK:
                    _LIVE_COMPANIONS.pop(user_id, None)
                try:
                    await db[COMPANIONS_COL].update_one(
                        {"user_id": user_id},
                        {"$set": {
                            "status":       "offline",
                            "signed_out_at": _now_iso(),
                        }, "$unset": {
                            "owner_pod": "",
                        }},
                    )
                except Exception:
                    pass
            try:
                await websocket.close()
            except Exception:
                pass

    # ─── WebSocket: CDP tunnel (server-internal) ─────────────

    @router.websocket("/cdp/{user_id}")
    async def companion_cdp_tunnel(
        websocket: WebSocket, user_id: str,
        pod_secret: Optional[str] = Query(default=None),
    ) -> None:
        """Playwright connects here with ``connect_over_cdp``.
        Frames are bridged to the user's companion WebSocket
        registered on THIS pod.

        Not user-facing.  Guarded by ``pod_secret`` so an attacker
        who discovers the URL can't dial it.  The server's own
        Playwright code reads the secret from
        ``COMPANION_POD_SECRET`` / module default.
        """
        if pod_secret != _POD_SECRET:
            await websocket.close(code=4401)
            return
        await websocket.accept()
        async with _LIVE_LOCK:
            live = _LIVE_COMPANIONS.get(user_id)
        if not live:
            await websocket.send_json({
                "error": "companion not connected on this pod",
            })
            await websocket.close(code=4404)
            return
        companion_ws: WebSocket = live["ws"]
        q: asyncio.Queue = live["recv_queue"]
        stop = asyncio.Event()

        async def playwright_to_companion():
            try:
                while not stop.is_set():
                    msg = await websocket.receive()
                    if msg.get("type") == "websocket.disconnect":
                        return
                    payload = msg.get("text") or msg.get("bytes")
                    if payload is None:
                        continue
                    if isinstance(payload, bytes):
                        await companion_ws.send_bytes(payload)
                    else:
                        await companion_ws.send_text(payload)
            except Exception:
                pass
            finally:
                stop.set()

        async def companion_to_playwright():
            try:
                while not stop.is_set():
                    payload = await q.get()
                    if isinstance(payload, bytes):
                        await websocket.send_bytes(payload)
                    else:
                        await websocket.send_text(payload)
            except Exception:
                pass
            finally:
                stop.set()

        try:
            await asyncio.gather(
                playwright_to_companion(),
                companion_to_playwright(),
            )
        finally:
            try:
                await websocket.close()
            except Exception:
                pass

    return router


# ─── Public helpers for betway_automation ─────────────────────


def companion_live_on_this_pod(user_id: str) -> bool:
    """O(1) check used by betway_automation to decide whether this
    pod can drive the user's companion directly."""
    return user_id in _LIVE_COMPANIONS


def build_cdp_url_for(user_id: str, request_host: str) -> Optional[str]:
    """Return the pod-local ``ws://`` URL Playwright should use to
    connect to this user's companion, or None when no companion is
    registered on this pod.

    ``request_host`` is passed by the caller (e.g. ``127.0.0.1:8001``)
    so the URL is always same-pod loopback — the tunnel endpoint
    MUST NOT be reachable from outside the pod.
    """
    if user_id not in _LIVE_COMPANIONS:
        return None
    return (
        f"ws://{request_host}/api/companion/cdp/{user_id}"
        f"?pod_secret={_POD_SECRET}"
    )


async def companion_mark_signed_in(db, user_id: str) -> None:
    await db[COMPANIONS_COL].update_one(
        {"user_id": user_id},
        {"$set": {
            "status":       "signed_in",
            "signed_in_at": _now_iso(),
        }, "$unset": {
            "signed_out_at": "",
        }},
    )


async def companion_mark_signed_out(db, user_id: str, reason: str = "") -> None:
    await db[COMPANIONS_COL].update_one(
        {"user_id": user_id},
        {"$set": {
            "status":        "signed_out",
            "signed_out_at": _now_iso(),
            "last_fail_reason": (reason or "")[:300],
        }},
    )
