"""Iter 89 — Autopilot background scheduler.

Spawned once from `server.py` on startup. Walks every autopilot_config
with `enabled=true` on each cycle and runs a `run_tick(..., trigger='scheduler')`
if enough time has elapsed since that user's last tick.

The cadence per user is their `scan_interval_minutes` (default 15 min).
"""
from __future__ import annotations

import asyncio
import logging
import time
from typing import Any, Dict

logger = logging.getLogger(__name__)

# user_id → last tick epoch seconds (process-local)
_LAST_TICK: Dict[str, float] = {}

# Global master so we can disable the whole loop quickly in tests
_ENABLED = True


def disable_scheduler_for_tests() -> None:
    global _ENABLED
    _ENABLED = False


async def reap_stale_placing(db) -> int:
    """Iter 90c — Reap `placing` tickets whose Playwright worker died
    (process restart, proxy timeout, OS kill).  Place Bet may already have
    been clicked, so they go to `needs_review` (stops autopilot until the
    user checks My Bets), never `failed`, which would free the dedup slot
    and allow a second real bet."""
    try:
        from datetime import datetime as _dt, timedelta as _td, timezone as _tz
        now = _dt.now(_tz.utc)
        cutoff = (now - _td(minutes=5)).isoformat()
        reaped = await db.auto_bet_tickets.update_many(
            {"state": "placing", "created_at": {"$lt": cutoff}},
            {"$set": {
                "state": "needs_review",
                "message": (
                    "Worker died or timed out while placing (>5 min). Place Bet "
                    "may have gone through on Betway - check My Bets before "
                    "placing anything else."
                ),
                "stage": "worker_timeout",
                "needs_review_at": now.isoformat(),
            }},
        )
        total = reaped.modified_count
        if reaped.modified_count:
            logger.warning(
                f"[autopilot-scheduler] moved {reaped.modified_count} stale "
                f"placing bets to needs_review"
            )
        # Parlay slips live in a separate collection and were never reaped,
        # so a slip whose worker died stayed in `placing` forever.
        # 2026-11 (stuck-placing) — reduce the stale-placing window to 6
        # minutes so "placing" doesn't hang for 15 min before being
        # reaped.  Betway's slowest legitimate path (lock wait + 4 min
        # Betway budget) still beats this guard because the stage
        # checkpoint keeps placing_at advancing via placing_stage_at
        # (when present). Rule: NEEDS_REVIEW, never FAILED, to avoid a
        # double stake.
        parlay_cutoff = (now - _td(minutes=6)).isoformat()
        parlay_reaped = await db.auto_parlay_slips.update_many(
            {
                "state": "placing",
                "$or": [
                    {"placing_stage_at": {"$lt": parlay_cutoff}},
                    {"placing_stage_at": {"$exists": False},
                     "placing_at": {"$lt": parlay_cutoff}},
                    {"placing_stage_at": {"$exists": False},
                     "placing_at": {"$exists": False},
                     "created_at": {"$lt": parlay_cutoff}},
                ],
            },
            {"$set": {
                "state": "needs_review",
                "message": (
                    "Worker died or timed out while placing. Place Bet may "
                    "have gone through on Betway - check My Bets before "
                    "retrying."
                ),
                "stage": "worker_timeout",
                "needs_review_at": now.isoformat(),
            }},
        )
        if parlay_reaped.modified_count:
            logger.warning(
                f"[autopilot-scheduler] moved {parlay_reaped.modified_count} stale "
                f"placing parlay slips to needs_review"
            )
        total += parlay_reaped.modified_count
        return total
    except Exception as reap_err:
        logger.warning(f"[autopilot-scheduler] reap failed: {reap_err}")
        return 0


async def _scheduler_loop(db) -> None:
    """Infinite loop. Logs errors but never dies."""
    logger.info("[autopilot-scheduler] loop started")
    # 2026-11 — leader-gated: in a 2-replica deployment both pods run
    # this loop, but only the one holding the `scheduler_leader` lease
    # actually ticks user configs so we never place a slip twice.
    try:
        from leader_lease import is_leader_sync
    except Exception:  # pragma: no cover
        def is_leader_sync() -> bool:  # type: ignore
            return True
    while _ENABLED:
        try:
            if not is_leader_sync():
                await asyncio.sleep(30)
                continue
            await reap_stale_placing(db)

            async for cfg_doc in db.autopilot_config.find({"enabled": True}, {"_id": 0}):
                user_id = cfg_doc.get("user_id")
                if not user_id:
                    continue
                interval_min = max(1, int(cfg_doc.get("scan_interval_minutes") or 15))
                last = _LAST_TICK.get(user_id, 0.0)
                now = time.time()
                if (now - last) < (interval_min * 60):
                    continue
                try:
                    from routes.autopilot_routes import run_tick
                    env = await run_tick(db, user_id, trigger="scheduler")
                    skip = env.get("skip_reason")
                    bet_id = env.get("placed_bet_id")
                    if skip and not bet_id:
                        logger.info(f"[autopilot-scheduler] user={user_id[:8]} skipped: {skip}")
                    elif bet_id:
                        logger.info(f"[autopilot-scheduler] user={user_id[:8]} queued bet {bet_id[:8]} "
                                    f"({env.get('candidate',{}).get('home_team','?')} vs "
                                    f"{env.get('candidate',{}).get('away_team','?')} / "
                                    f"{env.get('candidate',{}).get('market_type','?')} / "
                                    f"stake={env.get('candidate',{}).get('stake','?')})")
                    # Persist the envelope so the user can inspect the
                    # last skipped tick (per-candidate drops included).
                    try:
                        from datetime import datetime, timezone
                        import copy
                        snapshot = copy.deepcopy(env)
                        snapshot["user_id"] = user_id
                        snapshot["persisted_at"] = datetime.now(timezone.utc).isoformat()
                        await db.autopilot_tick_log.insert_one(snapshot)
                    except Exception as pe:
                        logger.debug(f"[autopilot-scheduler] tick log persist failed: {pe}")
                except Exception as tick_err:
                    logger.exception(f"[autopilot-scheduler] tick failed for user={user_id[:8]}: {tick_err}")
                finally:
                    _LAST_TICK[user_id] = time.time()
            # Short poll so new users become active within ~30s
            await asyncio.sleep(30)
        except asyncio.CancelledError:
            logger.info("[autopilot-scheduler] loop cancelled")
            raise
        except Exception as outer:
            logger.exception(f"[autopilot-scheduler] outer loop error: {outer}")
            await asyncio.sleep(30)
    logger.info("[autopilot-scheduler] loop exited (disabled)")


def start_scheduler(app, db) -> None:
    """Attach a startup handler to spawn the loop as a background task."""
    @app.on_event("startup")
    async def _spawn():
        asyncio.create_task(_scheduler_loop(db))
