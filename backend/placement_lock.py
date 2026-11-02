"""
placement_lock.py — Mongo-backed, cross-replica placement serialisation.

Previously an in-process ``asyncio.Lock``.  In production the backend
runs 2 replicas and the asyncio lock only serialised placements inside
one pod — the other pod could start a parallel Betway placement and
fight for the single Browserless CDP slot (observed symptom: both
replicas' slips 240s'd out at the same wall-clock minute).

This module now wraps :mod:`distributed_lock` so every Betway
placement (parlay, single bet, verify run) across every replica
serialises on the same Mongo-held lock.

Backwards-compat
----------------
The public API is unchanged::

    async with placement_lock(label="..."):
        await run_betway_parlay(...)

    if is_placement_in_progress(): ...

``placement_lock()`` now also accepts ``wait=False`` so manual re-runs
can fail fast with :class:`distributed_lock.LockBusy` instead of
queueing silently.  ``is_placement_in_progress()`` is kept synchronous
(callers are mostly synchronous schedulers) and returns the last known
state cached by the heartbeat; use :func:`is_placement_in_progress_async`
for a fresh DB check (the Betway availability refresher).
"""
from __future__ import annotations

import asyncio
import contextlib
import contextvars
import logging
import time
from typing import Any, Dict, Optional

from distributed_lock import (
    BETWAY_PLACEMENT_LOCK, DEFAULT_TTL_S, LockBusy, LockWaitTimeout,
    is_locked as _is_locked_async, mongo_lock, owner_of,
)

logger = logging.getLogger(__name__)

# Context flag: True inside an active ``placement_lock(...)`` block.
# Lets nested callers (e.g. ``run_betway_parlay`` invoked from the
# background worker which already holds the lock) short-circuit the
# acquire so the second attempt doesn't deadlock against itself.
_IN_LOCK: contextvars.ContextVar[bool] = contextvars.ContextVar(
    "_placement_lock_in_lock", default=False,
)

# Cached last-seen state; refreshed by callers via
# ``is_placement_in_progress()`` using a short Mongo peek that's run on
# a background loop.  Avoids a sync-blocking DB call from the refresher
# thread (which runs under ``asyncio.run`` in a child thread).
_state: Dict[str, Any] = {
    "locked": False,
    "started_at": None,
    "label": None,
    "last_peek_at": 0.0,
}
_PEEK_TTL_S = 2.0


async def _refresh_peek() -> None:
    locked = await _is_locked_async(BETWAY_PLACEMENT_LOCK)
    _state["locked"] = locked
    _state["last_peek_at"] = time.time()
    if locked:
        doc = await owner_of(BETWAY_PLACEMENT_LOCK)
        if doc:
            _state["label"] = doc.get("label")
            _state["started_at"] = doc.get("acquired_at")
    else:
        _state["label"] = None
        _state["started_at"] = None


def is_placement_in_progress() -> bool:
    """Non-blocking peek using the last cached state.  Refresh lazily
    once the cache goes stale.  Safe to call from both async and
    threaded contexts (the refresher thread).
    """
    now = time.time()
    if now - _state["last_peek_at"] > _PEEK_TTL_S:
        # Fire-and-forget refresh — never block the caller.  If no
        # loop is running (threaded refresher), schedule it on the
        # main loop if we can find one; otherwise fall back to the
        # cached value (worst case the refresher runs one pass we
        # could have skipped — the placement will still queue).
        try:
            loop = asyncio.get_event_loop()
            if loop.is_running():
                asyncio.ensure_future(_refresh_peek())
        except RuntimeError:
            # No current loop (threaded context); try to reach the main one.
            try:
                import server  # pylint: disable=import-outside-toplevel
                main_loop = getattr(server, "_MAIN_LOOP", None)
                if main_loop is not None:
                    asyncio.run_coroutine_threadsafe(_refresh_peek(), main_loop)
            except Exception:
                pass
    return bool(_state["locked"])


async def is_placement_in_progress_async() -> bool:
    """Fresh Mongo peek — use from async callers that need certainty."""
    await _refresh_peek()
    return bool(_state["locked"])


def seconds_since_start() -> Optional[float]:
    """Approximate wall-time since the current placement started.
    Returns None when no placement is in flight (cached peek).
    """
    s = _state.get("started_at")
    if not s:
        return None
    try:
        from datetime import datetime as _dt, timezone as _tz
        if hasattr(s, "timestamp"):
            return (_dt.now(_tz.utc) - s).total_seconds()
    except Exception:
        pass
    return None


@contextlib.asynccontextmanager
async def placement_lock(label: str = "placement",
                         *, wait: bool = True,
                         wait_timeout_s: float = 300.0,
                         ttl_s: int = DEFAULT_TTL_S):
    """Acquire the Mongo-backed Betway placement lock.

    ``wait=False`` raises :class:`distributed_lock.LockBusy` immediately
    when another replica (or another coroutine in this replica) is
    already placing.  Used by manual re-runs so the API can return
    503 "placement in progress" instead of silently blocking.

    Re-entrant inside the same async task: a nested
    ``placement_lock(...)`` call (e.g. the outer worker already holds
    it and the inner ``run_betway_parlay`` tries to take it again) is
    a no-op so we don't deadlock against ourselves.
    """
    if _IN_LOCK.get():
        # Already holding — no-op; outer frame will release.
        yield "reentrant"
        return
    async with mongo_lock(
        BETWAY_PLACEMENT_LOCK,
        ttl_s=ttl_s, label=label,
        wait=wait, wait_timeout_s=wait_timeout_s,
    ) as owner:
        tok = _IN_LOCK.set(True)
        _state["locked"] = True
        _state["label"] = label
        from datetime import datetime as _dt, timezone as _tz
        _state["started_at"] = _dt.now(_tz.utc)
        _state["last_peek_at"] = time.time()
        try:
            yield owner
        finally:
            _IN_LOCK.reset(tok)
            _state["locked"] = False
            _state["label"] = None
            _state["started_at"] = None
            _state["last_peek_at"] = time.time()


# Re-exported so callers can `from placement_lock import LockBusy`.
__all__ = [
    "placement_lock",
    "is_placement_in_progress",
    "is_placement_in_progress_async",
    "seconds_since_start",
    "LockBusy",
    "LockWaitTimeout",
]
