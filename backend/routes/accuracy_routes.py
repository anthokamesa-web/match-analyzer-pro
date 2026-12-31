"""
Accuracy routes — wraps accuracy_tracker functions.
"""
import logging
from typing import Any, Dict, Optional
from hidden_picks import mongo_row_filter as hidden_row_filter
from fastapi import APIRouter, BackgroundTasks, HTTPException

from accuracy_tracker import (
    update_results_for_finished_matches,
    get_accuracy_summary,
    get_track_record,
)

logger = logging.getLogger(__name__)


def build_accuracy_router(db, api_key: str) -> APIRouter:
    router = APIRouter(prefix="/accuracy", tags=["accuracy"])

    @router.get("/stats")
    async def stats():
        """Real historical accuracy summary."""
        return await get_accuracy_summary(db)

    @router.get("/track_record")
    async def track_record(days: int = 30):
        """Public rolling N-day track record (default 30 days)."""
        if days < 1 or days > 365:
            raise HTTPException(status_code=400, detail="days must be 1..365")
        return await get_track_record(db, days=days)

    @router.get("/settle/history")
    async def settle_history(limit: int = 7):
        """Recent settle runs + how many fixtures are ready to grade right now."""
        from datetime import datetime, timezone, timedelta

        # Recent runs (newest first)
        runs = await db.settle_history.find({}, {"_id": 0}).sort("run_at", -1).limit(max(1, min(limit, 50))).to_list(None)

        # Ready-to-grade preview: predicted fixtures whose kickoff was >110 min ago
        # but have no prediction_results entry yet.
        now = datetime.now(timezone.utc)
        cutoff_kickoff = now - timedelta(minutes=110)
        cutoff_old = now - timedelta(hours=72)

        # Pull recent prediction fixtures
        pipeline = [
            {"$match": {"generated_at": {"$gte": cutoff_old.isoformat()}}},
            {"$group": {"_id": "$fixture_id"}},
            {"$limit": 500},
        ]
        recent_fids = [d["_id"] async for d in db.predictions.aggregate(pipeline) if d.get("_id")]

        ready_to_grade = 0
        if recent_fids:
            # Fixtures whose kickoff is past + we have a match record + not yet in prediction_results
            already_settled = set()
            async for doc in db.prediction_results.find({"fixture_id": {"$in": recent_fids}}, {"_id": 0, "fixture_id": 1}):
                already_settled.add(doc["fixture_id"])

            # Match docs to compare kickoff time
            async for m in db.matches.find(
                {"fixture_id": {"$in": recent_fids}, "date": {"$lte": cutoff_kickoff.isoformat()}},
                {"_id": 0, "fixture_id": 1},
            ):
                if m["fixture_id"] not in already_settled:
                    ready_to_grade += 1

        return {
            "runs": runs,
            "ready_to_grade": ready_to_grade,
            "now_utc": now.isoformat(),
        }

    @router.post("/settle")
    async def settle(
        background_tasks: BackgroundTasks,
        lookback_hours: int = 48,
        sync: bool = False,
    ):
        """Walk finished fixtures we predicted; record outcomes.

        - sync=false (default): schedule in background, return immediately.
        - sync=true: run inline and return the actual settle summary so the UI
          can surface real numbers (settled / failed / skipped).
        """
        if not api_key:
            raise HTTPException(status_code=400, detail="RAPIDAPI_KEY not configured")

        if sync:
            try:
                result = await update_results_for_finished_matches(
                    db, api_key, lookback_hours=lookback_hours
                )
                return {"success": True, "mode": "sync", **result}
            except Exception as e:
                logger.error(f"Accuracy settle failed: {e}")
                raise HTTPException(status_code=500, detail=str(e))

        async def _job():
            try:
                await update_results_for_finished_matches(
                    db, api_key, lookback_hours=lookback_hours
                )
            except Exception as e:
                logger.error(f"Accuracy settle failed: {e}")

        background_tasks.add_task(_job)
        return {"success": True, "mode": "background", "message": "Settlement scheduled in background"}

    @router.get("/by_league")
    async def accuracy_by_league(
        days: int = 30,
        min_samples: int = 5,
        limit: int = 500,
        include_hidden: bool = False,
        include_baseline: bool = False,
    ):
        """Per-league accuracy over the last `days` settled days.

        Pass `days=0` for the ALL-TIME window (no date cutoff) — used by
        the "All time" tab so operators can compare a league's genuine
        long-run performance rather than an arbitrary 180-day slice.

        Iter 68 — By default, only rows from NDAKUBET's own live
        predictions are aggregated.  Rows created by the historical
        seasons backfill (`origin == "historical_backfill"`) represent
        market base rates (how often each outcome happens regardless of
        any predictor) and would DISTORT the by-league display average.
        Pass `include_baseline=true` to fold them in — the Top 20 Elite
        selector always uses the full corpus internally.
        """
        from datetime import datetime, timezone, timedelta
        # Iter 67 — allow days=0 to mean "all-time" (no cutoff).
        base_filter: Dict[str, Any] = {}
        if not include_baseline:
            base_filter["origin"] = {"$ne": "historical_backfill"}

        if days == 0:
            base_filter["results"] = {"$exists": True, "$ne": []}
            match_stage = {"$match": base_filter}
        else:
            if days < 1 or days > 3650:
                raise HTTPException(status_code=400, detail="days must be 0 (all-time), or 1..3650")
            cutoff = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat()
            base_filter["settled_at"] = {"$gte": cutoff}
            match_stage = {"$match": base_filter}

        # Iter 145bk — Pull hidden-league set once per request.
        hidden_cfg = await db.system_config.find_one(
            {"_id": "hidden_leagues"}, {"_id": 0},
        ) or {}
        hidden_set = {
            (h.get("league_name"), h.get("country") or "")
            for h in (hidden_cfg.get("entries") or [])
        }

        pipeline = [
            match_stage,
            {"$unwind": "$results"}, {"$match": hidden_row_filter()},
            {"$match": {
                "results.outcome": {"$in": [True, False]},
                "results.league_name": {"$ne": None, "$nin": ["", "Unknown"]},
            }},
            {"$group": {
                "_id": {
                    "league": "$results.league_name",
                    "country": {"$ifNull": ["$results.country", ""]},
                    "market": "$results.market_type",
                },
                "total": {"$sum": 1},
                "correct": {"$sum": {"$cond": ["$results.outcome", 1, 0]}},
                "last_settled_at": {"$max": "$settled_at"},
            }},
        ]

        rows = await db.prediction_results.aggregate(pipeline).to_list(None)
        by_league: dict = {}
        for r in rows:
            league = r["_id"]["league"]
            country = r["_id"].get("country") or ""
            market = r["_id"]["market"]
            key = (league, country)
            entry = by_league.setdefault(key, {
                "league_name": league,
                "country": country,
                "total": 0,
                "correct": 0,
                "last_settled_at": None,
                "by_market": {},
            })
            entry["total"] += r["total"]
            entry["correct"] += r["correct"]
            entry["by_market"][market] = {
                "total": r["total"],
                "correct": r["correct"],
                "accuracy_pct": round(r["correct"] / r["total"] * 100, 1) if r["total"] else 0.0,
            }
            ls = r.get("last_settled_at")
            if ls and (entry["last_settled_at"] is None or ls > entry["last_settled_at"]):
                entry["last_settled_at"] = ls

        leagues = []
        for v in by_league.values():
            if v["total"] < min_samples:
                continue
            # Iter 145bk — Skip hidden leagues unless asked to include them.
            league_key = (v["league_name"], v.get("country") or "")
            is_hidden = league_key in hidden_set
            if is_hidden and not include_hidden:
                continue
            v["accuracy_pct"] = round(v["correct"] / v["total"] * 100, 1) if v["total"] else 0.0
            v["hidden"] = is_hidden
            leagues.append(v)
        leagues.sort(key=lambda x: (-x["accuracy_pct"], -x["total"]))
        return {
            "days": days,
            "min_samples": min_samples,
            "league_count": len(leagues),
            "hidden_count": len(hidden_set),
            "leagues": leagues[:max(1, min(limit, 500))],
        }

    @router.get("/loss_insights")
    async def loss_insights_read():
        """Read the latest loss-analyzer insights doc (public — strictly
        analytical, no PII).  Used by the Accuracy page and by admins
        to audit which slices of the prediction surface are systemically
        biased."""
        doc = await db.loss_insights.find_one({"_id": "latest"}, {"_id": 0}) or {}
        return doc

    @router.get("/streaks")
    async def accuracy_streaks(
        baseline_days: int = 30,
        window_days: int = 7,
        top_n: int = 3,
        min_recent_samples: int = 8,
    ):
        """Iter 145i — Hot/Cold streak highlight strip.

        For every league with ≥`min_recent_samples` settled markets in
        the recent window, compute (recent_hit_rate − baseline_hit_rate)
        in percentage points.  Return the top-`top_n` upward movers
        ("hot") and the top-`top_n` downward movers ("cold").

        Mirrors the analytics drift-detection pipeline but on the
        user-facing accuracy page so visitors see what's actually
        working RIGHT NOW.
        """
        from datetime import datetime, timezone, timedelta
        if baseline_days < window_days or baseline_days > 365:
            raise HTTPException(
                status_code=400,
                detail="baseline_days must be >= window_days and <= 365",
            )
        if window_days < 1 or window_days > 60:
            raise HTTPException(status_code=400, detail="window_days must be 1..60")
        if top_n < 1 or top_n > 10:
            raise HTTPException(status_code=400, detail="top_n must be 1..10")

        now = datetime.now(timezone.utc)
        baseline_cutoff = (now - timedelta(days=baseline_days)).isoformat()
        recent_cutoff = (now - timedelta(days=window_days)).isoformat()

        # Baseline aggregate (full window).
        baseline_pipeline = [
            {"$match": {"settled_at": {"$gte": baseline_cutoff}}},
            {"$unwind": "$results"}, {"$match": hidden_row_filter()},
            {"$match": {
                "results.outcome": {"$in": [True, False]},
                "results.league_name": {"$ne": None, "$nin": ["", "Unknown"]},
            }},
            {"$group": {
                "_id": {
                    "league": "$results.league_name",
                    "country": {"$ifNull": ["$results.country", ""]},
                },
                "total": {"$sum": 1},
                "correct": {"$sum": {"$cond": ["$results.outcome", 1, 0]}},
                "league_id": {"$first": "$league_id"},
            }},
        ]

        # Recent aggregate (last `window_days`).
        recent_pipeline = [
            {"$match": {"settled_at": {"$gte": recent_cutoff}}},
            {"$unwind": "$results"}, {"$match": hidden_row_filter()},
            {"$match": {
                "results.outcome": {"$in": [True, False]},
                "results.league_name": {"$ne": None, "$nin": ["", "Unknown"]},
            }},
            {"$group": {
                "_id": {
                    "league": "$results.league_name",
                    "country": {"$ifNull": ["$results.country", ""]},
                },
                "total": {"$sum": 1},
                "correct": {"$sum": {"$cond": ["$results.outcome", 1, 0]}},
            }},
        ]

        baseline_rows = await db.prediction_results.aggregate(baseline_pipeline).to_list(None)
        recent_rows = await db.prediction_results.aggregate(recent_pipeline).to_list(None)

        baseline_by_key = {}
        for r in baseline_rows:
            key = (r["_id"]["league"], r["_id"].get("country") or "")
            tot = r["total"]
            cor = r["correct"]
            baseline_by_key[key] = {
                "total": tot,
                "correct": cor,
                "hit_rate": (cor * 100.0 / tot) if tot else 0.0,
                "league_id": r.get("league_id"),
            }

        movers = []
        for r in recent_rows:
            key = (r["_id"]["league"], r["_id"].get("country") or "")
            recent_total = r["total"]
            if recent_total < min_recent_samples:
                continue
            recent_hr = r["correct"] * 100.0 / recent_total if recent_total else 0.0
            base = baseline_by_key.get(key)
            if not base or base["total"] < min_recent_samples * 2:
                # Need a stable enough baseline to compare against.
                continue
            drift = recent_hr - base["hit_rate"]
            movers.append({
                "league_name": key[0],
                "country": key[1] or None,
                "league_id": base.get("league_id"),
                "baseline_hit_rate": round(base["hit_rate"], 1),
                "recent_hit_rate": round(recent_hr, 1),
                "drift_pp": round(drift, 1),
                "recent_settled": recent_total,
                "baseline_settled": base["total"],
            })

        # Sort: hottest first (biggest positive drift), coldest first
        # (most negative).  Tie-break on volume so high-sample leagues
        # outrank tiny noise samples.
        hot = sorted(
            movers, key=lambda x: (-x["drift_pp"], -x["recent_settled"]),
        )[:top_n]
        cold = sorted(
            movers, key=lambda x: (x["drift_pp"], -x["recent_settled"]),
        )[:top_n]

        return {
            "baseline_days": baseline_days,
            "window_days": window_days,
            "min_recent_samples": min_recent_samples,
            "movers_considered": len(movers),
            "hot": [m for m in hot if m["drift_pp"] > 0],
            "cold": [m for m in cold if m["drift_pp"] < 0],
        }

    @router.post("/loss_insights/rebuild")
    async def loss_insights_rebuild(lookback_days: int = 90):
        """Manual trigger for the loss-analyzer (cron runs nightly)."""
        from loss_analyzer import analyze_losses, load_active_filters
        out = await analyze_losses(db, lookback_days=lookback_days)
        await load_active_filters(db)
        return {"ok": True, "summary": out.get("summary")}

    @router.get("/calibration")
    async def calibration_view(league: Optional[str] = None):
        """Per-(market, league) historical hit rates by confidence bucket.

        - `league` query param filters to a specific league (or `_GLOBAL_`).
        - When omitted, returns ONLY the global rows so the UI starts simple.
        """
        from calibration import GLOBAL_KEY
        league_filter = league or GLOBAL_KEY
        rows = await db.market_calibration.find(
            {"league_name": league_filter}, {"_id": 0}
        ).sort([("market_type", 1), ("bucket_low", 1)]).to_list(None)

        by_market: dict = {}
        for r in rows:
            by_market.setdefault(r["market_type"], []).append(r)

        # Also list available leagues so the UI can build a dropdown
        leagues = sorted({
            r["league_name"]
            async for r in db.market_calibration.find({}, {"_id": 0, "league_name": 1})
            if r.get("league_name") and r["league_name"] != GLOBAL_KEY
        })
        return {
            "league": league_filter,
            "available_leagues": leagues,
            "by_market": by_market,
            "row_count": len(rows),
        }

    @router.get("/calibration/team")
    async def calibration_team(
        team: Optional[str] = None,
        market_type: Optional[str] = None,
        min_samples: int = 3,
        limit: int = 100,
    ):
        """Per-team calibration table (Iter 42).

        - `team` — case-insensitive exact match on the canonical team name.
          When omitted, returns the top `limit` rows ordered by sample count.
        - `market_type` — optionally filter to one market (e.g.
          `Both Teams to Score (BTTS)`).  Pass `_ANY_` for the
          cross-market summary row.
        - `min_samples` — drop rows below this volume (default 3).
        """
        q: dict = {"samples": {"$gte": max(1, min_samples)}}
        if team:
            q["team_norm"] = team.strip().lower()
        if market_type:
            q["market_type"] = market_type
        rows = await db.team_market_calibration.find(q, {"_id": 0}) \
            .sort([("samples", -1), ("delta_pp", 1)]) \
            .limit(max(1, min(limit, 500))) \
            .to_list(None)

        # Summary across rows
        total = len(rows)
        avg_delta = (
            round(sum(r.get("delta_pp", 0) for r in rows) / total, 1)
            if total else 0.0
        )
        return {
            "team": team,
            "market_type": market_type,
            "min_samples": min_samples,
            "row_count": total,
            "avg_delta_pp": avg_delta,
            "rows": rows,
        }

    # ── Iter 77 — Per-league veto for BTTS Yes + HT BTTS Yes ───────
    @router.get("/yes_side_veto")
    async def yes_side_veto():
        """Return the current auto-computed (market, league) pairs whose
        Yes-side live hit rate is below the veto threshold.  New picks
        for these pairs are dropped by `generate_professional_prediction`.

        Thresholds (Iter 77):
          * HT BTTS Yes    → veto when historical hit rate <30% and n>=15
          * BTTS Yes       → veto when historical hit rate <40% and n>=20
        """
        from market_league_veto import get_veto_detail
        return await get_veto_detail(db)

    @router.post("/yes_side_veto/refresh")
    async def yes_side_veto_refresh():
        """Force-recompute the veto list from live picks.  Useful after
        a big surge of new outcomes settles (e.g. after a busy weekend)."""
        from market_league_veto import _refresh_cache
        await _refresh_cache(db)
        from market_league_veto import get_veto_detail
        return await get_veto_detail(db)

    return router
