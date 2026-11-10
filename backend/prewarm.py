"""
Deploy-time Prewarm (Iter 91 #3)
================================

Pre-loads expensive in-memory state on cold deploy so the first
real user request doesn't pay the warm-up tax:

1. **Fixtures sync** — 7 days of upcoming fixtures into `db.matches`.
2. **Betway availability cache** — scrape map of {league: cards[]}.
3. **Loss analyzer / shrink rules** — global + per-league.
4. **Trust score cache** — bucket / league hit-rate matrices.
5. **Prediction compile** — top15 for today + tomorrow (in background).
6. **Slip-learning admit rules** — last 60 days aggregated.

Each step is wrapped in try/except so a failing upstream (e.g.
API-Sports rate-limit) doesn't abort the rest of the prewarm.
Returns a structured per-step report with timings.

Hit endpoint: `POST /api/admin/prewarm`
Also auto-fires on backend startup via `prewarm_on_startup()`.
"""

import asyncio
import logging
import time
from typing import Any, Dict, List

logger = logging.getLogger(__name__)


async def _step(name: str, coro) -> Dict[str, Any]:
    """Run a coroutine, time it, and capture any exception into the report."""
    t0 = time.perf_counter()
    try:
        result = await coro
        elapsed_ms = round((time.perf_counter() - t0) * 1000)
        logger.info(f"[prewarm] {name}: ok ({elapsed_ms}ms)")
        # Strip non-serialisable items if any
        return {
            "step": name,
            "ok": True,
            "elapsed_ms": elapsed_ms,
            "result": result if (result is None or isinstance(result, (int, float, str, bool, dict, list))) else str(result),
        }
    except Exception as e:
        elapsed_ms = round((time.perf_counter() - t0) * 1000)
        logger.warning(f"[prewarm] {name}: failed after {elapsed_ms}ms — {e}")
        return {
            "step": name,
            "ok": False,
            "elapsed_ms": elapsed_ms,
            "error": str(e)[:200],
        }


async def run_prewarm(
    db,
    api_football_key: str,
    *,
    fast: bool = False,
) -> Dict[str, Any]:
    """
    Walk the prewarm steps.  Set `fast=True` to skip the long-running
    fixtures-sync (used when called shortly after the cron-driven sync
    has already run).

    Returns: { steps: [...], total_ms, ok_count, fail_count }.
    """
    steps: List[Dict[str, Any]] = []
    t_start = time.perf_counter()

    # 1. Fixtures sync (7 days) — heavy, ~5-15s.  Skip in fast mode.
    if not fast and api_football_key:
        from fixtures_sync import sync_fixtures
        steps.append(await _step("fixtures_sync_7d", sync_fixtures(db, api_football_key, days=7)))

    # 2. Betway availability cache refresh.
    try:
        # 2026-11 — never run the Betway scraper on the API event loop:
        # hand it to the background refresh worker and return at once.
        from betway_availability import trigger_background_refresh

        async def _queue_betway_refresh():
            return trigger_background_refresh("prewarm")

        steps.append(await _step("betway_cache", _queue_betway_refresh()))
    except Exception as e:
        logger.debug(f"[prewarm] betway_cache skipped: {e}")

    # 3. Loss analyzer rebuild (global + per-league shrink rules).
    try:
        from loss_analyzer import analyze_losses, load_active_filters
        steps.append(await _step("loss_analyzer", analyze_losses(db)))
        await load_active_filters(db)  # refresh in-mem filters
    except Exception as e:
        logger.debug(f"[prewarm] loss_analyzer skipped: {e}")

    # 4. Trust score cache prime.
    try:
        from trust_score import prime_trust_cache
        steps.append(await _step("trust_score_cache", prime_trust_cache(db)))
    except Exception as e:
        logger.debug(f"[prewarm] trust_score_cache skipped: {e}")

    # 5. Slip-learning admit rules (just touch — they re-build each
    # compile, but warm the join now).
    try:
        from slip_learning import build_slip_admit_rules
        rules = await build_slip_admit_rules(db)
        steps.append({
            "step": "slip_learning_rules",
            "ok": True,
            "elapsed_ms": 0,
            "result": {"rules_count": len(rules)},
        })
    except Exception as e:
        steps.append({"step": "slip_learning_rules", "ok": False, "error": str(e)[:200]})

    # 6. Prediction compile for today + tomorrow — fire-and-forget so
    # the prewarm endpoint returns fast.  The compile populates
    # db.prediction_cache so the first real `/api/predictions/top15`
    # call is sub-second.
    try:
        from server import _compile_top_predictions_background  # type: ignore
        asyncio.create_task(_compile_top_predictions_background("today", "today"))
        asyncio.create_task(_compile_top_predictions_background("tomorrow", "tomorrow"))
        steps.append({
            "step": "prediction_compile_today_tomorrow",
            "ok": True,
            "elapsed_ms": 0,
            "result": "background_started",
        })
    except Exception as e:
        steps.append({"step": "prediction_compile_today_tomorrow", "ok": False, "error": str(e)[:200]})

    total_ms = round((time.perf_counter() - t_start) * 1000)
    ok_count = sum(1 for s in steps if s.get("ok"))
    fail_count = len(steps) - ok_count
    return {
        "steps": steps,
        "total_ms": total_ms,
        "ok_count": ok_count,
        "fail_count": fail_count,
        "fast": fast,
    }


async def prewarm_on_startup(db, api_football_key: str) -> None:
    """
    Auto-fired on backend startup.  Uses `fast=True` because the
    existing `startup_sync_fixtures` already runs `sync_fixtures` —
    duplicating it would just waste API quota.

    Errors are swallowed; this is best-effort warmup, not a gate.
    """
    try:
        report = await run_prewarm(db, api_football_key, fast=True)
        logger.info(
            f"[prewarm] startup complete in {report['total_ms']}ms · "
            f"{report['ok_count']} ok · {report['fail_count']} failed"
        )
    except Exception as e:
        logger.warning(f"[prewarm] startup hook failed: {e}")
