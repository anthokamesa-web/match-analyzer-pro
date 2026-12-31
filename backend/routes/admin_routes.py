"""Admin-only routes — health dashboard at `/api/admin/health`.

Aggregates live diagnostic state from:
  - `auto_repair.WATCHDOG_STATE` (last-run, actions, totals)
  - `cron_jobs.get_status()` (next-run countdowns per job)
  - `betway_availability.cache_status()` (age, league count, refreshing flag)
  - `prediction_cache` (row counts, oldest/newest compiled_at, stuck rows)
  - `watchdog_history` (last 24h heal actions, bucketed hourly)

Also exposes one-shot admin actions:
  - `POST /admin/fixtures/sync` — manually trigger fixtures sync +
    clear prediction cache.  Required to bootstrap fresh production
    deployments where the daily 00:30 UTC cron hasn't fired yet.

Gated by `is_admin=True` on the resolved user (see `auth.build_admin_dep`).
"""
from __future__ import annotations

import logging
import os
import time
from datetime import datetime, timezone, timedelta
from typing import Any, Dict, List

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from typing import Optional


# Iter 209d — body schema for the per-market enable/disable admin toggle.
class _ToggleBody(BaseModel):
    engine: str
    market_type: str
    reason: Optional[str] = None


class _HiddenPickBody(BaseModel):
    hidden: bool

from auth import build_admin_dep

logger = logging.getLogger(__name__)


def _iso_to_ts(iso: str | None) -> float | None:
    if not iso:
        return None
    try:
        return datetime.fromisoformat(iso.replace("Z", "+00:00")).timestamp()
    except Exception:
        return None


async def _prediction_cache_summary(db) -> Dict[str, Any]:
    """Lightweight stats over the prediction_cache collection."""
    try:
        total = await db.prediction_cache.count_documents({})
        compiling = await db.prediction_cache.count_documents({"compiling": True})
        stuck = await db.prediction_cache.count_documents({
            "compiling": True,
            "predictions.0": {"$exists": True},
        })
        # Oldest + newest compiled_at
        cursor_old = db.prediction_cache.find(
            {"compiled_at": {"$exists": True}},
            {"_id": 0, "cache_key": 1, "compiled_at": 1, "predictions": 1},
        ).sort("compiled_at", 1).limit(1)
        cursor_new = db.prediction_cache.find(
            {"compiled_at": {"$exists": True}},
            {"_id": 0, "cache_key": 1, "compiled_at": 1, "predictions": 1},
        ).sort("compiled_at", -1).limit(1)
        oldest = await cursor_old.to_list(1)
        newest = await cursor_new.to_list(1)
        rows: List[Dict[str, Any]] = []
        all_rows = await db.prediction_cache.find(
            {}, {"_id": 0, "cache_key": 1, "compiled_at": 1, "compiling": 1, "predictions": 1}
        ).to_list(None)
        for r in all_rows:
            rows.append({
                "cache_key": r.get("cache_key"),
                "compiled_at": r.get("compiled_at"),
                "compiling": bool(r.get("compiling")),
                "prediction_count": len(r.get("predictions") or []),
            })
        return {
            "total_rows": total,
            "compiling_rows": compiling,
            "stuck_rows": stuck,
            "oldest_compiled_at": (oldest[0].get("compiled_at") if oldest else None),
            "newest_compiled_at": (newest[0].get("compiled_at") if newest else None),
            "rows": rows,
        }
    except Exception as e:
        logger.warning(f"prediction_cache_summary failed: {e}")
        return {"error": str(e)}


async def _watchdog_24h_history(db) -> Dict[str, Any]:
    """Bucket watchdog actions by hour over the last 24h."""
    try:
        cutoff_ts = int(time.time()) - 24 * 3600
        rows = await db.watchdog_history.find(
            {"ran_at_ts": {"$gte": cutoff_ts}},
            {"_id": 0},
        ).sort("ran_at_ts", 1).to_list(None)

        # Build 24 hour-aligned buckets ending at now (UTC)
        now_dt = datetime.now(timezone.utc).replace(minute=0, second=0, microsecond=0)
        buckets: List[Dict[str, Any]] = []
        bucket_index: Dict[int, int] = {}
        for h in range(23, -1, -1):
            start = now_dt - timedelta(hours=h)
            buckets.append({
                "hour_utc": start.isoformat(),
                "total_actions": 0,
                "by_kind": {},
            })
            bucket_index[int(start.timestamp())] = len(buckets) - 1

        action_totals: Dict[str, int] = {}
        for r in rows:
            ts = int(r.get("ran_at_ts") or 0)
            if not ts:
                continue
            hr_start = ts - (ts % 3600)
            idx = bucket_index.get(hr_start)
            actions = r.get("actions") or {}
            total = int(r.get("total_actions") or sum(actions.values()))
            for kind, n in actions.items():
                action_totals[kind] = action_totals.get(kind, 0) + int(n)
            if idx is None:
                continue
            buckets[idx]["total_actions"] += total
            for kind, n in actions.items():
                buckets[idx]["by_kind"][kind] = buckets[idx]["by_kind"].get(kind, 0) + int(n)

        return {
            "buckets": buckets,
            "totals_by_kind": action_totals,
            "tick_count": len(rows),
        }
    except Exception as e:
        logger.warning(f"watchdog_24h_history failed: {e}")
        return {"buckets": [], "totals_by_kind": {}, "tick_count": 0, "error": str(e)}


def build_admin_router(db) -> APIRouter:
    router = APIRouter(prefix="/admin", tags=["admin"])
    get_current_admin = build_admin_dep(db)

    @router.get("/health")
    async def admin_health(_admin=Depends(get_current_admin)) -> Dict[str, Any]:
        from auto_repair import WATCHDOG_STATE, WATCHDOG_INTERVAL_S
        from cron_jobs import get_status as cron_get_status
        from betway_availability import cache_status as betway_cache_status

        # Last successful settle: pull from cron_jobs settle@every-15m
        cron_snapshot = cron_get_status()
        last_settle_at = None
        last_settle_result = None
        for job in cron_snapshot.get("jobs", []):
            if job.get("name") == "settle@every-15m" and job.get("last_run_at"):
                last_settle_at = job.get("last_run_at")
                last_settle_result = job.get("last_result")
                break

        watchdog = {
            "last_run_at": WATCHDOG_STATE.get("last_run_at"),
            "actions_total": WATCHDOG_STATE.get("actions_total", 0),
            "actions_last_run": WATCHDOG_STATE.get("actions_last_run", {}),
            "running": bool(WATCHDOG_STATE.get("running")),
            "interval_s": WATCHDOG_INTERVAL_S,
        }
        last_wd_ts = _iso_to_ts(watchdog["last_run_at"])
        if last_wd_ts:
            watchdog["seconds_since_last_run"] = int(time.time() - last_wd_ts)

        prediction_cache = await _prediction_cache_summary(db)
        heal_history = await _watchdog_24h_history(db)
        betway = betway_cache_status()

        return {
            "now_utc": datetime.now(timezone.utc).isoformat(),
            "watchdog": watchdog,
            "cron": cron_snapshot,
            "betway_availability": betway,
            "prediction_cache": prediction_cache,
            "last_settle": {
                "ran_at": last_settle_at,
                "result": last_settle_result,
            },
            "heal_history_24h": heal_history,
        }

    @router.post("/fixtures/sync")
    async def admin_fixtures_sync(_admin=Depends(get_current_admin)) -> Dict[str, Any]:
        """One-shot manual fixtures sync + prediction-cache clear.

        Used to bootstrap fresh production deployments where the
        scheduled `fixtures-sync@00:30 UTC` cron hasn't run yet, or
        to force a refresh after an upstream API outage.
        """
        api_key = os.environ.get("RAPIDAPI_KEY", "")
        if not api_key:
            raise HTTPException(
                status_code=503,
                detail="RAPIDAPI_KEY env var not set on the backend.",
            )
        from fixtures_sync import sync_fixtures
        try:
            result = await sync_fixtures(db, api_key)
        except Exception as e:
            logger.exception("admin fixtures sync failed")
            raise HTTPException(status_code=500, detail=f"Sync failed: {e}")
        # Clear prediction cache so the next /predictions/top15 request
        # triggers a fresh compile against the newly synced fixtures.
        try:
            cleared = await db.prediction_cache.delete_many({})
            cleared_count = cleared.deleted_count
        except Exception:
            cleared_count = 0
        today_count = await db.matches.count_documents({"match_day": "today"})
        tomorrow_count = await db.matches.count_documents({"match_day": "tomorrow"})
        return {
            "ok": True,
            "sync_result": {
                "total_inserted": result.get("total_inserted"),
                "days_synced": result.get("days_synced"),
            },
            "fixtures_today": today_count,
            "fixtures_tomorrow": tomorrow_count,
            "prediction_cache_cleared": cleared_count,
        }

    @router.get("/upstream/diagnose")
    async def diagnose_upstream(_admin=Depends(get_current_admin)) -> Dict[str, Any]:
        """Admin-only diagnostic — probes API-Sports with the backend's
        current `RAPIDAPI_KEY` and returns the raw response status +
        the first error message + remaining-quota headers.  Used to
        figure out why a fresh production deployment isn't pulling
        fixtures (suspended account, wrong key, network, etc.) WITHOUT
        exposing the key itself."""
        import requests
        from datetime import datetime, timezone
        api_key = os.environ.get("RAPIDAPI_KEY", "")
        info: Dict[str, Any] = {
            "rapidapi_key_set": bool(api_key),
            "rapidapi_key_length": len(api_key) if api_key else 0,
            "rapidapi_key_prefix": (api_key[:4] + "…") if api_key else None,
            "now_utc": datetime.now(timezone.utc).isoformat(),
        }
        if not api_key:
            info["api_sports"] = {"status": "no_key"}
            return info
        date_str = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        try:
            r = requests.get(
                "https://v3.football.api-sports.io/fixtures",
                headers={"x-apisports-key": api_key},
                params={"date": date_str, "timezone": "UTC"},
                timeout=15,
            )
            data: Any = None
            try:
                data = r.json()
            except Exception:
                data = {"_raw": r.text[:500]}
            info["api_sports"] = {
                "http_status": r.status_code,
                "response_count": len((data or {}).get("response", []))
                    if isinstance(data, dict) else 0,
                "errors": (data or {}).get("errors")
                    if isinstance(data, dict) else None,
                "results": (data or {}).get("results")
                    if isinstance(data, dict) else None,
                "remaining_quota_header": r.headers.get("x-ratelimit-requests-remaining"),
                "limit_header": r.headers.get("x-ratelimit-requests-limit"),
            }
        except Exception as e:
            info["api_sports"] = {"error": str(e)}
        return info

    @router.post("/results/backfill-corners-cards")
    async def admin_backfill_corners_cards(
        max_fixtures: int = 200,
        _admin=Depends(get_current_admin),
    ) -> Dict[str, Any]:
        """Re-grade Corners + Cards markets on existing `prediction_results`
        rows where `outcome=None` (legacy data from before stats fetching
        was wired in).  Pulls fixture statistics from API-Sports for each
        candidate fixture and re-runs the per-market evaluator.
        """
        api_key = os.environ.get("RAPIDAPI_KEY", "")
        if not api_key:
            raise HTTPException(status_code=503, detail="RAPIDAPI_KEY env var not set")
        from accuracy_tracker import backfill_corners_cards
        try:
            result = await backfill_corners_cards(db, api_key, max_fixtures=max_fixtures)
        except Exception as e:
            logger.exception("corners/cards backfill failed")
            raise HTTPException(status_code=500, detail=f"Backfill failed: {e}")
        return {"ok": True, **result}

    @router.get("/calibration/status")
    async def calibration_status(_admin=Depends(get_current_admin)) -> Dict[str, Any]:
        """Self-learning calibration coverage report.  Surfaces:
        - total settled outcomes feeding calibration
        - per-market sample counts + hit rates (global)
        - per-team coverage size
        - calibration meta (which markets are flagged underperforming)
        - last successful settle timestamp
        Used by the admin dashboard to verify the platform is learning
        from real outcomes and to spot under-sampled markets."""
        from datetime import datetime, timezone, timedelta

        # Total settled fixtures + market outcomes
        settled_fixtures = await db.prediction_results.count_documents({})
        cal_rows = await db.market_calibration.count_documents({})
        team_cal_rows = await db.team_market_calibration.count_documents({})

        # Per-market: total samples + hit rate (global only)
        per_market: List[Dict[str, Any]] = []
        pipeline = [
            {"$group": {
                "_id": "$market_type",
                "samples": {"$sum": "$samples"},
                "hits": {"$sum": "$hits"},
                "buckets": {"$sum": 1},
            }},
            {"$sort": {"samples": -1}},
        ]
        async for r in db.market_calibration.aggregate(pipeline):
            samples = int(r.get("samples") or 0)
            hits = int(r.get("hits") or 0)
            hit_rate = round(100.0 * hits / samples, 1) if samples else None
            per_market.append({
                "market_type": r.get("_id"),
                "samples": samples,
                "hits": hits,
                "hit_rate_pct": hit_rate,
                "bucket_rows": int(r.get("buckets") or 0),
            })

        # Calibration meta — which markets are flagged underperforming
        meta_doc = await db.calibration_meta.find_one(
            {"_id": "latest"}, {"_id": 0}
        ) or {}

        # Last successful settle
        last_settle = await db.settle_history.find_one(
            {}, sort=[("run_at", -1)], projection={"_id": 0}
        ) or {}

        # 30-day trend (count of new settled fixtures per day)
        cutoff = (datetime.now(timezone.utc) - timedelta(days=30)).isoformat()
        timeline_pipeline = [
            {"$match": {"settled_at": {"$gte": cutoff}}},
            {"$group": {
                "_id": {"$substr": ["$settled_at", 0, 10]},
                "count": {"$sum": 1},
            }},
            {"$sort": {"_id": 1}},
        ]
        timeline = []
        async for r in db.prediction_results.aggregate(timeline_pipeline):
            timeline.append({"date": r["_id"], "settled": int(r["count"])})

        return {
            "settled_fixtures_total": settled_fixtures,
            "calibration_rows": cal_rows,
            "team_calibration_rows": team_cal_rows,
            "per_market": per_market,
            "underperforming_markets": meta_doc.get("underperforming_markets", []),
            "high_delta_markets": meta_doc.get("high_delta_markets", []),
            "high_delta_pairs": meta_doc.get("high_delta_pairs", []),
            "underperforming_pairs": meta_doc.get("underperforming_pairs", []),
            "rebuilt_at": meta_doc.get("rebuilt_at"),
            "last_settle": last_settle,
            "settled_30d_timeline": timeline,
            "now_utc": datetime.now(timezone.utc).isoformat(),
        }

    # ------------------------------------------------------------------
    # Iter 209d — Per-market enable/disable toggle (soft off).
    #
    # GET  /admin/market-settings           -> list all stored settings
    # POST /admin/market-settings/disable   -> disable {engine, market_type, reason}
    # POST /admin/market-settings/enable    -> re-enable {engine, market_type}
    # ------------------------------------------------------------------

    @router.get("/market-settings", dependencies=[Depends(get_current_admin)])
    async def admin_list_market_settings() -> Dict[str, Any]:
        from market_settings import list_settings
        settings = await list_settings(db)
        return {
            "settings": settings,
            "now_utc": datetime.now(timezone.utc).isoformat(),
        }

    @router.post("/market-settings/disable")
    async def admin_disable_market(
        body: _ToggleBody,
        admin=Depends(get_current_admin),
    ) -> Dict[str, Any]:
        from market_settings import set_market_enabled
        engine = body.engine.lower()
        if engine not in ("classic", "quantum"):
            raise HTTPException(400, "engine must be 'classic' or 'quantum'")
        if not body.market_type or not body.market_type.strip():
            raise HTTPException(400, "market_type is required")
        admin_email = getattr(admin, "email", None) if admin else None
        updated = await set_market_enabled(
            db,
            market_type=body.market_type.strip(),
            engine=engine,
            enabled=False,
            reason=body.reason,
            admin_email=admin_email,
        )
        return {"ok": True, "setting": updated}

    @router.post("/market-settings/enable")
    async def admin_enable_market(
        body: _ToggleBody,
        admin=Depends(get_current_admin),
    ) -> Dict[str, Any]:
        from market_settings import set_market_enabled
        engine = body.engine.lower()
        if engine not in ("classic", "quantum"):
            raise HTTPException(400, "engine must be 'classic' or 'quantum'")
        if not body.market_type or not body.market_type.strip():
            raise HTTPException(400, "market_type is required")
        admin_email = getattr(admin, "email", None) if admin else None
        updated = await set_market_enabled(
            db,
            market_type=body.market_type.strip(),
            engine=engine,
            enabled=True,
            admin_email=admin_email,
        )
        return {"ok": True, "setting": updated}

    # ── Hidden picks (platform-wide, hidden by default) ─────────────
    @router.get("/hidden-picks", dependencies=[Depends(get_current_admin)])
    async def admin_list_hidden_picks() -> Dict[str, Any]:
        from hidden_picks import list_settings as _hp_list
        return {"picks": await _hp_list(db)}

    @router.put("/hidden-picks/{key}")
    async def admin_set_hidden_pick(
        key: str,
        body: _HiddenPickBody,
        admin=Depends(get_current_admin),
    ) -> Dict[str, Any]:
        import asyncio as _asyncio
        from hidden_picks import set_hidden
        from accuracy_tracker import rebuild_accuracy_summary
        admin_email = admin.get("email") if isinstance(admin, dict) else getattr(admin, "email", None)
        try:
            picks = await set_hidden(db, key, body.hidden, admin_email)
        except ValueError:
            raise HTTPException(404, "Unknown pick")
        _asyncio.create_task(rebuild_accuracy_summary(db))
        return {"picks": picks}

    # ── Iter 275e — Betway catalog monitor endpoints ────────────────
    #
    # `/betway/catalog` returns the full effective league list: the
    # curated `BETWAY_KNOWN_LEAGUES` catalog plus the auto-discovered
    # extensions.  `/betway/catalog/sync` runs the discovery on demand
    # (in addition to the daily cron).

    @router.get("/betway/catalog", dependencies=[Depends(get_current_admin)])
    async def get_betway_catalog() -> Dict[str, Any]:
        from betway_league_catalog import BETWAY_KNOWN_LEAGUES

        # Curated catalog.
        catalog = [
            {"country": e.get("country"), "name": e.get("name"), "source": "catalog"}
            for e in BETWAY_KNOWN_LEAGUES
        ]
        # Auto-discovered extensions.
        extensions: List[Dict[str, Any]] = []
        async for doc in db.betway_league_extensions.find(
            {}, {"_id": 0, "country": 1, "name": 1, "slug": 1,
                 "first_seen_at": 1, "last_seen_at": 1, "source": 1},
        ).sort([("country", 1), ("name", 1)]):
            extensions.append({
                "country": doc.get("country"),
                "name": doc.get("name"),
                "slug": doc.get("slug"),
                "first_seen_at": (doc.get("first_seen_at").isoformat()
                                  if doc.get("first_seen_at") else None),
                "last_seen_at": (doc.get("last_seen_at").isoformat()
                                 if doc.get("last_seen_at") else None),
                "source": doc.get("source") or "auto-scrape",
            })

        by_country: Dict[str, int] = {}
        for e in catalog + extensions:
            c = e.get("country") or "Unknown"
            by_country[c] = by_country.get(c, 0) + 1
        return {
            "totals": {
                "catalog": len(catalog),
                "extensions": len(extensions),
                "combined": len(catalog) + len(extensions),
                "countries": len(by_country),
            },
            "by_country_count": dict(sorted(by_country.items())),
            "catalog": catalog,
            "extensions": extensions,
        }

    @router.post("/betway/catalog/sync", dependencies=[Depends(get_current_admin)])
    async def run_betway_catalog_sync() -> Dict[str, Any]:
        """On-demand Betway league discovery.  Same code path as the
        daily `betway-catalog-sync@every-24h` cron — safe to call
        repeatedly (idempotent, add-only)."""
        from betway_catalog_sync import sync_betway_catalog
        import betway_league_filter
        summary = await sync_betway_catalog(db)
        try:
            await betway_league_filter.refresh_extensions(force=True)
        except Exception:
            pass
        return summary

    return router
