"""Iter 145bi — Quantum Engine accuracy + history routes.

Mirrors the Classic engine's `/api/accuracy/*` and `/api/history/*`
shapes so the frontend can render the SAME pages with a one-line
toggle.  All endpoints read from `db.quantum_prediction_results`
(graded by `quantum_settle`) and `db.quantum_predictions`
(unsettled raw output).
"""
from __future__ import annotations

from datetime import datetime, timezone, timedelta
from typing import Optional
from hidden_picks import mongo_row_filter as hidden_row_filter

from fastapi import APIRouter, HTTPException, Query


def build_quantum_accuracy_router(db) -> APIRouter:
    router = APIRouter()

    # ------------------------------------------------------------------
    # Top-line stats
    # ------------------------------------------------------------------
    @router.get("/quantum/accuracy/stats")
    async def quantum_accuracy_stats(days: int = Query(365, ge=1, le=365)):
        """Overall Quantum accuracy summary.  Schema mirrors
        `/api/accuracy/stats` so the same UI components render.

        Iter 209d — admin-disabled markets are excluded from totals/
        by_market and surfaced in the `disabled_markets` field.

        Iter 84 — `by_market` is now direction-aware for every binary
        market the user requested (BTTS Yes/No, HT BTTS Yes/No, HT
        O/U 0.5 Over/Under, Over/Under 1.5/2.5/3.5, Goal Before 15'
        Yes/No).  See `accuracy_tracker._display_market_key`.
        """
        from market_settings import get_disabled_markets
        from accuracy_tracker import _display_market_key
        disabled = await get_disabled_markets(db, "quantum")
        cutoff = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat()
        match_stage = {
            "settled_at": {"$gte": cutoff},
        }
        agg = [
            {"$match": match_stage},
            {"$unwind": "$results"}, {"$match": hidden_row_filter()},
            {"$match": {
                "results.outcome": {"$in": [True, False]},
                "results.market_type": {"$nin": list(disabled)},
            }},
            {"$facet": {
                "by_market_side": [
                    # Iter 84 — group by (market_type, prediction) so
                    # `_display_market_key` can fold each side into its
                    # own row.  Prediction is already normalised
                    # upstream so the string prefix ("yes"/"no"/
                    # "over"/"under") is a stable side signal.
                    {"$group": {
                        "_id": {
                            "market_type": "$results.market_type",
                            "prediction": "$results.prediction",
                        },
                        "total": {"$sum": 1},
                        "correct": {"$sum": {"$cond": ["$results.outcome", 1, 0]}},
                    }},
                ],
                "by_risk_level": [
                    {"$group": {
                        "_id": {"$ifNull": ["$results.risk_level", "Unknown"]},
                        "total": {"$sum": 1},
                        "correct": {"$sum": {"$cond": ["$results.outcome", 1, 0]}},
                    }},
                ],
                "totals": [
                    {"$group": {
                        "_id": None,
                        "total": {"$sum": 1},
                        "correct": {"$sum": {"$cond": ["$results.outcome", 1, 0]}},
                    }},
                ],
            }},
        ]
        rows = await db.quantum_prediction_results.aggregate(agg).to_list(None)
        facet = rows[0] if rows else {"by_market_side": [], "by_risk_level": [], "totals": []}

        # Fold (market_type, prediction) rows down into their display
        # keys.  Every non-binary market maps to its raw `market_type`
        # so nothing collapses that wasn't binary already.
        market_agg: dict = {}
        for r in facet.get("by_market_side") or []:
            _id = r.get("_id") or {}
            mt = _id.get("market_type") or "Unknown"
            pr = _id.get("prediction")
            key = _display_market_key(mt, pr)
            slot = market_agg.setdefault(key, {"total": 0, "correct": 0})
            slot["total"] += r.get("total") or 0
            slot["correct"] += r.get("correct") or 0

        def _to_pct_dict_from_agg(agg_map):
            out = {}
            for k, v in agg_map.items():
                tot = v["total"]
                cor = v["correct"]
                pct = round(cor * 100 / tot, 1) if tot else 0.0
                out[k] = {
                    "total": tot, "correct": cor,
                    "accuracy": pct,
                    "accuracy_pct": pct,  # alias used by some panels
                }
            return out

        def _to_pct_dict(arr):
            out = {}
            for r in arr:
                k = r["_id"] or "Unknown"
                tot = r["total"]
                cor = r["correct"]
                pct = round(cor * 100 / tot, 1) if tot else 0.0
                out[k] = {
                    "total": tot, "correct": cor,
                    "accuracy": pct,
                    "accuracy_pct": pct,  # alias used by some panels
                }
            return out

        totals = facet["totals"][0] if facet["totals"] else {"total": 0, "correct": 0}
        return {
            "engine": "quantum",
            "total_predictions": totals["total"],
            "correct_predictions": totals["correct"],
            "accuracy_rate": round(totals["correct"] * 100 / totals["total"], 1) if totals["total"] else 0.0,
            "by_market": _to_pct_dict_from_agg(market_agg),
            "by_risk_level": _to_pct_dict(facet["by_risk_level"]),
            "disabled_markets": sorted(disabled),
            "updated_at": datetime.now(timezone.utc).isoformat(),
        }

    # ------------------------------------------------------------------
    # Public rolling track record
    # ------------------------------------------------------------------
    @router.get("/quantum/accuracy/track_record")
    async def quantum_track_record(days: int = Query(30, ge=1, le=365)):
        """Iter 84 — direction-aware `by_market`, same rule as
        `/quantum/accuracy/stats`."""
        from accuracy_tracker import _display_market_key
        cutoff = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat()
        # Per (market_type, prediction) breakdown; folded to display keys below.
        agg = [
            {"$match": {"settled_at": {"$gte": cutoff}}},
            {"$unwind": "$results"}, {"$match": hidden_row_filter()},
            {"$match": {"results.outcome": {"$in": [True, False]}}},
            {"$group": {
                "_id": {
                    "market_type": "$results.market_type",
                    "prediction": "$results.prediction",
                },
                "settled": {"$sum": 1},
                "wins": {"$sum": {"$cond": ["$results.outcome", 1, 0]}},
            }},
        ]
        rows = await db.quantum_prediction_results.aggregate(agg).to_list(None)
        by_market: dict = {}
        for r in rows:
            _id = r.get("_id") or {}
            mt = _id.get("market_type") or "Unknown"
            pr = _id.get("prediction")
            key = _display_market_key(mt, pr)
            slot = by_market.setdefault(key, {"settled": 0, "wins": 0})
            slot["settled"] += r.get("settled") or 0
            slot["wins"] += r.get("wins") or 0
        for k, v in by_market.items():
            v["win_rate"] = round(v["wins"] * 100 / v["settled"], 1) if v["settled"] else 0.0
        total_settled = sum(v["settled"] for v in by_market.values())
        total_wins = sum(v["wins"] for v in by_market.values())
        return {
            "engine": "quantum",
            "days": days,
            "total_settled": total_settled,
            "total_wins": total_wins,
            "win_rate": round(total_wins * 100 / total_settled, 1) if total_settled else 0.0,
            "by_market": by_market,
            "generated_at": datetime.now(timezone.utc).isoformat(),
        }

    # ------------------------------------------------------------------
    # Per-league + per-market drill-down
    # ------------------------------------------------------------------
    @router.get("/quantum/accuracy/by_league")
    async def quantum_by_league(
        days: int = Query(30, ge=0, le=3650),
        min_samples: int = 5,
        limit: int = 500,
        include_hidden: bool = False,
    ):
        # Iter 67 — days=0 → all-time window (no cutoff).
        if days == 0:
            match_stage = {"$match": {"results": {"$exists": True, "$ne": []}}}
        else:
            cutoff = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat()
            match_stage = {"$match": {"settled_at": {"$gte": cutoff}}}
        # Iter 145bk — Hidden-leagues blacklist (shared with classic).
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
                    # Iter 84 — include prediction so per-league
                    # by_market can also be direction-split (Yes/No,
                    # Over/Under).  Folded via `_display_market_key`
                    # in the reducer below.
                    "prediction": "$results.prediction",
                },
                "total": {"$sum": 1},
                "correct": {"$sum": {"$cond": ["$results.outcome", 1, 0]}},
                "last_settled_at": {"$max": "$settled_at"},
            }},
        ]
        rows = await db.quantum_prediction_results.aggregate(pipeline).to_list(None)
        from accuracy_tracker import _display_market_key
        by_league: dict = {}
        for r in rows:
            league = r["_id"]["league"]
            country = r["_id"].get("country") or ""
            market = _display_market_key(r["_id"]["market"], r["_id"].get("prediction"))
            key = (league, country)
            entry = by_league.setdefault(key, {
                "league_name": league, "country": country,
                "total": 0, "correct": 0, "last_settled_at": None, "by_market": {},
            })
            entry["total"] += r["total"]
            entry["correct"] += r["correct"]
            slot = entry["by_market"].setdefault(market, {"total": 0, "correct": 0})
            slot["total"] += r["total"]
            slot["correct"] += r["correct"]
            slot["accuracy_pct"] = round(slot["correct"] * 100 / slot["total"], 1) if slot["total"] else 0.0
            ls = r.get("last_settled_at")
            if ls and (entry["last_settled_at"] is None or ls > entry["last_settled_at"]):
                entry["last_settled_at"] = ls

        leagues = []
        for v in by_league.values():
            if v["total"] < min_samples:
                continue
            league_key = (v["league_name"], v.get("country") or "")
            is_hidden = league_key in hidden_set
            if is_hidden and not include_hidden:
                continue
            v["accuracy_pct"] = round(v["correct"] * 100 / v["total"], 1) if v["total"] else 0.0
            v["hidden"] = is_hidden
            leagues.append(v)
        leagues.sort(key=lambda x: (-x["accuracy_pct"], -x["total"]))
        return {
            "engine": "quantum",
            "days": days, "min_samples": min_samples,
            "league_count": len(leagues),
            "hidden_count": len(hidden_set),
            "leagues": leagues[:max(1, min(limit, 500))],
        }

    # ------------------------------------------------------------------
    # Prediction Archive — list of days with Quantum picks
    # ------------------------------------------------------------------
    @router.get("/quantum/history/days")
    async def quantum_history_days(limit: int = Query(30, ge=1, le=120)):
        """List the most recent days that have Quantum predictions."""
        # Aggregate fixtures by kickoff UTC date.
        pipeline = [
            {"$match": {"kickoff": {"$ne": None}}},
            {"$project": {
                "_id": 0,
                "fixture_id": 1,
                "date": {"$substr": ["$kickoff", 0, 10]},
            }},
            {"$group": {
                "_id": "$date",
                "count": {"$sum": 1},
            }},
            {"$sort": {"_id": -1}},
            {"$limit": limit},
        ]
        rows = await db.quantum_predictions.aggregate(pipeline).to_list(None)
        # Decorate with settled counts.
        out = []
        for r in rows:
            date_iso = r["_id"]
            day_low = f"{date_iso}T00:00:00+00:00"
            day_high = f"{date_iso}T23:59:59+00:00"
            settled = await db.quantum_prediction_results.count_documents({
                "settled_at": {"$gte": day_low, "$lte": day_high},
            })
            out.append({
                "date": date_iso,
                "count": r["count"],
                "settled": settled,
            })
        return {"days": out, "engine": "quantum"}

    # ------------------------------------------------------------------
    # Prediction Archive — full day detail
    # ------------------------------------------------------------------
    @router.get("/quantum/history/day")
    async def quantum_history_day(date: str = Query(...)):
        """Return every Quantum prediction for the given UTC date plus
        graded outcomes per fixture.  Mirrors `/api/history/day`."""
        # Validate date
        try:
            datetime.strptime(date, "%Y-%m-%d")
        except ValueError:
            raise HTTPException(status_code=400, detail="date must be YYYY-MM-DD")

        day_low = f"{date}T00:00:00+00:00"
        day_high = f"{date}T23:59:59+00:00"

        # 1. Pull predictions in this kickoff window.
        preds = []
        async for q in db.quantum_predictions.find(
            {"kickoff": {"$gte": day_low, "$lte": day_high}},
            {"_id": 0},
        ):
            preds.append(q)

        fids = [int(p.get("fixture_id")) for p in preds if p.get("fixture_id") is not None]

        # 2. Pull graded results.
        graded = {}
        async for r in db.quantum_prediction_results.find(
            {"fixture_id": {"$in": fids}},
            {"_id": 0},
        ):
            graded[int(r["fixture_id"])] = r

        # 3. Stitch.
        predictions = []
        markets_total = 0
        markets_correct = 0
        markets_graded = 0
        fixtures_settled = 0
        for p in preds:
            fid = int(p.get("fixture_id"))
            grade_doc = graded.get(fid)
            # Iter 209f — key by (market_type, prediction) so multiple
            # entries per market (e.g. 1X2 → Home + Draw + Away) all
            # map to their own settled outcomes.
            outcome_by_key: dict = {}
            if grade_doc:
                fixtures_settled += 1
                for row in grade_doc.get("results") or []:
                    mt = row.get("market_type")
                    pred = row.get("prediction")
                    if mt:
                        outcome_by_key[(mt, pred)] = row.get("outcome")
                        markets_total += 1
                        if row.get("outcome") is True:
                            markets_correct += 1
                            markets_graded += 1
                        elif row.get("outcome") is False:
                            markets_graded += 1

            # Enrich markets with outcome AND outcome_state.
            fixture_is_settled = grade_doc is not None
            enriched = []
            for m in (p.get("markets") or []):
                key = (m.get("market_type"), m.get("prediction"))
                if key in outcome_by_key:
                    raw = outcome_by_key[key]
                    if raw is True:
                        st = "won"
                    elif raw is False:
                        st = "lost"
                    else:
                        st = "void"
                elif fixture_is_settled:
                    raw = None
                    st = "void"  # graded fixture, market missing → push/void
                else:
                    raw = None
                    st = "pending"  # fixture not finished yet
                enriched.append({
                    **m,
                    "outcome": raw,            # back-compat
                    "outcome_state": st,       # explicit label
                })

            predictions.append({
                "fixture_id": fid,
                "home_team": p.get("home_team"),
                "away_team": p.get("away_team"),
                "league_name": p.get("league_name"),
                "league_id": p.get("league_id"),
                "kickoff": p.get("kickoff"),
                "markets": enriched,
                "actual_score": (grade_doc or {}).get("actual_score"),
                "actual_ht_score": (grade_doc or {}).get("actual_ht_score"),
                "settled": fixture_is_settled,
                "is_settled": fixture_is_settled,  # match Classic shape
            })

        summary = {
            "fixtures_total": len(predictions),
            "fixtures_settled": fixtures_settled,
            "markets_graded": markets_graded,
            "markets_correct": markets_correct,
            "hit_rate": round(markets_correct * 100 / markets_graded, 1) if markets_graded else 0.0,
        }
        return {
            "engine": "quantum",
            "date": date,
            "count": len(predictions),
            "predictions": predictions,
            "summary": summary,
        }

    # ------------------------------------------------------------------
    # Per-league calibration buckets (mirrors /api/accuracy/calibration)
    # ------------------------------------------------------------------
    @router.get("/quantum/accuracy/calibration")
    async def quantum_calibration_view(league: str = None):
        """Per-(market, league) historical hit rates by confidence bucket.

        - `league` query param filters to a specific league (or `_GLOBAL_`).
        - When omitted, returns ONLY the global rows so the UI starts simple.
        """
        from calibration import GLOBAL_KEY
        league_filter = league or GLOBAL_KEY
        rows = await db.quantum_market_calibration.find(
            {"league_name": league_filter}, {"_id": 0},
        ).sort([("market_type", 1), ("bucket_low", 1)]).to_list(None)

        by_market: dict = {}
        for r in rows:
            by_market.setdefault(r["market_type"], []).append(r)

        leagues = sorted({
            r["league_name"]
            async for r in db.quantum_market_calibration.find(
                {}, {"_id": 0, "league_name": 1},
            )
            if r.get("league_name") and r["league_name"] != GLOBAL_KEY
        })
        return {
            "engine": "quantum",
            "league": league_filter,
            "available_leagues": leagues,
            "by_market": by_market,
            "row_count": len(rows),
        }

    # ------------------------------------------------------------------
    # Manual settle trigger (admin-equivalent / safe to expose).
    # ------------------------------------------------------------------
    @router.post("/quantum/accuracy/settle")
    async def quantum_settle_now(lookback_hours: int = Query(72, ge=1, le=240)):
        """Grade Quantum predictions for all finished fixtures within
        the lookback window.  Idempotent — already-settled rows are
        skipped."""
        from quantum_settle import settle_quantum_for_finished
        result = await settle_quantum_for_finished(db)
        return {"ok": True, **result}

    return router
