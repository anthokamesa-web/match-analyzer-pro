"""
Iter 249 — Admin routes for the Ensemble engine.

Mounted at /api/admin/ensemble/*.  Every route requires an admin bearer
(injected via the factory below).  server.py owns the Motor db handle
and the `_get_current_admin` dep — this module receives them via
`build_ensemble_admin_router()`.
"""
from __future__ import annotations

import logging
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Query

logger = logging.getLogger("ensemble_admin")


def build_ensemble_admin_router(db, engine, ratings, weights, store, admin_dep):
    router = APIRouter(prefix="/api/admin/ensemble", tags=["ensemble-admin"])

    @router.get("/status")
    async def status(_admin=Depends(admin_dep)):
        """Health snapshot — feature flag, ELO counts, weight table sizes, drift alerts."""
        cfg = await db["system_config"].find_one({"_id": "ensemble.engine.enabled"})
        enabled = bool((cfg or {}).get("value", False))
        n_ratings = await db["team_ratings"].estimated_document_count()
        n_weights = await db["league_weights"].estimated_document_count()
        n_features = await db["match_features"].estimated_document_count()
        from drift_detector import scan_drift
        drift = await scan_drift(db)
        return {
            "enabled": enabled,
            "team_ratings_count": n_ratings,
            "league_weights_count": n_weights,
            "match_features_count": n_features,
            "drift": drift,
            "engine": "adaptive_ensemble_v1",
        }

    @router.post("/enable")
    async def enable(_admin=Depends(admin_dep)):
        await db["system_config"].update_one(
            {"_id": "ensemble.engine.enabled"},
            {"$set": {"value": True}}, upsert=True,
        )
        return {"enabled": True}

    @router.post("/disable")
    async def disable(_admin=Depends(admin_dep)):
        await db["system_config"].update_one(
            {"_id": "ensemble.engine.enabled"},
            {"$set": {"value": False}}, upsert=True,
        )
        return {"enabled": False}

    @router.get("/ratings/top")
    async def ratings_top(
        league_id: Optional[int] = Query(None),
        limit: int = Query(25, ge=1, le=100),
        _admin=Depends(admin_dep),
    ):
        return {"top": await ratings.top_n(league_id=league_id, limit=limit)}

    @router.get("/weights")
    async def weights_snapshot(_admin=Depends(admin_dep)):
        return await weights.snapshot_all()

    @router.get("/backtest")
    async def backtest(
        limit: int = Query(300, ge=10, le=2000),
        league_id: Optional[int] = Query(None),
        _admin=Depends(admin_dep),
    ):
        from backtest_harness import run_backtest
        return await run_backtest(db, limit=limit, league_id=league_id)

    @router.get("/drift")
    async def drift_scan(_admin=Depends(admin_dep)):
        from drift_detector import scan_drift
        return await scan_drift(db)

    @router.get("/features/coverage")
    async def feature_coverage(_admin=Depends(admin_dep)):
        return await store.coverage()

    @router.post("/features/hydrate/{fixture_id}")
    async def hydrate_fixture(fixture_id: int, _admin=Depends(admin_dep)):
        """
        Combined BetsAPI + API-Sports hydration for a single fixture.
        Fire-and-return: writes what each provider serves, returns the
        merged coverage snapshot.
        """
        from apisports_feature_collector import CombinedFeatureHydrator
        hydrator = CombinedFeatureHydrator(db)
        return await hydrator.hydrate_fixture(int(fixture_id))

    @router.post("/features/hydrate-batch")
    async def hydrate_batch(
        limit: int = Query(20, ge=1, le=100),
        upcoming_only: bool = Query(True),
        _admin=Depends(admin_dep),
    ):
        """
        Batch-hydrate the next `limit` upcoming fixtures.  Rate-limit
        aware — dies gracefully if API-Sports 429s.
        """
        from apisports_feature_collector import CombinedFeatureHydrator
        hydrator = CombinedFeatureHydrator(db)
        # Match either the nested status shape (`status.short == "NS"`)
        # or the top-level shape (`status == "NS"`).  The `matches`
        # collection has evolved over time; both live in the wild.
        q = ({"$or": [
            {"status.short": "NS"},
            {"status": "NS"},
            {"status.short": {"$in": ["NS", "TBD"]}},
        ]} if upcoming_only else {})
        cursor = db["matches"].find(q).sort("date", 1).limit(int(limit))
        results = []
        async for m in cursor:
            fid = m.get("fixture_id")
            if not fid:
                continue
            res = await hydrator.hydrate_fixture(int(fid))
            results.append({
                "fixture_id": fid,
                "coverage_pct": res.get("schema_coverage_pct"),
                "keys_filled": res.get("total_keys_filled"),
            })
        return {
            "processed": len(results),
            "results": results,
        }

    @router.get("/preview/{fixture_id}")
    async def preview(fixture_id: int, _admin=Depends(admin_dep)):
        m = await db["matches"].find_one({"fixture_id": int(fixture_id)})
        if not m:
            raise HTTPException(status_code=404, detail="fixture not found in matches collection")
        home = (m.get("home_team") or {})
        away = (m.get("away_team") or {})
        xg = ((m.get("predictions") or {}).get("xg") or {})
        result = await engine.predict(
            league_id=(m.get("league") or {}).get("id"),
            home_team_id=int(home.get("id") or 0),
            away_team_id=int(away.get("id") or 0),
            home_xg=xg.get("home_xg"),
            away_xg=xg.get("away_xg"),
            rule_probs_1x2=None,
            odds=(m.get("predictions") or {}).get("odds"),
        )
        return {
            "fixture_id": fixture_id,
            "teams": {"home": home.get("name"), "away": away.get("name")},
            "ensemble": result,
        }

    return router
