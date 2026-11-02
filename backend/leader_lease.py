"""
leader_lease.py — "which replica owns the schedulers today".

A multi-replica FastAPI deployment runs every ``@app.on_event("startup")``
scheduler loop twice.  For the autopilot parlay tick, X5 / T20 rollover
scheduler and the Betway availability refresh that means two pods try
to place the same slip at the same time and fight for the single
Browserless CDP slot.

This module provides a single boolean the loops can poll::

    if await am_i_leader(): run_one_tick()
    else: await asyncio.sleep(interval)

Internals use the shared :mod:`distributed_lock` collection with a
different ``_id`` so a replica owning the scheduler lease does NOT
also own the betway placement lock (those are separate serialisation
concerns).

Design
------
* Lease name: ``scheduler_leader``.
* Lease TTL: 60 s.  Shorter than the placement lock because a dead
  leader should fail over quickly; a bet is cheaper to retry than to
  double-place.
* A background :func:`run_lease_loop` task continuously tries to be
  the leader and refreshes the lease every 20 s while it is.
* Loops never block waiting for the lease — they ask "am I leader?"
  non-blockingly.  This mirrors the usual k8s leader-election pattern.
"""
from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timezone
from typing import Any, Optional

from distributed_lock import (
    LOCKS_COL, _acquire_once, _owner_id, release,
)

logger = logging.getLogger(__name__)

LEASE_NAME = "scheduler_leader"
LEASE_TTL_S = 60
LEASE_REFRESH_S = 20

_db: Any = None
_my_owner: Optional[str] = None
_am_leader: bool = False
_task: Optional[asyncio.Task] = None


def attach_db(db) -> None:
    global _db
    _db = db


def is_leader_sync() -> bool:
    """Non-blocking peek — may be stale by up to ``LEASE_REFRESH_S``."""
    return _am_leader


async def am_i_leader() -> bool:
    """Fresh lookup against Mongo for callers that need certainty.

    Prefer :func:`is_leader_sync` in hot paths — it never hits the DB.
    """
    if _db is None or not _my_owner:
        return False
    try:
        doc = await _db[LOCKS_COL].find_one({"_id": LEASE_NAME})
        if not doc:
            return False
        if doc.get("owner") != _my_owner:
            return False
        exp = doc.get("expires_at")
        if isinstance(exp, datetime) and exp <= datetime.now(timezone.utc):
            return False
        return True
    except Exception as e:
        logger.debug(f"[leader_lease] peek failed: {e}")
        return False


async def _lease_loop() -> None:
    """Background task — campaign for the lease, refresh while held."""
    global _am_leader, _my_owner
    _my_owner = _owner_id()
    logger.info(f"[leader_lease] starting campaign owner={_my_owner}")
    while True:
        try:
            got = await _acquire_once(
                LEASE_NAME, _my_owner, LEASE_TTL_S,
                label="scheduler_leader",
            )
            if got != _am_leader:
                _am_leader = got
                logger.info(
                    f"[leader_lease] leader={_am_leader} owner={_my_owner}"
                )
            await asyncio.sleep(LEASE_REFRESH_S if got else LEASE_REFRESH_S)
        except asyncio.CancelledError:
            if _am_leader:
                try:
                    await release(LEASE_NAME, _my_owner)
                except Exception:
                    pass
            raise
        except Exception as e:
            logger.exception(f"[leader_lease] loop error: {e}")
            await asyncio.sleep(LEASE_REFRESH_S)


def start_lease(app) -> None:
    """Attach the lease campaign to FastAPI startup."""
    @app.on_event("startup")
    async def _spawn():
        global _task
        _task = asyncio.create_task(_lease_loop(), name="leader_lease")
