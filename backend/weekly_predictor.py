"""
Iter 143 — Weekly bulk-predict job.
===================================

The Schedule page (Iter 142) only shows fixtures whose predictions
already exist in `db.predictions`.  Up to now we relied on lazy
generation on first user click, which left most of the week's catalogue
empty.  This module runs a throttled background job that walks every
NS/TBD/POSTP fixture in the next 7 days and pre-computes its prediction
so the Schedule page is genuinely comprehensive.

Schedule
--------
* Boot-time: scheduled 60s after startup so the API is already serving
  traffic before the heavy work begins.
* Daily cron: kicked off at 02:00 UTC every day to top-up newly
  ingested fixtures.
* Manual: admin POST /api/admin/schedule/recompile-week (with an
  optional `?force=true` to re-generate even if a prediction already
  exists for a given fixture).

Strict no-fabrication
---------------------
Each fixture is run through `generate_prediction_with_external_sources`
which returns `None` when real form / xG data isn't available.  Those
fixtures are skipped (not cached as failures) so we can re-attempt
them on the next cron tick once upstream data ripens.
"""
from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timedelta, timezone
from typing import Any, Awaitable, Callable, Dict, List, Optional

logger = logging.getLogger(__name__)

# Throttle so we don't blow through API-Sports / B365 quotas.  At 2 RPS
# a worst-case 7000-fixture week takes ~58 minutes — acceptable as a
# background top-up since we already serve most fixtures lazily within
# 5s on first user click.
_THROTTLE_SECONDS = 0.5
_DAILY_CRON_HOUR_UTC = 2          # 02:00 UTC daily refresh
_STARTUP_DELAY_SECONDS = 60       # don't hammer the pod during boot


async def compile_week_predictions(
    db,
    *,
    days: int = 7,
    force: bool = False,
    match_factory: Callable[[Dict[str, Any]], Any],
    generator: Callable[[Any], Awaitable[Any]],
) -> Dict[str, int]:
    """Walk the next `days` days of fixtures and generate any missing
    predictions.  Returns a small summary dict (counts) suitable for
    surfacing to admins.

    `match_factory` and `generator` are injected so this module stays
    decoupled from `server.py`'s Match model and the generator function.
    """
    base = datetime.now(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0)
    ts_low = int(datetime.now(timezone.utc).timestamp())
    ts_high = int((base + timedelta(days=days)).timestamp())

    # Pull all upcoming fixtures in the window.
    cursor = db.matches.find(
        {
            "timestamp": {"$gte": ts_low, "$lt": ts_high},
            "status": {"$in": ["NS", "TBD", "POSTP"]},
        },
        {
            "_id": 0,
            "id": 1, "fixture_id": 1, "date": 1, "timestamp": 1, "status": 1,
            "league": 1, "home_team": 1, "away_team": 1,
            "goals_home": 1, "goals_away": 1,
        },
    ).sort("timestamp", 1)

    fixtures: List[Dict[str, Any]] = []
    async for m in cursor:
        fixtures.append(m)

    summary = {
        "window_days": days,
        "scanned": len(fixtures),
        "skipped_already_predicted": 0,
        "generated": 0,
        "skipped_no_real_data": 0,
        "errored": 0,
    }
    if not fixtures:
        logger.info("[weekly-pred] no upcoming fixtures in next %dd", days)
        return summary

    # Build a set of match_ids that already have predictions so we
    # don't re-run for them (unless force=True).
    existing_ids: set = set()
    if not force:
        ids = [m["id"] for m in fixtures if m.get("id")]
        if ids:
            async for p in db.predictions.find(
                {"match_id": {"$in": ids}},
                {"_id": 0, "match_id": 1},
            ):
                existing_ids.add(p["match_id"])

    logger.info(
        "[weekly-pred] starting window=%dd fixtures=%d already=%d force=%s",
        days, len(fixtures), len(existing_ids), force,
    )

    # Iter 145 — Concurrent prediction generation.  Pre-Iter-145 we
    # processed fixtures sequentially with a 0.5s throttle: 1,978
    # fixtures took ~16 min per pass.  With a semaphore of 4 parallel
    # coroutines we hit ~4-5 min for the same workload while keeping
    # the per-task throttle (so the upstream rate-limit budget is
    # unchanged — we never have more than 4 outbound calls in flight).
    sem = asyncio.Semaphore(4)
    lock = asyncio.Lock()  # protects the `summary` counters

    async def _process_one(m: Dict[str, Any]) -> None:
        mid = m.get("id")
        if not mid:
            return
        if not force and mid in existing_ids:
            async with lock:
                summary["skipped_already_predicted"] += 1
            return
        async with sem:
            try:
                match_obj = match_factory(m)
                prediction = await asyncio.wait_for(
                    generator(match_obj), timeout=35.0,
                )
                if prediction is None:
                    async with lock:
                        summary["skipped_no_real_data"] += 1
                else:
                    pred_dict = prediction.model_dump()
                    pred_dict.pop("_id", None)
                    pred_dict["compiled_at"] = datetime.now(timezone.utc).isoformat()
                    await db.predictions.update_one(
                        {"match_id": mid},
                        {"$set": pred_dict},
                        upsert=True,
                    )
                    async with lock:
                        summary["generated"] += 1
            except asyncio.TimeoutError:
                logger.info(
                    "[weekly-pred] timeout fid=%s (%s vs %s) — skipping",
                    m.get("fixture_id"),
                    (m.get("home_team") or {}).get("name"),
                    (m.get("away_team") or {}).get("name"),
                )
                async with lock:
                    summary["errored"] += 1
            except Exception as exc:
                logger.warning(
                    "[weekly-pred] error fid=%s (%s vs %s): %s",
                    m.get("fixture_id"),
                    (m.get("home_team") or {}).get("name"),
                    (m.get("away_team") or {}).get("name"),
                    exc,
                )
                async with lock:
                    summary["errored"] += 1
            # Per-task throttle keeps upstream RPS budget intact.
            await asyncio.sleep(_THROTTLE_SECONDS)

    # Periodic checkpoint logger so prod ops can confirm liveness.
    async def _checkpoint_logger():
        prev = 0
        while True:
            await asyncio.sleep(15)
            async with lock:
                processed = (
                    summary["generated"]
                    + summary["skipped_no_real_data"]
                    + summary["errored"]
                )
            if processed > prev:
                logger.info("[weekly-pred] checkpoint processed=%d %s", processed, summary)
                prev = processed

    chk = asyncio.create_task(_checkpoint_logger())
    try:
        await asyncio.gather(*(_process_one(m) for m in fixtures))
    finally:
        chk.cancel()

    logger.info("[weekly-pred] done summary=%s", summary)
    # Persist the latest summary so admins / health endpoints can read it.
    try:
        await db.weekly_predict_log.insert_one({
            "ran_at": datetime.now(timezone.utc),
            **summary,
        })
    except Exception:
        pass
    return summary


async def weekly_predict_scheduler(
    db,
    *,
    match_factory: Callable[[Dict[str, Any]], Any],
    generator: Callable[[Any], Awaitable[Any]],
) -> None:
    """Long-running background task.

    Iter 145d — Pre-compile cadence upgraded from "daily 02:00 UTC" to:
      • Boot-time tick (after STARTUP_DELAY).
      • Every 6 hours — matches the new fixture-sync cadence so any
        newly ingested fixture gets its prediction generated within a
        single tick instead of waiting up to 24h.  Schedule-page
        users never see "Predictions pending" once a full tick has
        run.
      • Explicit "end-of-week" tick every **Sunday 23:30 UTC** that
        runs with `days=14` to guarantee the upcoming Mon-Sun is
        fully precompiled before Monday's traffic hits.  Without this
        extra pass, Sunday's 02:00 UTC tick covered Sun-Sat (7d) but
        not the next Sunday, leaving the last day of the week stuck
        in "Predictions pending" all weekend.
    """
    await asyncio.sleep(_STARTUP_DELAY_SECONDS)
    try:
        await compile_week_predictions(
            db, match_factory=match_factory, generator=generator,
        )
    except Exception as exc:
        logger.warning("[weekly-pred] initial run failed: %s", exc)

    # Track when we last fired the "end-of-week" pass to avoid double-
    # firing if a 6h tick happens to land near Sunday 23:30 UTC.
    last_eow_iso_week = None

    while True:
        now = datetime.now(timezone.utc)

        # Identify next 6h checkpoint and next Sun 23:30 UTC.
        # 6h checkpoints: 00:00 / 06:00 / 12:00 / 18:00 UTC.
        hour_block = ((now.hour // 6) + 1) * 6
        if hour_block >= 24:
            next_6h = (now + timedelta(days=1)).replace(
                hour=0, minute=0, second=0, microsecond=0,
            )
        else:
            next_6h = now.replace(
                hour=hour_block, minute=0, second=0, microsecond=0,
            )

        # Sunday is weekday() == 6.  Compute the upcoming Sun 23:30.
        days_until_sun = (6 - now.weekday()) % 7
        next_eow = (now + timedelta(days=days_until_sun)).replace(
            hour=23, minute=30, second=0, microsecond=0,
        )
        if next_eow <= now:
            next_eow += timedelta(days=7)

        next_run = min(next_6h, next_eow)
        is_eow = next_run == next_eow

        wait_s = max((next_run - now).total_seconds(), 1)
        await asyncio.sleep(wait_s)

        iso_year, iso_week, _ = datetime.now(timezone.utc).isocalendar()
        iso_key = f"{iso_year}-W{iso_week:02d}"
        if is_eow and iso_key == last_eow_iso_week:
            # Already fired the EOW tick for this ISO week — fall
            # through to the next 6h checkpoint instead.
            continue

        try:
            days = 14 if is_eow else 7
            label = "end-of-week" if is_eow else "6h"
            logger.info(
                "[weekly-pred] %s tick starting (days=%d)", label, days,
            )
            await compile_week_predictions(
                db, days=days,
                match_factory=match_factory, generator=generator,
            )
            if is_eow:
                last_eow_iso_week = iso_key
        except Exception as exc:
            logger.warning("[weekly-pred] tick failed: %s", exc)
