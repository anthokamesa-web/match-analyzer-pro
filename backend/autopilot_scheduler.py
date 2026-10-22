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


async def _scheduler_loop(db) -> None:
    """Infinite loop. Logs errors but never dies."""
    logger.info("[autopilot-scheduler] loop started")
    while _ENABLED:
        try:
            # Iter 90c — Reap stale `placing` bets whose Playwright
            # worker died (process restart, proxy timeout, OS kill).
            # Any bet that's been in `placing` for > 5 min is marked
            # failed so its dedup slot is freed for retries.
            try:
                from datetime import datetime as _dt, timedelta as _td, timezone as _tz
                cutoff = (_dt.now(_tz.utc) - _td(minutes=5)).isoformat()
                reaped = await db.auto_bet_tickets.update_many(
                    {"state": "placing", "created_at": {"$lt": cutoff}},
                    {"$set": {
                        "state": "failed",
                        "message": "watchdog: placing >5 min, worker assumed dead",
                        "stage": "worker_timeout",
                    }},
                )
                if reaped.modified_count:
                    logger.warning(
                        f"[autopilot-scheduler] reaped {reaped.modified_count} "
                        f"stale placing bets"
                    )
            except Exception as reap_err:
                logger.warning(f"[autopilot-scheduler] reap failed: {reap_err}")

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
