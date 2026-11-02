"""
distributed_lock.py — cross-process / cross-pod lock backed by MongoDB.

Replaces the in-process ``asyncio.Lock`` previously used by
``placement_lock.py`` so a 2-replica deployment can't double-book the
single Browserless Betway slot.

Design
------
* Collection: ``locks`` (one document per named lock).
* Document shape::

      {
          "_id":        "<lock_name>",
          "owner":      "<caller-supplied id>",   # pid-hostname-uuid
          "acquired_at": datetime,
          "expires_at":  datetime,                # TTL ceiling
          "heartbeat_at": datetime,
          "label":       "run_betway_parlay:place",
      }

* ``_acquire_once`` is race-safe: a hostile pod either wins the
  ``find_one_and_update`` (expired / stale lock) OR the ``insert_one``
  (lock doc not yet created) — never both.
* A heartbeat task bumps ``expires_at`` while the context is held so
  long placements don't time themselves out at the 300 s TTL.
* ``release`` deletes the document only when the caller still owns it,
  so a replica that steals an expired lock won't be stepped on by the
  original owner finally returning.

Tests
-----
``backend/tests/test_distributed_lock.py`` exercises the two-pod
scenario (concurrent ``_acquire_once`` calls → exactly one wins).
"""
from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import socket
import time
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Optional

logger = logging.getLogger(__name__)

LOCKS_COL = "locks"
BETWAY_PLACEMENT_LOCK = "betway_placement"
# TTL budget — covers a full parlay placement (login, probe, slip,
# verify, confirm).  Heartbeat keeps extending while work is live.
DEFAULT_TTL_S = 300
# Heartbeat cadence — must be comfortably smaller than TTL/3 so a
# single missed beat (slow I/O, GC pause) does not expire the lock.
HEARTBEAT_S = 20

_db: Any = None


def attach_db(db) -> None:
    """Called once from ``server.py`` on startup."""
    global _db
    _db = db


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _owner_id() -> str:
    """Stable per-process identifier used to prove ownership on
    release / heartbeat.  Hostname pins us to a replica, PID + a
    random suffix survive forks."""
    return f"{socket.gethostname()}:{os.getpid()}:{uuid.uuid4().hex[:8]}"


async def _acquire_once(name: str, owner: str, ttl_s: int,
                        label: Optional[str] = None) -> bool:
    """Try to acquire ``name`` exactly once.  Returns True on success.

    Non-blocking: a hot lock means we lose and return False immediately.
    """
    if _db is None:
        raise RuntimeError("distributed_lock.attach_db(...) was never called")
    now = _now()
    exp = now + timedelta(seconds=ttl_s)
    set_doc = {
        "owner": owner,
        "acquired_at": now,
        "expires_at": exp,
        "heartbeat_at": now,
        "label": label or "",
    }
    # Fast path — someone (maybe us) already has the doc.  Take it
    # over iff the lock is expired OR we already own it (re-entrant
    # heartbeat on the same owner also lands here, which is fine).
    try:
        updated = await _db[LOCKS_COL].find_one_and_update(
            {"_id": name, "$or": [
                {"expires_at": {"$lte": now}},
                {"owner": owner},
            ]},
            {"$set": set_doc},
            upsert=False,
        )
        if updated is not None:
            return True
    except Exception as e:
        logger.warning(f"[distributed_lock] update failed name={name}: {e}")
        return False

    # Doc didn't exist yet — try to insert it atomically.
    try:
        await _db[LOCKS_COL].insert_one({"_id": name, **set_doc})
        return True
    except Exception:
        # DuplicateKeyError or a concurrent inserter: another pod has it.
        return False


async def _heartbeat(name: str, owner: str, ttl_s: int,
                     stop_event: asyncio.Event) -> None:
    """Background task — refresh ``expires_at`` while we hold the lock."""
    while not stop_event.is_set():
        try:
            await asyncio.wait_for(stop_event.wait(), timeout=HEARTBEAT_S)
            return
        except asyncio.TimeoutError:
            pass
        try:
            now = _now()
            exp = now + timedelta(seconds=ttl_s)
            await _db[LOCKS_COL].update_one(
                {"_id": name, "owner": owner},
                {"$set": {"heartbeat_at": now, "expires_at": exp}},
            )
        except Exception as e:
            logger.warning(f"[distributed_lock] heartbeat failed name={name}: {e}")


async def release(name: str, owner: str) -> bool:
    """Release the lock iff we still own it.  Returns True on success."""
    if _db is None:
        return False
    try:
        res = await _db[LOCKS_COL].delete_one({"_id": name, "owner": owner})
        return bool(res.deleted_count)
    except Exception as e:
        logger.warning(f"[distributed_lock] release failed name={name}: {e}")
        return False


async def is_locked(name: str) -> bool:
    """Peek — True if a non-expired lock doc exists.  Called from the
    availability refresher so it skips while a placement is in flight.
    """
    if _db is None:
        return False
    try:
        doc = await _db[LOCKS_COL].find_one({"_id": name})
        if not doc:
            return False
        exp = doc.get("expires_at")
        if isinstance(exp, datetime):
            # Motor returns naive UTC by default — normalise before
            # comparing against our aware _now().
            if exp.tzinfo is None:
                exp = exp.replace(tzinfo=timezone.utc)
            if exp <= _now():
                return False
        return True
    except Exception as e:
        logger.debug(f"[distributed_lock] is_locked peek failed: {e}")
        return False


async def owner_of(name: str) -> Optional[Dict[str, Any]]:
    """Return the live lock document, or None.  Used for diagnostics
    (`placement in progress — owner=<pod>, label=<...>`)."""
    if _db is None:
        return None
    try:
        doc = await _db[LOCKS_COL].find_one({"_id": name})
        if not doc:
            return None
        exp = doc.get("expires_at")
        if isinstance(exp, datetime):
            if exp.tzinfo is None:
                exp = exp.replace(tzinfo=timezone.utc)
            if exp <= _now():
                return None
        return doc
    except Exception:
        return None


@contextlib.asynccontextmanager
async def mongo_lock(name: str, *, ttl_s: int = DEFAULT_TTL_S,
                     label: Optional[str] = None,
                     wait: bool = True,
                     wait_timeout_s: float = 300.0,
                     poll_s: float = 1.0):
    """Async context manager wrapping ``_acquire_once`` + heartbeat.

    ``wait=False`` raises :class:`LockBusy` immediately when the lock
    is held — used by manual re-runs so the UI can surface a "placement
    in progress, please retry" message instead of silently queueing.
    """
    owner = _owner_id()
    deadline = time.time() + wait_timeout_s
    acquired = False
    while True:
        acquired = await _acquire_once(name, owner, ttl_s, label=label)
        if acquired:
            break
        if not wait:
            raise LockBusy(name)
        if time.time() >= deadline:
            raise LockWaitTimeout(name)
        await asyncio.sleep(poll_s)

    stop_event = asyncio.Event()
    hb_task = asyncio.create_task(
        _heartbeat(name, owner, ttl_s, stop_event),
        name=f"lock-heartbeat:{name}",
    )
    try:
        yield owner
    finally:
        stop_event.set()
        try:
            await asyncio.wait_for(hb_task, timeout=2.0)
        except Exception:
            hb_task.cancel()
        try:
            await release(name, owner)
        except Exception:
            pass


class LockBusy(Exception):
    """Raised by ``mongo_lock(wait=False)`` when the lock is held."""

    def __init__(self, name: str):
        super().__init__(f"lock '{name}' busy")
        self.name = name


class LockWaitTimeout(Exception):
    """Raised when ``wait_timeout_s`` elapses before acquiring."""

    def __init__(self, name: str):
        super().__init__(f"lock '{name}' wait timed out")
        self.name = name
