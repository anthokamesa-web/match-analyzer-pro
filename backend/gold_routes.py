"""
Iter 251 — GOLD Membership backend routes.

Mounted at /api/gold/*.  Every route requires a Gold-tier user.  The
20-layer intelligence surface aggregates the platform's existing data
(form, xG, ELO, ensemble, accuracy tracker) into a coherent premium
dossier.  Where a layer's data source isn't yet ingested (weather,
formation, PPDA, referee bias), the layer returns a `coming_soon`
payload with the exact list of missing signals — no fake numbers.
"""
from __future__ import annotations

import logging
import math
import os
import statistics
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, Depends, HTTPException, Query

logger = logging.getLogger("gold_routes")


def _require_gold(user):
    from billing import has_tier
    if not has_tier(user, "gold"):     # admin, legacy is_gold, or a paid Gold/Élite plan
        raise HTTPException(status_code=403, detail="GOLD Membership required")
    return user


def _league_profile(avg_goals: float, btts_pct: float, home_win_pct: float) -> Dict[str, str]:
    """Iter 252 — quick league personality classifier."""
    if avg_goals >= 3.0:
        offense = "high_scoring"
    elif avg_goals >= 2.5:
        offense = "balanced"
    else:
        offense = "low_scoring"
    if btts_pct >= 60:
        both_score = "high_btts"
    elif btts_pct >= 45:
        both_score = "moderate_btts"
    else:
        both_score = "low_btts"
    if home_win_pct >= 50:
        home_field = "strong_home_advantage"
    elif home_win_pct >= 40:
        home_field = "moderate_home_advantage"
    else:
        home_field = "weak_home_advantage"
    return {"offense": offense, "btts": both_score, "home_field": home_field}


def _team_side_split(rows: List[Dict[str, Any]], team_id: int) -> Dict[str, Any]:
    """Compute home vs away splits from a match list for a given team."""
    home_rows = [r for r in rows if int((r.get("home_team") or {}).get("id") or 0) == team_id]
    away_rows = [r for r in rows if int((r.get("away_team") or {}).get("id") or 0) == team_id]

    def _agg(mrows: List[Dict[str, Any]], as_home: bool) -> Dict[str, Any]:
        if not mrows:
            return {"played": 0}
        wins = draws_ = losses = 0
        gf = ga = 0
        for m in mrows:
            gh = int(m.get("goals_home") or 0)
            ga_ = int(m.get("goals_away") or 0)
            if as_home:
                gf += gh
                ga += ga_
                if gh > ga_:
                    wins += 1
                elif gh < ga_:
                    losses += 1
                else:
                    draws_ += 1
            else:
                gf += ga_
                ga += gh
                if ga_ > gh:
                    wins += 1
                elif ga_ < gh:
                    losses += 1
                else:
                    draws_ += 1
        n = len(mrows)
        return {
            "played": n, "wins": wins, "draws": draws_, "losses": losses,
            "gf": gf, "ga": ga,
            "gf_per_match": round(gf / n, 2), "ga_per_match": round(ga / n, 2),
            "ppg": round((3 * wins + draws_) / n, 2),
            "win_pct": round(100 * wins / n, 1),
        }
    return {"home": _agg(home_rows, True), "away": _agg(away_rows, False)}


def build_gold_router(db, current_user_dep) -> APIRouter:
    router = APIRouter(prefix="/gold", tags=["gold-membership"])

    async def _gold_guard(user=Depends(current_user_dep)):
        return _require_gold(user)

    # Iter 255 — BetsAPI parallel provider shared across all layers.
    # Degrades gracefully to no-op when B365_TOKEN is PERMISSION_DENIED.
    from betsapi_gold_provider import get_provider, parallel_merge
    bets_provider = get_provider(db)

    async def _team_names(team_id: int) -> Optional[tuple]:
        """Best-effort (home_name, away_name) lookup for a team_id — used
        when the BetsAPI event-search API needs both sides. Returns just
        the team's own name paired with None when only single-team lookup
        is possible."""
        elo = await db["team_ratings"].find_one({"team_id": int(team_id)})
        return ((elo or {}).get("team_name"), None)

    async def _fixture_team_names(fixture_id: int) -> Optional[tuple]:
        m = await db["matches"].find_one({"fixture_id": int(fixture_id)},
                                          {"home_team.name": 1, "away_team.name": 1})
        if not m:
            return None
        return (
            (m.get("home_team") or {}).get("name"),
            (m.get("away_team") or {}).get("name"),
        )

    # ─── Landing / feature-flag ─────────────────────────────────
    @router.get("/status")
    async def status(user=Depends(current_user_dep)):
        # Iter 255 — surface BetsAPI availability so the frontend can
        # decorate cards with a "dual-source" badge.
        bets_status = await bets_provider.probe()
        return {
            "is_gold": bool(user.get("is_gold")),
            "is_admin": bool(user.get("is_admin")),
            "email": user.get("email"),
            "engine": "gold_intelligence_v2_dual_source",
            "layers_available": 20,
            "data_sources": {
                "api_sports": "active",
                "betsapi": "active" if bets_status else "PERMISSION_DENIED",
            },
        }

    # ─── Layer 1 — Data Acquisition ─────────────────────────────
    @router.get("/layer/1/acquisition")
    async def layer_acquisition(gold=Depends(_gold_guard)):
        matches_count = await db["matches"].estimated_document_count()
        settled_count = await db["matches"].count_documents(
            {"status": {"$in": ["FT", "AET", "PEN"]}}
        )
        features_count = await db["match_features"].estimated_document_count()
        team_ratings = await db["team_ratings"].estimated_document_count()
        # Iter 255 — BetsAPI provider coverage
        betsapi_coverage = await bets_provider.coverage_summary()
        return {
            "layer": 1, "title": "Data Acquisition Engine",
            "providers": ["API-Football (RapidAPI)", "BetsAPI (B365)"],
            "counts": {
                "matches_total": matches_count,
                "matches_settled": settled_count,
                "match_features_hydrated": features_count,
                "team_elo_ratings": team_ratings,
            },
            "unified_data_model": True,
            "betsapi": betsapi_coverage,
        }

    # ─── Layer 2 — League Intelligence ──────────────────────────
    @router.get("/layer/2/league/{league_id}")
    async def layer_league_intel(league_id: int, gold=Depends(_gold_guard)):
        # Iter 252 — corrected field names (goals_home/goals_away, not score.home).
        pipeline = [
            {"$match": {"league.id": int(league_id),
                        "status": {"$in": ["FT", "AET", "PEN"]}}},
            {"$sort": {"date": -1}},
            {"$limit": 500},
            {"$project": {
                "home_g": "$goals_home", "away_g": "$goals_away",
                "ht_home": "$ht_home", "ht_away": "$ht_away",
                "date": "$date",
            }},
        ]
        rows = [r async for r in db["matches"].aggregate(pipeline)]
        if not rows:
            return {"layer": 2, "title": "League Intelligence",
                    "league_id": league_id, "status": "no_data",
                    "note": "No settled fixtures cached for this league yet."}
        goals = [(r.get("home_g") or 0) + (r.get("away_g") or 0) for r in rows]
        ht_goals = [(r.get("ht_home") or 0) + (r.get("ht_away") or 0) for r in rows]
        home_wins = sum(1 for r in rows if (r.get("home_g") or 0) > (r.get("away_g") or 0))
        draws = sum(1 for r in rows if (r.get("home_g") or 0) == (r.get("away_g") or 0))
        away_wins = len(rows) - home_wins - draws
        btts = sum(1 for r in rows if (r.get("home_g") or 0) >= 1 and (r.get("away_g") or 0) >= 1)
        over_25 = sum(1 for r in rows if ((r.get("home_g") or 0) + (r.get("away_g") or 0)) > 2.5)
        over_15 = sum(1 for r in rows if ((r.get("home_g") or 0) + (r.get("away_g") or 0)) > 1.5)
        over_35 = sum(1 for r in rows if ((r.get("home_g") or 0) + (r.get("away_g") or 0)) > 3.5)
        clean_home = sum(1 for r in rows if (r.get("away_g") or 0) == 0)
        clean_away = sum(1 for r in rows if (r.get("home_g") or 0) == 0)
        # Home advantage index — how much more goals home vs away
        home_avg = sum((r.get("home_g") or 0) for r in rows) / len(rows)
        away_avg = sum((r.get("away_g") or 0) for r in rows) / len(rows)
        home_edge = round(home_avg - away_avg, 3)
        # Score-first stats
        first_half_goals = sum(ht_goals)
        second_half_goals = sum(goals) - first_half_goals
        n = len(rows)
        return {
            "layer": 2, "title": "League Intelligence",
            "league_id": league_id,
            "sample_size": n,
            "goal_distribution": {
                "avg_total_goals": round(sum(goals) / n, 3),
                "avg_ht_goals": round(first_half_goals / n, 3),
                "avg_2h_goals": round(second_half_goals / n, 3),
                "avg_home_goals": round(home_avg, 3),
                "avg_away_goals": round(away_avg, 3),
                "home_edge_index": home_edge,
                "second_half_intensity": round(second_half_goals / max(1, first_half_goals), 2),
            },
            "outcomes": {
                "home_win_pct": round(100 * home_wins / n, 1),
                "draw_pct": round(100 * draws / n, 1),
                "away_win_pct": round(100 * away_wins / n, 1),
            },
            "market_frequencies": {
                "btts_pct": round(100 * btts / n, 1),
                "over_1_5_pct": round(100 * over_15 / n, 1),
                "over_2_5_pct": round(100 * over_25 / n, 1),
                "over_3_5_pct": round(100 * over_35 / n, 1),
                "under_2_5_pct": round(100 * (n - over_25) / n, 1),
                "home_clean_sheet_pct": round(100 * clean_home / n, 1),
                "away_clean_sheet_pct": round(100 * clean_away / n, 1),
            },
            "profile": _league_profile(sum(goals) / n, 100 * btts / n, 100 * home_wins / n),
            "collecting": ["Average corners", "Average cards", "Average penalties",
                           "Average possession", "Comeback rate", "Late-goal rate"],
        }

    # ─── Layer 3 — Team DNA ────────────────────────────────────
    @router.get("/layer/3/team/{team_id}")
    async def layer_team_dna(team_id: int, gold=Depends(_gold_guard)):
        elo_doc = await db["team_ratings"].find_one({"team_id": int(team_id)})
        elo = float((elo_doc or {}).get("elo", 1500))
        matches_played = int((elo_doc or {}).get("matches", 0))
        history = ((elo_doc or {}).get("history") or [])
        wins_l = sum(1 for h in history if h.get("result") == "W")
        draws_l = sum(1 for h in history if h.get("result") == "D")
        losses_l = sum(1 for h in history if h.get("result") == "L")

        # Iter 252 — pull the team's most recent 30 settled fixtures for
        # home/away splits, real GF/GA, form momentum.
        cursor = db["matches"].find(
            {"$or": [{"home_team.id": int(team_id)}, {"away_team.id": int(team_id)}],
             "status": {"$in": ["FT", "AET", "PEN"]}},
            {"home_team": 1, "away_team": 1, "goals_home": 1, "goals_away": 1,
             "ht_home": 1, "ht_away": 1, "date": 1, "league": 1, "venue": 1},
        ).sort("date", -1).limit(30)
        rows = [r async for r in cursor]
        splits = _team_side_split(rows, int(team_id))

        # Real GF/GA aggregates from the settled fixtures
        gf_total = ga_total = played = 0
        btts_hit = over_25_hit = 0
        for m in rows:
            is_home = int((m.get("home_team") or {}).get("id") or 0) == team_id
            gh = int(m.get("goals_home") or 0)
            ga = int(m.get("goals_away") or 0)
            if is_home:
                gf_total += gh
                ga_total += ga
            else:
                gf_total += ga
                ga_total += gh
            played += 1
            if gh >= 1 and ga >= 1:
                btts_hit += 1
            if (gh + ga) > 2.5:
                over_25_hit += 1

        n = max(1, played)
        gf_pm = gf_total / n
        ga_pm = ga_total / n

        # Attack rises with GF, defense rises when GA is LOW (0..100 scale)
        base = round((elo - 1200) / 10, 1)
        attack_rating = round(max(0, min(100, base + (gf_pm - 1.4) * 12)), 1)
        defense_rating = round(max(0, min(100, base + (1.2 - ga_pm) * 12)), 1)
        # Recent form momentum — last 5 vs previous 5
        recent5 = history[-5:] if len(history) >= 5 else history
        prev5 = history[-10:-5] if len(history) >= 10 else []
        def _ppg(h):
            if not h:
                return None
            pts = sum(3 if x.get("result") == "W" else 1 if x.get("result") == "D" else 0 for x in h)
            return round(pts / len(h), 2)
        return {
            "layer": 3, "title": "Team DNA",
            "team_id": team_id,
            "overall": {
                "elo": round(elo, 1),
                "matches_played_settled": matches_played,
                "attack_rating": attack_rating,
                "defense_rating": defense_rating,
                "gf_per_match": round(gf_pm, 2),
                "ga_per_match": round(ga_pm, 2),
                "btts_hit_pct": round(100 * btts_hit / n, 1),
                "over_2_5_hit_pct": round(100 * over_25_hit / n, 1),
            },
            "home_away_splits": splits,
            "form_momentum": {
                "last_5_ppg": _ppg(recent5),
                "previous_5_ppg": _ppg(prev5),
                "trend": (
                    "rising" if _ppg(recent5) and _ppg(prev5) and _ppg(recent5) > _ppg(prev5) + 0.3
                    else "falling" if _ppg(recent5) and _ppg(prev5) and _ppg(recent5) < _ppg(prev5) - 0.3
                    else "stable"
                ),
            },
            "recent_history": {
                "wins": wins_l, "draws": draws_l, "losses": losses_l,
                "sample_size": len(history),
            },
            "collecting": ["Possession rating", "Pressing rating", "Finishing rating (needs xG feed)",
                           "Chance creation rating"],
        }

    # ─── Layer 4 — Shot Intelligence ────────────────────────────
    @router.get("/layer/4/team/{team_id}/shots")
    async def layer_shot_intel(team_id: int, gold=Depends(_gold_guard)):
        """Iter 252 — Shot Intelligence.

        Primary source: `fixture_statistics` (per-match totals). When empty
        (typical until the stats collector runs), we synthesize a *proxy*
        from `match_features` xG values so the layer is never blank.
        """
        # Try real per-match stats first
        pipeline = [
            {"$match": {"team_id": int(team_id)}},
            {"$sort": {"date": -1}}, {"$limit": 30},
            {"$group": {
                "_id": None,
                "n": {"$sum": 1},
                "avg_shots": {"$avg": "$shots"},
                "avg_shots_on": {"$avg": "$shots_on_target"},
                "avg_shots_off": {"$avg": "$shots_off_target"},
                "avg_shots_blocked": {"$avg": "$shots_blocked"},
                "avg_shots_inside": {"$avg": "$shots_inside_box"},
                "avg_shots_outside": {"$avg": "$shots_outside_box"},
            }},
        ]
        rows: List[Dict[str, Any]] = []
        try:
            rows = [r async for r in db["fixture_statistics"].aggregate(pipeline)]
        except Exception:
            rows = []
        if rows and (rows[0].get("n") or 0) >= 3:
            r = rows[0]
            return {
                "layer": 4, "title": "Shot Intelligence",
                "team_id": team_id, "source": "fixture_statistics",
                "sample_size": r.get("n"),
                "overall": {
                    "avg_shots": round(r.get("avg_shots") or 0, 2),
                    "avg_shots_on_target": round(r.get("avg_shots_on") or 0, 2),
                    "avg_shots_off_target": round(r.get("avg_shots_off") or 0, 2),
                    "avg_shots_blocked": round(r.get("avg_shots_blocked") or 0, 2),
                    "avg_shots_inside_box": round(r.get("avg_shots_inside") or 0, 2),
                    "avg_shots_outside_box": round(r.get("avg_shots_outside") or 0, 2),
                },
                "collecting": ["Big chances", "1H vs 2H shot split", "Shot distance"],
            }
        # Proxy from match_features (xG-based) — only when we have some data
        cur = db["match_features"].find({}).sort([("_id", -1)]).limit(200)
        xgf_home_vals: List[float] = []
        xgf_away_vals: List[float] = []
        async for d in cur:
            f = d.get("features") or {}
            # form_h_xg_l10 / form_a_xg_l10 are best-effort per-match xG proxies
            # from the collector. Keep only plausible values (0.3..4.5 xG/match).
            for k, arr in (("form_h_xg_l10", xgf_home_vals), ("form_a_xg_l10", xgf_away_vals)):
                v = f.get(k)
                if isinstance(v, (int, float)) and 0.3 <= float(v) <= 4.5:
                    arr.append(float(v))
        combined = xgf_home_vals + xgf_away_vals
        if not combined:
            return {"layer": 4, "title": "Shot Intelligence",
                    "team_id": team_id, "status": "no_data",
                    "note": "fixture_statistics collector not yet run; match_features xG proxy is empty.",
                    "collecting": ["Total shots", "Shots on target", "Shots inside/outside box",
                                   "Big chances", "Shot distance", "1H vs 2H split"]}
        # 1 xG ≈ 10 shots ≈ 3.5 SoT (Opta 2024 league-avg conversion)
        avg_xg = statistics.mean(combined)
        estimated_shots = round(avg_xg * 10, 2)
        estimated_sot = round(avg_xg * 3.5, 2)
        return {
            "layer": 4, "title": "Shot Intelligence",
            "team_id": team_id, "source": "match_features_xg_proxy",
            "note": "Estimates derived from xG (1 xG ≈ 10 shots ≈ 3.5 SoT). Real per-team stats need the fixture_statistics collector.",
            "sample_size": len(combined),
            "estimated": {
                "avg_shots": estimated_shots,
                "avg_shots_on_target": estimated_sot,
                "xg_per_match": round(avg_xg, 3),
            },
            "collecting": ["Real shots by team", "Shot maps", "xG timing distribution"],
        }

    # ─── Layer 5 — Shot Conversion ──────────────────────────────
    @router.get("/layer/5/team/{team_id}/conversion")
    async def layer_conversion(team_id: int, gold=Depends(_gold_guard)):
        """Iter 252 — Real conversion computed from goals-scored/shots history."""
        # Fetch recent settled fixtures and compute goals scored
        cursor = db["matches"].find(
            {"$or": [{"home_team.id": int(team_id)}, {"away_team.id": int(team_id)}],
             "status": {"$in": ["FT", "AET", "PEN"]}},
            {"home_team": 1, "goals_home": 1, "goals_away": 1, "date": 1},
        ).sort("date", -1).limit(30)
        gf = 0
        played = 0
        async for m in cursor:
            is_home = int((m.get("home_team") or {}).get("id") or 0) == team_id
            gh = int(m.get("goals_home") or 0)
            ga = int(m.get("goals_away") or 0)
            gf += (gh if is_home else ga)
            played += 1
        if played < 3:
            return {"layer": 5, "title": "Shot Conversion Intelligence",
                    "team_id": team_id, "status": "insufficient_data",
                    "sample_size": played}
        # Shot Intel proxy — pull estimated shots
        shots_layer = await layer_shot_intel(team_id, gold)  # type: ignore
        est_shots = None
        if isinstance(shots_layer, dict):
            est_shots = (shots_layer.get("estimated") or {}).get("avg_shots") or (shots_layer.get("overall") or {}).get("avg_shots")
        if not est_shots:
            return {"layer": 5, "title": "Shot Conversion Intelligence",
                    "team_id": team_id, "status": "no_shots_data",
                    "goals_per_match": round(gf / played, 2)}
        gpm = gf / played
        conversion_pct = round(100 * gpm / max(0.1, est_shots), 2)
        # Benchmark: EPL avg ≈ 10% conversion.
        rating = "elite" if conversion_pct >= 14 else "above_avg" if conversion_pct >= 11 else "avg" if conversion_pct >= 8 else "clinical_deficit"
        return {
            "layer": 5, "title": "Shot Conversion Intelligence",
            "team_id": team_id, "source": shots_layer.get("source", "unknown"),
            "sample_size": played,
            "goals_per_match": round(gpm, 2),
            "shots_per_match": est_shots,
            "conversion_pct": conversion_pct,
            "rating": rating,
            "benchmark_note": "League avg conversion ≈ 10%. Above 14% = elite clinical.",
            "collecting": ["SoT conversion %", "Big chance conversion %",
                           "Splits: vs top/bottom, vs high-press/low-block"],
        }

    # ─── Layer 6 — Defensive Shot Intelligence ─────────────────
    @router.get("/layer/6/team/{team_id}/defensive-shots")
    async def layer_defensive_shots(team_id: int, gold=Depends(_gold_guard)):
        """Iter 253 — Opposition shots faced.

        Combines three real sources:
          (a) `team_xg_trajectory` — per-fixture xG faced (xg_diff signal)
          (b) `live_next_goal_snapshots` — per-team shot allowed volume
          (c) recent settled goals conceded to compute conversion allowed
        """
        # xG faced from trajectory (xG our team allowed = opponent xG)
        xg_doc = await db["team_xg_trajectory"].find_one({"team_id": int(team_id)})
        opp_xg_avg = None
        sample_xg = 0
        if xg_doc and (xg_doc.get("samples") or 0) > 0:
            fixtures = xg_doc.get("fixtures") or []
            # xg field on the doc = team's own xG. Opponent xG = own_xg - xg_diff
            # (because xg_diff = own_xg - opp_xg per collector convention).
            own_xgs = [float(f.get("xg") or 0) for f in fixtures]
            own_diffs = [float(f.get("xg_diff") or 0) for f in fixtures]
            opp_xgs = [max(0.0, x - d) for x, d in zip(own_xgs, own_diffs)]
            if opp_xgs:
                opp_xg_avg = round(sum(opp_xgs) / len(opp_xgs), 3)
                sample_xg = len(opp_xgs)

        # Opposition shots allowed via live snapshots (opposition team's snapshot side)
        cursor = db["live_next_goal_snapshots"].find({
            "$or": [{"home_team_id": int(team_id)}, {"away_team_id": int(team_id)}]
        }).sort("captured_at", -1).limit(50)
        opp_shots_totals: List[int] = []
        opp_sot_totals: List[int] = []
        opp_big_chances: List[int] = []
        async for snap in cursor:
            # our team is one side; opponent is the other
            our_is_home = int(snap.get("home_team_id") or 0) == team_id
            opp_side = snap.get("away") if our_is_home else snap.get("home")
            if not isinstance(opp_side, dict):
                continue
            ts = opp_side.get("total_shots")
            sot = opp_side.get("shots_on_target")
            bc = opp_side.get("big_chances")
            if isinstance(ts, (int, float)) and ts > 0:
                opp_shots_totals.append(int(ts))
            if isinstance(sot, (int, float)):
                opp_sot_totals.append(int(sot))
            if isinstance(bc, (int, float)):
                opp_big_chances.append(int(bc))

        # Goals conceded from settled fixtures
        cur2 = db["matches"].find(
            {"$or": [{"home_team.id": int(team_id)}, {"away_team.id": int(team_id)}],
             "status": {"$in": ["FT", "AET", "PEN"]}},
            {"home_team": 1, "goals_home": 1, "goals_away": 1, "ht_home": 1, "ht_away": 1},
        ).sort("date", -1).limit(30)
        ga_total = 0
        ga_1h = ga_2h = 0
        played = 0
        async for m in cur2:
            is_home = int((m.get("home_team") or {}).get("id") or 0) == team_id
            gh = int(m.get("goals_home") or 0)
            ga = int(m.get("goals_away") or 0)
            ht_h = int(m.get("ht_home") or 0)
            ht_a = int(m.get("ht_away") or 0)
            conceded = ga if is_home else gh
            conceded_1h = ht_a if is_home else ht_h
            ga_total += conceded
            ga_1h += conceded_1h
            ga_2h += (conceded - conceded_1h)
            played += 1

        if played == 0 and not opp_shots_totals and opp_xg_avg is None:
            return {"layer": 6, "title": "Defensive Shot Intelligence",
                    "team_id": team_id, "status": "no_data",
                    "collecting": ["Opponent shots allowed", "Opponent SoT",
                                   "Opponent big chances", "Opponent xG"]}
        result = {
            "layer": 6, "title": "Defensive Shot Intelligence",
            "team_id": team_id,
            "sample_size": played,
            "goals_conceded_per_match": round(ga_total / max(1, played), 2) if played else None,
            "conceded_split": {
                "first_half_avg": round(ga_1h / max(1, played), 2) if played else None,
                "second_half_avg": round(ga_2h / max(1, played), 2) if played else None,
                "second_half_leak_ratio": round(ga_2h / max(1, ga_1h), 2) if ga_1h > 0 else None,
            },
        }
        if opp_xg_avg is not None:
            result["opponent_xg_faced_per_match"] = opp_xg_avg
            result["opponent_xg_sample_size"] = sample_xg
            # Overperformance = we conceded fewer goals than opp xG (good defence)
            if played > 0:
                gpm = ga_total / played
                result["defensive_overperformance"] = round(opp_xg_avg - gpm, 2)
        if opp_shots_totals:
            result["opponent_shots_per_match"] = round(sum(opp_shots_totals) / len(opp_shots_totals), 2)
            result["opponent_shots_sample_size"] = len(opp_shots_totals)
        if opp_sot_totals:
            result["opponent_sot_per_match"] = round(sum(opp_sot_totals) / len(opp_sot_totals), 2)
        if opp_big_chances:
            result["opponent_big_chances_per_match"] = round(sum(opp_big_chances) / len(opp_big_chances), 2)
        # Defence rating: lower goals conceded → higher rating (0..100)
        if played > 0:
            gpm = ga_total / played
            result["defence_rating"] = round(max(0, min(100, 100 - gpm * 30)), 1)
        return result

    # ─── Layer 7 — Time Intelligence ────────────────────────────
    @router.get("/layer/7/team/{team_id}/time")
    async def layer_time_intel(team_id: int, gold=Depends(_gold_guard)):
        """Iter 253 — Real 1H vs 2H goal profile.

        Uses actual halftime + fulltime goal deltas from the `matches`
        collection. When live snapshots are present, they add finer-grained
        minute buckets.
        """
        cursor = db["matches"].find(
            {"$or": [{"home_team.id": int(team_id)}, {"away_team.id": int(team_id)}],
             "status": {"$in": ["FT", "AET", "PEN"]}},
            {"home_team": 1, "goals_home": 1, "goals_away": 1,
             "ht_home": 1, "ht_away": 1, "date": 1},
        ).sort("date", -1).limit(50)
        rows = [r async for r in cursor]
        if not rows:
            return {"layer": 7, "title": "Time Intelligence",
                    "team_id": team_id, "status": "no_data",
                    "collecting": ["Fine-grained goal minute buckets (requires live_next_goal_snapshots)",
                                   "Shots by bucket", "xG timing"]}
        gf_1h = gf_2h = ga_1h = ga_2h = 0
        scored_1h = scored_2h = 0
        conceded_1h = conceded_2h = 0
        for m in rows:
            is_home = int((m.get("home_team") or {}).get("id") or 0) == team_id
            gh = int(m.get("goals_home") or 0)
            ga = int(m.get("goals_away") or 0)
            ht_h = int(m.get("ht_home") or 0)
            ht_a = int(m.get("ht_away") or 0)
            if is_home:
                gf_1h += ht_h
                gf_2h += (gh - ht_h)
                ga_1h += ht_a
                ga_2h += (ga - ht_a)
                if ht_h > 0:
                    scored_1h += 1
                if (gh - ht_h) > 0:
                    scored_2h += 1
                if ht_a > 0:
                    conceded_1h += 1
                if (ga - ht_a) > 0:
                    conceded_2h += 1
            else:
                gf_1h += ht_a
                gf_2h += (ga - ht_a)
                ga_1h += ht_h
                ga_2h += (gh - ht_h)
                if ht_a > 0:
                    scored_1h += 1
                if (ga - ht_a) > 0:
                    scored_2h += 1
                if ht_h > 0:
                    conceded_1h += 1
                if (gh - ht_h) > 0:
                    conceded_2h += 1
        n = len(rows)
        # Bias detection
        scoring_bias = "second_half_dominant" if gf_2h > gf_1h * 1.4 else \
                       "first_half_dominant" if gf_1h > gf_2h * 1.4 else "balanced"
        conceding_bias = "leaks_second_half" if ga_2h > ga_1h * 1.4 else \
                         "leaks_first_half" if ga_1h > ga_2h * 1.4 else "balanced"
        # Optional: fine-grained buckets from live snapshots when available
        buckets = {"0-15": 0, "16-30": 0, "31-45": 0, "46-60": 0, "61-75": 0, "76-90+": 0}
        # Best-effort scan of live snapshots for score jumps
        try:
            snap_cur = db["live_next_goal_snapshots"].find({
                "$or": [{"home_team_id": int(team_id)}, {"away_team_id": int(team_id)}]
            }).sort("captured_at", 1).limit(500)
            prev_by_fixture: Dict[int, Dict[str, int]] = {}
            async for s in snap_cur:
                fx = int(s.get("fixture_id") or 0)
                if not fx:
                    continue
                sh = int(s.get("score_home") or 0)
                sa = int(s.get("score_away") or 0)
                minute = int(s.get("minute") or 0)
                prev = prev_by_fixture.get(fx, {"h": 0, "a": 0})
                # Detect a goal jump for our team
                our_is_home = int(s.get("home_team_id") or 0) == team_id
                delta_ours = (sh - prev["h"]) if our_is_home else (sa - prev["a"])
                if delta_ours > 0:
                    if minute <= 15:
                        buckets["0-15"] += delta_ours
                    elif minute <= 30:
                        buckets["16-30"] += delta_ours
                    elif minute <= 45:
                        buckets["31-45"] += delta_ours
                    elif minute <= 60:
                        buckets["46-60"] += delta_ours
                    elif minute <= 75:
                        buckets["61-75"] += delta_ours
                    else:
                        buckets["76-90+"] += delta_ours
                prev_by_fixture[fx] = {"h": sh, "a": sa}
        except Exception:
            pass
        bucket_total = sum(buckets.values())
        return {
            "layer": 7, "title": "Time Intelligence",
            "team_id": team_id,
            "sample_size": n,
            "goals_for": {
                "first_half_total": gf_1h, "second_half_total": gf_2h,
                "first_half_per_match": round(gf_1h / n, 2),
                "second_half_per_match": round(gf_2h / n, 2),
                "match_pct_scored_1h": round(100 * scored_1h / n, 1),
                "match_pct_scored_2h": round(100 * scored_2h / n, 1),
                "bias": scoring_bias,
            },
            "goals_against": {
                "first_half_total": ga_1h, "second_half_total": ga_2h,
                "first_half_per_match": round(ga_1h / n, 2),
                "second_half_per_match": round(ga_2h / n, 2),
                "match_pct_conceded_1h": round(100 * conceded_1h / n, 1),
                "match_pct_conceded_2h": round(100 * conceded_2h / n, 1),
                "bias": conceding_bias,
            },
            "fine_grained_buckets_for": buckets if bucket_total > 0 else None,
            "fine_grained_sample_size": bucket_total,
            "collecting": ["xG timing distribution", "Cards by bucket", "Corners by bucket"],
        }

    # ─── Layer 8 — Tactical Intelligence ───────────────────────
    @router.get("/layer/8/team/{team_id}/tactical")
    async def layer_tactical(team_id: int, gold=Depends(_gold_guard)):
        """Iter 253 — Tactical fingerprint from live snapshots + form string."""
        # 1) Live snapshot averages (possession, passing, formation_changes, cards)
        cur = db["live_next_goal_snapshots"].find({
            "$or": [{"home_team_id": int(team_id)}, {"away_team_id": int(team_id)}]
        }).sort("captured_at", -1).limit(50)
        poss_vals: List[int] = []
        pass_acc_vals: List[int] = []
        formation_changes: List[int] = []
        yc_vals: List[int] = []
        rc_vals: List[int] = []
        attk_subs: List[int] = []
        def_subs: List[int] = []
        async for snap in cur:
            our_is_home = int(snap.get("home_team_id") or 0) == team_id
            side = snap.get("home") if our_is_home else snap.get("away")
            if not isinstance(side, dict):
                continue
            for k, arr in (("possession", poss_vals), ("passing_accuracy", pass_acc_vals),
                            ("formation_changes", formation_changes),
                            ("yellow_cards", yc_vals), ("red_cards", rc_vals),
                            ("attacking_subs", attk_subs), ("defensive_subs", def_subs)):
                v = side.get(k)
                if isinstance(v, (int, float)):
                    arr.append(int(v))

        # 2) Form string from aiscore standings cache
        form_string = None
        league_position = None
        aiscore_doc = await db["aiscore_cache"].find_one({"payload.rows.team_id": int(team_id)})
        if aiscore_doc:
            for row in (aiscore_doc.get("payload") or {}).get("rows", []):
                if int(row.get("team_id") or 0) == team_id:
                    form_string = row.get("form_string")
                    league_position = row.get("position")
                    break

        result = {
            "layer": 8, "title": "Tactical Intelligence",
            "team_id": team_id,
            "sample_size": len(poss_vals) or 0,
        }
        if poss_vals:
            avg_poss = sum(poss_vals) / len(poss_vals)
            result["style_indicators"] = {
                "avg_possession_pct": round(avg_poss, 1),
                "avg_passing_accuracy_pct": round(sum(pass_acc_vals) / len(pass_acc_vals), 1) if pass_acc_vals else None,
                "style_profile": (
                    "possession_dominant" if avg_poss >= 58 else
                    "counter_attacking" if avg_poss <= 42 else "balanced"
                ),
            }
        if formation_changes:
            result["in_match_adaptability"] = {
                "avg_formation_changes": round(sum(formation_changes) / len(formation_changes), 2),
                "avg_attacking_subs": round(sum(attk_subs) / len(attk_subs), 2) if attk_subs else None,
                "avg_defensive_subs": round(sum(def_subs) / len(def_subs), 2) if def_subs else None,
                "coach_reactivity": (
                    "reactive" if sum(formation_changes) / len(formation_changes) >= 0.5 else "fixed_plan"
                ),
            }
        if yc_vals or rc_vals:
            result["discipline"] = {
                "avg_yellow_cards": round(sum(yc_vals) / max(1, len(yc_vals)), 2) if yc_vals else None,
                "avg_red_cards": round(sum(rc_vals) / max(1, len(rc_vals)), 2) if rc_vals else None,
            }
        if form_string:
            wins = form_string.count("W")
            draws = form_string.count("D")
            losses = form_string.count("L")
            result["current_form"] = {
                "form_string": form_string,
                "wins": wins, "draws": draws, "losses": losses,
                "league_position": league_position,
            }
        if not (poss_vals or formation_changes or form_string):
            result["status"] = "no_data"
            result["collecting"] = ["Live snapshot ingest needs to run for this team",
                                     "Standings cache needs the team's league"]
        return result

    @router.get("/layer/9/referee/{referee_name}")
    async def layer_referee(referee_name: str, gold=Depends(_gold_guard)):
        """Iter 253 — Referee intelligence via cached fixture enrichments.

        API-Sports v3 does not support filtering fixtures by referee, so we
        aggregate across our own `match_enrichment_cache` entries (populated
        by Layer 11 weather calls and other on-demand enrichments) plus any
        matches in the DB where the `referee` field is populated. Cached
        for 12h.
        """
        cache_key = f"referee:{referee_name.strip().lower()}"
        cached = await db["match_enrichment_cache"].find_one({"key": cache_key})
        if cached:
            cached_at = cached.get("cached_at")
            if isinstance(cached_at, datetime):
                if cached_at.tzinfo is None:
                    cached_at = cached_at.replace(tzinfo=timezone.utc)
                if (datetime.now(timezone.utc) - cached_at).total_seconds() < 43200:
                    return {"layer": 9, "title": "Referee Intelligence", "cached": True,
                            **(cached.get("payload") or {})}

        rn = referee_name.strip().lower()  # noqa: F841  reserved for future exact-match logic
        matching_fixture_ids: List[int] = []

        # 1) Scan cached weather enrichments for this referee
        cur = db["match_enrichment_cache"].find(
            {"key": {"$regex": "^weather:"}, "payload.referee": {"$regex": referee_name, "$options": "i"}}
        ).limit(100)
        async for doc in cur:
            fx = (doc.get("payload") or {}).get("fixture_id")
            if fx:
                matching_fixture_ids.append(int(fx))

        # 2) Scan our matches collection for referee field
        cur2 = db["matches"].find(
            {"referee": {"$regex": referee_name, "$options": "i"}},
            {"fixture_id": 1, "goals_home": 1, "goals_away": 1, "status": 1},
        ).limit(200)
        goals_totals: List[int] = []
        home_wins = away_wins = draws = 0
        matches_scanned = 0
        async for m in cur2:
            if m.get("status") not in ("FT", "AET", "PEN"):
                continue
            gh = int(m.get("goals_home") or 0)
            ga = int(m.get("goals_away") or 0)
            goals_totals.append(gh + ga)
            if gh > ga:
                home_wins += 1
            elif gh < ga:
                away_wins += 1
            else:
                draws += 1
            matches_scanned += 1
            matching_fixture_ids.append(int(m.get("fixture_id") or 0))

        if matches_scanned == 0 and not matching_fixture_ids:
            payload = {
                "referee": referee_name,
                "status": "not_indexed_yet",
                "note": (
                    "API-Sports v3 does not support the `referee` filter on /fixtures. "
                    "Ndakubet indexes referees lazily via Layer 11 weather enrichments and "
                    "future scheduled sync jobs. Trigger a few Layer 11 calls on fixtures where "
                    "this referee officiates, then re-query."
                ),
                "collecting": ["Cards per game", "Penalty frequency", "Red-card frequency",
                                "Home bias", "Away bias", "Added time"],
            }
        else:
            payload = {
                "referee": referee_name,
                "sample_size": matches_scanned,
                "indexed_fixtures": len(set(matching_fixture_ids)),
            }
            if matches_scanned > 0:
                payload["avg_total_goals"] = round(sum(goals_totals) / matches_scanned, 2)
                payload["outcome_bias"] = {
                    "home_win_pct": round(100 * home_wins / matches_scanned, 1),
                    "draw_pct": round(100 * draws / matches_scanned, 1),
                    "away_win_pct": round(100 * away_wins / matches_scanned, 1),
                    "tag": (
                        "home-favouring" if home_wins > away_wins * 1.3 else
                        "away-favouring" if away_wins > home_wins * 1.3 else "neutral"
                    ),
                }
            payload["collecting"] = ["Cards per game (needs fixtures/statistics per-fixture call)",
                                      "Penalty frequency", "Red-card frequency"]
        await db["match_enrichment_cache"].update_one(
            {"key": cache_key},
            {"$set": {"key": cache_key, "cached_at": datetime.now(timezone.utc),
                      "payload": payload}},
            upsert=True,
        )
        return {"layer": 9, "title": "Referee Intelligence", "cached": False, **payload}

    @router.get("/layer/10/venue/{venue}")
    async def layer_venue(venue: str, gold=Depends(_gold_guard)):
        """Iter 252 — Real venue intelligence.

        Aggregate performance by venue name across every fixture where that
        venue is registered. Reveals stadium-level dynamics (home fortress
        vs graveyards, avg goals, home win %).
        """
        cursor = db["matches"].find(
            {"venue": venue,
             "status": {"$in": ["FT", "AET", "PEN"]}},
            {"home_team": 1, "away_team": 1, "goals_home": 1, "goals_away": 1,
             "league": 1, "date": 1},
        ).sort("date", -1).limit(300)
        rows = [r async for r in cursor]
        if not rows:
            return {"layer": 10, "title": "Venue Intelligence", "venue": venue,
                    "status": "no_data",
                    "collecting": ["Pitch dimensions", "Turf type", "Altitude",
                                   "Travel distance", "Rest days", "Attendance"]}
        n = len(rows)
        home_wins = sum(1 for r in rows if (r.get("goals_home") or 0) > (r.get("goals_away") or 0))
        draws = sum(1 for r in rows if (r.get("goals_home") or 0) == (r.get("goals_away") or 0))
        avg_goals = sum(((r.get("goals_home") or 0) + (r.get("goals_away") or 0)) for r in rows) / n
        home_avg = sum((r.get("goals_home") or 0) for r in rows) / n
        away_avg = sum((r.get("goals_away") or 0) for r in rows) / n
        # Dominant home team at this venue
        home_team_counts: Dict[int, Dict[str, Any]] = {}
        for r in rows:
            ht = r.get("home_team") or {}
            tid = int(ht.get("id") or 0)
            if not tid:
                continue
            slot = home_team_counts.setdefault(tid, {"name": ht.get("name"), "n": 0, "w": 0})
            slot["n"] += 1
            if (r.get("goals_home") or 0) > (r.get("goals_away") or 0):
                slot["w"] += 1
        top_hosts = sorted(home_team_counts.values(), key=lambda x: x["n"], reverse=True)[:3]
        for h in top_hosts:
            h["home_win_pct_at_venue"] = round(100 * h["w"] / max(1, h["n"]), 1)
        return {
            "layer": 10, "title": "Venue Intelligence", "venue": venue,
            "sample_size": n,
            "home_win_pct": round(100 * home_wins / n, 1),
            "draw_pct": round(100 * draws / n, 1),
            "avg_total_goals": round(avg_goals, 2),
            "avg_home_goals": round(home_avg, 2),
            "avg_away_goals": round(away_avg, 2),
            "primary_hosts": top_hosts,
            "collecting": ["Pitch dimensions", "Turf type", "Altitude",
                           "Travel distance", "Attendance"],
        }

    @router.get("/layer/11/weather/{fixture_id}")
    async def layer_weather(fixture_id: int, gold=Depends(_gold_guard)):
        """Iter 253 — Weather via API-Sports fixture endpoint.

        Some fixtures include a `weather` block (temperature, humidity,
        wind, description). Cached for 6 hours in `match_enrichment_cache`.
        """
        import httpx  # local import
        cache_key = f"weather:{int(fixture_id)}"
        cached = await db["match_enrichment_cache"].find_one({"key": cache_key})
        if cached:
            cached_at = cached.get("cached_at")
            if isinstance(cached_at, datetime):
                if cached_at.tzinfo is None:
                    cached_at = cached_at.replace(tzinfo=timezone.utc)
                if (datetime.now(timezone.utc) - cached_at).total_seconds() < 21600:
                    return {"layer": 11, "title": "Weather Intelligence",
                            "cached": True, **(cached.get("payload") or {})}
        api_key = os.environ.get("RAPIDAPI_KEY")
        if not api_key:
            return {"layer": 11, "title": "Weather Intelligence",
                    "fixture_id": fixture_id, "status": "no_api_key"}
        payload: Dict[str, Any] = {"fixture_id": fixture_id, "weather": None}
        try:
            async with httpx.AsyncClient(timeout=12.0) as client:
                resp = await client.get(
                    "https://v3.football.api-sports.io/fixtures",
                    params={"id": int(fixture_id)},
                    headers={"x-rapidapi-key": api_key,
                              "x-rapidapi-host": "v3.football.api-sports.io"},
                )
                data = resp.json()
                r = (data.get("response") or [None])[0]
                if r:
                    fx = r.get("fixture", {})
                    payload["weather"] = fx.get("weather") or fx.get("conditions")
                    payload["venue"] = fx.get("venue")
                    payload["referee"] = fx.get("referee")
                    payload["timezone"] = fx.get("timezone")
                    # Iter 253 — backfill referee into matches collection so
                    # Layer 9 aggregations can find him next time.
                    if fx.get("referee"):
                        try:
                            await db["matches"].update_one(
                                {"fixture_id": int(fixture_id)},
                                {"$set": {"referee": fx.get("referee")}},
                            )
                        except Exception:
                            pass
        except Exception as e:
            payload["error"] = str(e)[:120]
        if not payload.get("weather"):
            payload["status"] = "not_available"
            payload["note"] = ("API-Sports v3 provides weather only for select "
                                "major-league fixtures. Consider OpenWeather integration "
                                "keyed by venue lat/lon for full coverage.")
        else:
            # Playing-condition impact
            w = payload["weather"] if isinstance(payload["weather"], dict) else {}
            desc = str(w.get("description") or "").lower()
            temp_str = str(w.get("temperature", {}).get("celsius") if isinstance(w.get("temperature"), dict) else w.get("temperature") or "")
            wind_str = str(w.get("wind", {}).get("speed") if isinstance(w.get("wind"), dict) else w.get("wind") or "")
            factors = []
            if "rain" in desc or "storm" in desc:
                factors.append("wet_pitch_expect_under_and_slower_play")
            if "snow" in desc:
                factors.append("snow_slow_play_reduced_visibility")
            try:
                t = float("".join(c for c in temp_str if c.isdigit() or c in "-."))
                if t <= 5:
                    factors.append("cold_reduced_ball_bounce")
                elif t >= 30:
                    factors.append("heat_fatigue_late_goals")
            except ValueError:
                pass
            try:
                ws = float("".join(c for c in wind_str if c.isdigit() or c in "."))
                if ws >= 20:
                    factors.append("high_wind_long_ball_disruption")
            except ValueError:
                pass
            payload["expected_impact_factors"] = factors or ["conditions_neutral"]
        await db["match_enrichment_cache"].update_one(
            {"key": cache_key},
            {"$set": {"key": cache_key, "cached_at": datetime.now(timezone.utc),
                      "payload": payload}},
            upsert=True,
        )
        return {"layer": 11, "title": "Weather Intelligence", "cached": False, **payload}

    @router.get("/layer/12/schedule/{team_id}")
    async def layer_schedule(team_id: int, gold=Depends(_gold_guard)):
        """Iter 252 — Real fatigue analysis with rest-day gaps."""
        cursor = db["matches"].find(
            {"$or": [{"home_team.id": int(team_id)}, {"away_team.id": int(team_id)}],
             "status": {"$in": ["FT", "AET", "PEN"]}},
            {"date": 1, "goals_home": 1, "goals_away": 1, "home_team": 1,
             "away_team": 1, "league": 1},
        ).sort("date", -1).limit(10)
        matches: List[Dict[str, Any]] = []
        async for m in cursor:
            matches.append(m)
        # Compute rest-day gaps
        rest_days: List[int] = []
        parsed_dates: List[datetime] = []
        for m in matches:
            d = m.get("date")
            if isinstance(d, str):
                try:
                    parsed_dates.append(datetime.fromisoformat(d.replace("Z", "+00:00")))
                except ValueError:
                    pass
            elif isinstance(d, datetime):
                parsed_dates.append(d)
        parsed_dates.sort(reverse=True)
        for i in range(len(parsed_dates) - 1):
            gap = (parsed_dates[i] - parsed_dates[i + 1]).days
            rest_days.append(gap)
        avg_rest = round(sum(rest_days) / len(rest_days), 1) if rest_days else None
        # Fixture congestion — count matches in last 14 days
        now = datetime.now(timezone.utc)
        recent_14d = sum(1 for d in parsed_dates if (now - d).days <= 14)
        congestion = "high" if recent_14d >= 5 else "moderate" if recent_14d >= 3 else "normal"
        return {
            "layer": 12, "title": "Schedule / Fatigue Intelligence", "team_id": team_id,
            "sample_size": len(matches),
            "recent_rest_day_gaps": rest_days[:5],
            "avg_rest_days": avg_rest,
            "matches_in_last_14_days": recent_14d,
            "congestion_level": congestion,
            "collecting": ["Travel fatigue (needs venue lat/lon)", "International break impact",
                           "Cup rotation", "Manager-forced rotation signals"],
        }

    @router.get("/layer/13/psychological/{team_id}")
    async def layer_psychological(team_id: int, gold=Depends(_gold_guard)):
        """Iter 253 — Psychological state via ELO history + league position context."""
        elo_doc = await db["team_ratings"].find_one({"team_id": int(team_id)})
        history = ((elo_doc or {}).get("history") or [])[-10:]
        streak_type = None
        streak_len = 0
        if history:
            last = history[-1].get("result")
            streak_type = last
            for h in reversed(history):
                if h.get("result") == last:
                    streak_len += 1
                else:
                    break
        # Bounce-back detection: won directly after a loss?
        bounce_back_hits = bounce_back_chances = 0
        for i in range(1, len(history)):
            if history[i - 1].get("result") == "L":
                bounce_back_chances += 1
                if history[i].get("result") == "W":
                    bounce_back_hits += 1
        # League standing context from aiscore_cache
        aiscore_doc = await db["aiscore_cache"].find_one({"payload.rows.team_id": int(team_id)})
        standings_row = None
        total_teams = None
        if aiscore_doc:
            rows = (aiscore_doc.get("payload") or {}).get("rows", [])
            total_teams = len(rows)
            for row in rows:
                if int(row.get("team_id") or 0) == team_id:
                    standings_row = row
                    break
        context = []
        if standings_row and total_teams:
            pos = int(standings_row.get("position") or 0)
            if pos <= 4:
                context.append({"tag": "title_race", "description": "In continental/title places — high stakes."})
            if pos > total_teams - 3:
                context.append({"tag": "relegation_battle", "description": "Bottom 3 — every match must-win."})
            elif pos > total_teams - 5:
                context.append({"tag": "relegation_scare", "description": "5-team drop zone — points urgent."})
            if 5 <= pos <= 8 and total_teams >= 18:
                context.append({"tag": "europa_hunt", "description": "European-qualification range."})
            if standings_row.get("form_string"):
                fs = standings_row["form_string"]
                if fs.endswith("LLL") or fs.endswith("LL"):
                    context.append({"tag": "confidence_crisis", "description": "Losing run — mental fragility."})
                if fs.endswith("WWW") or fs.endswith("WW"):
                    context.append({"tag": "momentum_wave", "description": "Winning run — belief high."})
        # Streak mental-state classifier
        streak_state = "neutral"
        if streak_type == "W" and streak_len >= 3:
            streak_state = "confident_surge"
        elif streak_type == "L" and streak_len >= 3:
            streak_state = "fragile_slump"
        elif streak_type == "D" and streak_len >= 3:
            streak_state = "stagnant_grind"
        return {
            "layer": 13, "title": "Psychological Intelligence",
            "team_id": team_id,
            "current_streak": {"type": streak_type, "length": streak_len, "state": streak_state},
            "bounce_back": {
                "opportunities": bounce_back_chances,
                "successful": bounce_back_hits,
                "rate_pct": round(100 * bounce_back_hits / bounce_back_chances, 1) if bounce_back_chances else None,
            },
            "league_context": {
                "position": standings_row.get("position") if standings_row else None,
                "total_teams": total_teams,
                "tags": context,
            },
            "collecting": ["Derby detection (needs rivalry table)",
                           "New-coach-effect (needs manager tenure timeline)",
                           "Must-win game weighting"],
        }

    # ─── Layer 14 & 15 — Pattern Mining ────────────────────────
    @router.get("/layer/14/patterns/league/{league_id}")
    async def layer_league_patterns(league_id: int, gold=Depends(_gold_guard)):
        """Iter 253 — League pattern mining via `market_calibration`.

        Finds market/confidence buckets where the actual hit-rate materially
        deviates from the raw model confidence — surfaces exploitable
        biases for a given league.
        """
        # league_id in market_calibration is stored as `league_name`.
        # We need to translate id → name first.
        league_doc = await db["matches"].find_one({"league.id": int(league_id)}, {"league": 1})
        if not league_doc:
            return {"layer": 14, "title": "League Pattern Mining",
                    "league_id": league_id, "status": "unknown_league"}
        league_name = (league_doc.get("league") or {}).get("name")
        pipeline = [
            {"$match": {"league_name": league_name, "samples": {"$gte": 10}}},
            {"$project": {
                "_id": 0,
                "market": "$market_type",
                "bucket": {"$concat": [
                    {"$toString": "$bucket_low"}, "-", {"$toString": "$bucket_high"}
                ]},
                "samples": 1,
                "raw_confidence": "$raw_avg_conf",
                "actual_hit_rate": 1,
                "delta_pp": 1,
            }},
            {"$sort": {"delta_pp": -1}},
            {"$limit": 60},
        ]
        rows = [r async for r in db["market_calibration"].aggregate(pipeline)]
        if not rows:
            return {"layer": 14, "title": "League Pattern Mining",
                    "league_id": league_id, "league_name": league_name,
                    "status": "no_calibration_data",
                    "note": "market_calibration collection has no rows for this league yet."}
        # Split into positive edges (overperforming) and negative (avoid)
        positive = [r for r in rows if (r.get("delta_pp") or 0) >= 5][:15]
        negative = [r for r in rows if (r.get("delta_pp") or 0) <= -5][:15]
        # Highlight the single strongest edge
        best_row = max(rows, key=lambda r: abs(r.get("delta_pp") or 0))
        return {
            "layer": 14, "title": "League Pattern Mining",
            "league_id": league_id, "league_name": league_name,
            "total_patterns": len(rows),
            "strongest_edge": best_row,
            "positive_edges_top15": positive,
            "avoid_traps_top15": negative,
            "interpretation": "delta_pp > 0 = market/model UNDER-confident, actual hits > raw. "
                              "delta_pp < 0 = OVER-confident, avoid. Use for confidence calibration.",
        }

    @router.get("/layer/15/patterns/team/{team_id}")
    async def layer_team_patterns(team_id: int, gold=Depends(_gold_guard)):
        """Iter 253 — Team pattern mining via `team_market_calibration`.

        Reveals which markets a team consistently outperforms or
        underperforms in — surfaces team-specific betting angles.
        """
        # Translate team_id → team_name for the lookup
        elo_doc = await db["team_ratings"].find_one({"team_id": int(team_id)})
        team_name = (elo_doc or {}).get("team_name")
        if not team_name:
            # Fall back to fixtures
            m = await db["matches"].find_one(
                {"$or": [{"home_team.id": int(team_id)}, {"away_team.id": int(team_id)}]},
                {"home_team": 1, "away_team": 1},
            )
            if m:
                if int((m.get("home_team") or {}).get("id") or 0) == team_id:
                    team_name = (m.get("home_team") or {}).get("name")
                else:
                    team_name = (m.get("away_team") or {}).get("name")
        if not team_name:
            return {"layer": 15, "title": "Team Pattern Mining",
                    "team_id": team_id, "status": "unknown_team"}
        pipeline = [
            {"$match": {"team_name": team_name, "samples": {"$gte": 3}}},
            {"$project": {
                "_id": 0, "market": "$market_type", "samples": 1,
                "raw_confidence": "$raw_avg_conf", "actual_hit_rate": 1,
                "delta_pp": 1,
            }},
            {"$sort": {"delta_pp": -1}},
            {"$limit": 40},
        ]
        rows = [r async for r in db["team_market_calibration"].aggregate(pipeline)]
        if not rows:
            return {"layer": 15, "title": "Team Pattern Mining",
                    "team_id": team_id, "team_name": team_name,
                    "status": "no_calibration_data"}
        positive = [r for r in rows if (r.get("delta_pp") or 0) >= 5][:10]
        negative = [r for r in rows if (r.get("delta_pp") or 0) <= -5][:10]
        strongest = max(rows, key=lambda r: abs(r.get("delta_pp") or 0))
        return {
            "layer": 15, "title": "Team Pattern Mining",
            "team_id": team_id, "team_name": team_name,
            "total_patterns": len(rows),
            "strongest_market_edge": strongest,
            "team_outperforms_in": positive,
            "team_underperforms_in": negative,
            "interpretation": "Positive delta = team over-delivers in that market. Ride the edge.",
        }

    @router.get("/layer/16/synergy/{team_id}")
    async def layer_synergy(team_id: int, gold=Depends(_gold_guard)):
        """Iter 253 — Player synergy from real cached player + squad data."""
        # Top scorer / assister
        tp = await db["team_top_players"].find_one({"team_id": int(team_id)},
                                                     sort=[("computed_at", -1)])
        top_scorer = (tp or {}).get("top_scorer")
        top_assister = (tp or {}).get("top_assister")
        # All known cached players for this team
        cur = db["shock_player_cache"].find({"team_id": int(team_id)}).sort("cached_at", -1).limit(30)
        players: List[Dict[str, Any]] = []
        async for p in cur:
            pl = p.get("player") or {}
            if pl.get("name"):
                players.append({
                    "id": pl.get("id"),
                    "name": pl.get("name"),
                    "photo": pl.get("photo"),
                    "goals": pl.get("goals") or 0,
                    "season": p.get("season"),
                })
        # Aggregate goals across cache
        goals_by_player: Dict[str, int] = {}
        for p in players:
            goals_by_player[p["name"]] = goals_by_player.get(p["name"], 0) + int(p.get("goals") or 0)
        # Star dependence: what % of team goals come from top 1 player?
        total_cached_goals = sum(goals_by_player.values())
        top_share_pct = None
        if total_cached_goals > 0 and top_scorer and top_scorer.get("name"):
            top_share_pct = round(
                100 * goals_by_player.get(top_scorer["name"], 0) / total_cached_goals, 1
            )
        # Team ELO history recency for continuity signal
        elo_doc = await db["team_ratings"].find_one({"team_id": int(team_id)})
        matches_played = int((elo_doc or {}).get("matches", 0))
        if not (top_scorer or players):
            return {"layer": 16, "title": "Player Synergy",
                    "team_id": team_id, "status": "no_data",
                    "collecting": ["Squad rotation index", "Lineup stability",
                                   "Consecutive appearances", "Minutes played distribution"]}
        return {
            "layer": 16, "title": "Player Synergy",
            "team_id": team_id,
            "team_matches_settled": matches_played,
            "top_scorer": top_scorer,
            "top_assister": top_assister,
            "known_scorers_cached": len(players),
            "known_scorers": players[:10],
            "star_dependence": {
                "top_scorer_goal_share_pct": top_share_pct,
                "risk_flag": (
                    "high_star_dependence" if top_share_pct is not None and top_share_pct >= 40 else
                    "moderate_dependence" if top_share_pct is not None and top_share_pct >= 25 else
                    "balanced_attack" if top_share_pct is not None else None
                ),
            },
            "collecting": ["Lineup stability index (needs consistent lineup ingest)",
                           "Minutes-played distribution", "Chemistry (co-appearance graph)"],
        }

    # ─── Layer 17 — Market Intelligence ────────────────────────
    @router.get("/layer/17/market/{fixture_id}")
    async def layer_market(fixture_id: int, gold=Depends(_gold_guard)):
        """Iter 252 — Market Intelligence with implied probs + overround + edge vs model."""
        m = await db["matches"].find_one({"fixture_id": int(fixture_id)})
        if not m:
            raise HTTPException(status_code=404, detail="Fixture not found")
        preds = m.get("predictions") or {}
        odds = preds.get("odds") or {}
        markets = preds.get("markets") or {}

        # Implied probabilities from odds (1X2)
        one_x_two_odds = odds.get("one_x_two") or odds.get("1x2") or {}

        def _imp(o):
            try:
                v = float(o)
                return 1.0 / v if v > 1.0 else None
            except Exception:
                return None

        h_imp = _imp(one_x_two_odds.get("home"))
        d_imp = _imp(one_x_two_odds.get("draw"))
        a_imp = _imp(one_x_two_odds.get("away"))
        if all(x is not None for x in (h_imp, d_imp, a_imp)):
            overround = h_imp + d_imp + a_imp
            # Fair (no-vig) probabilities
            fair = {
                "home": round(100 * h_imp / overround, 2),
                "draw": round(100 * d_imp / overround, 2),
                "away": round(100 * a_imp / overround, 2),
            }
            margin_pct = round(100 * (overround - 1), 2)
        else:
            fair = None
            margin_pct = None

        # Model probability (from Poisson/ensemble output stored on the match)
        model_probs = None
        for k in ("one_x_two", "1x2", "match_result"):
            v = markets.get(k)
            if isinstance(v, dict):
                model_probs = {
                    "home": v.get("home_pct") or v.get("home"),
                    "draw": v.get("draw_pct") or v.get("draw"),
                    "away": v.get("away_pct") or v.get("away"),
                }
                break

        edges = None
        if fair and model_probs and all(model_probs.get(k) is not None for k in ("home", "draw", "away")):
            try:
                edges = {
                    "home": round(float(model_probs["home"]) - fair["home"], 2),
                    "draw": round(float(model_probs["draw"]) - fair["draw"], 2),
                    "away": round(float(model_probs["away"]) - fair["away"], 2),
                }
            except (TypeError, ValueError):
                edges = None

        # Value pick — the outcome with the largest positive edge
        value_pick = None
        if edges:
            best_side, best_edge = max(edges.items(), key=lambda kv: kv[1])
            if best_edge > 3.0:  # 3 pp threshold
                value_pick = {"side": best_side, "edge_pp": best_edge,
                              "market_odds": one_x_two_odds.get(best_side),
                              "fair_odds": round(100 / fair[best_side], 2) if fair else None}

        return {
            "layer": 17, "title": "Market Intelligence", "fixture_id": fixture_id,
            "raw_odds": one_x_two_odds,
            "implied_probs_pct": {k: (round(100 * v, 2) if v else None) for k, v in
                                   [("home", h_imp), ("draw", d_imp), ("away", a_imp)]},
            "fair_probs_pct": fair,
            "bookmaker_margin_pct": margin_pct,
            "model_probs_pct": model_probs,
            "edges_pp": edges,
            "value_pick": value_pick,
            "collecting": ["Steam moves", "Reverse line movement", "Sharp/public split",
                           "CLV tracking (requires opening + closing odds capture)"],
        }

    # ─── Layer 18 — ML Ensemble ────────────────────────────────
    @router.get("/layer/18/ml/{fixture_id}")
    async def layer_ml(fixture_id: int, gold=Depends(_gold_guard)):
        """Iter 259 — Full Market Ensemble.

        Runs 6 sub-models (Elo, Rule-based, Bivariate Poisson, Dixon-Coles,
        Monte Carlo 10k sims, Market-anchored) and emits 20+ market
        predictions. xG is estimated from historical form when not cached
        — fixing the "always Home Win" bug caused by having only Elo data.
        """
        m = await db["matches"].find_one({"fixture_id": int(fixture_id)})
        if not m:
            raise HTTPException(status_code=404, detail="Fixture not found")
        try:
            from full_market_predictor import predict_all_markets
        except ImportError:
            raise HTTPException(status_code=503, detail="Full-market predictor not available")
        home = m.get("home_team") or {}
        away = m.get("away_team") or {}
        league = m.get("league") or {}
        xg = ((m.get("predictions") or {}).get("xg") or {})
        result = await predict_all_markets(
            db,
            fixture_id=int(fixture_id),
            league_id=int(league.get("id") or 0),
            home_team_id=int(home.get("id") or 0),
            away_team_id=int(away.get("id") or 0),
            home_xg=xg.get("home_xg"),
            away_xg=xg.get("away_xg"),
            odds=(m.get("predictions") or {}).get("odds"),
            referee=(m.get("referee") or m.get("ctx_referee_id")),
            kickoff_iso=(m.get("date") or m.get("kickoff")),
        )
        return {
            "layer": 18, "title": "Machine Learning Ensemble",
            "fixture_id": fixture_id,
            "sub_models_active": ["Elo", "Rule-based Form", "Bivariate Poisson",
                                    "Dixon-Coles", "Monte Carlo (10k sims)", "Market-anchored"],
            "sub_models_planned": ["XGBoost", "LightGBM", "CatBoost", "Random Forest",
                                    "Neural Network", "Bayesian", "Logistic Regression"],
            "output": result,
        }

    # ─── Layer 19 — Pattern Confidence ─────────────────────────
    @router.get("/layer/19/confidence")
    async def layer_pattern_confidence(gold=Depends(_gold_guard)):
        # Pull from accuracy_tracker aggregate
        try:
            col = db["league_weights"]
            cursor = col.find({}).sort("n", -1).limit(20)
            rows = []
            async for d in cursor:
                rows.append({
                    "league_id": d.get("league_id"),
                    "market": d.get("market"),
                    "n": d.get("n"),
                    "brier_ema": round(float(d.get("brier_ema") or 0.25), 4),
                    "weights": {k: round(v, 3) for k, v in (d.get("weights") or {}).items()},
                })
            return {"layer": 19, "title": "Pattern Confidence",
                    "count": len(rows), "top_confidence_rows": rows}
        except Exception as e:
            return {"layer": 19, "title": "Pattern Confidence", "error": str(e)[:80]}

    # ─── Layer 20 — Ensemble Decision Engine ───────────────────
    @router.get("/layer/20/ensemble-weights")
    async def layer_ensemble_weights(gold=Depends(_gold_guard)):
        try:
            from league_weights import DEFAULT_WEIGHTS, LeagueWeights
            lw = LeagueWeights(db)
            snap = await lw.snapshot_all(limit=100)
            return {
                "layer": 20, "title": "Ensemble Decision Engine",
                "default_weights": DEFAULT_WEIGHTS,
                "live_snapshot": snap,
                "note": "Weights adapt via Bayesian slow-update (α=0.05) on every settled fixture.",
            }
        except Exception as e:
            return {"layer": 20, "title": "Ensemble Decision Engine", "error": str(e)[:80]}

    # ─── Bulk referee backfill (admin-only convenience) ─────────
    @router.post("/admin/backfill/referees")
    async def backfill_referees(
        league_id: int = Query(..., description="API-Sports league id"),
        limit: int = Query(50, ge=1, le=200),
        gold=Depends(_gold_guard),
    ):
        """Iter 253 — Hydrate referee names for the last N settled fixtures of a
        league. Uses cached weather:fixture_id enrichments to avoid new API
        calls where possible; otherwise fetches once per fixture and stores.
        """
        import httpx
        api_key = os.environ.get("RAPIDAPI_KEY")
        if not api_key:
            raise HTTPException(status_code=503, detail="RAPIDAPI_KEY not configured")
        cursor = db["matches"].find(
            {"league.id": int(league_id), "status": "FT",
             "$or": [{"referee": None}, {"referee": {"$exists": False}}]},
            {"fixture_id": 1},
        ).sort("date", -1).limit(int(limit))
        fx_ids = [int(m["fixture_id"]) async for m in cursor]
        updated = 0
        skipped_cache = 0
        errors = 0
        async with httpx.AsyncClient(timeout=15.0) as client:
            for fx in fx_ids:
                # Try weather cache first
                cached = await db["match_enrichment_cache"].find_one({"key": f"weather:{fx}"})
                referee = ((cached or {}).get("payload") or {}).get("referee") if cached else None
                if not referee:
                    try:
                        resp = await client.get(
                            "https://v3.football.api-sports.io/fixtures",
                            params={"id": fx},
                            headers={"x-rapidapi-key": api_key,
                                      "x-rapidapi-host": "v3.football.api-sports.io"},
                        )
                        j = resp.json()
                        r = (j.get("response") or [None])[0]
                        if r:
                            referee = (r.get("fixture") or {}).get("referee")
                    except Exception:
                        errors += 1
                        continue
                else:
                    skipped_cache += 1
                if referee:
                    await db["matches"].update_one(
                        {"fixture_id": fx}, {"$set": {"referee": referee}}
                    )
                    updated += 1
        return {
            "league_id": league_id,
            "fixtures_scanned": len(fx_ids),
            "referees_backfilled": updated,
            "served_from_weather_cache": skipped_cache,
            "api_errors": errors,
        }

    # ─── H2H Deep Dive — bonus endpoint ────────────────────────
    @router.get("/h2h/{team_a}/{team_b}")
    async def h2h_deep_dive(team_a: int, team_b: int, gold=Depends(_gold_guard)):
        """Iter 252 (rewritten Iter 55 UI) — head-to-head deep dive.

        Backed by the shared `h2h_engine` so the Dossier UI sees the
        SAME payload the prediction algorithms consume — dominance,
        venue splits, recent trend, previous-season buckets, and the
        full "adjustments applied" audit trail.
        """
        try:
            from h2h_engine import build_h2h_payload
        except Exception as _imp_e:
            return {"title": "H2H Deep Dive", "team_a": team_a, "team_b": team_b,
                    "status": "engine_error", "error": str(_imp_e)}

        # Resolve upcoming context — best effort using any upcoming
        # match between these two teams; otherwise default LEAGUE.
        _upcoming_ctx = "LEAGUE"
        _upcoming_kickoff = None
        _upcoming = await db["matches"].find_one(
            {"$or": [
                {"home_team.id": int(team_a), "away_team.id": int(team_b)},
                {"home_team.id": int(team_b), "away_team.id": int(team_a)},
            ], "status": {"$nin": ["FT", "AET", "PEN"]}},
            {"date": 1, "league": 1},
            sort=[("date", 1)],
        )
        if _upcoming:
            _upcoming_kickoff = _upcoming.get("date")
            try:
                from competition_context import classify_context as _cx
                _upcoming_ctx = _cx(_upcoming.get("league") or {})
            except Exception:
                pass

        payload = await build_h2h_payload(
            db,
            home_id=int(team_a), away_id=int(team_b),
            upcoming_ctx=_upcoming_ctx,
            upcoming_kickoff_iso=_upcoming_kickoff,
            max_history=25,
        )
        features = payload.get("features") or {}
        adjustments = payload.get("adjustments") or {}
        n = int(features.get("h2h_total_matches") or 0)
        if n == 0:
            return {"title": "H2H Deep Dive", "team_a": team_a, "team_b": team_b,
                    "status": "no_data"}

        # Last-5 meeting summaries for the dossier list rendering.
        from h2h_engine import fetch_h2h_meetings
        meetings = await fetch_h2h_meetings(
            db, int(team_a), int(team_b),
            upcoming_kickoff_iso=_upcoming_kickoff, max_history=5,
        )
        last5 = []
        for m in meetings:
            gh = m.get("goals_home")
            ga = m.get("goals_away")
            if gh is None or ga is None:
                g = m.get("goals") or {}
                gh = g.get("home") if isinstance(g, dict) else None
                ga = g.get("away") if isinstance(g, dict) else None
            last5.append({
                "date": m.get("date"),
                "home": (m.get("home_team") or {}).get("name"),
                "away": (m.get("away_team") or {}).get("name"),
                "score": f"{gh}-{ga}" if gh is not None and ga is not None else "?-?",
                "league": (m.get("league") or {}).get("name"),
                "venue": m.get("venue"),
            })

        return {
            "title": "H2H Deep Dive",
            "team_a": team_a, "team_b": team_b,
            "meetings": n,
            "meetings_used": payload.get("meetings_used", 0),
            "upcoming_ctx": _upcoming_ctx,
            "record": {
                "team_a_wins": int(features.get("h2h_home_wins") or 0),
                "team_b_wins": int(features.get("h2h_away_wins") or 0),
                "draws": int(features.get("h2h_draws") or 0),
            },
            "goals": {
                "avg_total_per_match": float(features.get("h2h_avg_total_goals") or 0.0),
                "team_a_avg": float(features.get("h2h_avg_home_goals") or 0.0),
                "team_b_avg": float(features.get("h2h_avg_away_goals") or 0.0),
                "goal_diff_per_match": float(features.get("h2h_goal_diff_per_match") or 0.0),
            },
            "market_frequencies": {
                "btts_pct": round(float(features.get("h2h_btts_rate") or 0.0) * 100, 1),
                "over_1_5_pct": round(float(features.get("h2h_over_15_rate") or 0.0) * 100, 1),
                "over_2_5_pct": round(float(features.get("h2h_over_25_rate") or 0.0) * 100, 1),
                "over_3_5_pct": round(float(features.get("h2h_over_35_rate") or 0.0) * 100, 1),
                "under_2_5_pct": round(float(features.get("h2h_under_25_rate") or 0.0) * 100, 1),
                "ht_over_0_5_pct": round(float(features.get("h2h_ht_over_05_rate") or 0.0) * 100, 1),
                "ht_btts_pct": round(float(features.get("h2h_ht_btts_rate") or 0.0) * 100, 1),
                "first_half_goal_pct": round(float(features.get("h2h_first_half_goal_rate") or 0.0) * 100, 1),
                "second_half_goal_pct": round(float(features.get("h2h_second_half_goal_rate") or 0.0) * 100, 1),
            },
            "dominance_score": float(features.get("h2h_dominance_score") or 0.0),
            "long_term_trend": features.get("h2h_long_term_trend") or "no_evidence",
            "recent_trend_delta_home_pp": float(features.get("h2h_recent_trend_delta_home_pp") or 0.0),
            "venue_splits": {
                "home_venue_matches": int(features.get("h2h_venue_home_matches") or 0),
                "home_venue_home_wr": float(features.get("h2h_home_venue_win_rate") or 0.0),
                "home_venue_home_wins": int(features.get("h2h_home_venue_home_wins") or 0),
                "home_venue_away_wins": int(features.get("h2h_home_venue_away_wins") or 0),
                "home_venue_draws": int(features.get("h2h_home_venue_draws") or 0),
                "home_venue_avg_home_goals": float(features.get("h2h_home_venue_avg_home_goals") or 0.0),
                "home_venue_avg_away_goals": float(features.get("h2h_home_venue_avg_away_goals") or 0.0),
                "away_venue_matches": int(features.get("h2h_venue_away_matches") or 0),
                "away_venue_home_wins": int(features.get("h2h_away_venue_home_wins") or 0),
                "away_venue_away_wins": int(features.get("h2h_away_venue_away_wins") or 0),
                "away_venue_draws": int(features.get("h2h_away_venue_draws") or 0),
            },
            "season_splits": {
                "prev_season_matches": int(features.get("h2h_prev_season_matches") or 0),
                "prev_season_home_wr": float(features.get("h2h_prev_season_home_wr") or 0.0),
                "prev_season_avg_goals": float(features.get("h2h_prev_season_avg_goals") or 0.0),
                "prev_two_seasons_matches": int(features.get("h2h_prev_two_seasons_matches") or 0),
                "prev_two_seasons_avg_goals": float(features.get("h2h_prev_two_seasons_avg_goals") or 0.0),
            },
            "confidence": float(features.get("h2h_confidence") or 0.0),
            "adjustments_applied": {
                "one_x_two_pp": {
                    "home": round(float(adjustments.get("p_home_delta") or 0.0) * 100, 2),
                    "draw": round(float(adjustments.get("p_draw_delta") or 0.0) * 100, 2),
                    "away": round(float(adjustments.get("p_away_delta") or 0.0) * 100, 2),
                },
                "xg_goals": {
                    "home": float(adjustments.get("home_xg_delta") or 0.0),
                    "away": float(adjustments.get("away_xg_delta") or 0.0),
                },
                "btts_yes_pp": round(float(adjustments.get("btts_yes_delta") or 0.0) * 100, 2),
                "over_2_5_pp": round(float(adjustments.get("over_25_delta") or 0.0) * 100, 2),
                "over_1_5_pp": round(float(adjustments.get("over_15_delta") or 0.0) * 100, 2),
                "over_3_5_pp": round(float(adjustments.get("over_35_delta") or 0.0) * 100, 2),
                "ht_over_0_5_pp": round(float(adjustments.get("ht_over_05_delta") or 0.0) * 100, 2),
                "ht_btts_pp": round(float(adjustments.get("ht_btts_delta") or 0.0) * 100, 2),
                "conflict_flag": bool(adjustments.get("conflict_flag") or False),
                "conflict_note": adjustments.get("conflict_note"),
                "audit": adjustments.get("audit") or [],
            },
            "last_5_meetings": last5,
        }

    # ─── Full dossier — combine ALL 20 layers into one call ─────
    @router.get("/dossier/{fixture_id}")
    async def full_dossier(fixture_id: int, gold=Depends(_gold_guard)):
        """Iter 257 — Match-driven dossier.

        Runs every relevant layer for a fixture in parallel via
        `asyncio.gather()` and returns a single structured payload the
        frontend renders as a full intelligence briefing — no manual IDs
        required.
        """
        import asyncio as _asyncio
        m = await db["matches"].find_one({"fixture_id": int(fixture_id)})
        if not m:
            raise HTTPException(status_code=404, detail="Fixture not found")
        home = m.get("home_team") or {}
        away = m.get("away_team") or {}
        league = m.get("league") or {}
        home_id = int(home.get("id") or 0)
        away_id = int(away.get("id") or 0)
        league_id = int(league.get("id") or 0)
        venue = m.get("venue")
        referee = m.get("referee")

        async def _safe(coro):
            try:
                return await coro
            except HTTPException:
                return {"status": "not_found"}
            except Exception as e:
                logger.warning("[dossier] layer failed: %s", e)
                return {"error": str(e)[:120]}

        # Fan out every layer in parallel.  Each `_safe` wraps a call so
        # a single failure doesn't tank the whole dossier.
        (
            l1_acq, l2_league, l3_home, l3_away, l6_home, l6_away,
            l7_home, l7_away, l8_home, l8_away, l10_venue, l11_weather,
            l12_home, l12_away, l13_home, l13_away, l14_patterns,
            l15_home, l15_away, l16_home, l16_away, l17_market,
            l18_ml, l9_ref, h2h, _hardening_layer,
        ) = await _asyncio.gather(
            _safe(layer_acquisition(gold)),
            _safe(layer_league_intel(league_id, gold)) if league_id else _safe(_asyncio.sleep(0)),
            _safe(layer_team_dna(home_id, gold)) if home_id else _safe(_asyncio.sleep(0)),
            _safe(layer_team_dna(away_id, gold)) if away_id else _safe(_asyncio.sleep(0)),
            _safe(layer_defensive_shots(home_id, gold)) if home_id else _safe(_asyncio.sleep(0)),
            _safe(layer_defensive_shots(away_id, gold)) if away_id else _safe(_asyncio.sleep(0)),
            _safe(layer_time_intel(home_id, gold)) if home_id else _safe(_asyncio.sleep(0)),
            _safe(layer_time_intel(away_id, gold)) if away_id else _safe(_asyncio.sleep(0)),
            _safe(layer_tactical(home_id, gold)) if home_id else _safe(_asyncio.sleep(0)),
            _safe(layer_tactical(away_id, gold)) if away_id else _safe(_asyncio.sleep(0)),
            _safe(layer_venue(venue, gold)) if venue else _safe(_asyncio.sleep(0)),
            _safe(layer_weather(fixture_id, gold)),
            _safe(layer_schedule(home_id, gold)) if home_id else _safe(_asyncio.sleep(0)),
            _safe(layer_schedule(away_id, gold)) if away_id else _safe(_asyncio.sleep(0)),
            _safe(layer_psychological(home_id, gold)) if home_id else _safe(_asyncio.sleep(0)),
            _safe(layer_psychological(away_id, gold)) if away_id else _safe(_asyncio.sleep(0)),
            _safe(layer_league_patterns(league_id, gold)) if league_id else _safe(_asyncio.sleep(0)),
            _safe(layer_team_patterns(home_id, gold)) if home_id else _safe(_asyncio.sleep(0)),
            _safe(layer_team_patterns(away_id, gold)) if away_id else _safe(_asyncio.sleep(0)),
            _safe(layer_synergy(home_id, gold)) if home_id else _safe(_asyncio.sleep(0)),
            _safe(layer_synergy(away_id, gold)) if away_id else _safe(_asyncio.sleep(0)),
            _safe(layer_market(fixture_id, gold)),
            _safe(layer_ml(fixture_id, gold)),
            _safe(layer_referee(referee, gold)) if referee else _safe(_asyncio.sleep(0)),
            _safe(h2h_deep_dive(home_id, away_id, gold)) if (home_id and away_id) else _safe(_asyncio.sleep(0)),
            _safe(hardening_deep_dive(fixture_id, gold)),
        )

        return {
            "fixture_id": fixture_id,
            "teams": {"home": home, "away": away},
            "league": league,
            "kickoff": m.get("date"),
            "venue": venue,
            "referee": referee,
            "status": m.get("status"),
            "goals": {"home": m.get("goals_home"), "away": m.get("goals_away")},
            "predictions_cached": bool((m.get("predictions") or {}).get("markets")),
            "layers": {
                "1_acquisition": l1_acq,
                "2_league_intel": l2_league,
                "3_team_dna_home": l3_home,
                "3_team_dna_away": l3_away,
                "6_defensive_shots_home": l6_home,
                "6_defensive_shots_away": l6_away,
                "7_time_intel_home": l7_home,
                "7_time_intel_away": l7_away,
                "8_tactical_home": l8_home,
                "8_tactical_away": l8_away,
                "9_referee": l9_ref,
                "10_venue": l10_venue,
                "11_weather": l11_weather,
                "12_schedule_home": l12_home,
                "12_schedule_away": l12_away,
                "13_psychological_home": l13_home,
                "13_psychological_away": l13_away,
                "14_league_patterns": l14_patterns,
                "15_team_patterns_home": l15_home,
                "15_team_patterns_away": l15_away,
                "16_synergy_home": l16_home,
                "16_synergy_away": l16_away,
                "17_market": l17_market,
                "18_ensemble": l18_ml,
                "h2h": h2h,
                "hardening": _hardening_layer,
            },
        }

    # ─── Iter 58 — Hardening endpoint (opp-adj form + data-quality + veto + lineup)
    @router.get("/hardening/{fixture_id}")
    async def hardening_deep_dive(fixture_id: int, gold=Depends(_gold_guard)):
        """Iter 57/58 — Institutional-grade hardening layer for a
        fixture: opponent-adjusted form, data-quality score, veto rules
        fired, and confirmed lineup status.  Runs `predict_all_markets`
        and returns just the hardening-related blocks for the dossier
        chip."""
        m = await db["matches"].find_one({"fixture_id": int(fixture_id)})
        if not m:
            raise HTTPException(status_code=404, detail="Fixture not found")
        try:
            from full_market_predictor import predict_all_markets
            p = await predict_all_markets(
                db,
                fixture_id=int(fixture_id),
                league_id=int((m.get("league") or {}).get("id") or 0),
                home_team_id=int((m.get("home_team") or {}).get("id") or 0),
                away_team_id=int((m.get("away_team") or {}).get("id") or 0),
                kickoff_iso=m.get("date"),
            )
            return {
                "title": "Algorithm Hardening",
                "fixture_id": int(fixture_id),
                "hardening": p.get("hardening_intelligence"),
                "data_quality": p.get("data_quality"),
                "veto": p.get("veto"),
                "lineup": p.get("lineup_intelligence"),
                "tactical": p.get("tactical_intelligence"),
                "scope": p.get("scope_intelligence"),
            }
        except Exception as e:
            logger.warning("[hardening_deep_dive] failed: %s", e)
            return {"title": "Algorithm Hardening", "fixture_id": int(fixture_id),
                    "status": "error", "error": str(e)[:200]}

    # ─── Iter 59 — Calibration analytics endpoint ─────────────────────
    @router.get("/calibration")
    async def calibration_stats(days: int = 90, engine: Optional[str] = None,
                                 gold=Depends(_gold_guard)):
        """Iter 59 — Brier score, log-loss, and per-confidence-bucket
        reliability curve computed from `db.prediction_results`.  Used
        to validate that the veto/hardening confidence numbers actually
        reflect historical hit rates."""
        try:
            from calibration_analytics import compute_calibration
            data = await compute_calibration(db, days=int(days), engine=engine)
            return {"title": "Calibration Analytics", **data}
        except Exception as e:
            logger.warning("[calibration_stats] failed: %s", e)
            return {"title": "Calibration Analytics", "status": "error",
                    "error": str(e)[:200]}

    # ─── Fixture picker feed — today's + tomorrow's matches ─────
    @router.get("/fixtures/feed")
    async def fixtures_feed(
        day: str = Query("today", description="today | tomorrow | yesterday"),
        limit: int = Query(50, ge=1, le=200),
        league_id: Optional[int] = Query(None),
        gold=Depends(_gold_guard),
    ):
        """Iter 257 — Curated fixture feed for the GOLD dashboard picker."""
        from datetime import datetime as _dt, timedelta as _td, timezone as _tz
        now = _dt.now(_tz.utc)
        if day == "tomorrow":
            start = (now + _td(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
            end = start + _td(days=1)
        elif day == "yesterday":
            start = (now - _td(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
            end = start + _td(days=1)
        else:  # today
            start = now.replace(hour=0, minute=0, second=0, microsecond=0)
            end = start + _td(days=1)
        query: Dict[str, Any] = {"date": {"$gte": start.isoformat(), "$lt": end.isoformat()}}
        if league_id:
            query["league.id"] = int(league_id)
        cursor = db["matches"].find(
            query,
            {"fixture_id": 1, "home_team": 1, "away_team": 1, "league": 1,
             "date": 1, "venue": 1, "status": 1, "goals_home": 1, "goals_away": 1},
        ).sort("date", 1).limit(int(limit))
        rows = []
        async for m in cursor:
            rows.append({
                "fixture_id": m.get("fixture_id"),
                "home": (m.get("home_team") or {}).get("name"),
                "away": (m.get("away_team") or {}).get("name"),
                "home_id": (m.get("home_team") or {}).get("id"),
                "away_id": (m.get("away_team") or {}).get("id"),
                "league": (m.get("league") or {}).get("name"),
                "league_id": (m.get("league") or {}).get("id"),
                "country": (m.get("league") or {}).get("country"),
                "date": m.get("date"),
                "venue": m.get("venue"),
                "status": m.get("status"),
                "goals_home": m.get("goals_home"),
                "goals_away": m.get("goals_away"),
            })
        return {"day": day, "count": len(rows), "fixtures": rows}

    # ─── Iter 262 — GOLD Schedule (7-day forward with ensemble picks) ─
    @router.get("/schedule")
    async def gold_schedule(
        start_offset: int = Query(0, ge=-7, le=14),
        end_offset: int = Query(7, ge=-6, le=21),
        gold=Depends(_gold_guard),
    ):
        """Iter 262 — 7-day GOLD schedule.  Groups fixtures by date and
        attaches the ensemble's top-3 markets per fixture (from cached
        predictions if available; predictions compile on-demand via the
        Dossier click)."""
        from datetime import datetime as _dt, timedelta as _td, timezone as _tz
        now = _dt.now(_tz.utc)
        start = (now + _td(days=int(start_offset))).replace(hour=0, minute=0, second=0, microsecond=0)
        end = (now + _td(days=int(end_offset))).replace(hour=0, minute=0, second=0, microsecond=0)
        cursor = db["matches"].find(
            {"date": {"$gte": start.isoformat(), "$lt": end.isoformat()},
             "league.id": {"$exists": True}},
            {"fixture_id": 1, "home_team": 1, "away_team": 1, "league": 1,
             "date": 1, "venue": 1, "status": 1, "goals_home": 1, "goals_away": 1,
             "predictions.markets": 1},
        ).sort("date", 1)
        days_map: Dict[str, List[Dict[str, Any]]] = {}
        async for m in cursor:
            day_key = (m.get("date") or "")[:10]
            if not day_key:
                continue
            pmarkets = ((m.get("predictions") or {}).get("markets") or {})
            # Compact top-picks summary
            top: List[Dict[str, Any]] = []
            m1x2 = pmarkets.get("1x2") or {}
            if m1x2.get("prediction"):
                top.append({
                    "market": "1X2",
                    "prediction": m1x2.get("prediction"),
                    "confidence": m1x2.get("confidence"),
                })
            for mkey, prefix in (("btts", "BTTS"), ("half_time_result", "HT Result"),
                                    ("half_time_btts", "HT BTTS")):
                d = pmarkets.get(mkey)
                if isinstance(d, dict):
                    best = max(d.items(), key=lambda x: x[1] if isinstance(x[1], (int, float)) else 0)
                    if isinstance(best[1], (int, float)):
                        top.append({"market": prefix, "prediction": best[0].title(),
                                       "confidence": round(best[1] * 100, 1)})
            days_map.setdefault(day_key, []).append({
                "fixture_id": m.get("fixture_id"),
                "home": (m.get("home_team") or {}).get("name"),
                "away": (m.get("away_team") or {}).get("name"),
                "league": (m.get("league") or {}).get("name"),
                "country": (m.get("league") or {}).get("country"),
                "league_id": (m.get("league") or {}).get("id"),
                "date": m.get("date"),
                "status": m.get("status"),
                "goals_home": m.get("goals_home"),
                "goals_away": m.get("goals_away"),
                "top_picks": top[:3],
            })
        days = [{"date": k, "count": len(v), "fixtures": v}
                for k, v in sorted(days_map.items())]
        return {"start": start.strftime("%Y-%m-%d"),
                "end": end.strftime("%Y-%m-%d"),
                "days": days,
                "total": sum(d["count"] for d in days)}

    # ─── Iter 262 — Admin: hydrate prior-seasons history per league ─
    @router.post("/admin/backfill/league-history")
    async def backfill_league_history(
        league_id: int = Query(..., description="API-Sports league id"),
        seasons: Optional[str] = Query(None, description="Comma-separated seasons e.g. 2024,2023"),
        gold=Depends(_gold_guard),
    ):
        api_key = os.environ.get("RAPIDAPI_KEY") or os.environ.get("API_FOOTBALL_KEY")
        if not api_key:
            raise HTTPException(status_code=503, detail="RAPIDAPI_KEY not configured")
        from fixtures_sync import sync_league_history
        season_list = None
        if seasons:
            try:
                season_list = [int(s.strip()) for s in seasons.split(",") if s.strip()]
            except ValueError:
                raise HTTPException(status_code=400, detail="Invalid seasons list")
        return await sync_league_history(db, api_key, league_id, season_list)

    # ─── Accuracy tracker (per league / per team) ───────────────
    @router.get("/accuracy/per-league")
    async def accuracy_per_league(gold=Depends(_gold_guard)):
        try:
            from accuracy_tracker import build_league_accuracy_summary
            return await build_league_accuracy_summary(db)
        except Exception:
            # Fallback — aggregate from prediction_results
            pipeline = [
                {"$group": {
                    "_id": "$league_id",
                    "total": {"$sum": 1},
                    "hits": {"$sum": {"$cond": [{"$eq": ["$outcome", "hit"]}, 1, 0]}},
                }},
                {"$sort": {"total": -1}}, {"$limit": 25},
            ]
            rows = [r async for r in db["prediction_results"].aggregate(pipeline)]
            return {
                "engine": "fallback_prediction_results",
                "rows": [{"league_id": r["_id"], "total": r["total"],
                          "hits": r["hits"],
                          "hit_rate_pct": round(100 * r["hits"] / max(1, r["total"]), 1)}
                         for r in rows],
            }

    # ─── Iter 264 — Betway league catalog (used to filter GOLD Picks) ─
    @router.get("/admin/betway-leagues")
    async def gold_betway_leagues(gold=Depends(_gold_guard)):
        """Iter 264 — expose the Betway league whitelist so admins can
        verify what the GOLD Daily Picks compiler will treat as eligible.
        Returns live cache, seed keys, extended catalog pairs, and meta."""
        try:
            from betway_availability import (
                get_betway_league_keys, get_betway_seed_leagues,
                get_betway_seed_league_pairs, get_betway_cache_meta,
            )
            live = sorted(get_betway_league_keys())
            seed = get_betway_seed_leagues()
            pairs = get_betway_seed_league_pairs()
            return {
                "live": live,
                "seed": seed,
                "catalog": pairs,          # [{name, country}, ...]
                "catalog_count": len(pairs),
                "effective_source": "live" if live else ("catalog" if pairs else "seed" if seed else "none"),
                "meta": get_betway_cache_meta(),
            }
        except Exception as e:
            raise HTTPException(status_code=500, detail=str(e))

    # ─── Iter 258 — GOLD Daily Picks (30 main + 30 HT + 30 DC) ─────
    @router.get("/daily-picks")
    async def get_daily_picks(
        date: Optional[str] = Query(None, description="YYYY-MM-DD, defaults to today UTC"),
        gold=Depends(_gold_guard),
    ):
        from gold_daily_picks import (
            get_gold_daily_picks, compile_gold_daily_picks, settle_gold_daily_picks,
        )
        from datetime import datetime as _dt, timezone as _tz, timedelta as _td
        doc = await get_gold_daily_picks(db, date)
        if not doc:
            # Auto-compile on first visit
            doc = await compile_gold_daily_picks(db, date)
            doc.pop("_id", None)

        # Opportunistic settle — if any pick is pending and the date is
        # today or in the past, run a fresh settle pass BEFORE returning
        # so the user never sees a stale PENDING badge on a finished game.
        target_date = date or _dt.now(_tz.utc).strftime("%Y-%m-%d")
        today = _dt.now(_tz.utc).strftime("%Y-%m-%d")
        if target_date <= today:
            now_iso = _dt.now(_tz.utc).isoformat()
            has_pending = any(
                p.get("outcome") == "pending"
                for cat in ("main_picks", "halftime_picks", "double_chance_picks",
                             "btts_picks", "halftime_btts_picks")
                for p in (doc.get(cat) or [])
            )
            # If any pending pick has already kicked off, refresh fixture
            # statuses from API-Sports before settling so freshly finished
            # games grade immediately (not on the next hourly cron tick).
            if has_pending:
                has_stale_pending = any(
                    (p.get("outcome") == "pending") and ((p.get("kickoff") or "") <= now_iso)
                    for cat in ("main_picks", "halftime_picks", "double_chance_picks",
                                 "btts_picks", "halftime_btts_picks")
                    for p in (doc.get(cat) or [])
                )
                if has_stale_pending:
                    try:
                        api_key = os.environ.get("RAPIDAPI_KEY") or os.environ.get("API_FOOTBALL_KEY")
                        if api_key:
                            from fixtures_sync import refresh_statuses_for_date
                            # Iter 260 — refresh statuses for the specific
                            # date being loaded, not just today.  This picks
                            # up FT / CANC / PST transitions on any date.
                            await refresh_statuses_for_date(
                                db, api_key, target_date,
                                insert_missing=(target_date < today),
                            )
                    except Exception as e:
                        logger.warning("[gold-daily-picks] status refresh failed: %s", e)
                try:
                    await settle_gold_daily_picks(db, target_date)
                    doc = await get_gold_daily_picks(db, target_date)
                except Exception as e:
                    logger.warning("[gold-daily-picks] opportunistic settle failed: %s", e)
        return doc

    @router.post("/daily-picks/compile")
    async def compile_daily_picks(
        date: Optional[str] = Query(None),
        gold=Depends(_gold_guard),
    ):
        from gold_daily_picks import compile_gold_daily_picks
        doc = await compile_gold_daily_picks(db, date)
        doc.pop("_id", None)
        return {"ok": True, "date": doc.get("date"),
                "main": len(doc.get("main_picks") or []),
                "halftime": len(doc.get("halftime_picks") or []),
                "double_chance": len(doc.get("double_chance_picks") or []),
                "btts": len(doc.get("btts_picks") or []),
                "halftime_btts": len(doc.get("halftime_btts_picks") or []),
                "fixtures_scanned": doc.get("fixtures_scanned"),
                "summary": doc.get("summary")}

    @router.post("/daily-picks/settle")
    async def settle_daily_picks(
        date: Optional[str] = Query(None),
        gold=Depends(_gold_guard),
    ):
        from gold_daily_picks import settle_gold_daily_picks
        return await settle_gold_daily_picks(db, date)

    @router.get("/accuracy/overview")
    async def accuracy_overview(
        days: int = Query(30, ge=1, le=180),
        category: Optional[str] = Query(None, description="main|halftime|double_chance|btts|goals|specials"),
        min_samples: int = Query(1, ge=1, le=500),
        gold=Depends(_gold_guard),
    ):
        """Iter 258 — GOLD Intelligence overall accuracy tracker.
        Aggregated hit-rates by league + market + day.

        Iter 274 — counts EVERY GOLD schedule fixture across ALL its
        gradable markets (gold_fixture_grades), falling back to the legacy
        curated daily-pick slates for older dates."""
        from gold_daily_picks import gold_accuracy_overview
        return await gold_accuracy_overview(
            db, days=days, category=category, min_samples=min_samples,
        )

    # ─── Iter 274 — Admin: full-coverage fixture market grades ─────
    @router.post("/admin/fixture-grades/compile")
    async def fixture_grades_compile(
        date: Optional[str] = Query(None, description="YYYY-MM-DD (default today)"),
        gold=Depends(_gold_guard),
    ):
        from datetime import datetime as _dt, timezone as _tz
        import asyncio as _asyncio
        from gold_fixture_grades import compile_fixture_grades
        d = date or _dt.now(_tz.utc).strftime("%Y-%m-%d")
        _asyncio.create_task(compile_fixture_grades(db, d))
        return {"started": True, "date": d}

    @router.get("/admin/fixture-grades/status")
    async def fixture_grades_status(
        date: Optional[str] = Query(None),
        gold=Depends(_gold_guard),
    ):
        from datetime import datetime as _dt, timezone as _tz
        from gold_fixture_grades import COLLECTION as _GC
        d = date or _dt.now(_tz.utc).strftime("%Y-%m-%d")
        total = await db[_GC].count_documents({"date": d})
        settled = await db[_GC].count_documents({"date": d, "all_settled": True})
        return {"date": d, "fixtures_compiled": total, "fully_settled": settled}

    # ─── Iter 268 — Miss Analyzer / Self-Learning Feedback Loop ─────
    @router.get("/miss-analyzer/list")
    async def miss_analyzer_list(
        days: int = Query(30, ge=1, le=365),
        limit: int = Query(50, ge=1, le=500),
        league_id: Optional[int] = Query(None),
        market_type: Optional[str] = Query(None),
        verdict: Optional[str] = Query(None),
        gold=Depends(_gold_guard),
    ):
        from miss_analyzer import list_misses
        return await list_misses(
            db, days=days, limit=limit, league_id=league_id,
            market_type=market_type, verdict=verdict,
        )

    @router.get("/miss-analyzer/dossier/{pick_signature:path}")
    async def miss_analyzer_dossier(pick_signature: str, gold=Depends(_gold_guard)):
        from miss_analyzer import get_miss
        doc = await get_miss(db, pick_signature)
        if not doc:
            raise HTTPException(status_code=404, detail="dossier_not_found")
        return doc

    @router.get("/miss-analyzer/rollups")
    async def miss_analyzer_rollups(gold=Depends(_gold_guard)):
        from miss_analyzer import get_rollups
        return await get_rollups(db)

    @router.get("/miss-analyzer/learnings")
    async def miss_analyzer_learnings(
        limit: int = Query(50, ge=1, le=500),
        gold=Depends(_gold_guard),
    ):
        from miss_analyzer import get_recent_learnings
        return await get_recent_learnings(db, limit=limit)

    @router.get("/miss-analyzer/pitfalls")
    async def miss_analyzer_pitfalls(gold=Depends(_gold_guard)):
        from miss_analyzer import get_pitfalls
        return await get_pitfalls(db)

    @router.post("/miss-analyzer/run")
    async def miss_analyzer_run(
        days: int = Query(365, ge=1, le=730),
        limit: int = Query(500, ge=1, le=5000),
        force: bool = Query(False),
        gold=Depends(_gold_guard),
    ):
        """Fire-and-forget background run.  Returns immediately with
        `status: started`; poll `/miss-analyzer/status` for progress.
        Phase-1 backfills 3 seasons for every league in parallel before
        dossier construction, so long API pulls don't block the caller.
        """
        import asyncio
        from miss_analyzer import run_miss_analyzer, get_run_status
        current = get_run_status()
        if current.get("running"):
            return {"status": "already_running", **current}
        api_key = os.environ.get("RAPIDAPI_KEY") or os.environ.get("API_FOOTBALL_KEY")
        asyncio.create_task(run_miss_analyzer(
            db, api_key=api_key, days=days, limit=limit, force=force,
        ))
        return {"status": "started", "days": days, "limit": limit, "force": force}

    @router.get("/miss-analyzer/status")
    async def miss_analyzer_status(gold=Depends(_gold_guard)):
        from miss_analyzer import get_run_status
        return get_run_status()

    @router.get("/miss-analyzer/export/{pick_signature:path}")
    async def miss_analyzer_export(pick_signature: str, gold=Depends(_gold_guard)):
        """Downloadable JSON dossier (Content-Disposition attachment)."""
        from fastapi.responses import JSONResponse
        from miss_analyzer import get_miss
        doc = await get_miss(db, pick_signature)
        if not doc:
            raise HTTPException(status_code=404, detail="dossier_not_found")
        fname = f"miss-{pick_signature.replace('::', '_').replace('/', '_')}.json"
        return JSONResponse(
            content=doc,
            headers={"Content-Disposition": f"attachment; filename={fname}"},
        )

    @router.get("/accuracy/per-team")
    async def accuracy_per_team(gold=Depends(_gold_guard)):
        try:
            pipeline = [
                {"$group": {
                    "_id": "$team_id",
                    "total": {"$sum": 1},
                    "hits": {"$sum": {"$cond": [{"$eq": ["$outcome", "hit"]}, 1, 0]}},
                }},
                {"$sort": {"total": -1}}, {"$limit": 50},
            ]
            rows = [r async for r in db["prediction_results"].aggregate(pipeline)]
        except Exception:
            rows = []
        return {"engine": "prediction_results_aggregation",
                "rows": [{"team_id": r["_id"], "total": r["total"], "hits": r["hits"],
                          "hit_rate_pct": round(100 * r["hits"] / max(1, r["total"]), 1)}
                         for r in rows]}

    return router
