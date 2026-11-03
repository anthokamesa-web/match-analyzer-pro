"""
Auto-repair watchdog (Iter 48).

Runs once per minute and self-heals known stuck-state failure modes
without paging the operator.  Each heal is *idempotent*: if the broken
condition isn't actually present, nothing happens.

Healers (executed in order, fast first):

  1. **prediction_cache**: Stuck `compiling=True` rows that have
     populated `predictions` — clear the sentinel.
  2. **prediction_cache**: All-stale rows (every fixture's kickoff is
     in the past) — drop the row so the next request triggers a
     fresh compile instead of returning an empty live-only list.
  3. **betway_availability_cache**: When the in-memory `_CACHE` is
     stale > 10 min AND the persisted snapshot is fresher, restore
     from the DB snapshot (handles worker thread death).
  4. **streams**: orphaned aiscore stream rows older than 24h with
     `working=False` — purge so the next click triggers a fresh scrape.
  5. **prediction_results**: ungraded fixtures with kickoff > 6h ago
     and `outcome=None` — flag for the next nightly settle pass.

Each healer logs *only* on action — no noise on healthy ticks.
"""

import asyncio
import logging
import time
from datetime import datetime, timezone, timedelta
from typing import Dict, Any

logger = logging.getLogger(__name__)

WATCHDOG_INTERVAL_S = 60
WATCHDOG_STATE: Dict[str, Any] = {
    "last_run_at": None,
    "actions_total": 0,
    "actions_last_run": [],
    "running": False,
}


async def _heal_stuck_prediction_cache(db) -> int:
    """Heal cache rows where `compiling=True` but predictions exist."""
    try:
        result = await db.prediction_cache.update_many(
            {"compiling": True, "predictions.0": {"$exists": True}},
            {"$set": {
                "compiling": False,
                "compiled_at": datetime.now(timezone.utc).isoformat(),
            }},
        )
        if result.modified_count:
            logger.warning(
                f"[watchdog] cleared stuck `compiling=True` sentinel on "
                f"{result.modified_count} prediction_cache rows"
            )
        return result.modified_count
    except Exception as e:
        logger.error(f"[watchdog] prediction_cache heal failed: {e}")
        return 0


async def _heal_all_stale_predictions(db) -> int:
    """Drop prediction_cache rows where every fixture kicked off > 4h ago.
    Next request will trigger a fresh compile."""
    try:
        cutoff_ts = int(time.time()) - 4 * 3600
        rows = await db.prediction_cache.find({}, {"_id": 0}).to_list(None)
        dropped = 0
        for row in rows:
            preds = row.get("predictions") or []
            if not preds:
                continue
            all_stale = all(
                (p.get("match", {}).get("timestamp", 0) or 0) < cutoff_ts
                for p in preds
            )
            if all_stale:
                await db.prediction_cache.delete_one({"cache_key": row["cache_key"]})
                logger.warning(
                    f"[watchdog] dropped fully-stale prediction_cache row "
                    f"`{row['cache_key']}` ({len(preds)} preds, all kickoff > 4h ago)"
                )
                dropped += 1
        return dropped
    except Exception as e:
        logger.error(f"[watchdog] all-stale heal failed: {e}")
        return 0


async def _heal_betway_cache_from_snapshot(db) -> int:
    """When the in-memory betway availability cache is empty/stale but
    the persisted snapshot is fresh, restore from DB.  This handles
    background-thread death without needing a backend restart."""
    try:
        from betway_availability import _CACHE
        age = time.time() - (_CACHE.get("updated_at") or 0)
        # Only heal if memory is empty OR stale > 30 min
        if _CACHE.get("leagues") and age < 30 * 60:
            return 0
        snap = await db.betway_availability_cache.find_one(
            {"_id": "latest"}, {"_id": 0}
        )
        if not snap or not snap.get("leagues"):
            return 0
        snap_ts = snap.get("updated_at") or snap.get("updated_at_ts") or 0  # persist writes `updated_at`
        snap_age = time.time() - snap_ts
        if snap_age > 60 * 60:
            # Snapshot itself is too old — nothing to restore.
            return 0
        _CACHE["leagues"] = snap["leagues"]
        _CACHE["updated_at"] = snap_ts or time.time()
        logger.warning(
            f"[watchdog] restored betway availability cache from DB snapshot "
            f"({len(snap['leagues'])} leagues, snapshot age {snap_age:.0f}s)"
        )
        return 1
    except Exception as e:
        logger.debug(f"[watchdog] betway cache heal skipped: {e}")
        return 0


async def _heal_orphan_streams(db) -> int:
    """Drop aiscore stream rows older than 24h with working=False so
    the next "Watch live" click triggers a fresh scrape."""
    try:
        cutoff = (datetime.now(timezone.utc) - timedelta(hours=24)).isoformat()
        result = await db.streams.delete_many({
            "working": False,
            "updated_at": {"$lt": cutoff},
        })
        if result.deleted_count:
            logger.warning(
                f"[watchdog] purged {result.deleted_count} stale non-working stream rows"
            )
        return result.deleted_count
    except Exception as e:
        logger.error(f"[watchdog] stream heal failed: {e}")
        return 0


async def run_once(db) -> Dict[str, Any]:
    """Single watchdog tick — runs all healers, returns summary."""
    actions = {}
    n = await _heal_stuck_prediction_cache(db)
    if n:
        actions["prediction_cache_unstuck"] = n
    n = await _heal_all_stale_predictions(db)
    if n:
        actions["prediction_cache_dropped_stale"] = n
    n = await _heal_betway_cache_from_snapshot(db)
    if n:
        actions["betway_cache_restored"] = n
    n = await _heal_orphan_streams(db)
    if n:
        actions["streams_orphan_purged"] = n
    return actions


async def watchdog_loop(db):
    """Run watchdog forever on a 60-second cadence.  Started from
    `server.py`'s startup hook alongside the cron loop."""
    logger.info(f"[watchdog] starting auto-repair loop (every {WATCHDOG_INTERVAL_S}s)")
    while True:
        try:
            await asyncio.sleep(WATCHDOG_INTERVAL_S)
            WATCHDOG_STATE["running"] = True
            actions = await run_once(db)
            total = sum(actions.values())
            now_iso = datetime.now(timezone.utc).isoformat()
            WATCHDOG_STATE.update({
                "last_run_at": now_iso,
                "actions_last_run": actions,
                "actions_total": WATCHDOG_STATE["actions_total"] + total,
                "running": False,
            })
            # Persist a tick record so the admin dashboard can render a
            # 24h heal-actions chart.  Keep it cheap — only insert when
            # something actually healed (skip no-op ticks).
            if total > 0:
                try:
                    await db.watchdog_history.insert_one({
                        "ran_at": now_iso,
                        "ran_at_ts": int(time.time()),
                        "actions": actions,
                        "total_actions": total,
                    })
                except Exception as e:
                    logger.debug(f"[watchdog] history persist failed: {e}")
        except asyncio.CancelledError:
            WATCHDOG_STATE["running"] = False
            raise
        except Exception as e:
            WATCHDOG_STATE["running"] = False
            logger.error(f"[watchdog] tick crashed: {e}")
            await asyncio.sleep(30)
