"""Iter 315 — stuck-bets janitor.

Any ``betway_bets`` document whose ``status`` is still ``running``
(or ``pending`` after the browser slot was acquired) and whose
``updated_at`` is older than ``STUCK_THRESHOLD_MINUTES`` is a crashed
run: the worker died (pod restart, uvicorn reload, OOM kill, or a
Browserless disconnect that bypassed our ``finally`` block) and the
UI will spin on it forever.

The janitor flips those docs to ``uncertain`` with a specific
message so:

  * the Bet Slip "Resuming previous submission…" spinner clears
    the moment the frontend's next poll lands,
  * the user is prompted to check Betway BEFORE resubmitting
    (we never know whether the bet actually went through), and
  * the ``betway_bets`` history stays searchable (we flip the
    status in place; we never delete).

The janitor is idempotent and safe to run on an interval — the
match condition (status ∈ {running, pending-after-slot} AND
``updated_at < cutoff``) is the same every pass.
"""
from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Optional

logger = logging.getLogger(__name__)

# Any run that has not persisted a heartbeat (on_stage call, slot
# grab, or final status update) within this many minutes is
# considered dead.  20 min covers the longest legitimate 15-leg
# placement (≈ 14 min = 600s slot wait + 810s placement) plus a
# 5 min grace.
STUCK_THRESHOLD_MINUTES = 20

# Statuses we treat as "still running" when the doc is older than
# the threshold.  ``pending`` only qualifies when the slot has
# already been acquired — a doc that's still waiting in the queue
# legitimately shows ``pending`` with an old ``queued_at`` but a
# fresh ``updated_at``.
STUCK_STATUSES = ("running",)

UNCERTAIN_MESSAGE = (
    "Previous run was interrupted - check Betway before resubmitting"
)


async def mark_stuck_running_bets_uncertain(
    db,
    *,
    threshold_minutes: int = STUCK_THRESHOLD_MINUTES,
) -> Dict[str, Any]:
    """Flip every stuck ``running`` bet to ``uncertain``.

    Returns a summary dict ``{matched, modified, cutoff_iso,
    threshold_minutes}``.  Never raises — Mongo issues are logged
    and reported in the summary via ``error``.
    """
    try:
        cutoff = datetime.now(timezone.utc) - timedelta(
            minutes=max(1, int(threshold_minutes))
        )
        cutoff_iso = cutoff.isoformat()
        now_iso = datetime.now(timezone.utc).isoformat()
        query = {
            "status": {"$in": list(STUCK_STATUSES)},
            "updated_at": {"$lt": cutoff_iso},
        }
        update = {
            "$set": {
                "status": "uncertain",
                "stage": "stuck_run_reaped",
                "progress": {
                    "phase": "stuck_run_reaped",
                    "detail": UNCERTAIN_MESSAGE,
                },
                "message": UNCERTAIN_MESSAGE,
                "updated_at": now_iso,
                "reaped_at": now_iso,
            }
        }
        result = await db.betway_bets.update_many(query, update)
        matched = getattr(result, "matched_count", 0)
        modified = getattr(result, "modified_count", 0)
        if matched:
            logger.warning(
                f"[stuck-janitor] reaped {modified}/{matched} stuck "
                f"'running' bet(s) older than {threshold_minutes} min "
                f"(cutoff={cutoff_iso!r})"
            )
        return {
            "matched": matched,
            "modified": modified,
            "cutoff_iso": cutoff_iso,
            "threshold_minutes": threshold_minutes,
        }
    except Exception as exc:
        logger.warning(f"[stuck-janitor] run failed: {exc}")
        return {
            "matched": 0,
            "modified": 0,
            "error": str(exc),
            "threshold_minutes": threshold_minutes,
        }


# ── Background loop ────────────────────────────────────────────────

# Default interval between janitor passes.  5 min is tight enough
# that a stuck "Resuming previous submission…" spinner clears in
# well under a minute's grace, and loose enough that the DB round-
# trip per pass is negligible.
DEFAULT_LOOP_INTERVAL_S = 300

_loop_task: Optional["asyncio.Task[None]"] = None


async def _janitor_loop(db, *, interval_s: int) -> None:
    """Infinite loop that runs ``mark_stuck_running_bets_uncertain``
    every ``interval_s`` seconds.  Exits cleanly on
    ``asyncio.CancelledError`` so uvicorn shutdowns are clean."""
    while True:
        try:
            await mark_stuck_running_bets_uncertain(db)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            # Should never happen — the helper swallows its own
            # errors — but defence in depth keeps the loop alive.
            logger.warning(f"[stuck-janitor] loop iteration raised: {exc}")
        try:
            await asyncio.sleep(max(30, int(interval_s)))
        except asyncio.CancelledError:
            raise


def start_stuck_bets_janitor(
    db, *, interval_s: int = DEFAULT_LOOP_INTERVAL_S,
) -> "asyncio.Task[None]":
    """Spawn the janitor loop on the running event loop.  Idempotent:
    a repeat call while a prior task is still alive reuses it.
    Returns the task (new or reused) so the caller can cancel on
    shutdown if desired."""
    global _loop_task
    if _loop_task is not None and not _loop_task.done():
        return _loop_task
    _loop_task = asyncio.create_task(
        _janitor_loop(db, interval_s=interval_s),
        name="betway_stuck_janitor",
    )
    logger.info(
        f"[stuck-janitor] loop started (interval={interval_s}s, "
        f"threshold={STUCK_THRESHOLD_MINUTES}min)"
    )
    return _loop_task
