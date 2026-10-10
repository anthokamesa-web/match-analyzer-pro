"""Quantum Engine routes — admin + comparison + status endpoints.

Mounted in server.py as a sub-router so the main file stays lean.
"""
from __future__ import annotations

from typing import Any, Dict, List, Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel


class EngineToggleBody(BaseModel):
    classic: Optional[bool] = None
    quantum: Optional[bool] = None


class HeadlineRoutingBody(BaseModel):
    routing: Dict[str, str]  # {market_type: "classic" | "quantum" | "best"}


class CompareBatchItem(BaseModel):
    fixture_id: int
    market_type: str
    prediction: Optional[str] = None  # classic's pick, used for void-detection


class CompareBatchBody(BaseModel):
    items: List[CompareBatchItem]


class HideLeagueBody(BaseModel):
    league_name: str
    country: Optional[str] = ""


def build_quantum_router(db, get_current_admin) -> APIRouter:
    router = APIRouter()

    # ---- ADMIN CONFIG ----
    @router.get("/admin/engines/config")
    async def get_config(current_user=Depends(get_current_admin)):
        from quantum_engine.engine_config import get_engine_config
        return await get_engine_config(db)

    @router.post("/admin/engines/toggle")
    async def toggle_engines(
        body: EngineToggleBody,
        current_user=Depends(get_current_admin),
    ):
        """Enable/disable the Classic or Quantum engine site-wide."""
        from quantum_engine.engine_config import update_engine_config
        engines: Dict[str, bool] = {}
        if body.classic is not None:
            engines["classic"] = bool(body.classic)
        if body.quantum is not None:
            engines["quantum"] = bool(body.quantum)
        if not engines:
            raise HTTPException(status_code=400, detail="Provide classic and/or quantum boolean.")
        return await update_engine_config(
            db, engines=engines, updated_by=current_user.get("email"),
        )

    @router.post("/admin/engines/headline-routing")
    async def set_headline_routing(
        body: HeadlineRoutingBody,
        current_user=Depends(get_current_admin),
    ):
        """Update per-market headline routing.  Keys are market types
        (e.g. 'Over/Under 2.5'), values are 'classic' | 'quantum' | 'best'."""
        from quantum_engine.engine_config import update_engine_config
        normalised: Dict[str, str] = {}
        for mt, eng in (body.routing or {}).items():
            if eng not in ("classic", "quantum", "best"):
                raise HTTPException(
                    status_code=400,
                    detail=f"Invalid engine '{eng}' for '{mt}'. Use classic|quantum|best.",
                )
            normalised[str(mt)] = eng
        return await update_engine_config(
            db, headline_routing=normalised, updated_by=current_user.get("email"),
        )

    # ---- COMPARISON ----
    @router.get("/match/{fixture_id}/compare-engines")
    async def compare(fixture_id: int):
        """Side-by-side comparison of Classic vs Quantum for one fixture."""
        from quantum_engine.comparison import compare_predictions
        from quantum_engine.auto_learning import build_market_performance_table

        classic = await db.predictions.find_one(
            {"fixture_id": int(fixture_id)},
            {"_id": 0, "markets": 1, "top_predictions": 1, "fixture_id": 1,
             "home_team": 1, "away_team": 1, "league_name": 1},
            sort=[("generated_at", -1)],
        )
        quantum = await db.quantum_predictions.find_one(
            {"fixture_id": int(fixture_id)},
            {"_id": 0},
            sort=[("generated_at", -1)],
        )
        if not classic and not quantum:
            raise HTTPException(status_code=404, detail="No predictions for this fixture.")
        classic_markets = (classic or {}).get("markets") or (classic or {}).get("top_predictions") or []
        quantum_markets = (quantum or {}).get("markets") or []

        # Rolling trust tables for both engines
        try:
            trust = {
                "classic": await build_market_performance_table(db, days=60, engine="classic"),
                "quantum": await build_market_performance_table(db, days=60, engine="quantum"),
            }
        except Exception:
            trust = None

        summary = compare_predictions(classic_markets, quantum_markets, market_trust=trust)
        # Headline routing decision (for the UI's "Final Pick" badge)
        from quantum_engine.engine_config import get_engine_config, headline_for_market
        cfg = await get_engine_config(db)

        for pair in summary["pairs"]:
            mt = pair["market_type"]
            route = headline_for_market(cfg, mt)
            pair["headline_engine"] = route

        return {
            "fixture_id": fixture_id,
            "context": {
                "home_team": (classic or quantum or {}).get("home_team"),
                "away_team": (classic or quantum or {}).get("away_team"),
                "league_name": (classic or quantum or {}).get("league_name"),
            },
            "classic_meta": {"engine": "classic", "generated_at": (classic or {}).get("generated_at")},
            "quantum_meta": (quantum or {}).get("meta"),
            **summary,
            "engine_config": {
                "engines": cfg.get("engines"),
                "headline_routing": cfg.get("headline_routing"),
            },
        }

    # ---- ENGINE PERFORMANCE DASHBOARD ----
    @router.get("/admin/engines/performance")
    async def engine_performance(
        days: int = Query(60, ge=1, le=365),
        current_user=Depends(get_current_admin),
    ):
        """Compares hit-rate + ROI of both engines per market.  Powers the
        Analytics page's Engine Comparison panel."""
        from quantum_engine.auto_learning import build_market_performance_table
        classic = await build_market_performance_table(db, days=days, engine="classic")
        quantum = await build_market_performance_table(db, days=days, engine="quantum")
        markets = sorted(set(classic.keys()) | set(quantum.keys()))
        rows = []
        for mt in markets:
            c = classic.get(mt) or {}
            q = quantum.get(mt) or {}
            rows.append({
                "market_type": mt,
                "classic": c,
                "quantum": q,
                "winner": (
                    "quantum" if q.get("est_roi", -999) > c.get("est_roi", -999) + 0.02
                    else "classic" if c.get("est_roi", -999) > q.get("est_roi", -999) + 0.02
                    else "tie"
                ),
            })
        return {"days": days, "markets": rows}

    # ---- PER-(LEAGUE, MARKET) DRILL-DOWN ----
    @router.get("/admin/engines/performance/by-league")
    async def engine_performance_by_league(
        days: int = Query(60, ge=1, le=365),
        min_samples: int = Query(5, ge=1, le=200),
        sort: str = Query("hit_rate", regex="^(hit_rate|roi)$"),
        current_user=Depends(get_current_admin),
    ):
        """Per-(league, market_type) hit-rate AND ROI comparison.

        Aggregates `prediction_results` (Classic) and
        `quantum_prediction_results` (Quantum) into a single drill-down
        ranked by:
          * `sort=hit_rate` (default) → ranked by largest |Δ hit-rate pp|
          * `sort=roi`                → ranked by largest |Δ ROI pp|

        ROI is the model-implied flat-stake estimate:
            roi = hit_rate * avg_implied_odds - 1     where
            avg_implied_odds = mean(1 / (confidence / 100))
        It expresses how much the model would have made staking 1 unit
        per pick at its own implied price — independent of bookmaker odds.

        Only rows with ≥ min_samples on EITHER engine are returned.
        """
        from datetime import datetime, timezone, timedelta
        cutoff = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat()

        async def _aggregate(coll):
            # Average implied odds is sum(1 / (conf/100)) / samples.
            # The Mongo pipeline computes the sum of $divide and we
            # finalise the average + ROI in Python.
            pipeline = [
                {"$match": {"settled_at": {"$gte": cutoff}}},
                {"$unwind": "$results"},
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
                    "implied_sum": {"$sum": {
                        "$divide": [
                            1.0,
                            {"$max": [0.05, {"$divide": [
                                {"$ifNull": ["$results.confidence", 50]}, 100.0,
                            ]}]},
                        ]
                    }},
                }},
            ]
            out: Dict[tuple, Dict[str, Any]] = {}
            async for r in coll.aggregate(pipeline):
                key = (r["_id"]["league"], r["_id"].get("country") or "", r["_id"]["market"])
                n = r["total"]
                hits = r["correct"]
                avg_odds = (r["implied_sum"] / n) if n else 0.0
                hr = (hits / n) if n else 0.0
                est_roi = (hr * avg_odds - 1.0) if n else None
                out[key] = {
                    "total": n,
                    "correct": hits,
                    "avg_odds": round(avg_odds, 3),
                    "roi_pct": round(est_roi * 100, 1) if est_roi is not None else None,
                }
            return out

        classic = await _aggregate(db.prediction_results)
        quantum = await _aggregate(db.quantum_prediction_results)

        keys = set(classic.keys()) | set(quantum.keys())
        rows = []
        for k in keys:
            league, country, market = k
            c = classic.get(k) or {"total": 0, "correct": 0, "avg_odds": None, "roi_pct": None}
            q = quantum.get(k) or {"total": 0, "correct": 0, "avg_odds": None, "roi_pct": None}
            if c["total"] < min_samples and q["total"] < min_samples:
                continue
            c_pct = round(c["correct"] * 100 / c["total"], 1) if c["total"] else None
            q_pct = round(q["correct"] * 100 / q["total"], 1) if q["total"] else None
            delta = None
            winner = "tie"
            if c_pct is not None and q_pct is not None:
                delta = round(q_pct - c_pct, 1)
                if delta >= 3:
                    winner = "quantum"
                elif delta <= -3:
                    winner = "classic"
            elif q_pct is not None:
                winner = "quantum_only"
            elif c_pct is not None:
                winner = "classic_only"
            # ROI delta (pp).  Use 3pp threshold to mirror hit-rate winner gate.
            delta_roi = None
            roi_winner = "tie"
            if c["roi_pct"] is not None and q["roi_pct"] is not None:
                delta_roi = round(q["roi_pct"] - c["roi_pct"], 1)
                if delta_roi >= 3:
                    roi_winner = "quantum"
                elif delta_roi <= -3:
                    roi_winner = "classic"
            elif q["roi_pct"] is not None:
                roi_winner = "quantum_only"
            elif c["roi_pct"] is not None:
                roi_winner = "classic_only"
            rows.append({
                "league_name": league,
                "country": country,
                "market_type": market,
                "classic": {
                    "samples": c["total"], "correct": c["correct"],
                    "hit_rate": c_pct, "roi_pct": c["roi_pct"],
                    "avg_odds": c["avg_odds"],
                },
                "quantum": {
                    "samples": q["total"], "correct": q["correct"],
                    "hit_rate": q_pct, "roi_pct": q["roi_pct"],
                    "avg_odds": q["avg_odds"],
                },
                "delta_pp": delta,
                "delta_roi_pp": delta_roi,
                "winner": winner,
                "roi_winner": roi_winner,
            })

        # Sort key depends on `sort`.
        if sort == "roi":
            rows.sort(key=lambda r: (
                -abs(r["delta_roi_pp"]) if r["delta_roi_pp"] is not None else 0,
                -(r["classic"]["samples"] + r["quantum"]["samples"]),
            ))
        else:
            rows.sort(key=lambda r: (
                -abs(r["delta_pp"]) if r["delta_pp"] is not None else 0,
                -(r["classic"]["samples"] + r["quantum"]["samples"]),
            ))
        return {
            "days": days,
            "min_samples": min_samples,
            "sort": sort,
            "row_count": len(rows),
            "rows": rows,
        }

    # ---- AUTO-TUNE STATUS / TRIGGER ----
    @router.get("/admin/engines/auto-tune/status")
    async def auto_tune_status(current_user=Depends(get_current_admin)):
        """Latest auto-tune cycle outcome + the rate it set."""
        doc = await db.system_config.find_one(
            {"_id": "engine_config"}, {"_id": 0}
        ) or {}
        log = await db.quantum_auto_tune_log.find_one(
            {}, {"_id": 0}, sort=[("ran_at", -1)],
        )
        return {
            "current_sample_rate": doc.get("parallel_sample_rate"),
            "last_tune": log,
        }

    @router.post("/admin/engines/auto-tune/run")
    async def auto_tune_run(current_user=Depends(get_current_admin)):
        from quantum_auto_tune import auto_tune_sample_rate
        result = await auto_tune_sample_rate(db, updated_by=current_user.get("email"))
        return result

    # ---- ITER 86 — AUTO-ROUTE OPTIMISER ------------------------------
    # Reads Classic-vs-Quantum hit-rate + ROI per market and flips
    # `headline_routing` where the loser trails by ≥3pp hit-rate AND
    # ≥2pp ROI, with a 14-day cooldown per market so the dial can't
    # thrash on edge noise.  Three endpoints:
    #   • GET  /admin/engines/auto-route/preview — dry-run; what would flip
    #   • POST /admin/engines/auto-route/run     — real run; writes config
    #   • GET  /admin/engines/auto-route/status  — latest run audit log

    @router.get("/admin/engines/auto-route/preview")
    async def auto_route_preview(
        days: int = Query(30, ge=7, le=180),
        min_samples: int = Query(50, ge=10, le=1000),
        min_hit_delta_pp: float = Query(3.0, ge=0.0, le=25.0),
        min_roi_delta_pp: float = Query(2.0, ge=0.0, le=25.0),
        current_user=Depends(get_current_admin),
    ):
        """Dry-run the auto-router — returns every decision + the
        would-flip list without touching engine_config."""
        from quantum_engine.auto_routing import optimise_headline_routing
        return await optimise_headline_routing(
            db, days=days, min_samples=min_samples,
            min_hit_delta_pp=min_hit_delta_pp,
            min_roi_delta_pp=min_roi_delta_pp,
            dry_run=True,
            actor=current_user.get("email") or "admin:preview",
        )

    @router.post("/admin/engines/auto-route/run")
    async def auto_route_run(
        days: int = Query(30, ge=7, le=180),
        min_samples: int = Query(50, ge=10, le=1000),
        min_hit_delta_pp: float = Query(3.0, ge=0.0, le=25.0),
        min_roi_delta_pp: float = Query(2.0, ge=0.0, le=25.0),
        current_user=Depends(get_current_admin),
    ):
        """Apply the auto-router — persists flips to engine_config
        and logs each change."""
        from quantum_engine.auto_routing import optimise_headline_routing
        return await optimise_headline_routing(
            db, days=days, min_samples=min_samples,
            min_hit_delta_pp=min_hit_delta_pp,
            min_roi_delta_pp=min_roi_delta_pp,
            dry_run=False,
            actor=current_user.get("email") or "admin",
        )

    @router.get("/admin/engines/auto-route/status")
    async def auto_route_status(current_user=Depends(get_current_admin)):
        """Latest auto-router run — decision table + applied flips."""
        from quantum_engine.auto_routing import latest_status
        last = await latest_status(db)
        return {"last_run": last}

    # ---- HIDE / UNHIDE LEAGUES IN ACCURACY VIEWS ----
    @router.get("/admin/accuracy/league/hidden")
    async def list_hidden_leagues(current_user=Depends(get_current_admin)):
        """Return the current blacklist of leagues hidden from accuracy
        by-league computations (shared across Classic + Quantum)."""
        cfg = await db.system_config.find_one(
            {"_id": "hidden_leagues"}, {"_id": 0},
        ) or {}
        return {
            "entries": cfg.get("entries") or [],
            "updated_at": cfg.get("updated_at"),
            "updated_by": cfg.get("updated_by"),
        }

    @router.post("/admin/accuracy/league/hide")
    async def hide_league(
        body: HideLeagueBody,
        current_user=Depends(get_current_admin),
    ):
        """Add a league to the accuracy blacklist.  Hidden leagues are
        filtered from both `/api/accuracy/by_league` and
        `/api/quantum/accuracy/by_league` by default.

        Idempotent — adding the same (league, country) twice is a no-op.
        """
        from datetime import datetime, timezone
        name = (body.league_name or "").strip()
        country = (body.country or "").strip()
        if not name:
            raise HTTPException(status_code=400, detail="league_name is required")
        await db.system_config.update_one(
            {"_id": "hidden_leagues"},
            {
                "$addToSet": {
                    "entries": {"league_name": name, "country": country}
                },
                "$set": {
                    "updated_at": datetime.now(timezone.utc).isoformat(),
                    "updated_by": current_user.get("email") or "admin",
                },
            },
            upsert=True,
        )
        return {"ok": True, "league_name": name, "country": country, "hidden": True}

    @router.post("/admin/accuracy/league/unhide")
    async def unhide_league(
        body: HideLeagueBody,
        current_user=Depends(get_current_admin),
    ):
        """Remove a league from the blacklist."""
        from datetime import datetime, timezone
        name = (body.league_name or "").strip()
        country = (body.country or "").strip()
        if not name:
            raise HTTPException(status_code=400, detail="league_name is required")
        await db.system_config.update_one(
            {"_id": "hidden_leagues"},
            {
                "$pull": {
                    "entries": {"league_name": name, "country": country}
                },
                "$set": {
                    "updated_at": datetime.now(timezone.utc).isoformat(),
                    "updated_by": current_user.get("email") or "admin",
                },
            },
        )
        return {"ok": True, "league_name": name, "country": country, "hidden": False}

    # ---- MANUAL PURGE (Iter 145bk) ----
    @router.post("/admin/purge-forebet-enhanced")
    async def purge_forebet_enhanced_now(current_user=Depends(get_current_admin)):
        """Manually trigger the Forebet/Enhanced market purge migration.
        Idempotent — safe to call repeatedly.  Useful after a redeploy
        in case the boot-time hook hasn't run yet."""
        from migrations.purge_forebet_enhanced import purge_forebet_enhanced
        result = await purge_forebet_enhanced(db)
        return {"ok": True, **result}

    # ---- PUBLIC BATCH COMPARISON (used by HT slip / Schedule / Daily Double / Curated slips) ----
    @router.post("/quantum/compare-batch")
    async def quantum_compare_batch(body: CompareBatchBody):
        """Return Quantum's per-(fixture, market_type) pick + graded outcome.

        Used by panels (Halftime, Schedule, Daily Curated, Daily Double)
        to render a Classic-vs-Quantum side-by-side comparison.

        Response shape:
        {
          "quantum": {
            "<fixture_id>": {
              "<requested_market_type>": {
                "prediction": str | None,
                "confidence": float | None,
                "outcome": "hit" | "miss" | "void" | "pending" | None,
                "matched_market_type": str | None,
              },
              ...
            }
          }
        }
        """
        from quantum_engine.comparison import _normalise_mt, _normalise_pred
        from accuracy_tracker import _evaluate_prediction

        items = body.items or []
        if not items:
            return {"quantum": {}}
        # Anti-abuse: cap batch size.
        if len(items) > 250:
            raise HTTPException(status_code=400, detail="Max 250 items per batch.")

        fixture_ids = sorted({int(it.fixture_id) for it in items})

        # 1) Bulk pull Quantum predictions for these fixtures.
        q_by_fid: Dict[int, Dict[str, Any]] = {}
        async for q in db.quantum_predictions.find(
            {"fixture_id": {"$in": fixture_ids}},
            {"_id": 0, "fixture_id": 1, "markets": 1},
        ):
            fid = int(q.get("fixture_id"))
            # If multiple, last write wins (engine refreshes overwrite by fid).
            q_by_fid[fid] = q

        # 2) Bulk pull match scores for grading.
        match_by_fid: Dict[int, Dict[str, Any]] = {}
        async for m in db.matches.find(
            {"fixture_id": {"$in": fixture_ids}},
            {"_id": 0, "fixture_id": 1, "status": 1, "goals_home": 1,
             "goals_away": 1, "ht_home": 1, "ht_away": 1},
        ):
            match_by_fid[int(m.get("fixture_id"))] = m

        # 3) Build per-fixture lookup of Quantum markets keyed by
        #    normalised market_type for fast resolution.
        q_market_index: Dict[int, Dict[str, Dict[str, Any]]] = {}
        for fid, q in q_by_fid.items():
            idx: Dict[str, Dict[str, Any]] = {}
            for m in (q.get("markets") or []):
                key = _normalise_mt(m.get("market_type") or "")
                if key and key not in idx:
                    idx[key] = m
            q_market_index[fid] = idx

        TERMINAL = {"FT", "AET", "PEN"}
        VOID = {"CANC", "PST", "ABD", "AWD", "WO"}

        out: Dict[str, Dict[str, Any]] = {}
        for it in items:
            fid = int(it.fixture_id)
            req_mt = it.market_type or ""
            norm_mt = _normalise_mt(req_mt)
            slot = out.setdefault(str(fid), {})

            q_markets = q_market_index.get(fid) or {}
            q_pick = q_markets.get(norm_mt)
            if q_pick is None:
                # Quantum hasn't produced this market for this fixture.
                slot[req_mt] = {
                    "prediction": None,
                    "confidence": None,
                    "outcome": None,
                    "matched_market_type": None,
                }
                continue

            # Grade against the match.
            match = match_by_fid.get(fid) or {}
            status = match.get("status") or ""
            outcome = "pending"
            if status in VOID:
                outcome = "void"
            elif status in TERMINAL:
                gh, ga = match.get("goals_home"), match.get("goals_away")
                hh, ha = match.get("ht_home"), match.get("ht_away")
                # _evaluate_prediction expects ints; tolerate None for HT markets.
                if gh is not None and ga is not None:
                    try:
                        graded = _evaluate_prediction(
                            {"market_type": q_pick.get("market_type"),
                             "prediction": q_pick.get("prediction")},
                            int(gh), int(ga),
                            ht_home=int(hh) if hh is not None else None,
                            ht_away=int(ha) if ha is not None else None,
                        )
                        if graded is True:
                            outcome = "hit"
                        elif graded is False:
                            outcome = "miss"
                        else:
                            outcome = "void"
                    except Exception:
                        outcome = "pending"

            # Don't compare void against pending — keep that as the
            # quantum-equivalent outcome.
            slot[req_mt] = {
                "prediction": q_pick.get("prediction"),
                "confidence": (
                    round(float(q_pick["confidence"]), 1)
                    if q_pick.get("confidence") is not None else None
                ),
                # Iter 145bl — Surface the auto-learning shift + Kelly stake
                # so the UI badge can show e.g. "raw 88 → cal 22 (-66pp)".
                "raw_confidence": (
                    round(float(q_pick["raw_confidence"]), 1)
                    if q_pick.get("raw_confidence") is not None else None
                ),
                "calibration_pp": q_pick.get("calibration_pp"),
                "kelly_stake_pct": q_pick.get("kelly_stake_pct"),
                "outcome": outcome,
                "matched_market_type": q_pick.get("market_type"),
            }

        return {"quantum": out}

    # ---- QUANTUM PREDICTION (single-shot, for the comparison UI) ----
    @router.get("/admin/engines/quantum/coverage")
    async def quantum_coverage(
        current_user=Depends(get_current_admin),
    ):
        """Coverage stats: how many of today/tomorrow's fixtures have a
        Quantum prediction.  Makes it obvious that the cron is
        running automatically."""
        from datetime import datetime, timezone, timedelta
        now = datetime.now(timezone.utc)

        async def _coverage_for(date_offset: int) -> dict:
            day = now + timedelta(days=date_offset)
            day_start = datetime(day.year, day.month, day.day, tzinfo=timezone.utc)
            day_end = day_start + timedelta(days=1)
            ts_low = int(day_start.timestamp())
            ts_high = int(day_end.timestamp())
            # Fixture pool for this day
            fids = []
            async for m in db.matches.find(
                {"timestamp": {"$gte": ts_low, "$lt": ts_high}},
                {"_id": 0, "fixture_id": 1, "status": 1},
            ):
                if m.get("status") in ("FT", "CANC", "PST", "ABD", "AWD"):
                    continue
                if m.get("fixture_id") is not None:
                    fids.append(int(m["fixture_id"]))
            total = len(fids)
            if total == 0:
                return {"total_fixtures": 0, "classic_covered": 0, "quantum_covered": 0,
                        "classic_pct": 0, "quantum_pct": 0}
            # Classic predictions store one row per (fixture, market) so we
            # must count DISTINCT fixture_ids to get a coverage % aligned
            # with quantum_predictions (one doc per fixture).
            classic_fids = await db.predictions.distinct("fixture_id", {"fixture_id": {"$in": fids}})
            classic = len(classic_fids)
            quantum = await db.quantum_predictions.count_documents({"fixture_id": {"$in": fids}})
            return {
                "total_fixtures": total,
                "classic_covered": classic,
                "quantum_covered": quantum,
                "classic_pct": round(100 * classic / total, 1),
                "quantum_pct": round(100 * quantum / total, 1),
            }

        # Last cron run timestamp (from the batch-run log if present,
        # else from the most recent quantum_predictions doc).
        last_log = await db.quantum_batch_run_log.find_one(
            {}, {"_id": 0}, sort=[("finished_at_iso", -1)]
        )
        last_pred = await db.quantum_predictions.find_one(
            {}, {"_id": 0, "generated_at": 1}, sort=[("generated_at", -1)]
        )
        return {
            "today": await _coverage_for(0),
            "tomorrow": await _coverage_for(1),
            "last_batch_run": last_log,
            "last_quantum_prediction_at": (last_pred or {}).get("generated_at"),
            "now_utc": now.isoformat(),
        }

    @router.post("/admin/engines/quantum/batch-run")
    async def quantum_batch_run(
        date: Optional[str] = None,
        force: bool = False,
        current_user=Depends(get_current_admin),
    ):
        """Run the Quantum engine on every fixture for `date` (default today).
        `force=true` bypasses the 6h cache and the parallel_sample_rate.

        Iter 145bf — The run is fired-and-forgotten as a background task
        because the full slate (200+ fixtures) can take 30-60s — past
        the ingress proxy's HTTP timeout.  The endpoint returns
        immediately with `started=true`; progress can be polled via
        the engine-performance / quantum_predictions endpoints.
        """
        import asyncio as _asyncio
        from datetime import datetime, timezone
        from quantum_parallel_run import parallel_run_for_date, parallel_run_for_today
        target_date = date or datetime.now(timezone.utc).strftime("%Y-%m-%d")

        async def _run_in_bg():
            try:
                if date:
                    out = await parallel_run_for_date(db, date, force=force)
                else:
                    out = await parallel_run_for_today(db, force=force)
                await db.quantum_batch_run_log.insert_one({
                    "started_at_iso": started_iso,
                    "finished_at_iso": datetime.now(timezone.utc).isoformat(),
                    "date": target_date,
                    "force": force,
                    **out,
                })
            except Exception as e:
                await db.quantum_batch_run_log.insert_one({
                    "started_at_iso": started_iso,
                    "finished_at_iso": datetime.now(timezone.utc).isoformat(),
                    "date": target_date,
                    "force": force,
                    "error": str(e)[:500],
                })

        started_iso = datetime.now(timezone.utc).isoformat()
        _asyncio.create_task(_run_in_bg())
        # Give the worker a small head-start so the user sees a quick
        # response and the log entry materialises within a few seconds.
        return {
            "started": True,
            "date": target_date,
            "force": force,
            "started_at_iso": started_iso,
            "message": (
                "Quantum batch-run launched in background. Check "
                "/api/admin/engines/quantum/batch-run/status for progress."
            ),
        }

    @router.get("/admin/engines/quantum/batch-run/status")
    async def quantum_batch_run_status(
        limit: int = 5,
        current_user=Depends(get_current_admin),
    ):
        """Returns the last N background batch-runs with their results."""
        out = []
        async for h in db.quantum_batch_run_log.find(
            {}, {"_id": 0}
        ).sort("started_at_iso", -1).limit(int(limit)):
            out.append(h)
        return {"recent_runs": out}

    @router.post("/admin/engines/quantum/run")
    async def run_quantum_for_fixture(
        fixture_id: int,
        current_user=Depends(get_current_admin),
    ):
        """Force-run the Quantum engine on a single fixture.  Useful for
        side-by-side comparisons when the parallel-run hook hasn't
        sampled this match yet."""
        m = await db.matches.find_one(
            {"fixture_id": int(fixture_id)}, {"_id": 0}
        )
        if not m:
            raise HTTPException(status_code=404, detail="fixture not found in db.matches")
        from quantum_engine import predict_match
        result = await predict_match(
            db,
            home_team_id=(m.get("home_team") or {}).get("id"),
            away_team_id=(m.get("away_team") or {}).get("id"),
            home_team_name=(m.get("home_team") or {}).get("name") or "Home",
            away_team_name=(m.get("away_team") or {}).get("name") or "Away",
            league_id=(m.get("league") or {}).get("id"),
            league_name=(m.get("league") or {}).get("name") or "",
            upcoming_kickoff_iso=m.get("date"),
        )
        # Persist
        from datetime import datetime, timezone
        await db.quantum_predictions.update_one(
            {"fixture_id": int(fixture_id)},
            {"$set": {
                "fixture_id": int(fixture_id),
                "home_team": (m.get("home_team") or {}).get("name"),
                "away_team": (m.get("away_team") or {}).get("name"),
                "league_id": (m.get("league") or {}).get("id"),
                "league_name": (m.get("league") or {}).get("name"),
                "markets": result["markets"],
                "meta": result["meta"],
                "generated_at": datetime.now(timezone.utc).isoformat(),
            }},
            upsert=True,
        )
        return {"fixture_id": fixture_id, **result}

    return router
