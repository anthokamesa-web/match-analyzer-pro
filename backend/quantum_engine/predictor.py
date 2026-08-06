"""Top-level `predict_match()` — the public Quantum Engine API.

Designed to be drop-in callable from the existing prediction pipeline
running alongside the classic engine.  Same output shape as the
classic predictor so betslip builders, UI, and rankers work unchanged.
"""
from __future__ import annotations

from typing import Any, Dict, Optional

from .ensemble import ENGINE_VERSION, build_quantum_markets
from .halftime import predict_halftime_markets
from .auto_learn import apply_quantum_calibration


async def predict_match(
    db,
    *,
    home_team_id: Optional[int],
    away_team_id: Optional[int],
    home_team_name: str,
    away_team_name: str,
    league_id: Optional[int] = None,
    league_name: str = "",
    market_odds: Optional[Dict[str, float]] = None,
    home_elo: Optional[float] = None,
    away_elo: Optional[float] = None,
) -> Dict[str, Any]:
    """Build the Quantum Engine prediction for one fixture.

    Pulls Elo + league strength + historical calibration from the DB.
    Returns the same `{markets, meta}` shape as `build_quantum_markets`
    plus a `ht_markets` list for the halftime sub-engine.
    """
    # 1. Resolve Elo — pull from cached ratings, fall back to default
    if home_elo is None or away_elo is None:
        elo_doc = await db.quantum_elo_ratings.find_one(
            {"team_id": {"$in": [home_team_id, away_team_id]}},
            {"_id": 0},
        )
        # Lightweight default — equal ratings means the league average
        # determines lambdas
        if home_elo is None:
            home_elo = (elo_doc or {}).get("rating") if (elo_doc or {}).get("team_id") == home_team_id else 1500.0
        if away_elo is None:
            away_elo = (elo_doc or {}).get("rating") if (elo_doc or {}).get("team_id") == away_team_id else 1500.0
    home_elo = float(home_elo or 1500.0)
    away_elo = float(away_elo or 1500.0)

    # 2. League scoring profile (auto-learned).  Cheap fallback.
    league_avg_goals = 2.6
    if league_id is not None:
        try:
            from .auto_learning import get_league_strength
            ls = await get_league_strength(db, int(league_id))
            if ls.get("samples", 0) >= 10:
                league_avg_goals = float(ls["avg_goals"])
        except Exception:
            pass

    # 3. Historical calibration: market hit-rate from prior settled rows
    historical: Dict[str, Dict[str, float]] = {}
    try:
        async for cal in db.market_calibration.find(
            {"market_type": {"$in": [
                "1X2 Home", "1X2 Draw", "1X2 Away",
                "Over 2.5", "Under 2.5", "BTTS Yes", "BTTS No",
            ]}},
            {"_id": 0, "market_type": 1, "samples": 1,
             "actual_hit_rate_pct": 1},
        ).limit(50):
            mt = cal.get("market_type")
            if mt:
                historical[mt] = {
                    "hit_rate": float(cal.get("actual_hit_rate_pct") or 50) / 100.0,
                    "samples": int(cal.get("samples") or 0),
                }
    except Exception:
        pass

    # Iter 145bq (F7) — Per-team form adjustment from auto-learned
    # team_market_calibration.  Each team accumulates a `delta_pp`
    # signal (actual_hit_rate − raw_avg_conf, weighted by recency).
    # Positive delta = team consistently overperforms the model →
    # nudge λ up; negative = underperforms → nudge λ down.
    # Translation: 1 pp of delta ≈ 0.02 λ-goals (~5% xG shift),
    # clamped to ±0.30 to keep low-sample teams from blowing up.
    home_form_adj = 0.0
    away_form_adj = 0.0
    try:
        from .auto_learning import _normalize_team_name  # safe even if helper absent
    except Exception:
        _normalize_team_name = None  # type: ignore
    def _norm(name: Optional[str]) -> Optional[str]:
        if not name:
            return None
        if _normalize_team_name:
            try:
                return _normalize_team_name(name)
            except Exception:
                pass
        return name.strip().lower()
    try:
        names = [_norm(home_team_name), _norm(away_team_name)]
        names = [n for n in names if n]
        if names:
            async for row in db.quantum_team_market_calibration.find(
                {"team_norm": {"$in": names}, "market_type": "_ANY_"},
                {"_id": 0, "team_norm": 1, "samples": 1, "delta_pp": 1},
            ):
                if int(row.get("samples") or 0) < 8:
                    continue
                delta = float(row.get("delta_pp") or 0.0)
                lam_shift = max(-0.30, min(0.30, delta * 0.02))
                if row["team_norm"] == _norm(home_team_name):
                    home_form_adj = lam_shift
                elif row["team_norm"] == _norm(away_team_name):
                    away_form_adj = lam_shift
    except Exception as _e:
        # Non-fatal; absent table or query failure just leaves adj at 0.
        pass

    # 4. Pre-match Quantum ensemble
    result = build_quantum_markets(
        home_elo=home_elo,
        away_elo=away_elo,
        league_avg_goals=league_avg_goals,
        league_name=league_name,
        home_form_adj=home_form_adj,
        away_form_adj=away_form_adj,
        market_odds=market_odds,
        historical_calibration=historical,
    )

    # 5. Tag markets with team + league context for downstream use
    for mk in result["markets"]:
        mk["home_team"] = home_team_name
        mk["away_team"] = away_team_name
        mk["league_name"] = league_name
        mk["league_id"] = league_id

    # Stamp form adjustments into meta for observability.
    result.setdefault("meta", {})["home_form_adj"] = round(home_form_adj, 3)
    result["meta"]["away_form_adj"] = round(away_form_adj, 3)

    # 6. Iter 145bl — Auto-learning calibration + Kelly stake pass.
    # Shrinks overconfident picks toward historical reality and
    # stamps a Kelly bankroll fraction on every market.
    try:
        cal_summary = await apply_quantum_calibration(
            db, result["markets"],
            home_team_name=home_team_name,
            away_team_name=away_team_name,
            league_name=league_name,
        )
        result.setdefault("meta", {})["calibration"] = cal_summary
    except Exception as _e:  # noqa: BLE001 - never let calibration break a prediction
        result.setdefault("meta", {})["calibration"] = {"error": str(_e)}

    return result


async def predict_match_halftime(
    db,
    *,
    home_elo: float = 1500.0,
    away_elo: float = 1500.0,
    league_name: str = "",
    league_id: Optional[int] = None,
    fast_start_idx: float = 1.0,
) -> Dict[str, Any]:
    """Halftime-only Quantum prediction (used by the HT betslip compiler
    when the admin enables Quantum for HT markets)."""
    from .elo import derive_expected_goals_from_elo

    league_avg = 2.6
    if league_id is not None:
        try:
            from .auto_learning import get_league_strength
            ls = await get_league_strength(db, int(league_id))
            if ls.get("samples", 0) >= 10:
                league_avg = float(ls["avg_goals"])
        except Exception:
            pass
    lam_h, lam_a = derive_expected_goals_from_elo(home_elo, away_elo, league_avg)
    ht = predict_halftime_markets(
        lam_home_ft=lam_h, lam_away_ft=lam_a,
        league_name=league_name, fast_start_idx=fast_start_idx,
    )
    # Pack into market_dict shape so the same UI can render
    from .bayesian import confidence_to_risk_tier
    out_markets = []

    def push(market_type: str, prediction: str, p: float, rationale: str = ""):
        out_markets.append({
            "market_type": market_type,
            "prediction": prediction,
            "confidence": round(p * 100, 1),
            "raw_confidence": round(p * 100, 1),
            "risk_level": confidence_to_risk_tier(p),
            "rationale": rationale,
            "_engine": "quantum",
            "_engine_version": ENGINE_VERSION,
        })

    # HT 1X2
    candidates = [(ht["ht_p_home"], "Home Win (HT)"),
                  (ht["ht_p_draw"], "Draw (HT)"),
                  (ht["ht_p_away"], "Away Win (HT)")]
    p, label = max(candidates, key=lambda x: x[0])
    push("HT Result", label, p, "Halftime λ from Dixon-Coles HT model.")
    # HT Over/Under 0.5
    p = ht["ht_p_over_0_5"]
    if p >= 0.5:
        push("HT O/U 0.5", "Over 0.5 HT", p, f"E[HT goals]={ht['ht_xg_total']:.2f}.")
    else:
        push("HT O/U 0.5", "Under 0.5 HT", 1 - p, f"E[HT goals]={ht['ht_xg_total']:.2f}.")
    # HT Over/Under 1.5
    p = ht["ht_p_over_1_5"]
    push("HT O/U 1.5", "Over 1.5 HT" if p >= 0.5 else "Under 1.5 HT", max(p, 1 - p),
         "Halftime totals from DC matrix.")
    # HT BTTS
    p = ht["ht_p_btts_yes"]
    push("HT BTTS", "Yes" if p >= 0.5 else "No", max(p, 1 - p),
         "Both teams score in 1H (Bivariate Poisson cell sum).")
    # Goal before 30'
    p = ht["p_goal_before_30"]
    push("Goal Before 30'", "Yes" if p >= 0.5 else "No", max(p, 1 - p),
         f"P(at least one goal in first 30 min) = {p:.1%}.")
    # Goal before 15' (specials)
    p = ht["p_goal_before_15"]
    push("Goal Before 15'", "Yes" if p >= 0.5 else "No", max(p, 1 - p),
         "Fast-start probability scaled from 15-minute window.")

    return {
        "markets": out_markets,
        "meta": {
            "engine_version": ENGINE_VERSION,
            "ht_xg_home": ht["ht_xg_home"],
            "ht_xg_away": ht["ht_xg_away"],
            "ht_top_scores": ht["ht_top_scores"],
            "fast_start_idx": fast_start_idx,
        },
    }
