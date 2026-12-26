"""2026-12-VIII — Local Companion routes.

Three concerns:
  1. HTTP endpoints for pairing + status + unpair (/api/companion/*).
  2. Companion WebSocket ``/api/companion/ws`` — the outbound link
     from the user's computer.  The companion authenticates in its
     FIRST message (``{"__companion": "auth", "pair_code"|"token"}``),
     never in the URL, so codes and tokens stay out of access logs.
  3. CDP tunnel endpoint ``/api/companion/cdp/{user_id}?pod_secret=…``
     — INTERNAL.  Playwright on this backend connects to it via
     ``connect_over_cdp``; frames are then relayed to the companion
     WebSocket that this same pod owns.  Each tunnel tells the
     companion to open a FRESH Chrome CDP connection (``cdp_open``)
     and to close it when the task ends (``cdp_close``), so nothing
     from one task leaks into the next.

Multi-server (2026-12-15 support fix, ticket 335223)
---------------------------------------------------
Production runs more than one backend pod.  The companion's
WebSocket lives on exactly one of them (``owner_pod``).  Every Betway
task for a companion user goes through ``companion_route``:
  * ``local``   — this pod owns the link, run here;
  * ``remote``  — another pod owns it, hand the task over through the
                  ``betway_companion_tasks`` collection and wait;
  * ``offline`` — paired but not connected (or heartbeat stale):
                  return ``needs_reconnect``, NEVER fall back to the
                  shared remote browser or a password login.

Mongo collections
-----------------
``betway_companions``  (one doc per user)::
    {
      user_id, enc_token, token_hash,
      status            : 'offline' | 'online' | 'signed_in' | 'signed_out' | 'unpaired',
      owner_pod         : str | null,   # pod currently holding the ws
      last_seen_at      : iso str,      # refreshed by every pong
      signed_in_at      : iso str | null,
      signed_out_at     : iso str | null,
    }

``betway_companion_pairs``  (ephemeral, TTL 5 min)::
    { code_hash, user_id, created_at, expires_at, consumed_at? }

``betway_companion_tasks``  (cross-pod hand-over)::
    { task_id, user_id, owner_pod, state, kwargs, stages[], result,
      created_at }   state: queued|running|done|error|cancel_requested|cancelled

Boundaries
----------
* No Betway cookies ever leave the companion.  ``storage_state`` is
  never serialised into Mongo or any log line here, and the Betway
  password is never put into a hand-over task.
* Pairing codes + tokens are hashed with ``sha256`` before storing
  (only the companion holds the plaintext); the token is written to
  Mongo encrypted with ``security_utils`` as a defence-in-depth.
* No collection drops; teardown is narrow ``$set``.
"""
from __future__ import annotations

import asyncio
import hashlib
import inspect
import json
import logging
import os
import secrets
import socket
import time
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Optional, Tuple

from fastapi import (
    APIRouter, Depends, Query, WebSocket,
    WebSocketDisconnect,
)
from starlette.websockets import WebSocketState

from auth import build_auth_deps
from security_utils import encrypt_str

logger = logging.getLogger(__name__)

COMPANIONS_COL = "betway_companions"
PAIRS_COL      = "betway_companion_pairs"
TASKS_COL      = "betway_companion_tasks"

PAIRING_TTL_SEC = 5 * 60
HEARTBEAT_SEC   = 30
# A companion whose last pong is older than this is treated as
# offline, even if a pod died before it could write status=offline.
STALE_SEC       = 90
AUTH_TIMEOUT_SEC = 15
# Hand-over tasks that nobody picked up within this window are dropped.
TASK_PICKUP_SEC = 20
TASK_MAX_AGE_SEC = 120
DISPATCH_TIMEOUT_SEC = 300

# shortcut: per-pod, in-memory failed-pairing counter; upgrade to a
# Mongo/Redis counter if brute-force attempts ever span many pods.
MAX_FAILED_AUTH = 10
FAILED_AUTH_WINDOW_SEC = 10 * 60
_FAILED_AUTH: Dict[str, list] = {}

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

# user_id -> {"ws", "recv_queue", "tunnel_active", "attached_at"}
_LIVE_COMPANIONS: Dict[str, Dict[str, Any]] = {}
_LIVE_LOCK = asyncio.Lock()
_USER_LOCKS: Dict[str, asyncio.Lock] = {}
_DB = None
_POLLER_TASK: Optional[asyncio.Task] = None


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


def _client_ip(websocket: WebSocket) -> str:
    fwd = websocket.headers.get("x-forwarded-for") or ""
    if fwd:
        return fwd.split(",")[0].strip()
    return getattr(websocket.client, "host", None) or "unknown"


def _auth_blocked(ip: str) -> bool:
    cutoff = time.monotonic() - FAILED_AUTH_WINDOW_SEC
    hits = [t for t in _FAILED_AUTH.get(ip, []) if t > cutoff]
    _FAILED_AUTH[ip] = hits
    return len(hits) >= MAX_FAILED_AUTH


def _note_failed_auth(ip: str) -> None:
    _FAILED_AUTH.setdefault(ip, []).append(time.monotonic())


def _is_stale(row: Dict[str, Any]) -> bool:
    ts = row.get("last_seen_at")
    if not ts:
        return True
    try:
        dt = datetime.fromisoformat(ts)
    except Exception:
        return True
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return (_now() - dt).total_seconds() > STALE_SEC


def effective_status(row: Optional[Dict[str, Any]]) -> Optional[str]:
    """Status the rest of the app should act on.  ``None`` = no
    companion (never paired or unpaired).  A connected status with a
    stale heartbeat is reported as ``offline``."""
    if not row:
        return None
    status_val = row.get("status") or "offline"
    if status_val == "unpaired":
        return None
    if status_val in ("online", "signed_in", "signed_out") and _is_stale(row):
        return "offline"
    return status_val


def reconnect_result(status_val: Optional[str] = None) -> Dict[str, Any]:
    return {
        "success": False,
        "stage": "needs_reconnect",
        "needs_reconnect": True,
        "message": (
            f"Local Companion is {status_val or 'offline'}. Autopilot is "
            "paused. Start the companion on your computer, sign in to "
            "Betway in its window, then try again."
        ),
    }


LAST_SEEN_WRITE_SEC = 10


def _touch_last_seen(live: Dict[str, Any], user_id: str) -> None:
    """Record proof-of-life for a companion without blocking the
    receive loop.  The in-memory stamp is updated on every frame;
    Mongo's ``last_seen_at`` is written at most once per
    ``LAST_SEEN_WRITE_SEC`` by a background task, so a slow Mongo
    cannot delay frame handling.  The 90 s stale rule (STALE_SEC) is
    unchanged and still reads the Mongo value."""
    now = time.monotonic()
    live["last_seen_mem"] = now
    if now - live.get("last_seen_written", float("-inf")) < LAST_SEEN_WRITE_SEC:
        return
    live["last_seen_written"] = now  # claim the slot before spawning

    async def _write() -> None:
        try:
            await _DB[COMPANIONS_COL].update_one(
                {"user_id": user_id, "owner_pod": POD_ID},
                {"$set": {"last_seen_at": _now_iso()}},
            )
        except Exception as e:
            logger.warning(f"[companion-ws] last_seen write failed user={user_id}: {e}")

    t = asyncio.create_task(_write())
    tasks = live.setdefault("bg_tasks", set())
    tasks.add(t)
    t.add_done_callback(tasks.discard)


def _fail_pending_bridge(live: Dict[str, Any]) -> int:
    """Fail every in-flight ``_bridge_rpc`` of this socket with
    ``companion_offline`` and clear the table.  Returns how many."""
    pending = live.get("bridge_pending") or {}
    n = 0
    for fut in list(pending.values()):
        if not fut.done():
            fut.set_exception(RuntimeError("companion_offline"))
            n += 1
    pending.clear()
    return n


async def companion_route(user_id: Optional[str]) -> Tuple[Optional[str], Optional[str]]:
    """Decide where a Betway task for ``user_id`` must run.

    Returns ``(route, owner_pod)`` with route one of ``None`` (user has
    no companion: use the normal browser path), ``"local"``,
    ``"remote"`` or ``"offline"``."""
    if not user_id or _DB is None:
        return None, None
    row = await _DB[COMPANIONS_COL].find_one(
        {"user_id": user_id},
        {"_id": 0, "status": 1, "owner_pod": 1, "last_seen_at": 1},
    )
    st = effective_status(row)
    if st is None:
        return None, None
    if user_id in _LIVE_COMPANIONS:
        return "local", POD_ID
    owner = (row or {}).get("owner_pod")
    if st in ("online", "signed_in", "signed_out") and owner and owner != POD_ID:
        return "remote", owner
    return "offline", owner


async def companion_mode(user_id: Optional[str]) -> Optional[str]:
    """Return the paired companion's operating mode (``"cdp"`` or
    ``"bridge"``), or ``None`` if the user has no companion at all.

    Bridge-mode wiring (Autopilot / Bet Slip / Autonomous Bets):

        companion_mode == "bridge"  → run_betway_parlay dispatches to
                                       betway_bridge.run_bridge_parlay()
        companion_mode == "cdp"     → existing CDP tunnel path (unchanged)
        companion_mode is None      → no companion; normal browser path
    """
    if not user_id or _DB is None:
        return None
    row = await _DB[COMPANIONS_COL].find_one(
        {"user_id": user_id},
        {"_id": 0, "mode": 1, "status": 1},
    )
    if not row:
        return None
    # ``unpaired`` rows should not steer routing at all.
    if (row.get("status") or "") == "unpaired":
        return None
    return str(row.get("mode") or "cdp")


async def _bridge_rpc(
    user_id: str, frame: Dict[str, Any], timeout: float = 30.0,
) -> Dict[str, Any]:
    """Send a ``bridge.*`` command to the user's paired extension and
    await its ``*.result`` / ``bridge.error`` reply.

    The frame MUST already carry a ``type`` string (e.g. ``bridge.exec``);
    this helper adds a fresh ``request_id`` and tracks the pending reply
    in ``live["bridge_pending"]``.  A timeout or extension error raises
    ``RuntimeError`` so the caller can convert it to a stage result.

    Chrome's Native Messaging transport caps individual frames at 1 MiB;
    callers that need to send more (e.g. big script bodies) should split
    the work.  We do not try to enforce the cap here — Chrome does.
    """
    async with _LIVE_LOCK:
        live = _LIVE_COMPANIONS.get(user_id)
    if live is None:
        raise RuntimeError("companion_offline")
    ws = live.get("ws")
    if ws is None:
        raise RuntimeError("companion_offline")
    pending = live.setdefault("bridge_pending", {})
    rid = f"br-{uuid.uuid4().hex}"
    out = dict(frame)
    out["request_id"] = rid
    fut: asyncio.Future = asyncio.get_event_loop().create_future()
    pending[rid] = fut
    _t0 = time.monotonic()
    _ftype = out.get("type")
    try:
        await ws.send_json(out)
    except Exception as e:
        pending.pop(rid, None)
        logger.warning(
            f"[bridge-rpc] send_failed user={user_id} pod={POD_ID} "
            f"rid={rid} type={_ftype} err={e}")
        raise RuntimeError(f"companion_send_failed: {e}") from e
    logger.info(
        f"[bridge-rpc] send user={user_id} pod={POD_ID} rid={rid} "
        f"type={_ftype} timeout={timeout}s")
    try:
        reply = await asyncio.wait_for(fut, timeout=timeout)
    except asyncio.TimeoutError as e:
        pending.pop(rid, None)
        logger.warning(
            f"[bridge-rpc] TIMEOUT (no extension reply) user={user_id} "
            f"pod={POD_ID} rid={rid} type={_ftype} "
            f"elapsed_ms={int((time.monotonic() - _t0) * 1000)}")
        raise RuntimeError("bridge_rpc_timeout") from e
    logger.info(
        f"[bridge-rpc] reply user={user_id} pod={POD_ID} rid={rid} "
        f"type={_ftype} reply_type={reply.get('type')} "
        f"elapsed_ms={int((time.monotonic() - _t0) * 1000)}")
    return reply


def user_lock(user_id: str) -> asyncio.Lock:
    """One Betway task at a time per companion (one CDP tunnel)."""
    lk = _USER_LOCKS.get(user_id)
    if lk is None:
        lk = _USER_LOCKS[user_id] = asyncio.Lock()
    return lk


async def _call_on_stage(on_stage: Any, stage: Any) -> None:
    if on_stage is None:
        return
    try:
        # stages cross pods as "stage: detail"; the Bet Slip callback wants
        # (stage, detail), other callbacks take the one string.
        name, sep, detail = str(stage).partition(": ")
        try:
            r = on_stage(name, detail if sep else None)
        except TypeError:
            r = on_stage(stage)
        if inspect.isawaitable(r):
            await r
    except Exception as e:  # never let UI progress break a bet
        logger.warning(f"[companion-dispatch] on_stage raised: {e}")


async def dispatch_to_owner(
    user_id: str, owner_pod: str, run_kwargs: Dict[str, Any],
    on_stage: Any = None, timeout_s: float = DISPATCH_TIMEOUT_SEC,
    runner: Optional[str] = None,
) -> Dict[str, Any]:
    """Hand a Betway task to the pod that holds the user's companion
    link and wait for its result.  Stage updates are forwarded to
    ``on_stage``.  If the caller is cancelled (e.g. ``wait_for``
    timeout) the owner pod is told to cancel too, so a bet is never
    placed after the caller gave up.

    ``runner="bridge"`` makes the owner pod execute the task with
    ``betway_bridge.run_bridge_parlay`` (``run_kwargs`` is then the
    bridge request dict) instead of the CDP runner."""
    col = _DB[TASKS_COL]
    task_id = secrets.token_hex(12)
    created = time.monotonic()
    logger.info(
        f"[companion-dispatch] enqueue user={user_id} from_pod={POD_ID} "
        f"owner_pod={owner_pod} task={task_id} runner={runner or 'cdp'}")
    try:
        await col.insert_one({
            "task_id":   task_id,
            "user_id":   user_id,
            "owner_pod": owner_pod,
            "state":     "queued",
            "kwargs":    run_kwargs,
            "runner":    runner or "cdp",
            "stages":    [],
            "created_at": _now_iso(),
        })
    except Exception as e:
        logger.warning(f"[companion-dispatch] enqueue failed: {e}")
        return {
            "success": False, "stage": "companion_dispatch_failed",
            "message": f"Could not hand the task to the companion server: {e}",
        }
    seen = 0
    last_route_check = created
    try:
        while True:
            row = await col.find_one(
                {"task_id": task_id},
                {"_id": 0, "state": 1, "stages": 1, "result": 1},
            ) or {}
            stages = row.get("stages") or []
            for s in stages[seen:]:
                await _call_on_stage(on_stage, s)
            seen = len(stages)
            state = row.get("state")
            if state in ("done", "error", "cancelled"):
                logger.info(
                    f"[companion-dispatch] finished user={user_id} "
                    f"owner_pod={owner_pod} task={task_id} state={state} "
                    f"elapsed_ms={int((time.monotonic() - created) * 1000)}")
                await col.delete_one({"task_id": task_id})
                return row.get("result") or {
                    "success": False, "stage": state or "error",
                    "message": "Companion task ended without a result.",
                }
            now = time.monotonic()
            if state == "queued" and now - last_route_check > 5:
                last_route_check = now
                route, owner = await companion_route(user_id)
                if (route != "remote" or owner != owner_pod
                        or now - created > TASK_PICKUP_SEC):
                    res = await col.find_one_and_update(
                        {"task_id": task_id, "state": "queued"},
                        {"$set": {"state": "cancelled"}},
                    )
                    if res is not None:
                        await col.delete_one({"task_id": task_id})
                        return reconnect_result("unreachable")
            if now - created > timeout_s:
                logger.warning(
                    f"[companion-dispatch] TIMEOUT (owner pod did not finish) "
                    f"user={user_id} owner_pod={owner_pod} task={task_id} "
                    f"state={state} elapsed_ms={int((now - created) * 1000)}")
                await col.update_one(
                    {"task_id": task_id, "state": {"$in": ["queued", "running"]}},
                    {"$set": {"state": "cancel_requested"}},
                )
                return {
                    "success": False, "stage": "companion_timeout",
                    "message": "The companion did not finish in time; the task was cancelled.",
                }
            await asyncio.sleep(0.5)
    except asyncio.CancelledError:
        try:
            await col.update_one(
                {"task_id": task_id, "state": {"$in": ["queued", "running"]}},
                {"$set": {"state": "cancel_requested"}},
            )
        except Exception:
            pass
        raise


def _bson_safe(obj: Any) -> Any:
    return json.loads(json.dumps(obj, default=str))


async def _handle_task(doc: Dict[str, Any]) -> None:
    col = _DB[TASKS_COL]
    task_id = doc["task_id"]
    user_id = doc["user_id"]

    async def stage_writer(stage: Any, detail: Any = None) -> None:
        text = f"{stage}: {detail}" if detail else str(stage)
        await col.update_one(
            {"task_id": task_id}, {"$push": {"stages": text[:300]}},
        )

    try:
        created = datetime.fromisoformat(doc.get("created_at"))
        too_old = (_now() - created).total_seconds() > TASK_MAX_AGE_SEC
    except Exception:
        too_old = True
    if too_old:
        await col.update_one({"task_id": task_id}, {"$set": {
            "state": "error",
            "result": {"success": False, "stage": "companion_task_expired",
                       "message": "Companion task expired before it started."},
        }})
        return

    import betway_automation as _ba  # late import: avoids a cycle

    async def work() -> Dict[str, Any]:
        async with user_lock(user_id):
            if doc.get("runner") == "bridge":
                from betway_bridge import run_bridge_parlay
                return await run_bridge_parlay(None, user_id, doc["kwargs"], on_stage=stage_writer)
            return await _ba._run(
                **doc["kwargs"], on_stage=stage_writer,
                app_user_id=user_id, companion=True,
            )

    logger.info(
        f"[companion-task] start task={task_id} user={user_id} pod={POD_ID} "
        f"runner={doc.get('runner') or 'cdp'} "
        f"queue_wait_ms={int((_now() - created).total_seconds() * 1000) if isinstance(created, datetime) else -1}")
    _t_start = time.monotonic()
    t = asyncio.create_task(work())
    while not t.done():
        await asyncio.wait({t}, timeout=1.0)
        if not t.done():
            cur = await col.find_one({"task_id": task_id}, {"_id": 0, "state": 1})
            if (cur or {}).get("state") == "cancel_requested":
                t.cancel()
    try:
        result, state = t.result(), "done"
    except asyncio.CancelledError:
        result, state = {"success": False, "stage": "cancelled",
                         "message": "Cancelled by the requesting server."}, "cancelled"
    except Exception as e:
        logger.exception(f"[companion-task] {task_id} failed")
        result, state = {"success": False, "stage": "error",
                         "message": str(e)[:300]}, "error"
    logger.info(
        f"[companion-task] end task={task_id} user={user_id} pod={POD_ID} "
        f"state={state} stage={(result or {}).get('stage')} "
        f"elapsed_ms={int((time.monotonic() - _t_start) * 1000)}")
    await col.update_one({"task_id": task_id}, {"$set": {
        "state": state, "result": _bson_safe(result), "finished_at": _now_iso(),
    }})


async def _task_poller_loop(pod_id: Optional[str] = None) -> None:
    """Runs on a pod while it holds at least one companion link and
    executes hand-over tasks addressed to it."""
    pod = pod_id or POD_ID
    col = _DB[TASKS_COL]
    while _LIVE_COMPANIONS or pod_id is not None:
        try:
            doc = await col.find_one_and_update(
                {"owner_pod": pod, "state": "queued"},
                {"$set": {"state": "running", "started_at": _now_iso()}},
                sort=[("created_at", 1)],
                projection={"_id": 0},
            )
            if doc:
                asyncio.create_task(_handle_task(doc))
                continue
        except asyncio.CancelledError:
            raise
        except Exception as e:
            logger.warning(f"[companion-poller] {e}")
        await asyncio.sleep(0.5)


def _ensure_task_poller() -> None:
    global _POLLER_TASK
    if _POLLER_TASK is None or _POLLER_TASK.done():
        _POLLER_TASK = asyncio.create_task(_task_poller_loop())


def build_companion_router(db) -> APIRouter:
    global _DB
    _DB = db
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
            }, "$unset": {"consumed_at": ""}},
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
        status_val = effective_status(row)
        if status_val is None:
            return {
                "paired":    False,
                "status":    "not_paired",
                "online":    False,
                "signed_in": False,
            }
        return {
            "paired":    True,
            "status":    status_val,
            "online":    status_val in ("online", "signed_in", "signed_out"),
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

    async def _authenticate(websocket: WebSocket) -> Optional[str]:
        """Read the first frame and return the user_id, or None after
        telling the companion why."""
        ip = _client_ip(websocket)
        if _auth_blocked(ip):
            await websocket.send_json({"ok": False, "error": "too many failed attempts, wait 10 minutes"})
            await websocket.close(code=4429)
            return None
        try:
            first = await asyncio.wait_for(websocket.receive_text(), AUTH_TIMEOUT_SEC)
            hello = json.loads(first)
        except Exception:
            await websocket.send_json({"ok": False, "error": "auth message required"})
            await websocket.close(code=4400)
            return None
        if not isinstance(hello, dict) or hello.get("__companion") != "auth":
            await websocket.send_json({"ok": False, "error": "auth message required"})
            await websocket.close(code=4400)
            return None
        pair_code = (hello.get("pair_code") or "").strip().upper()
        token = (hello.get("token") or "").strip()
        # 2026-12-17 — Extension-first ("bridge") mode is the opt-in
        # architecture where the Companion reuses the user's real,
        # already-signed-in Chrome via the MV3 extension + native
        # messaging host.  We persist this so the autopilot preflight
        # routes tasks to `bridge.exec` instead of `cdp_open`.
        mode = "bridge" if hello.get("mode") == "bridge" else "cdp"
        if pair_code:
            now_iso = _now_iso()
            # Atomic consume: a code works exactly once, before expiry.
            pair_row = await db[PAIRS_COL].find_one_and_update(
                {"code_hash": _hash(pair_code),
                 "expires_at": {"$gt": now_iso},
                 "consumed_at": {"$exists": False}},
                {"$set": {"consumed_at": now_iso, "expires_at": now_iso}},
            )
            if not pair_row:
                _note_failed_auth(ip)
                await websocket.send_json({"ok": False, "error": "invalid or expired pairing code"})
                await websocket.close(code=4401)
                return None
            user_id = pair_row["user_id"]
            new_token = _rand_token()
            await db[COMPANIONS_COL].update_one(
                {"user_id": user_id},
                {"$set": {
                    "user_id":    user_id,
                    "enc_token":  encrypt_str(new_token),
                    "token_hash": _hash(new_token),
                    "status":     "online",
                    "mode":       mode,
                    "owner_pod":  POD_ID,
                    "last_seen_at": _now_iso(),
                    "paired_at":  _now_iso(),
                }, "$unset": {"unpaired_at": ""}},
                upsert=True,
            )
            await websocket.send_json({"ok": True, "token": new_token, "pod": POD_ID, "mode": mode})
            return user_id
        if token:
            row = await db[COMPANIONS_COL].find_one({
                "token_hash": _hash(token),
                "status":     {"$ne": "unpaired"},
            }, {"_id": 0})
            if not row:
                _note_failed_auth(ip)
                await websocket.send_json({"ok": False, "error": "invalid token"})
                await websocket.close(code=4401)
                return None
            user_id = row["user_id"]
            await db[COMPANIONS_COL].update_one(
                {"user_id": user_id},
                {"$set": {
                    "status":       "online",
                    "mode":         mode,
                    "owner_pod":    POD_ID,
                    "last_seen_at": _now_iso(),
                }},
            )
            await websocket.send_json({"ok": True, "pod": POD_ID, "mode": mode})
            return user_id
        await websocket.send_json({"ok": False, "error": "pair_code or token required"})
        await websocket.close(code=4400)
        return None

    @router.websocket("/ws")
    async def companion_ws(websocket: WebSocket) -> None:
        """Companion's outbound link.  First frame authenticates.

        Frames that start with the ``__companion`` envelope are
        CONTROL messages (ping / pong).  All other frames are CDP
        payload for the server-side CDP tunnel, accepted only while a
        tunnel is attached."""
        await websocket.accept()
        user_id: Optional[str] = None
        live: Optional[Dict[str, Any]] = None
        connected_at: Optional[float] = None
        close_code: Any = None
        close_reason: Any = None
        exit_exc: Optional[BaseException] = None
        try:
            user_id = await _authenticate(websocket)
            if not user_id:
                return

            # Register as live on this pod so the CDP tunnel can find it.
            live = {
                "ws":   websocket,
                "recv_queue": asyncio.Queue(maxsize=10000),
                "tunnel_active": False,
                # 2026-12-18 — Bridge-mode in-flight requests.
                #   { request_id: asyncio.Future }
                # Resolved by the recv loop when a ``bridge.*.result``
                # frame arrives.  Set/consumed by ``_bridge_rpc`` below.
                "bridge_pending": {},
                "attached_at": _now_iso(),
            }
            async with _LIVE_LOCK:
                old = _LIVE_COMPANIONS.get(user_id)
                _LIVE_COMPANIONS[user_id] = live
            if old and old.get("ws") is not websocket:
                try:
                    await old["ws"].close(code=4409, reason="replaced by a newer connection")
                except Exception:
                    pass
            _ensure_task_poller()
            connected_at = time.monotonic()
            logger.info(
                f"[companion-ws] connected user={user_id} pod={POD_ID}")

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

            try:
                while True:
                    try:
                        msg = await websocket.receive()
                    except WebSocketDisconnect as e:
                        close_code, close_reason = e.code, getattr(e, "reason", None)
                        break
                    if msg.get("type") == "websocket.disconnect":
                        close_code = msg.get("code")
                        close_reason = msg.get("reason")
                        break
                    payload = msg.get("text") or msg.get("bytes")
                    if payload is None:
                        continue
                    # Control envelope?
                    if isinstance(payload, str) and payload.startswith('{"__companion"'):
                        if '"pong"' in payload:
                            _touch_last_seen(live, user_id)
                        continue
                    # 2026-12-17 — Bridge-mode control frames
                    # (``{"type":"bridge.*"}``) are relayed here, not
                    # part of any CDP tunnel.  Accept them as control
                    # envelopes so they aren't silently dropped by the
                    # "late CDP frame" guard below.  Verification
                    # events update the per-user status so the Account
                    # page can show "paused for verification".
                    if isinstance(payload, str) and payload.startswith('{"type":"bridge.'):
                        try:
                            ctl = json.loads(payload)
                        except Exception:
                            continue
                        ctype = ctl.get("type", "")
                        # 2026-12-19 — Refresh ``last_seen_at`` on every
                        # bridge frame, not just verification events.
                        # Every ``bridge.*.result``, ``bridge.paused``,
                        # ``bridge.verification.*`` etc. counts as
                        # proof-of-life from the paired companion and
                        # must keep its heartbeat fresh.  Running this
                        # first means we never miss a tick even if the
                        # branches below short-circuit.
                        _touch_last_seen(live, user_id)
                        if ctype == "bridge.verification.detected":
                            await db[COMPANIONS_COL].update_one(
                                {"user_id": user_id},
                                {"$set": {
                                    "verification_required": True,
                                    "verification_reason":   ctl.get("reason") or "",
                                    "verification_at":       _now_iso(),
                                    "last_seen_at":          _now_iso(),
                                }},
                            )
                        elif ctype == "bridge.verification.cleared":
                            await db[COMPANIONS_COL].update_one(
                                {"user_id": user_id},
                                {"$set": {
                                    "verification_required": False,
                                    "last_seen_at":          _now_iso(),
                                }, "$unset": {"verification_reason": "", "verification_at": ""}},
                            )
                        # 2026-12-18 — Any bridge frame carrying a
                        # ``request_id`` that matches an in-flight
                        # ``_bridge_rpc`` resolves that call's future.
                        # This is the backend-side RPC tail of the
                        # extension's ``bridge.exec``/``bridge.navigate``/
                        # ``bridge.screenshot``/``bridge.status``
                        # commands.
                        rid = ctl.get("request_id")
                        if rid is not None:
                            fut = live.get("bridge_pending", {}).pop(rid, None)
                            if fut is not None and not fut.done():
                                fut.set_result(ctl)
                        continue
                    if not live["tunnel_active"]:
                        continue  # late frames from a finished task: drop
                    try:
                        live["recv_queue"].put_nowait(payload)
                    except asyncio.QueueFull:
                        logger.warning(f"[companion-ws] queue full for {user_id}; dropping frame")
            finally:
                hb_task.cancel()
        except Exception as e:
            exit_exc = e
            logger.exception(f"[companion-ws] fatal: {e}")
        finally:
            if user_id and live is not None:
                still_mine = False
                async with _LIVE_LOCK:
                    if _LIVE_COMPANIONS.get(user_id) is live:
                        _LIVE_COMPANIONS.pop(user_id, None)
                        still_mine = True
                # Requests sent over this socket can never be answered
                # now: fail them at once instead of letting each wait
                # out its RPC timeout.  Only this socket's own table is
                # touched, so a newer registration is unaffected.
                failed = _fail_pending_bridge(live)
                logger.info(
                    f"[companion-ws] closed user={user_id} pod={POD_ID} "
                    f"connected_s={(time.monotonic() - connected_at) if connected_at else 0:.1f} "
                    f"close_code={close_code} close_reason={close_reason!r} "
                    f"exc={type(exit_exc).__name__ if exit_exc else None} "
                    f"registered={still_mine} pending_failed={failed}")
                if still_mine:
                    try:
                        await db[COMPANIONS_COL].update_one(
                            {"user_id": user_id, "owner_pod": POD_ID,
                             "status": {"$ne": "unpaired"}},
                            {"$set": {"status": "offline"},
                             "$unset": {"owner_pod": ""}},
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
        registered on THIS pod.  Guarded by ``pod_secret``."""
        if not pod_secret or not secrets.compare_digest(pod_secret, _POD_SECRET):
            await websocket.close(code=4401)
            return
        await websocket.accept()
        async with _LIVE_LOCK:
            live = _LIVE_COMPANIONS.get(user_id)
            busy = bool(live and live.get("tunnel_active"))
            if live and not busy:
                live["tunnel_active"] = True
        if not live or busy:
            await websocket.send_json({
                "error": "companion busy" if busy else "companion not connected on this pod",
            })
            await websocket.close(code=4409 if busy else 4404)
            return
        companion_ws: WebSocket = live["ws"]
        q: asyncio.Queue = live["recv_queue"]
        while not q.empty():
            q.get_nowait()
        stop = asyncio.Event()
        # Fresh Chrome CDP connection for this task only.
        await companion_ws.send_json({"__companion": "cdp_open"})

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
                    try:
                        payload = await asyncio.wait_for(q.get(), timeout=1.0)
                    except asyncio.TimeoutError:
                        continue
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
            live["tunnel_active"] = False
            while not q.empty():
                q.get_nowait()
            try:
                await companion_ws.send_json({"__companion": "cdp_close"})
            except Exception:
                pass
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
    registered on this pod.  Always same-pod loopback."""
    if user_id not in _LIVE_COMPANIONS:
        return None
    return (
        f"ws://{request_host}/api/companion/cdp/{user_id}"
        f"?pod_secret={_POD_SECRET}"
    )


async def companion_mark_signed_in(db, user_id: str) -> None:
    await db[COMPANIONS_COL].update_one(
        {"user_id": user_id, "status": {"$nin": ["unpaired", "offline"]}},
        {"$set": {
            "status":       "signed_in",
            "signed_in_at": _now_iso(),
        }, "$unset": {
            "signed_out_at": "",
            "last_fail_reason": "",
        }},
    )


async def companion_mark_signed_out(db, user_id: str, reason: str = "") -> None:
    await db[COMPANIONS_COL].update_one(
        {"user_id": user_id, "status": {"$nin": ["unpaired", "offline"]}},
        {"$set": {
            "status":        "signed_out",
            "signed_out_at": _now_iso(),
            "last_fail_reason": (reason or "")[:300],
        }},
    )


async def mark_signed_in(user_id: str) -> None:
    if _DB is not None:
        await companion_mark_signed_in(_DB, user_id)


async def mark_signed_out(user_id: str, reason: str = "") -> None:
    if _DB is not None:
        await companion_mark_signed_out(_DB, user_id, reason)
