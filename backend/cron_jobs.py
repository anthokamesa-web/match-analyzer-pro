"""
Lightweight asyncio-based cron for daily background jobs.

Jobs publish their state into a shared dict so the API can expose it.
"""

import asyncio
import logging
import os
import random
from datetime import datetime, timezone, timedelta
from typing import Awaitable, Callable, Dict, Any

logger = logging.getLogger(__name__)

# In-process status registry — read by /api/cron/status
JOB_STATE: Dict[str, Dict[str, Any]] = {}

# Iter 86b — Startup-burst throttle.  When supervisor restarts the
# backend after any cron window, every job's catchup-check fires at
# once and they all pile onto Mongo + API-Sports concurrently.  Cap
# the concurrent catchup fire-off to 2 jobs so the burst flattens
# into a tolerable sequence without changing the end-of-day schedule.
_STARTUP_CATCHUP_SEMAPHORE = asyncio.Semaphore(2)


def _seconds_until(hour: int, minute: int = 0) -> float:
    now = datetime.now(timezone.utc)
    target = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
    if target <= now:
        target += timedelta(days=1)
    return (target - now).total_seconds()


def _next_run_iso(hour: int, minute: int) -> str:
    now = datetime.now(timezone.utc)
    target = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
    if target <= now:
        target += timedelta(days=1)
    return target.isoformat()


async def _loop_lag_monitor(threshold_s: float = 1.0, interval_s: float = 0.25):
    """Diagnostic only (ticket 340196) -- logs whenever the main event
    loop goes longer than `threshold_s` between checks, which means
    something blocked it long enough to risk starving /health and the
    companion websocket RPCs. Logs the names of whatever asyncio tasks
    were alive at that moment so the blocking coroutine can be pinned
    down from real evidence instead of guessing."""
    loop = asyncio.get_event_loop()
    last = loop.time()
    while True:
        await asyncio.sleep(interval_s)
        now = loop.time()
        lag = now - last - interval_s
        if lag > threshold_s:
            try:
                tasks = [t for t in asyncio.all_tasks() if not t.done()]
                names = [t.get_name() for t in tasks][:15]
            except Exception:
                names = ["<unavailable>"]
            logger.warning(
                f"[loop-lag] event loop stalled {lag:.2f}s "
                f"(threshold {threshold_s}s) at "
                f"{datetime.now(timezone.utc).isoformat()} -- "
                f"live tasks: {names}"
            )
        last = now


async def _daily_loop(
    name: str,
    hour: int,
    minute: int,
    job: Callable[[], Awaitable[Dict]],
    catchup_check: Callable[[], Awaitable[bool]] | None = None,
):
    """
    Daily cron loop with **startup catch-up**.

    On boot, calls `catchup_check()` (if provided) — when it returns True,
    we know today's run is overdue (e.g. supervisor restarted at 06:30 UTC
    after the 06:00 trigger).  Run the job immediately, then go back to
    the regular schedule.  This protects against the in-memory asyncio
    cron being lost across restarts.

    Iter 86b hardening:
      * **Running-guard**: if the previous run is still in progress when
        the scheduled time arrives, we SKIP the next tick instead of
        kicking off a second concurrent run.  Prevents stacking when a
        heavy job (settle backlog, calibration rebuild) overruns.
      * **Catchup throttle**: all startup catch-ups funnel through
        `_STARTUP_CATCHUP_SEMAPHORE` (concurrency = 2) so a batch of
        overdue jobs doesn't flood Mongo + API-Sports at once.
      * **Per-tick jitter**: 0–30s random jitter spreads out jobs that
        share the same `HH:MM` so they don't hit the DB at the exact
        same instant.
    """
    JOB_STATE[name] = {
        "name": name,
        "schedule_utc": f"{hour:02d}:{minute:02d}",
        "next_run_at": _next_run_iso(hour, minute),
        "last_run_at": None,
        "last_result": None,
        "last_error": None,
        "running": False,
        "skipped_count": 0,
    }

    if catchup_check is not None:
        try:
            now = datetime.now(timezone.utc)
            target_today = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
            if now >= target_today and await catchup_check():
                # Serialise catch-ups across all jobs — this prevents a
                # thundering-herd on startup when many jobs are overdue.
                async with _STARTUP_CATCHUP_SEMAPHORE:
                    JOB_STATE[name]["running"] = True
                    logger.info(f"[cron] {name} CATCH-UP: today's run was missed, running now…")
                    try:
                        result = await job()
                        JOB_STATE[name].update({
                            "last_run_at": datetime.now(timezone.utc).isoformat(),
                            "last_result": result if isinstance(result, dict) else {"ok": True, "catchup": True},
                            "last_error": None,
                            "running": False,
                        })
                        logger.info(f"[cron] {name} catch-up finished")
                    except Exception as e:
                        JOB_STATE[name].update({
                            "last_run_at": datetime.now(timezone.utc).isoformat(),
                            "last_error": f"catchup: {e}",
                            "running": False,
                        })
                        logger.error(f"[cron] {name} catch-up crashed: {e}")
        except Exception as e:
            logger.warning(f"[cron] {name} catch-up gate failed: {e}")

    while True:
        try:
            wait_s = _seconds_until(hour, minute)
            JOB_STATE[name]["next_run_at"] = _next_run_iso(hour, minute)
            logger.info(f"[cron] {name} sleeping {wait_s/3600:.2f}h until {hour:02d}:{minute:02d} UTC")
            await asyncio.sleep(wait_s)
            # Iter 86b — per-job jitter (0–30s) so two jobs that share
            # the same scheduled minute don't hit Mongo + API-Sports in
            # the same microsecond burst.
            await asyncio.sleep(random.uniform(0, 30))
            # Iter 86b — Running-guard.  If the previous tick is still
            # chewing (e.g. backfill job overran into the next day),
            # we SKIP rather than stack.  Prevents concurrent writers
            # on `prediction_results` + API quota exhaustion.
            if JOB_STATE[name].get("running"):
                JOB_STATE[name]["skipped_count"] = JOB_STATE[name].get("skipped_count", 0) + 1
                logger.warning(
                    f"[cron] {name} previous run still in progress — "
                    f"SKIPPING this tick (skipped={JOB_STATE[name]['skipped_count']})"
                )
                continue
            JOB_STATE[name]["running"] = True
            logger.info(f"[cron] {name} starting…")
            result = await job()
            JOB_STATE[name].update({
                "last_run_at": datetime.now(timezone.utc).isoformat(),
                "last_result": result if isinstance(result, dict) else {"ok": True},
                "last_error": None,
                "running": False,
                "next_run_at": _next_run_iso(hour, minute),
            })
            logger.info(f"[cron] {name} finished")
        except asyncio.CancelledError:
            JOB_STATE[name]["running"] = False
            logger.info(f"[cron] {name} cancelled")
            raise
        except Exception as e:
            JOB_STATE[name].update({
                "last_run_at": datetime.now(timezone.utc).isoformat(),
                "last_error": str(e),
                "running": False,
            })
            logger.error(f"[cron] {name} crashed: {e}")
            await asyncio.sleep(300)


async def _interval_loop(name: str, interval_s: int, job: Callable[[], Awaitable[Dict]]):
    """Runs `job` every `interval_s` seconds.  First run kicks off
    after `interval_s` so services have time to warm up.

    Used for jobs that need *near-real-time* behaviour — e.g. the
    settle loop: finished matches should grade within minutes, not
    sit at "pending" until midnight.

    Iter 86b — Running-guard: if a slow run exceeds `interval_s`, the
    next tick is SKIPPED rather than stacked, so a long settle backlog
    can't fan out into N concurrent settlers hitting the same rows.
    """
    schedule_label = f"every {interval_s // 60}m" if interval_s % 60 == 0 else f"every {interval_s}s"
    JOB_STATE[name] = {
        "name": name,
        "schedule_utc": schedule_label,
        "next_run_at": (datetime.now(timezone.utc) + timedelta(seconds=interval_s)).isoformat(),
        "last_run_at": None,
        "last_result": None,
        "last_error": None,
        "running": False,
        "skipped_count": 0,
    }
    while True:
        try:
            await asyncio.sleep(interval_s)
            if JOB_STATE[name].get("running"):
                JOB_STATE[name]["skipped_count"] = JOB_STATE[name].get("skipped_count", 0) + 1
                logger.warning(
                    f"[cron] {name} previous run still in progress — "
                    f"SKIPPING this tick (skipped={JOB_STATE[name]['skipped_count']})"
                )
                continue
            JOB_STATE[name]["running"] = True
            logger.info(f"[cron] {name} starting ({schedule_label})…")
            result = await job()
            JOB_STATE[name].update({
                "last_run_at": datetime.now(timezone.utc).isoformat(),
                "last_result": result if isinstance(result, dict) else {"ok": True},
                "last_error": None,
                "running": False,
                "next_run_at": (datetime.now(timezone.utc) + timedelta(seconds=interval_s)).isoformat(),
            })
            if isinstance(result, dict) and result.get("markets_settled_this_run"):
                logger.info(
                    f"[cron] {name} graded {result.get('markets_settled_this_run')} markets "
                    f"across {result.get('fixtures_processed')} fixtures"
                )
        except asyncio.CancelledError:
            JOB_STATE[name]["running"] = False
            raise
        except Exception as e:
            JOB_STATE[name].update({
                "last_run_at": datetime.now(timezone.utc).isoformat(),
                "last_error": str(e),
                "running": False,
            })
            logger.error(f"[cron] {name} crashed: {e}")
            await asyncio.sleep(60)


def start_cron(db, api_key: str, sync_fixtures_fn, settle_fn):
    tasks = []

    # Diagnostic only (ticket 340196) -- surfaces exactly what blocks the
    # loop the next time /health times out, instead of guessing further.
    tasks.append(asyncio.create_task(_loop_lag_monitor(), name="loop-lag-monitor"))

    async def settle_job():
        if not api_key:
            return {"skipped": "no_api_key"}
        # Iter 209e — full backlog scan instead of 48h sliding window
        # so missed cron ticks can't strand fixtures forever.
        result = await settle_fn(db, api_key, lookback_hours=48, full_backlog=True)
        # keep payload small
        return {
            "fixtures_processed": result.get("fixtures_processed"),
            "markets_settled_this_run": result.get("markets_settled_this_run"),
            "api_errors": result.get("api_errors"),
            "not_finished_yet": result.get("not_finished_yet"),
        }

    async def sync_job():
        if not api_key:
            return {"skipped": "no_api_key"}
        # 7-day window so Elite Week + Weekly Predictions have data
        # for the full lookahead (was: default days=2 which only covered
        # today + tomorrow, leaving Saturday/Sunday big-league fixtures
        # missing on production).
        result = await sync_fixtures_fn(db, api_key, days=7)
        return {
            "total_inserted": result.get("total_inserted"),
            "days_synced": result.get("days_synced"),
        }

    async def sanity_job():
        from model_sanity import run_model_sanity_check
        return await run_model_sanity_check(db)

    async def backfill_job():
        from daily_archive import backfill_yesterday
        return await backfill_yesterday(db)

    async def calibration_rebuild_job():
        """Nightly rebuild of the per-(market, league, bucket) hit-rate
        table.  Runs AFTER the settle job at 23:00 has had time to log
        new outcomes — 23:30 UTC is a safe slot.  Re-detects high-delta
        markets and underperforming markets; results are persisted in
        `calibration_meta` and reloaded by `predict_match()` lazily.

        Iter 74: also runs the loss-analyzer to surface deeper biases
        (low-value confidence buckets, calibration inversions,
        country-market blind spots, recency drift) and primes the
        in-memory filter set used by `get_top_predictions`.

        2026-11 reliability — all heavy CPU work inside
        ``rebuild_calibration_table`` / ``rebuild_accuracy_summary``
        is offloaded to worker threads via ``asyncio.to_thread`` so
        the main event loop stays free for ``/health`` and the rest
        of the site throughout the rebuild.  Explicit BEGIN/END
        timestamp lines frame the job so freezes can be lined up with
        it in the logs.
        """
        import time as _time
        t_begin = _time.time()
        logger.info(
            f"[cal-rebuild] JOB BEGIN at "
            f"{datetime.now(timezone.utc).isoformat()}"
        )
        from calibration import rebuild_calibration_table, load_calibration_meta
        out = await rebuild_calibration_table(db)
        await load_calibration_meta(db)
        try:
            from loss_analyzer import analyze_losses, load_active_filters
            losses = await analyze_losses(db, lookback_days=90)
            await load_active_filters(db)
            out["loss_insights_summary"] = losses.get("summary")
        except Exception as e:
            logger.warning(f"loss_analyzer step failed: {e}")
        try:
            from trust_score import prime_trust_cache
            await prime_trust_cache(db)
        except Exception as e:
            logger.warning(f"trust_score prime step failed: {e}")
        elapsed = int((_time.time() - t_begin) * 1000)
        logger.info(
            f"[cal-rebuild] JOB END at "
            f"{datetime.now(timezone.utc).isoformat()} — total {elapsed} ms"
        )
        return out

    async def daily_slip_job():
        """Compile the curated 20-leg daily betslip from today's prediction
        cache.  Runs at 06:00 UTC.

        Iter 110 — Pre-warms `db.prediction_cache` for today + tomorrow
        before compiling the slip.  The cache is normally populated
        lazily by the first `/api/predictions/top15` call from a user,
        but the slip schedule must NOT depend on user activity — so the
        cron itself populates the cache deterministically at 06:00 UTC.

        Iter 111 — `get_top_predictions(day=...)` returns [] immediately
        on a cold cache while compile runs in the background, which
        caused the morning slip to be built with 0 candidates.  We now
        poll `db.prediction_cache` for up to 8 minutes until BOTH the
        today and tomorrow caches have predictions (or `compiling=False`),
        then start the slip build.
        """
        from datetime import datetime as _dt, timezone as _tz
        # Pre-warm prediction cache so the candidate pool isn't empty.
        try:
            from server import get_top_predictions  # type: ignore
            preds_today = await get_top_predictions(day="today")
            preds_tomorrow = await get_top_predictions(day="tomorrow")
            logger.info(
                f"daily-slip pre-warm: today={len(preds_today)} "
                f"tomorrow={len(preds_tomorrow)} predictions cached"
            )
        except Exception as e:
            logger.warning(f"daily-slip pre-warm failed (continuing): {e}")

        # Iter 111 — wait for the background compile to finish populating
        # the cache before building the slip.  Polls every 10s for up
        # to 8 minutes.  Falls through after the deadline so we still
        # produce SOMETHING (a 0-leg slip is acceptable here — the
        # compiler will re-run on next user fetch via lazy auto-compile).
        today_key = f"predictions_today_{_dt.now(_tz.utc).strftime('%Y-%m-%d')}"
        for poll in range(48):  # 48 × 10s = 8 minutes
            doc = await db.prediction_cache.find_one(
                {"cache_key": today_key},
                {"_id": 0, "predictions": 1, "compiling": 1},
            )
            preds = (doc or {}).get("predictions") or []
            is_compiling = bool((doc or {}).get("compiling"))
            if preds and not is_compiling:
                logger.info(
                    f"daily-slip: cache ready after {poll * 10}s "
                    f"({len(preds)} predictions for today)"
                )
                break
            await asyncio.sleep(10)
        else:
            logger.warning(
                "daily-slip: cache still empty after 8 min — compiling slip "
                "with whatever candidates exist"
            )

        from daily_slip_compiler import build_daily_slip_for_date
        slip = await build_daily_slip_for_date(db, slot="morning")
        return {
            "slip_id": slip["slip_id"],
            "legs_count": slip["legs_count"],
            "avg_leg_confidence": slip["avg_leg_confidence"],
        }

    async def evening_slip_job():
        """Compile the curated 10-leg evening bonus betslip from late-window
        fixtures (kickoff >= 16:00 UTC).  Runs at 16:00 UTC.

        Iter 110 — Same deterministic pre-warm pattern as the morning
        slip so the evening compile never runs against a cold cache.
        Iter 111 — Waits for the background compile to finish before
        building the slip (see `daily_slip_job` for rationale).
        """
        from datetime import datetime as _dt, timezone as _tz
        try:
            from server import get_top_predictions  # type: ignore
            preds_today = await get_top_predictions(day="today")
            preds_tomorrow = await get_top_predictions(day="tomorrow")
            logger.info(
                f"evening-slip pre-warm: today={len(preds_today)} "
                f"tomorrow={len(preds_tomorrow)} predictions cached"
            )
        except Exception as e:
            logger.warning(f"evening-slip pre-warm failed (continuing): {e}")

        today_key = f"predictions_today_{_dt.now(_tz.utc).strftime('%Y-%m-%d')}"
        for poll in range(48):
            doc = await db.prediction_cache.find_one(
                {"cache_key": today_key},
                {"_id": 0, "predictions": 1, "compiling": 1},
            )
            preds = (doc or {}).get("predictions") or []
            is_compiling = bool((doc or {}).get("compiling"))
            if preds and not is_compiling:
                logger.info(
                    f"evening-slip: cache ready after {poll * 10}s "
                    f"({len(preds)} predictions for today)"
                )
                break
            await asyncio.sleep(10)
        else:
            logger.warning(
                "evening-slip: cache still empty after 8 min — compiling slip "
                "with whatever candidates exist"
            )

        from daily_slip_compiler import build_daily_slip_for_date
        slip = await build_daily_slip_for_date(db, slot="evening")
        return {
            "slip_id": slip["slip_id"],
            "legs_count": slip["legs_count"],
            "avg_leg_confidence": slip["avg_leg_confidence"],
        }

    # Settle finished matches every 15 minutes — user-requested
    # near-real-time grading (Iter 46).  The underlying function is
    # idempotent (already-graded fixtures are skipped via the
    # `prediction_results` uniqueness check) so running it every 15
    # minutes is cheap.  Typical throughput: 10-40 fixtures / tick.
    # Short lookback (6h) keeps each tick fast; the nightly full-sweep
    # handles anything missed (API-Sports outages, etc.).
    async def settle_job_fast():
        if not api_key:
            return {"skipped": "no_api_key"}
        # Iter 209e — full-backlog scan (capped 500/batch internally) so
        # this fast tick also picks up older stuck rows, not just the
        # last 6 hours.
        result = await settle_fn(db, api_key, lookback_hours=6, full_backlog=True)
        return {
            "fixtures_processed": result.get("fixtures_processed"),
            "markets_settled_this_run": result.get("markets_settled_this_run"),
            "api_errors": result.get("api_errors"),
            "not_finished_yet": result.get("not_finished_yet"),
        }

    # Iter 145bc — Auto-settle supervisor.  Targets the actual
    # settlement gap (finished + has-pred + no-result) every 5 min so
    # backlog never grows.  No cap-wasted slots.
    async def auto_settle_supervisor_job():
        if not api_key:
            return {"skipped": "no_api_key"}
        from auto_settle_supervisor import run_supervisor_pass
        result = await run_supervisor_pass(
            db, api_key, lookback_days=5, max_per_run=200,
        )
        return {
            "gap_size_before": result.get("gap_size_before"),
            "processed": result.get("processed"),
            "graded_markets": result.get("graded_markets"),
            "api_errors": result.get("api_errors"),
            "duration_s": result.get("duration_s"),
        }

    async def _missing_fixtures_today() -> bool:
        """True iff db.matches has fewer than 20 fixtures dated today —
        usually means the daily fixtures-sync hasn't run in this
        environment yet (fresh deploy, or restart-after-00:30 UTC)."""
        from datetime import datetime, timezone
        today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        n = await db.matches.count_documents({"date": {"$regex": f"^{today}"}})
        return n < 20

    async def _missing_morning_slip() -> bool:
        """Treat zero-leg slips as missing so the catchup re-runs.

        Iter 111 — without the `legs_count` check, a slip that compiled
        before the prediction cache was warm (returning 0 legs) would
        survive forever because the doc exists.  We now consider the
        slip 'present' only when it has at least 1 leg.
        """
        today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        doc = await db.daily_slips.find_one(
            {"slip_id": f"daily-{today}"},
            {"_id": 0, "legs_count": 1, "legs": 1},
        )
        if not doc:
            return True
        legs = doc.get("legs") or []
        return len(legs) == 0

    async def _missing_evening_slip() -> bool:
        today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        doc = await db.daily_slips.find_one(
            {"slip_id": f"evening-{today}"},
            {"_id": 0, "legs_count": 1, "legs": 1},
        )
        if not doc:
            return True
        legs = doc.get("legs") or []
        return len(legs) == 0

    async def smart_slip_job():
        """Iter 130 — Compile the conservative 5-leg 'Smart' slip alongside
        the morning slip.  Strict admission (conf >= 72% + league-market
        hit rate >= 60% with samples >= 30).  Same pre-warm + poll pattern
        as the morning compile so it runs against a warm prediction cache."""
        from datetime import datetime as _dt, timezone as _tz
        try:
            from server import get_top_predictions  # type: ignore
            await get_top_predictions(day="today")
        except Exception as e:
            logger.warning(f"smart-slip pre-warm failed (continuing): {e}")
        today_key = f"predictions_today_{_dt.now(_tz.utc).strftime('%Y-%m-%d')}"
        for poll in range(48):
            doc = await db.prediction_cache.find_one(
                {"cache_key": today_key},
                {"_id": 0, "predictions": 1, "compiling": 1},
            )
            if (doc or {}).get("predictions") and not (doc or {}).get("compiling"):
                break
            await asyncio.sleep(10)
        from daily_slip_compiler import build_daily_slip_for_date
        slip = await build_daily_slip_for_date(db, slot="smart")
        return {
            "slip_id": slip["slip_id"],
            "legs_count": slip["legs_count"],
            "avg_leg_confidence": slip["avg_leg_confidence"],
            "slip_win_probability_pct": slip.get("slip_win_probability_pct"),
        }

    async def _missing_smart_slip() -> bool:
        today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        doc = await db.daily_slips.find_one(
            {"slip_id": f"smart-{today}"},
            {"_id": 0, "legs_count": 1, "legs": 1},
        )
        if not doc:
            return True
        legs = doc.get("legs") or []
        return len(legs) == 0

    async def shock_games_job():
        """Iter 133 — Daily 06:10 UTC compile of the homepage 'Shock Games
        of the Day' carousel (top-3 prestige-weighted fixtures with star-
        player photos)."""
        from shock_games_compiler import compile_shock_games_for_date
        payload = await compile_shock_games_for_date(db)
        return {"date": payload["date"], "games": payload["count"]}

    async def _missing_shock_games() -> bool:
        today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        doc = await db.shock_games.find_one(
            {"compile_id": f"shock-{today}"},
            {"_id": 0, "count": 1},
        )
        return not doc or (doc.get("count") or 0) == 0

    tasks.append(asyncio.create_task(_interval_loop("settle@every-15m", 15 * 60, settle_job_fast)))
    # Iter 145bc — supervisor every 5 min to keep settlement gap at 0.
    tasks.append(asyncio.create_task(_interval_loop(
        "auto-settle-supervisor@every-5m", 5 * 60, auto_settle_supervisor_job,
    )))

    # Iter 145bd — Quantum Engine parallel-run: every 10 minutes (was 30)
    # so freshly-compiled classic predictions get a Quantum counterpart
    # within minutes, not half an hour.  Respects engine_config.quantum
    # toggle (silently skipped when disabled).
    async def quantum_batch_run_job():
        from quantum_parallel_run import parallel_run_for_today, parallel_run_for_tomorrow
        t = await parallel_run_for_today(db)
        tm = await parallel_run_for_tomorrow(db)
        return {"today": t, "tomorrow": tm}

    tasks.append(asyncio.create_task(_interval_loop(
        "quantum-parallel-run@every-10m", 10 * 60, quantum_batch_run_job,
    )))

    # Iter 145bi — Quantum settler: grade Quantum predictions for any
    # fixture that finished since the last tick.  Mirrors the classic
    # settle cadence so the user's Quantum accuracy page stays fresh.
    async def quantum_settle_job():
        from quantum_settle import settle_quantum_for_finished
        return await settle_quantum_for_finished(db)

    tasks.append(asyncio.create_task(_interval_loop(
        "quantum-settle@every-15m", 15 * 60, quantum_settle_job,
    )))

    # Iter 275i — Re-stamp `outcome` on daily_picks_snapshots (x5 /
    # top20 / easywin) so as soon as a game finishes and the accuracy
    # cron writes its outcome into `db.prediction_results`, the
    # matching pick's `outcome` flips.  Runs every 2 minutes (was
    # 15m) to give users near-instant hit/miss feedback after FT.
    # 90-day window covers the rolling archive the panel aggregates
    # across, still bounded so each tick stays cheap.
    async def picks_snapshot_settle_job():
        from picks_snapshot_settler import settle_snapshots_for_date_range
        return await settle_snapshots_for_date_range(db, lookback_days=90)

    tasks.append(asyncio.create_task(_interval_loop(
        "picks-snapshot-settle@every-2m", 2 * 60, picks_snapshot_settle_job,
    )))

    # Iter 275e — Daily Betway catalog monitor.  Scrapes betway.com
    # once every 24h, appends any newly-listed leagues to
    # `db.betway_league_extensions`.  Add-only — never removes an
    # entry even if Betway temporarily stops listing a league we
    # already know about, so the filter stays permissive of leagues we
    # have already confirmed.  Also refreshes the in-memory filter
    # cache so the new leagues are honoured immediately (no restart
    # required).
    async def betway_catalog_sync_job():
        from betway_catalog_sync import sync_betway_catalog
        import betway_league_filter
        summary = await sync_betway_catalog(db)
        try:
            await betway_league_filter.refresh_extensions(force=True)
        except Exception:
            pass
        return summary

    tasks.append(asyncio.create_task(_interval_loop(
        "betway-catalog-sync@every-24h", 24 * 60 * 60, betway_catalog_sync_job,
    )))

    # Iter 145bi — Auto-tune parallel_sample_rate based on Quantum's
    # recent ROI vs Classic.  Runs every 6h so daily settle accrues
    # before each decision.
    async def quantum_auto_tune_job():
        from quantum_auto_tune import auto_tune_sample_rate
        return await auto_tune_sample_rate(db)

    tasks.append(asyncio.create_task(_interval_loop(
        "quantum-auto-tune@every-6h", 6 * 60 * 60, quantum_auto_tune_job,
    )))

    # Iter 254 — Stats density hydrator. Populates fixture_statistics +
    # formations + referee/venue-city backfill for recently-settled matches.
    # Feeds GOLD Layers 4/6/7/8 with dense raw data. Every 30 minutes,
    # up to 20 fixtures per tick (~40 API calls/tick).
    async def stats_density_job():
        from stats_density_hydrator import hydrate_recent_settled
        return await hydrate_recent_settled(db, api_key, hours_back=72, limit=20)

    tasks.append(asyncio.create_task(_interval_loop(
        "stats-density-hydrator@every-30m", 30 * 60, stats_density_job,
    )))

    async def auto_route_job():
        """Iter 86 — Nightly auto-route optimiser.  Reads 30-day
        Classic-vs-Quantum hit-rate + ROI per market and flips
        `headline_routing` where the loser trails by ≥3pp hit-rate
        AND ≥2pp ROI, with a 14-day per-market cooldown.  Idempotent;
        safe to run daily."""
        from quantum_engine.auto_routing import optimise_headline_routing
        result = await optimise_headline_routing(
            db,
            days=30,
            min_samples=50,
            min_hit_delta_pp=3.0,
            min_roi_delta_pp=2.0,
            cooldown_days=14,
            dry_run=False,
            actor="cron:auto-route@02:15 UTC",
        )
        return {
            "markets_evaluated": result.get("markets_evaluated"),
            "flips_applied": result.get("flips_applied"),
        }

    tasks.append(asyncio.create_task(_daily_loop("settle@23:00 UTC", 23, 0, settle_job)))
    tasks.append(asyncio.create_task(_daily_loop("calibration-rebuild@23:30 UTC", 23, 30, calibration_rebuild_job)))
    tasks.append(asyncio.create_task(_daily_loop("fixtures-sync@00:30 UTC", 0, 30, sync_job, catchup_check=_missing_fixtures_today)))
    tasks.append(asyncio.create_task(_daily_loop("history-backfill@00:45 UTC", 0, 45, backfill_job)))
    tasks.append(asyncio.create_task(_daily_loop("model-sanity@01:00 UTC", 1, 0, sanity_job)))
    # Iter 86 — Auto-route optimiser at 02:15 UTC (after settle +
    # calibration + fixtures-sync have all landed so the hit-rate
    # table is fresh for the day).
    # Iter 86b — auto-route moved from 02:15 → 02:05 to uncollide
    # from ah-gt-recalibrate@02:15.  Still runs AFTER calibration
    # rebuild (23:30) so the hit-rate table is fresh.
    tasks.append(asyncio.create_task(_daily_loop("auto-route@02:05 UTC", 2, 5, auto_route_job)))

    # 2026-11 — Quantum Elo reseed at 02:00 UTC (right after settle +
    # calibration land, before auto-route reads fresh ratings).  This
    # rebuilds `quantum_elo_ratings` from the last 365 days of settled
    # matches so ratings don't drift if the settle pipeline misses a
    # fixture.  The incremental updater in `accuracy_tracker` keeps
    # the table fresh between reseeds.
    async def quantum_elo_reseed_job():
        import time as _t
        t0 = _t.time()
        logger.info(
            f"[quantum-elo-reseed] JOB BEGIN at "
            f"{datetime.now(timezone.utc).isoformat()}"
        )
        try:
            from quantum_elo_persistence import seed_ratings_from_history
            out = await seed_ratings_from_history(db, lookback_days=365)
        except Exception as e:
            logger.exception("quantum-elo-reseed failed")
            out = {"error": str(e)}
        elapsed = int((_t.time() - t0) * 1000)
        logger.info(
            f"[quantum-elo-reseed] JOB END at "
            f"{datetime.now(timezone.utc).isoformat()} — total {elapsed} ms"
        )
        return out
    tasks.append(asyncio.create_task(_daily_loop("quantum-elo-reseed@02:00 UTC", 2, 0, quantum_elo_reseed_job)))
    tasks.append(asyncio.create_task(_daily_loop("daily-slip@06:00 UTC", 6, 0, daily_slip_job, catchup_check=_missing_morning_slip)))
    # Iter 86b — Was 06:00 (collision with daily-slip).  Moved to 06:05.
    tasks.append(asyncio.create_task(_daily_loop("smart-slip@06:05 UTC", 6, 5, smart_slip_job, catchup_check=_missing_smart_slip)))
    tasks.append(asyncio.create_task(_daily_loop("shock-games@06:10 UTC", 6, 10, shock_games_job, catchup_check=_missing_shock_games)))
    tasks.append(asyncio.create_task(_daily_loop("evening-slip@16:00 UTC", 16, 0, evening_slip_job, catchup_check=_missing_evening_slip)))

    # Iter 119 — SendGrid email digests.  Fire 30 min after each slip
    # compile so the slip is guaranteed to be written before the email
    # template tries to read it.  Featured-picks digest at 07:00 UTC.
    # Iter 124e — Add startup catchup_check for each digest so a late
    # backend restart doesn't skip today's send entirely (the previous
    # behaviour was to sleep until tomorrow's 06:30 UTC).
    async def morning_curated_digest_job():
        try:
            from email_service import send_curated_slip_digest
            # Iter 134g — morning_curated digest sends the legacy 20-leg
            # "morning" slip to users opted into `morning_curated`.
            return await send_curated_slip_digest(db, slot="morning")
        except Exception as e:
            return {"error": str(e)}

    async def smart_slip_digest_job():
        try:
            from email_service import send_curated_slip_digest
            # Iter 134g — smart_slip digest sends the 5-leg smart slip
            # to users opted into `smart_slip`.
            return await send_curated_slip_digest(db, slot="smart")
        except Exception as e:
            return {"error": str(e)}

    async def evening_curated_digest_job():
        try:
            from email_service import send_curated_slip_digest
            return await send_curated_slip_digest(db, slot="evening")
        except Exception as e:
            return {"error": str(e)}

    async def featured_picks_digest_job():
        try:
            from email_service import send_featured_picks_digest
            return await send_featured_picks_digest(db)
        except Exception as e:
            return {"error": str(e)}

    async def _missing_morning_curated_digest() -> bool:
        from email_service import digest_was_sent_today
        return not await digest_was_sent_today(db, kind="curated_slips", slot="morning")

    async def _missing_smart_slip_digest() -> bool:
        from email_service import digest_was_sent_today
        return not await digest_was_sent_today(db, kind="curated_slips", slot="smart")

    async def _missing_evening_curated_digest() -> bool:
        from email_service import digest_was_sent_today
        return not await digest_was_sent_today(db, kind="curated_slips", slot="evening")

    async def _missing_featured_picks_digest() -> bool:
        from email_service import digest_was_sent_today
        return not await digest_was_sent_today(db, kind="featured_picks", slot="daily")

    tasks.append(asyncio.create_task(_daily_loop(
        "email-digest-morning-curated@06:30 UTC", 6, 30,
        morning_curated_digest_job, catchup_check=_missing_morning_curated_digest,
    )))
    tasks.append(asyncio.create_task(_daily_loop(
        "email-digest-smart-slip@06:35 UTC", 6, 35,
        smart_slip_digest_job, catchup_check=_missing_smart_slip_digest,
    )))
    tasks.append(asyncio.create_task(_daily_loop(
        "email-digest-evening-curated@16:30 UTC", 16, 30,
        evening_curated_digest_job, catchup_check=_missing_evening_curated_digest,
    )))
    tasks.append(asyncio.create_task(_daily_loop(
        "email-digest-featured-picks@07:00 UTC", 7, 0,
        featured_picks_digest_job, catchup_check=_missing_featured_picks_digest,
    )))

    # Iter 100 — Web Push live-alerts loop (kickoff + goal + HT + FT + red card)
    async def web_push_alerts_job():
        try:
            from web_push import run_one_alerts_pass
            from server import live_now_playing  # type: ignore
            return await run_one_alerts_pass(db, live_now_playing)
        except Exception as e:
            return {"error": str(e)}
    tasks.append(asyncio.create_task(_interval_loop("web-push-alerts@every-60s", 60, web_push_alerts_job)))

    # Iter 145n — Daily streak alerts (push when a league crosses ±20pp drift).
    async def streak_alerts_job():
        from streak_alerts import run_streak_alerts_pass
        return await run_streak_alerts_pass(db)
    tasks.append(asyncio.create_task(_daily_loop(
        "streak-alerts@07:30 UTC", 7, 30, streak_alerts_job,
    )))

    # 2026-11 — Autopilot self-learning rebuild.
    #   * Every 30 minutes: 30-day window (drives auto-exclusions
    #     + bucket-floor tuning).
    #   * Nightly @ 23:45 UTC: 30d + 90d windows + miss-analyzer
    #     tagging of every newly-missed Autopilot leg.
    #   * 2026-11-II — ONE-SHOT 15s after startup so a fresh pod
    #     doesn't have to wait 30 min for the first stats row.
    async def autopilot_learning_30m_job():
        from autopilot_learning import run_30m_rebuild
        return await run_30m_rebuild(db)

    async def autopilot_learning_nightly_job():
        from autopilot_learning import run_nightly_rebuild
        api_key = os.environ.get("RAPIDAPI_KEY")
        return await run_nightly_rebuild(db, api_key=api_key)

    async def autopilot_learning_startup_once():
        try:
            await asyncio.sleep(15)
            logger.info("[cron] autopilot-learning@startup running first rebuild…")
            out = await autopilot_learning_30m_job()
            logger.info(f"[cron] autopilot-learning@startup done: {out}")
        except Exception as e:
            logger.exception(f"[cron] autopilot-learning@startup failed: {e}")

    tasks.append(asyncio.create_task(autopilot_learning_startup_once()))
    tasks.append(asyncio.create_task(_interval_loop(
        "autopilot-learning@every-30m", 1800, autopilot_learning_30m_job,
    )))
    tasks.append(asyncio.create_task(_daily_loop(
        "autopilot-learning@23:45 UTC", 23, 45, autopilot_learning_nightly_job,
    )))

    # Iter 145o — Slack / Discord daily digest (only fires if a webhook URL is set).
    async def slack_discord_digest_job():
        from digest_webhook import send_digest
        return await send_digest(db)
    tasks.append(asyncio.create_task(_daily_loop(
        "slack-discord-digest@08:00 UTC", 8, 0, slack_discord_digest_job,
    )))

    # Iter 145x — Halftime Daily Betslip compile (06:45 UTC, before kickoffs).
    async def halftime_betslip_compile_job():
        from halftime_betslip_compiler import compile_halftime_betslip
        return await compile_halftime_betslip(db)
    tasks.append(asyncio.create_task(_daily_loop(
        "halftime-betslip-compile@06:45 UTC", 6, 45, halftime_betslip_compile_job,
    )))

    # Iter 145x — Halftime Daily Betslip settlement (every 15 min — picks
    # finalise as fixtures cross HT and reach FT throughout the day).
    # Iter 209e — Was "today + yesterday only" which strands picks any
    # time the cron misses a tick.  Now walks every distinct slate date
    # that still has a pending pick.
    async def halftime_betslip_settle_job():
        from halftime_betslip_compiler import settle_halftime_betslip_for_date
        out = {}
        dates = set()
        async for sd in db.halftime_betslip.find(
            {"picks.outcome": "pending"}, {"_id": 0, "date": 1}
        ):
            if sd.get("date"):
                dates.add(sd["date"])
        async for sd in db.halftime_betslip.find(
            {"picks.outcome": {"$exists": False}}, {"_id": 0, "date": 1}
        ):
            if sd.get("date"):
                dates.add(sd["date"])
        # Always include today + yesterday too in case a fresh slate
        # was just compiled and hasn't picked up its first pending pick.
        now = datetime.now(timezone.utc)
        dates.add(now.strftime("%Y-%m-%d"))
        dates.add((now - timedelta(days=1)).strftime("%Y-%m-%d"))
        for d in sorted(dates):
            try:
                out[d] = await settle_halftime_betslip_for_date(db, d)
            except Exception as e:
                out[d] = {"updated": False, "error": str(e)[:200]}
        return out
    tasks.append(asyncio.create_task(_interval_loop(
        "halftime-betslip-settle@every-15min", 15 * 60, halftime_betslip_settle_job,
    )))

    # Iter 145y — Twilio WhatsApp daily-25 broadcast (06:50 UTC, 5
    # minutes after the compile so the slate is guaranteed fresh).
    async def whatsapp_daily25_broadcast_job():
        from whatsapp_broadcast import broadcast_halftime_slate
        return await broadcast_halftime_slate(db)
    tasks.append(asyncio.create_task(_daily_loop(
        "whatsapp-daily25-broadcast@06:50 UTC", 6, 50, whatsapp_daily25_broadcast_job,
    )))

    # Iter 145ai — Daily 2.00× double-slip compile (06:55 UTC, just
    # after the halftime broadcast so users see today's "easy double"
    # slip alongside the main daily-25).
    async def daily_double_compile_job():
        from daily_double_compiler import compile_daily_double
        return await compile_daily_double(db)
    tasks.append(asyncio.create_task(_daily_loop(
        "daily-double-compile@06:55 UTC", 6, 55, daily_double_compile_job,
    )))

    # Iter 258 — GOLD Daily Picks compile (07:05 UTC) + settle every 15 min.
    # Produces 3 slates of 30 picks each (main / halftime / double chance)
    # using the full 20-layer intelligence engine.
    async def gold_daily_picks_compile_job():
        from gold_daily_picks import compile_gold_daily_picks
        from gold_fixture_grades import compile_fixture_grades
        now = datetime.now(timezone.utc)
        today = now.strftime("%Y-%m-%d")
        tomorrow = (now + timedelta(days=1)).strftime("%Y-%m-%d")
        out = {}
        for d in (today, tomorrow):
            try:
                doc = await compile_gold_daily_picks(db, d)
                out[d] = {
                    "main": len(doc.get("main_picks") or []),
                    "halftime": len(doc.get("halftime_picks") or []),
                    "double_chance": len(doc.get("double_chance_picks") or []),
                    "scanned": doc.get("fixtures_scanned"),
                }
            except Exception as e:
                out[d] = {"error": str(e)[:200]}
            # Iter 274 — full-coverage market grades for the Accuracy Tracker
            try:
                out[f"grades_{d}"] = await compile_fixture_grades(db, d)
            except Exception as e:
                out[f"grades_{d}"] = {"error": str(e)[:200]}
        return out
    tasks.append(asyncio.create_task(_daily_loop(
        "gold-daily-picks-compile@07:05 UTC", 7, 5, gold_daily_picks_compile_job,
    )))

    async def gold_daily_picks_settle_job():
        from gold_daily_picks import settle_gold_daily_picks
        from gold_fixture_grades import settle_fixture_grades
        now = datetime.now(timezone.utc)
        out = {}
        for offset in range(3):  # today + 2 prior days
            d = (now - timedelta(days=offset)).strftime("%Y-%m-%d")
            try:
                out[d] = await settle_gold_daily_picks(db, d)
            except Exception as e:
                out[d] = {"updated": False, "error": str(e)[:200]}
        # Iter 274 — settle the full-coverage fixture market grades too
        try:
            out["fixture_grades"] = await settle_fixture_grades(db)
        except Exception as e:
            out["fixture_grades"] = {"error": str(e)[:200]}
        return out
    tasks.append(asyncio.create_task(_interval_loop(
        "gold-daily-picks-settle@every-1min", 60, gold_daily_picks_settle_job,
    )))

    # Iter 268 — GOLD Miss Analyzer.  Nightly 04:30 UTC deep-diagnosis
    # of every graded miss from the last 365 days.  Produces dossiers,
    # rolls up root causes per (league, market), and auto-applies
    # learnings (weight nudges + pitfall flags).
    async def gold_miss_analyzer_job():
        from miss_analyzer import run_miss_analyzer
        try:
            key = os.environ.get("RAPIDAPI_KEY") or os.environ.get("API_FOOTBALL_KEY")
            return await run_miss_analyzer(db, api_key=key, days=365, limit=500)
        except Exception as e:
            return {"error": str(e)[:200]}
    tasks.append(asyncio.create_task(_daily_loop(
        "gold-miss-analyzer@04:30 UTC", 4, 30, gold_miss_analyzer_job,
    )))

    # Iter 270 — Data-ingestion cron.  Populates fixture_stats,
    # first_goal_minute, referee and injuries so Phases A-D consume
    # real per-fixture signals.  Runs nightly at 05:15 UTC (after the
    # miss analyzer so any fixtures graded today are picked up).
    async def data_ingest_stats_job():
        from historical_data_ingest import run_stats_backfill
        try:
            return await run_stats_backfill(db, days=30, limit=200)
        except Exception as e:
            return {"error": str(e)[:200]}
    tasks.append(asyncio.create_task(_daily_loop(
        "data-ingest-stats@05:15 UTC", 5, 15, data_ingest_stats_job,
    )))

    async def data_ingest_injuries_job():
        from historical_data_ingest import run_injuries_backfill
        try:
            return await run_injuries_backfill(db, days_ahead=7, limit=150)
        except Exception as e:
            return {"error": str(e)[:200]}
    tasks.append(asyncio.create_task(_daily_loop(
        "data-ingest-injuries@05:45 UTC", 5, 45, data_ingest_injuries_job,
    )))

    # Iter 145am — Daily-double live settle: every 2 min, refresh
    # today's fixture statuses (so HT scores/status flips land in
    # db.matches within seconds of the half ending) and immediately
    # re-grade today + yesterday's slip.  HT-market legs now grade
    # the moment status hits HT, not when the whole match ends.
    async def daily_double_settle_job():
        from daily_double_compiler import settle_daily_double, get_daily_double
        from fixtures_sync import refresh_today_statuses
        now = datetime.now(timezone.utc)
        today = now.strftime("%Y-%m-%d")

        # Refresh statuses ONLY when there's actual work to do (a
        # pending leg with kickoff in the past) — avoids burning the
        # API quota when the slip is fully settled or all kickoffs
        # are still future.
        api_key = os.environ.get("RAPIDAPI_KEY") or os.environ.get("API_FOOTBALL_KEY")
        refresh_result = None
        if api_key:
            try:
                slip = await get_daily_double(db, today)
                has_live_pending = any(
                    (l.get("outcome") not in ("hit", "miss"))
                    and (l.get("kickoff") or "") <= now.isoformat()
                    for l in (slip.get("legs") or [])
                )
                if has_live_pending:
                    refresh_result = await refresh_today_statuses(db, api_key)
            except Exception as e:
                logger.warning("[double-live-settle] refresh failed: %s", e)
                refresh_result = {"skipped": True, "reason": str(e)[:200]}

        # Settle the last 5 days (today + 4 prior) so late-finishing
        # games and midnight-rollover edge cases on stale slips still
        # grade automatically.
        settled = {}
        for offset in range(5):
            date_str = (now - timedelta(days=offset)).strftime("%Y-%m-%d")
            settled[date_str] = await settle_daily_double(db, date_str)
        return {
            "settled": settled,
            "refresh": refresh_result,
        }
    tasks.append(asyncio.create_task(_interval_loop(
        "daily-double-settle@every-2min", 2 * 60, daily_double_settle_job,
    )))

    # Iter 204e — Asian Handicap + Goal Timing slate settle.  Runs every
    # 15 min so picks grade as soon as their fixtures finish.
    # Iter 209e — Scans EVERY date that still has a pending pick (not
    # just the last 4 days) so picks stranded by a missed cron tick get
    # picked up on the next run.
    async def ah_gt_slate_settle_job():
        from markets_value_compiler import (
            settle_ah_slate_for_date, settle_goal_timing_slate_for_date,
        )
        out: Dict[str, Any] = {"ah": {}, "gt": {}}

        # AH — all distinct dates where at least one pick is still pending.
        ah_dates = set()
        async for sd in db.ah_daily_slate.find(
            {"picks.outcome": "pending"}, {"_id": 0, "date": 1}
        ):
            if sd.get("date"):
                ah_dates.add(sd["date"])
        # AH — also include slates that have NO outcome key yet (legacy
        # docs from before the "pending" marker landed).
        async for sd in db.ah_daily_slate.find(
            {"picks.outcome": {"$exists": False}}, {"_id": 0, "date": 1}
        ):
            if sd.get("date"):
                ah_dates.add(sd["date"])
        for d in sorted(ah_dates):
            try:
                out["ah"][d] = await settle_ah_slate_for_date(db, d)
            except Exception as e:
                out["ah"][d] = {"updated": False, "error": str(e)[:200]}

        # Goal Timing — same logic.
        gt_dates = set()
        async for sd in db.goal_timing_daily_slate.find(
            {"picks.outcome": "pending"}, {"_id": 0, "date": 1}
        ):
            if sd.get("date"):
                gt_dates.add(sd["date"])
        async for sd in db.goal_timing_daily_slate.find(
            {"picks.outcome": {"$exists": False}}, {"_id": 0, "date": 1}
        ):
            if sd.get("date"):
                gt_dates.add(sd["date"])
        for d in sorted(gt_dates):
            try:
                out["gt"][d] = await settle_goal_timing_slate_for_date(db, d)
            except Exception as e:
                out["gt"][d] = {"updated": False, "error": str(e)[:200]}
        return out
    tasks.append(asyncio.create_task(_interval_loop(
        "ah-gt-slate-settle@every-15min", 15 * 60, ah_gt_slate_settle_job,
    )))

    # Iter 204e — Nightly tier recalibration at 02:15 UTC (after settle
    # cron at 23:00 + double-chance settle + accuracy mirrors run).
    # Tightens / loosens tier thresholds based on the trailing-90-day
    # realised hit rate per tier vs the expected band.
    async def ah_gt_recalibrate_job():
        from markets_value_compiler import recalibrate_market_tiers
        return await recalibrate_market_tiers(db, days=90)
    tasks.append(asyncio.create_task(_daily_loop(
        "ah-gt-recalibrate@02:15 UTC", 2, 15, ah_gt_recalibrate_job,
    )))



    # Iter 145aj — WhatsApp Daily Drop for the Safe Daily Double slip
    # (07:05 UTC, 10 min after the 06:55 compile so the slate is sealed
    # and odds are real).  Re-uses the same subscriber list as the
    # halftime daily-25 broadcast — one number, two drops a day.
    async def whatsapp_daily_double_broadcast_job():
        from whatsapp_broadcast import broadcast_daily_double
        return await broadcast_daily_double(db)
    tasks.append(asyncio.create_task(_daily_loop(
        "whatsapp-daily-double-broadcast@07:10 UTC", 7, 10, whatsapp_daily_double_broadcast_job,
    )))

    # Iter 145z — Daily 24-hour data cache refresh (02:30 UTC, before
    # the 06:45 halftime compile so cache is warm if BTTS/Stats lookups
    # ever route through it).  Skip silently when RAPIDAPI_KEY isn't set.
    async def cache_24h_refresh_job():
        api_key = os.environ.get("RAPIDAPI_KEY") or os.environ.get("API_FOOTBALL_KEY")
        if not api_key:
            return {"skipped": True, "reason": "no API key"}
        from data_cache_manager import get_cache_manager
        cm = get_cache_manager(db, api_key)
        try:
            # Best-effort: clear expired entries first, then refresh.
            await cm.clear_expired_cache()
            return await cm.download_24h_data(max_games=80, season=2025)
        except Exception as e:
            logger.warning("[cache-24h] refresh failed: %s", e)
            return {"skipped": True, "reason": str(e)[:200]}
    tasks.append(asyncio.create_task(_daily_loop(
        "cache-24h-refresh@02:30 UTC", 2, 30, cache_24h_refresh_job,
    )))

    # Iter 145z → 145br — Pre-compile the FULL upcoming week's halftime
    # slates so the day-picker shows real counts the moment a user lands
    # on /halftime, and so every weekday's slate is ready before its UTC
    # day begins.  Runs:
    #   • once at startup (after a small delay to let the API ripen)
    #   • daily at 23:30 UTC (10 days ahead = today + 6 future days
    #     in case fixture sync just added more)
    # The compiler already short-circuits days lacking real fixtures.
    HALFTIME_WEEK_DAYS = 7

    async def halftime_betslip_pre_compile_week_job():
        from halftime_betslip_compiler import compile_halftime_betslip_week
        try:
            return await compile_halftime_betslip_week(db, days=HALFTIME_WEEK_DAYS)
        except Exception as e:
            logger.warning("[ht-precompile-week] failed: %s", e)
            return {"skipped": True, "reason": str(e)[:200]}
    tasks.append(asyncio.create_task(_daily_loop(
        "halftime-betslip-precompile-week@23:40 UTC", 23, 40,
        halftime_betslip_pre_compile_week_job,
    )))

    # Iter 145bt — Same precompile pattern for Double Chance (the
    # platform's strongest market, ~70% historical hit-rate).
    async def double_chance_pre_compile_week_job():
        from double_chance_compiler import compile_double_chance_week
        try:
            return await compile_double_chance_week(db, days=HALFTIME_WEEK_DAYS)
        except Exception as e:
            logger.warning("[dc-precompile-week] failed: %s", e)
            return {"skipped": True, "reason": str(e)[:200]}
    tasks.append(asyncio.create_task(_daily_loop(
        "double-chance-precompile-week@23:45 UTC", 23, 45,
        double_chance_pre_compile_week_job,
    )))

    async def double_chance_startup_week_pass():
        await asyncio.sleep(120)  # let the HT week-pass go first
        try:
            from double_chance_compiler import compile_double_chance_week
            out = await compile_double_chance_week(db, days=HALFTIME_WEEK_DAYS)
            logger.info(
                "[dc-precompile-week@startup] compiled %d-day week: %s",
                HALFTIME_WEEK_DAYS,
                [(o.get("date"), o.get("n_picks")) for o in (out or [])],
            )
        except Exception as e:
            logger.warning("[dc-precompile-week@startup] failed: %s", e)
    tasks.append(asyncio.create_task(double_chance_startup_week_pass()))

    # Double Chance settlement — every 5 min, last 3 days (matches
    # halftime's pattern but lighter since DC only needs final goals).
    async def double_chance_settle_job():
        from double_chance_compiler import settle_double_chance_for_date
        now = datetime.now(timezone.utc)
        settled = {}
        for offset in range(3):
            date_str = (now - timedelta(days=offset)).strftime("%Y-%m-%d")
            try:
                settled[date_str] = await settle_double_chance_for_date(db, date_str)
            except Exception as e:
                settled[date_str] = {"error": str(e)[:200]}
        return {"settled": settled}
    tasks.append(asyncio.create_task(_interval_loop(
        "double-chance-settle@every-5min", 5 * 60, double_chance_settle_job,
    )))

    # One-shot HT startup pass — runs ~90s after boot so the API is
    # already serving traffic before the heavy week-compile begins.
    async def halftime_betslip_startup_week_pass():
        await asyncio.sleep(90)
        try:
            from halftime_betslip_compiler import compile_halftime_betslip_week
            out = await compile_halftime_betslip_week(db, days=HALFTIME_WEEK_DAYS)
            logger.info(
                "[ht-precompile-week@startup] compiled %d-day week: %s",
                HALFTIME_WEEK_DAYS,
                [(o.get("date"), o.get("n_picks")) for o in (out or [])],
            )
        except Exception as e:
            logger.warning("[ht-precompile-week@startup] failed: %s", e)
    tasks.append(asyncio.create_task(halftime_betslip_startup_week_pass()))

    # Iter 145ab — Hourly in-place refresh of today's fixture statuses +
    # goals + HT scores so the halftime-betslip settle cron grades picks
    # within minutes of HT/FT rather than waiting for the once-a-day
    # 00:30 UTC full sync.  Chains an immediate settle pass after the
    # refresh so users see fresh outcomes on their next request.
    # Iter 145ah — also refreshes YESTERDAY UTC with `insert_missing=
    # True` so any matches the 00:30 sync purged before the today-1
    # cutoff fix landed get re-inserted with their final HT/FT scores
    # — letting the halftime settle cron grade past slates.
    async def fixtures_today_refresh_job():
        api_key = os.environ.get("RAPIDAPI_KEY") or os.environ.get("API_FOOTBALL_KEY")
        if not api_key:
            return {"skipped": True, "reason": "no API key"}
        try:
            from fixtures_sync import refresh_statuses_for_date
            from halftime_betslip_compiler import settle_halftime_betslip_for_date
            now = datetime.now(timezone.utc)
            today = now.strftime("%Y-%m-%d")
            yesterday = (now - timedelta(days=1)).strftime("%Y-%m-%d")
            today_refresh = await refresh_statuses_for_date(db, api_key, today, insert_missing=False)
            yest_refresh = await refresh_statuses_for_date(db, api_key, yesterday, insert_missing=True)
            today_settle = await settle_halftime_betslip_for_date(db, today)
            yest_settle = await settle_halftime_betslip_for_date(db, yesterday)
            return {
                "today": {"refresh": today_refresh, "settle": today_settle},
                "yesterday": {"refresh": yest_refresh, "settle": yest_settle},
            }
        except Exception as e:
            logger.warning("[fixtures-refresh] failed: %s", e)
            return {"skipped": True, "reason": str(e)[:200]}
    tasks.append(asyncio.create_task(_interval_loop(
        "fixtures-today-refresh@every-3min", 3 * 60, fixtures_today_refresh_job,
    )))

    # Iter 270 — Fast live-only refresh.  Two loops:
    #   - Every 20 s → `/fixtures?live=all` (1 API call).  Ensures the
    #     GOLD schedule live pill (minute + score) can never look stuck
    #     for more than 20 seconds.
    #   - Every 3 min → same call + STALE reconcile.  Batch-fetches
    #     final status for any fixture stranded in a live-status
    #     because the game ended (see Iter 270b).
    async def fixtures_live_tick_job():
        api_key = os.environ.get("RAPIDAPI_KEY") or os.environ.get("API_FOOTBALL_KEY")
        if not api_key:
            return {"skipped": True, "reason": "no API key"}
        try:
            from fixtures_sync import refresh_live_only
            return await refresh_live_only(db, api_key, reconcile_stale=False)
        except Exception as e:
            return {"skipped": True, "reason": str(e)[:200]}
    tasks.append(asyncio.create_task(_interval_loop(
        "fixtures-live-tick@every-20s", 20, fixtures_live_tick_job,
    )))

    async def fixtures_live_reconcile_job():
        api_key = os.environ.get("RAPIDAPI_KEY") or os.environ.get("API_FOOTBALL_KEY")
        if not api_key:
            return {"skipped": True, "reason": "no API key"}
        try:
            from fixtures_sync import refresh_live_only
            return await refresh_live_only(db, api_key, reconcile_stale=True)
        except Exception as e:
            return {"skipped": True, "reason": str(e)[:200]}
    tasks.append(asyncio.create_task(_interval_loop(
        "fixtures-live-reconcile@every-3min", 3 * 60, fixtures_live_reconcile_job,
    )))

    # Iter 145an — Startup-immediate kick of the refresh+settle job so a
    # fresh boot (or redeploy) doesn't leave users staring at stale
    # PENDING badges until the first interval tick lands 3 min later.
    async def _startup_kick_refresh_settle():
        try:
            await asyncio.sleep(5)  # let the rest of the boot settle
            res = await fixtures_today_refresh_job()
            logger.info("[startup] fixtures+settle kick result: %s", str(res)[:300])
        except Exception as e:
            logger.warning("[startup] refresh+settle kick failed: %s", e)
    tasks.append(asyncio.create_task(_startup_kick_refresh_settle()))

    # Iter 220 — Progressive Daily Auto-Betting Strategy.
    #
    #   * `strategy-executor@14:00 UTC` walks every opted-in user
    #     (`enabled=true && auto_place=true`), builds a 1-N leg parlay
    #     from today's Double Chance + Halftime slates, and fires it via
    #     the live Betway automation.
    #
    #   * `strategy-settler@every-30min` joins `betway_bets` against the
    #     existing `prediction_results.results[]` store and writes
    #     `settlement.verdict`/`payout` back into both `betway_bets` AND
    #     the originating `progressive_strategy_runs` row so the weekly
    #     ROI roll-up has real numbers.
    async def strategy_executor_job():
        try:
            from progressive_strategy import run_strategy_for_all_users
            return await run_strategy_for_all_users(db)
        except Exception as e:
            logger.warning("[strategy-executor] failed: %s", e)
            return {"skipped": True, "reason": str(e)[:200]}

    tasks.append(asyncio.create_task(_daily_loop(
        "strategy-executor@14:00 UTC", 14, 0, strategy_executor_job,
    )))

    async def strategy_settler_job():
        try:
            from strategy_settler import settle_betway_and_strategy
            return await settle_betway_and_strategy(db, lookback_days=14, max_per_run=100)
        except Exception as e:
            logger.warning("[strategy-settler] failed: %s", e)
            return {"skipped": True, "reason": str(e)[:200]}

    tasks.append(asyncio.create_task(_interval_loop(
        "strategy-settler@every-30min", 30 * 60, strategy_settler_job,
    )))

    return tasks


def get_status() -> Dict[str, Any]:
    """Snapshot of all cron jobs with computed countdowns."""
    now = datetime.now(timezone.utc)
    jobs = []
    for name, s in JOB_STATE.items():
        next_run_at = s.get("next_run_at")
        seconds_until = None
        if next_run_at:
            try:
                nra = datetime.fromisoformat(next_run_at)
                seconds_until = max(0, int((nra - now).total_seconds()))
            except Exception:
                pass
        jobs.append({**s, "seconds_until_next_run": seconds_until})
    return {"now_utc": now.isoformat(), "jobs": jobs}
