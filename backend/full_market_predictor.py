"""
Iter 259 — Full-Market Ensemble Predictor

Fixes the "always Home Win" bug that came from having only Elo data.
Now generates ALL of the following market predictions per fixture:

  * Full-time Result (1X2), Double Chance, Draw No Bet
  * Half-time Result, HT/FT combined
  * Correct Score (Top 5), Half-time Correct Score (Top 3)
  * Over/Under lines 0.5, 1.5, 2.5, 3.5, 4.5
  * Both Teams to Score
  * Team Goals (home / away Over 0.5, 1.5, 2.5)
  * Clean Sheet Probability (home / away)
  * First Team to Score
  * First-half / Second-half Goals (each side)
  * Comeback Probability (from draw or 1-goal deficit)
  * Total Corners / Cards / Penalties (est. from league averages)
  * Value Bet Score + Risk Rating per market
  * Most Important Factors driving the prediction

Approach:
  1. Hydrate xG from team form (form_h_gf_l10, form_a_gf_l10) when not
     cached. Median league goal rate is 1.35/team, so xG can be estimated
     from GF/played with home-advantage scaling.
  2. Run 6 sub-models in parallel: Elo, Rule-based (form momentum),
     Bivariate Poisson (xG), Dixon-Coles adjustment, Monte Carlo
     (10 000 simulations), Market-anchored (odds).
  3. Weighted ensemble for 1X2 → derive every other market from the
     resulting score grid.
"""
from __future__ import annotations

import logging
import math
import random
from typing import Any, Dict, List, Optional, Tuple

logger = logging.getLogger("full_market_predictor")

# ─── Elo lookup ─────────────────────────────────────────────────
async def _team_elo(db, team_id: int) -> float:
    doc = await db["team_ratings"].find_one({"team_id": int(team_id)})
    return float((doc or {}).get("elo", 1500.0))


async def _team_form(db, team_id: int, last: int = 20) -> Dict[str, float]:
    """Return average GF/GA/possession/xG per game over the last-N settled fixtures.

    Iter 262 — default sample size bumped from 10 → 20 for more stable form
    priors (reduces variance when recent form is atypical).
    """
    cursor = db["matches"].find(
        {"$or": [{"home_team.id": int(team_id)}, {"away_team.id": int(team_id)}],
         "status": {"$in": ["FT", "AET", "PEN"]}},
        {"home_team": 1, "goals_home": 1, "goals_away": 1, "ht_home": 1, "ht_away": 1, "date": 1},
    ).sort("date", -1).limit(last)
    gf = ga = gp = 0
    ht_gf = ht_ga = 0
    async for m in cursor:
        is_home = int((m.get("home_team") or {}).get("id") or 0) == team_id
        gh = int(m.get("goals_home") or 0)
        ga_ = int(m.get("goals_away") or 0)
        ht_h = int(m.get("ht_home") or 0)
        ht_a = int(m.get("ht_away") or 0)
        if is_home:
            gf += gh
            ga += ga_
            ht_gf += ht_h
            ht_ga += ht_a
        else:
            gf += ga_
            ga += gh
            ht_gf += ht_a
            ht_ga += ht_h
        gp += 1
    if gp == 0:
        return {"gf_pm": 1.35, "ga_pm": 1.35, "ht_gf_pm": 0.55, "ht_ga_pm": 0.55, "gp": 0}
    return {
        "gf_pm": gf / gp,
        "ga_pm": ga / gp,
        "ht_gf_pm": ht_gf / gp,
        "ht_ga_pm": ht_ga / gp,
        "gp": gp,
    }


async def _league_avg_goals(db, league_id: int, min_samples: int = 30) -> float:
    """League-wide average goals per fixture.

    Iter 262 — requires ≥ `min_samples` settled fixtures before trusting a
    league's own average.  Small samples produce noisy priors that skew
    xG estimates; fall back to the global 2.65 mean below the threshold.
    """
    pipeline = [
        {"$match": {"league.id": int(league_id), "status": {"$in": ["FT", "AET", "PEN"]}}},
        {"$group": {"_id": None,
                    "total": {"$avg": {"$add": ["$goals_home", "$goals_away"]}},
                    "n": {"$sum": 1}}},
    ]
    async for r in db["matches"].aggregate(pipeline):
        v = r.get("total")
        n = int(r.get("n") or 0)
        if isinstance(v, (int, float)) and n >= min_samples:
            return float(v)
    return 2.65  # global mean fallback (insufficient league data)


# ─── xG estimation from form ────────────────────────────────────
def _estimate_xg(form_home: Dict, form_away: Dict, league_avg: float) -> Tuple[float, float]:
    """xG proxy: blend team GF against opponent's GA, anchored to league mean."""
    home_att = form_home["gf_pm"]
    home_def = form_home["ga_pm"]
    away_att = form_away["gf_pm"]
    away_def = form_away["ga_pm"]
    league_side = league_avg / 2.0  # per-team baseline
    # Attack strength = own_att / league_side ; Defense strength = 1 - (opp_def / league_side normalised)
    ha_scale = 1.20  # home advantage multiplier
    home_xg = max(0.15, min(4.5, home_att * (away_def / max(0.5, league_side)) * ha_scale))
    away_xg = max(0.15, min(4.5, away_att * (home_def / max(0.5, league_side))))
    return round(home_xg, 3), round(away_xg, 3)


# ─── Model 1: Elo →1X2 probs ────────────────────────────────────
def _elo_probs(elo_home: float, elo_away: float, home_adv: float = 65.0) -> Tuple[float, float, float]:
    """Classic Elo win expectancy with home advantage; splits draw off the top."""
    diff = (elo_home + home_adv) - elo_away
    p_home_no_draw = 1.0 / (1.0 + 10 ** (-diff / 400.0))
    # Empirical draw baseline scales with tight matches
    p_draw = 0.28 - 0.15 * abs(p_home_no_draw - 0.5) * 2
    p_draw = max(0.16, min(0.32, p_draw))
    p_home = p_home_no_draw * (1 - p_draw)
    p_away = (1 - p_home_no_draw) * (1 - p_draw)
    return p_home, p_draw, p_away


# ─── Model 2: Rule-based form-momentum ─────────────────────────
def _rule_probs(form_home: Dict, form_away: Dict) -> Tuple[float, float, float]:
    """Momentum comparison: (GF - GA) diff scaled + home advantage."""
    h_mom = form_home["gf_pm"] - form_home["ga_pm"]
    a_mom = form_away["gf_pm"] - form_away["ga_pm"]
    delta = (h_mom - a_mom) + 0.35  # home boost
    # Convert to prob via sigmoid
    p_home_no_draw = 1.0 / (1.0 + math.exp(-1.4 * delta))
    p_draw = 0.28 - 0.10 * abs(p_home_no_draw - 0.5)
    p_home = p_home_no_draw * (1 - p_draw)
    p_away = (1 - p_home_no_draw) * (1 - p_draw)
    return p_home, p_draw, p_away


# ─── Model 3: Bivariate Poisson score grid ─────────────────────
def _poisson(k: int, lam: float) -> float:
    if lam <= 0:
        return 0.0 if k > 0 else 1.0
    return math.exp(-lam) * (lam ** k) / math.factorial(k)


def _poisson_grid(home_xg: float, away_xg: float, max_goals: int = 6) -> List[List[float]]:
    return [
        [_poisson(h, home_xg) * _poisson(a, away_xg) for a in range(max_goals + 1)]
        for h in range(max_goals + 1)
    ]


# ─── Model 4: Dixon-Coles low-score correction ─────────────────
def _dc_tau(h: int, a: int, home_xg: float, away_xg: float, rho: float = -0.13) -> float:
    if h == 0 and a == 0:
        return 1.0 - home_xg * away_xg * rho
    if h == 0 and a == 1:
        return 1.0 + home_xg * rho
    if h == 1 and a == 0:
        return 1.0 + away_xg * rho
    if h == 1 and a == 1:
        return 1.0 - rho
    return 1.0


def _dixon_coles_grid(home_xg: float, away_xg: float, max_goals: int = 6) -> List[List[float]]:
    grid = _poisson_grid(home_xg, away_xg, max_goals)
    total = 0.0
    for h in range(max_goals + 1):
        for a in range(max_goals + 1):
            grid[h][a] *= _dc_tau(h, a, home_xg, away_xg)
            total += grid[h][a]
    # renormalise
    if total > 0:
        for h in range(max_goals + 1):
            for a in range(max_goals + 1):
                grid[h][a] /= total
    return grid


# ─── Model 5: Monte Carlo simulation ────────────────────────────
def _monte_carlo(home_xg: float, away_xg: float, sims: int = 10000) -> Dict[str, Any]:
    """N simulations, returns 1X2 probs + BTTS + OU distributions."""
    home_wins = draws = away_wins = 0
    btts = 0
    over_lines = {0.5: 0, 1.5: 0, 2.5: 0, 3.5: 0, 4.5: 0}
    score_counts: Dict[str, int] = {}
    total_goals_sum = 0
    for _ in range(sims):
        # Poisson draw via inverse-CDF approximation
        h = _sample_poisson(home_xg)
        a = _sample_poisson(away_xg)
        total_goals_sum += h + a
        if h > a:
            home_wins += 1
        elif a > h:
            away_wins += 1
        else:
            draws += 1
        if h > 0 and a > 0:
            btts += 1
        for line in over_lines:
            if (h + a) > line:
                over_lines[line] += 1
        key = f"{h}-{a}"
        score_counts[key] = score_counts.get(key, 0) + 1
    top_scores = sorted(score_counts.items(), key=lambda kv: -kv[1])[:5]
    return {
        "home_prob": home_wins / sims,
        "draw_prob": draws / sims,
        "away_prob": away_wins / sims,
        "btts_yes": btts / sims,
        "over_lines_prob": {str(k): v / sims for k, v in over_lines.items()},
        "top_correct_scores": [{"score": s, "prob": c / sims} for s, c in top_scores],
        "expected_total_goals": total_goals_sum / sims,
        "sims": sims,
    }


def _sample_poisson(lam: float) -> int:
    """Knuth's Poisson sampler; fast enough for 10k sims × 2 draws."""
    if lam <= 0:
        return 0
    L = math.exp(-lam)
    k = 0
    p = 1.0
    while p > L:
        k += 1
        p *= random.random()
    return k - 1


# ─── Grid → derived markets ─────────────────────────────────────
def _grid_1x2(grid: List[List[float]]) -> Tuple[float, float, float]:
    n = len(grid)
    p_home = sum(grid[h][a] for h in range(n) for a in range(n) if h > a)
    p_draw = sum(grid[h][h] for h in range(n))
    p_away = 1 - p_home - p_draw
    return p_home, p_draw, p_away


def _grid_btts(grid: List[List[float]]) -> Tuple[float, float]:
    n = len(grid)
    yes = sum(grid[h][a] for h in range(1, n) for a in range(1, n))
    return yes, 1 - yes


def _grid_over_under(grid: List[List[float]], line: float) -> Tuple[float, float]:
    n = len(grid)
    over = sum(grid[h][a] for h in range(n) for a in range(n) if (h + a) > line)
    return over, 1 - over


def _grid_correct_scores(grid: List[List[float]], top_n: int = 5) -> List[Dict]:
    n = len(grid)
    scores = [(f"{h}-{a}", grid[h][a]) for h in range(n) for a in range(n)]
    scores.sort(key=lambda x: -x[1])
    return [{"score": s, "prob": round(p, 4)} for s, p in scores[:top_n]]


def _team_goals_over(grid: List[List[float]], side: str, line: float) -> float:
    n = len(grid)
    total = 0.0
    for h in range(n):
        for a in range(n):
            g = h if side == "home" else a
            if g > line:
                total += grid[h][a]
    return total


def _clean_sheet_prob(grid: List[List[float]], side: str) -> float:
    n = len(grid)
    if side == "home":
        return sum(grid[h][0] for h in range(n))
    else:
        return sum(grid[0][a] for a in range(n))


# ─── Comeback probability estimate ─────────────────────────────
def _comeback_prob(home_xg: float, away_xg: float) -> Dict[str, float]:
    """Probability that a team who trails after HT still doesn't lose FT."""
    ht_home = home_xg * 0.42
    ht_away = away_xg * 0.42
    sh_home = home_xg * 0.58
    sh_away = away_xg * 0.58
    # Placeholder — HT leader stats not currently emitted
    _ = ht_home + ht_away
    # Sim: 2nd half only
    sh_grid = _poisson_grid(sh_home, sh_away)
    n = len(sh_grid)
    away_2h_over_1 = sum(sh_grid[h][a] for h in range(n) for a in range(n) if a >= h + 2)
    home_2h_over_1 = sum(sh_grid[h][a] for h in range(n) for a in range(n) if h >= a + 2)
    return {
        "home_comeback_from_deficit": round(home_2h_over_1, 4),
        "away_comeback_from_deficit": round(away_2h_over_1, 4),
    }


# ─── Value Bet Score + Risk Rating ─────────────────────────────
def _value_score(model_prob: float, market_prob: Optional[float]) -> Optional[float]:
    if market_prob is None or market_prob <= 0:
        return None
    return round((model_prob - market_prob) * 100, 2)  # in pp


def _risk_rating(confidence: float) -> str:
    if confidence >= 75:
        return "low"
    if confidence >= 60:
        return "moderate"
    if confidence >= 45:
        return "high"
    return "very_high"


# ─── Adaptive module weights per league ────────────────────────
BASE_MODULE_WEIGHTS = {
    "league_intelligence": 0.08,
    "team_dna": 0.12,
    "home_away_dna": 0.10,
    "shot_intelligence": 0.10,
    "shot_conversion": 0.08,
    "defensive_shot_profile": 0.07,
    "tactical_analysis": 0.07,
    "player_availability": 0.08,
    "market_intelligence": 0.10,
    "referee": 0.03,
    "weather": 0.02,
    "schedule_fatigue": 0.04,
    "psychological": 0.04,
    "ml_ensemble": 0.07,
}


async def _adaptive_module_weights(db, league_id: int, market: str = "1X2") -> Dict[str, float]:
    """Fetch adaptive per-module weights when we have calibration data."""
    if not league_id:
        return dict(BASE_MODULE_WEIGHTS)
    # Look up if we have a saved adaptive weight doc
    doc = await db["module_weights_by_league"].find_one({"league_id": int(league_id), "market": market})
    if doc and isinstance(doc.get("weights"), dict):
        w = doc["weights"]
        # merge with base — unset modules use base weights
        merged = dict(BASE_MODULE_WEIGHTS)
        merged.update({k: float(v) for k, v in w.items() if k in BASE_MODULE_WEIGHTS})
        # Renormalize to sum=1
        total = sum(merged.values()) or 1.0
        return {k: v / total for k, v in merged.items()}
    return dict(BASE_MODULE_WEIGHTS)


# ─── Public entry point ────────────────────────────────────────
async def predict_all_markets(
    db,
    fixture_id: int,
    league_id: int,
    home_team_id: int,
    away_team_id: int,
    home_xg: Optional[float] = None,
    away_xg: Optional[float] = None,
    odds: Optional[Dict] = None,
    referee: Optional[str] = None,
    kickoff_iso: Optional[str] = None,
) -> Dict[str, Any]:
    """Run all sub-models and emit the full market set."""
    # ── Gather features ──
    elo_home, elo_away = await _team_elo(db, home_team_id), await _team_elo(db, away_team_id)
    form_home, form_away = await _team_form(db, home_team_id), await _team_form(db, away_team_id)
    league_avg = await _league_avg_goals(db, league_id) if league_id else 2.65

    # ── xG hydration (the crucial fix for "always Home Win") ──
    if home_xg is None or away_xg is None:
        home_xg, away_xg = _estimate_xg(form_home, form_away, league_avg)

    # ── Sub-models ──
    p_elo = _elo_probs(elo_home, elo_away)
    p_rule = _rule_probs(form_home, form_away)
    grid_poisson = _poisson_grid(home_xg, away_xg)
    grid_dc = _dixon_coles_grid(home_xg, away_xg)
    p_poisson = _grid_1x2(grid_poisson)
    p_dc = _grid_1x2(grid_dc)
    mc = _monte_carlo(home_xg, away_xg, sims=10000)
    p_mc = (mc["home_prob"], mc["draw_prob"], mc["away_prob"])

    # Market anchor
    p_market: Optional[Tuple[float, float, float]] = None
    if odds and isinstance(odds, dict):
        oh = odds.get("home") or (odds.get("1x2") or {}).get("home")
        od = odds.get("draw") or (odds.get("1x2") or {}).get("draw")
        oa = odds.get("away") or (odds.get("1x2") or {}).get("away")
        try:
            oh, od, oa = float(oh), float(od), float(oa)
            imp = (1 / oh, 1 / od, 1 / oa)
            total = sum(imp)
            p_market = (imp[0] / total, imp[1] / total, imp[2] / total)
        except (TypeError, ValueError):
            p_market = None

    # ── Weighted 1X2 ensemble ──
    sub_probs = {
        "elo": p_elo,
        "rule": p_rule,
        "poisson": p_poisson,
        "dixon_coles": p_dc,
        "monte_carlo": p_mc,
        "market": p_market,
    }
    weights = {"elo": 0.15, "rule": 0.15, "poisson": 0.20, "dixon_coles": 0.15,
                "monte_carlo": 0.20, "market": 0.15}

    # Iter 270 — Pitfall-driven weight override (Phase A of the
    # Miss-Analyzer feedback loop).  Loads any active pitfalls for
    # this (league, market) pair and rebalances the sub-model weights
    # accordingly so the engine stops repeating diagnosed mistakes.
    _pitfall_notes: List[str] = []
    try:
        from pitfall_engine import (
            load_pitfalls,
            apply_pitfall_weight_override,
            apply_pitfall_probability_floor,
        )
        _pf_by_key = await load_pitfalls(db)
        _pf_1x2 = _pf_by_key.get((int(league_id or 0), "1X2"), []) if league_id else []
        _pf_any = _pf_by_key.get((int(league_id or 0), ""), []) if league_id else []
        _pf_active = _pf_1x2 + _pf_any
        if _pf_active:
            weights = apply_pitfall_weight_override(weights, _pf_active)
            _pitfall_notes.append(f"weights_rebalanced:{len(_pf_active)}_pitfalls")
    except Exception as _pf_e:  # noqa: BLE001
        logger.debug("[pitfall] weight override skipped: %s", _pf_e)
        _pf_active = []

    # Renormalize if a sub-model is unavailable
    active_weights = {k: w for k, w in weights.items() if sub_probs[k] is not None}
    total_w = sum(active_weights.values()) or 1.0
    for k in active_weights:
        active_weights[k] /= total_w
    ens_h = sum(sub_probs[k][0] * w for k, w in active_weights.items())
    ens_d = sum(sub_probs[k][1] * w for k, w in active_weights.items())
    ens_a = sum(sub_probs[k][2] * w for k, w in active_weights.items())
    # Renormalise (safety)
    total_p = ens_h + ens_d + ens_a
    if total_p > 0:
        ens_h /= total_p
        ens_d /= total_p
        ens_a /= total_p

    # Iter 270 — direction-aware probability floor (post-ensemble).
    if _pf_active:
        try:
            (ens_h, ens_d, ens_a), _floor_notes = apply_pitfall_probability_floor(
                (ens_h, ens_d, ens_a),
                _pf_active,
                form_home_ppg=float(form_home.get("ppg", 1.0)),
                form_away_ppg=float(form_away.get("ppg", 1.0)),
            )
            if _floor_notes:
                _pitfall_notes.extend(_floor_notes)
        except Exception as _pf_e2:  # noqa: BLE001
            logger.debug("[pitfall] probability floor skipped: %s", _pf_e2)

    # Iter 270 — Phase B — Layer 9 Referee Intelligence.  When a
    # referee has a statistically-significant home/away bias, nudge
    # the 1X2 output by ≤2 pp in that direction.  Skipped silently if
    # no referee name or if sample size is thin.
    _referee_notes: List[str] = []
    _referee_bias_snapshot: Optional[Dict[str, Any]] = None
    if referee:
        try:
            from referee_intelligence import get_referee_bias, apply_referee_bias
            _referee_bias_snapshot = await get_referee_bias(db, referee)
            (ens_h, ens_d, ens_a), _ref_note = apply_referee_bias(
                (ens_h, ens_d, ens_a), _referee_bias_snapshot,
            )
            if _ref_note:
                _referee_notes.append(_ref_note)
        except Exception as _ref_e:
            logger.debug("[layer9] referee bias skipped: %s", _ref_e)

    # Iter 270 — Phase C — Layers 10, 11, 12, 13, 16.  Each layer is
    # bounded to ≤2 pp so no single context signal dominates the
    # ensemble.  Failures are silent.
    _context_audit: Dict[str, Any] = {}
    try:
        from context_layers import apply_context_layers
        (ens_h, ens_d, ens_a), _context_audit = await apply_context_layers(
            db, (ens_h, ens_d, ens_a),
            fixture_id=int(fixture_id or 0),
            league_id=int(league_id or 0),
            home_team_id=int(home_team_id or 0),
            away_team_id=int(away_team_id or 0),
            kickoff_iso=kickoff_iso or "",
        )
    except Exception as _ctx_e:
        logger.debug("[layers10-16] skipped: %s", _ctx_e)

    # Iter 55 — H2H Intelligence Layer.  Fetches up to 25 prior meetings
    # (competition-aware, venue-split, previous-season bucketed) and
    # returns bounded ±5pp 1X2 shifts, ±0.25 goal xG shifts, and ±6pp
    # BTTS/O-U shifts.  Wired here so it composes cleanly with the
    # ensemble + referee + context layers already applied above.
    _h2h_snapshot: Dict[str, Any] = {}
    _scope_snapshot: Dict[str, Any] = {}
    try:
        from h2h_engine import build_h2h_payload, apply_h2h_to_probs
        from competition_context import classify_context as _cx_classify_layer, CONTINENTAL_CLUB as _CX_CONT
        # Resolve upcoming context — fetch league doc if not cached.
        _upcoming_ctx = "LEAGUE"
        try:
            if league_id:
                _lg = await db["matches"].find_one(
                    {"league.id": int(league_id)}, {"league": 1, "_id": 0}
                )
                if _lg and _lg.get("league"):
                    _upcoming_ctx = _cx_classify_layer(_lg["league"])
        except Exception:
            pass
        _h2h_payload = await build_h2h_payload(
            db,
            home_id=int(home_team_id or 0),
            away_id=int(away_team_id or 0),
            upcoming_ctx=_upcoming_ctx,
            upcoming_kickoff_iso=kickoff_iso or None,
            home_form_ppg=float(form_home.get("ppg") or 1.0),
            away_form_ppg=float(form_away.get("ppg") or 1.0),
        )
        _h2h_adj = _h2h_payload.get("adjustments") or {}
        # Apply 1X2 shift (bounded, renormalised).
        (ens_h, ens_d, ens_a) = apply_h2h_to_probs((ens_h, ens_d, ens_a), _h2h_adj)
        # Apply xG shift (regenerates every derived market — O/U, BTTS,
        # team goals, HT, correct score — via the Dixon-Coles grid below).
        home_xg = max(0.1, home_xg + float(_h2h_adj.get("home_xg_delta") or 0.0))
        away_xg = max(0.1, away_xg + float(_h2h_adj.get("away_xg_delta") or 0.0))
        _h2h_snapshot = {
            "meetings_used": _h2h_payload.get("meetings_used", 0),
            "features": _h2h_payload.get("features"),
            "adjustments": _h2h_adj,
            "upcoming_ctx": _upcoming_ctx,
        }

        # Iter 56 — Scope-aware team form.  For continental/international
        # club competitions (UCL/UEL/UECL), study each team's DOMESTIC
        # league form deeply — a 30-match season sample dwarfs the ~6
        # matches available in the European sample.  Bounded ±0.20 goals
        # per xG side + ±3pp per 1X2 side so this supplements, never
        # overrides, the ensemble + H2H.
        try:
            from team_scope_form import build_team_scope_form, compute_scope_form_delta
            _sf_home = await build_team_scope_form(
                db, int(home_team_id or 0),
                upcoming_ctx=_upcoming_ctx,
                upcoming_kickoff_iso=kickoff_iso or None,
            )
            _sf_away = await build_team_scope_form(
                db, int(away_team_id or 0),
                upcoming_ctx=_upcoming_ctx,
                upcoming_kickoff_iso=kickoff_iso or None,
            )
            _sf_delta = compute_scope_form_delta(
                _sf_home, _sf_away, upcoming_ctx=_upcoming_ctx,
            )
            if _sf_delta.get("applied"):
                # xG shifts feed straight into the Dixon-Coles grid
                # rebuild that follows.
                home_xg = max(0.1, home_xg + float(_sf_delta.get("home_xg_delta") or 0.0))
                away_xg = max(0.1, away_xg + float(_sf_delta.get("away_xg_delta") or 0.0))
                # 1X2 nudge — apply and renormalise.
                ens_h = max(0.02, ens_h + float(_sf_delta.get("p_home_delta") or 0.0))
                ens_d = max(0.02, ens_d + float(_sf_delta.get("p_draw_delta") or 0.0))
                ens_a = max(0.02, ens_a + float(_sf_delta.get("p_away_delta") or 0.0))
                _tot = ens_h + ens_d + ens_a
                if _tot > 0:
                    ens_h, ens_d, ens_a = ens_h / _tot, ens_d / _tot, ens_a / _tot
            _scope_snapshot = {
                "upcoming_ctx": _upcoming_ctx,
                "applied": bool(_sf_delta.get("applied")),
                "reason": _sf_delta.get("reason"),
                "home_domestic": {
                    "matches": _sf_home["domestic"]["matches"],
                    "ppg": _sf_home["domestic"]["ppg"],
                    "gf_pm": _sf_home["domestic"]["gf_pm"],
                    "ga_pm": _sf_home["domestic"]["ga_pm"],
                    "home_ppg": _sf_home["domestic"]["home_ppg"],
                    "away_ppg": _sf_home["domestic"]["away_ppg"],
                    "form_seq": _sf_home["domestic"]["form_seq"],
                    "league_id": _sf_home.get("primary_domestic_league_id"),
                    "league_name": _sf_home.get("primary_domestic_league_name"),
                },
                "away_domestic": {
                    "matches": _sf_away["domestic"]["matches"],
                    "ppg": _sf_away["domestic"]["ppg"],
                    "gf_pm": _sf_away["domestic"]["gf_pm"],
                    "ga_pm": _sf_away["domestic"]["ga_pm"],
                    "home_ppg": _sf_away["domestic"]["home_ppg"],
                    "away_ppg": _sf_away["domestic"]["away_ppg"],
                    "form_seq": _sf_away["domestic"]["form_seq"],
                    "league_id": _sf_away.get("primary_domestic_league_id"),
                    "league_name": _sf_away.get("primary_domestic_league_name"),
                },
                "home_continental": _sf_home["continental"],
                "away_continental": _sf_away["continental"],
                "sample_dimensions": {
                    "home": _sf_home["sample_dimensions"],
                    "away": _sf_away["sample_dimensions"],
                },
                "adjustments": {
                    "home_xg_delta": _sf_delta.get("home_xg_delta"),
                    "away_xg_delta": _sf_delta.get("away_xg_delta"),
                    "p_home_delta": _sf_delta.get("p_home_delta"),
                    "p_draw_delta": _sf_delta.get("p_draw_delta"),
                    "p_away_delta": _sf_delta.get("p_away_delta"),
                },
                "audit": (_sf_delta.get("audit") or []) + (_sf_home.get("audit") or []) + (_sf_away.get("audit") or []),
            }
        except Exception as _sf_e:
            logger.debug("[layer-scope-form] skipped: %s", _sf_e)
            _scope_snapshot = {"error": str(_sf_e)}

        # Rebuild the DC grid with the new lambdas (may have been shifted
        # by H2H AND/OR scope-form).
        grid_dc = _dixon_coles_grid(home_xg, away_xg)
    except Exception as _h2h_e:
        logger.debug("[layer-h2h] skipped: %s", _h2h_e)
        _h2h_snapshot = {"error": str(_h2h_e)}

    # Iter 57 — Algorithm hardening (opponent-adjusted form + league
    # normalisation + data-quality + veto).  Bounded, informational
    # for /gold — the DC grid is not rebuilt again; instead 1X2 is
    # nudged ±2pp via opp-adj-delta and confidence is dampened by veto.
    _hardening_snapshot: Dict[str, Any] = {}
    try:
        from algo_hardening import (
            compute_opponent_adjusted_form, opponent_adjusted_delta,
            normalise_xg_to_league, compute_data_quality,
            evaluate_prediction_veto,
        )
        _oaf_h = await compute_opponent_adjusted_form(
            db, int(home_team_id or 0), kickoff_iso or None, window=10,
        )
        _oaf_a = await compute_opponent_adjusted_form(
            db, int(away_team_id or 0), kickoff_iso or None, window=10,
        )
        _oad = opponent_adjusted_delta(_oaf_h, _oaf_a)
        if _oad.get("applied"):
            ens_h = max(0.02, ens_h + float(_oad.get("p_home_delta") or 0.0))
            ens_d = max(0.02, ens_d + float(_oad.get("p_draw_delta") or 0.0))
            ens_a = max(0.02, ens_a + float(_oad.get("p_away_delta") or 0.0))
            _tot = ens_h + ens_d + ens_a
            if _tot > 0:
                ens_h, ens_d, ens_a = ens_h / _tot, ens_d / _tot, ens_a / _tot
        # League norm — informational (Gold already uses league_avg internally)
        _league_norm = {}
        if league_id:
            _league_norm = await normalise_xg_to_league(home_xg, away_xg, int(league_id), db)
        _hardening_snapshot = {
            "opponent_adjusted_home": {
                "sample": _oaf_h.get("sample"), "raw_ppg": _oaf_h.get("raw_ppg"),
                "adjusted_ppg": _oaf_h.get("adjusted_ppg"),
                "outperformance": _oaf_h.get("outperformance"),
                "sos_elo": _oaf_h.get("strength_of_schedule_elo"),
            },
            "opponent_adjusted_away": {
                "sample": _oaf_a.get("sample"), "raw_ppg": _oaf_a.get("raw_ppg"),
                "adjusted_ppg": _oaf_a.get("adjusted_ppg"),
                "outperformance": _oaf_a.get("outperformance"),
                "sos_elo": _oaf_a.get("strength_of_schedule_elo"),
            },
            "opponent_adj_delta": _oad,
            "league_norm": _league_norm,
            "audit": ((_oaf_h.get("audit") or []) + (_oaf_a.get("audit") or [])
                      + (_oad.get("audit") or []) + (_league_norm.get("audit") or [])),
        }
    except Exception as _harden_e:
        logger.debug("[layer-hardening] skipped: %s", _harden_e)
        _hardening_snapshot = {"error": str(_harden_e)}

    picks = [("Home Win", ens_h), ("Draw", ens_d), ("Away Win", ens_a)]
    picks.sort(key=lambda x: -x[1])
    top_1x2_label, top_1x2_prob = picks[0]

    # ── Derived market grids from Dixon-Coles (most accurate) ──
    grid = grid_dc

    # 1X2
    p_1x2 = (ens_h, ens_d, ens_a)
    # Double Chance
    dc_1x = p_1x2[0] + p_1x2[1]
    dc_12 = p_1x2[0] + p_1x2[2]
    dc_x2 = p_1x2[1] + p_1x2[2]
    # Draw No Bet
    dnb_h = p_1x2[0] / (p_1x2[0] + p_1x2[2]) if (p_1x2[0] + p_1x2[2]) > 0 else 0.5
    dnb_a = 1 - dnb_h
    # Half-time (proportional Poisson)
    ht_grid = _dixon_coles_grid(home_xg * 0.42, away_xg * 0.42)
    ht_1x2 = _grid_1x2(ht_grid)
    # BTTS
    btts_y, btts_n = _grid_btts(grid)
    # HT BTTS — derive from ht_grid (Iter 259)
    ht_btts_y, ht_btts_n = _grid_btts(ht_grid)
    # Over/Under
    ou_probs = {}
    for line in (0.5, 1.5, 2.5, 3.5, 4.5):
        o, u = _grid_over_under(grid, line)
        ou_probs[f"over_{str(line).replace('.', '_')}"] = round(o, 4)
        ou_probs[f"under_{str(line).replace('.', '_')}"] = round(u, 4)

    # Iter 270 — Phase B — Referee goal lean on O/U 2.5.
    if _referee_bias_snapshot and (_referee_bias_snapshot.get("gp") or 0) >= 15:
        ag = _referee_bias_snapshot.get("avg_goals")
        if ag is not None:
            delta = float(ag) - float(league_avg or 2.65)
            if abs(delta) >= 0.4:
                take = min(0.03, 0.01 * abs(delta) * 3)
                o25 = ou_probs.get("over_2_5", 0.5)
                u25 = ou_probs.get("under_2_5", 0.5)
                if delta > 0:  # ref averages more goals than league
                    shift = min(take, max(0.0, u25 - 0.05))
                    ou_probs["under_2_5"] = round(u25 - shift, 4)
                    ou_probs["over_2_5"] = round(o25 + shift, 4)
                    _referee_notes.append(
                        f"ref_goal_lean_over:avg={ag}_vs_league={round(league_avg,2)}_+{round(shift*100,1)}pp"
                    )
                else:
                    shift = min(take, max(0.0, o25 - 0.05))
                    ou_probs["over_2_5"] = round(o25 - shift, 4)
                    ou_probs["under_2_5"] = round(u25 + shift, 4)
                    _referee_notes.append(
                        f"ref_goal_lean_under:avg={ag}_vs_league={round(league_avg,2)}_+{round(shift*100,1)}pp"
                    )

    # Iter 55 — Apply direct H2H BTTS + O/U probability shifts on top
    # of the xG-driven grid derivation. This is a bounded ±6pp nudge
    # informed by the matchup's historical BTTS/O2.5 rate — an
    # independent signal from raw xG (e.g. two teams that meet in
    # tight defensive derbies despite having strong attacks league-wide).
    try:
        _h2h_adj_final = (_h2h_snapshot or {}).get("adjustments") or {}
        if _h2h_adj_final:
            _btts_d = float(_h2h_adj_final.get("btts_yes_delta") or 0.0)
            if _btts_d:
                btts_y = max(0.02, min(0.98, btts_y + _btts_d))
                btts_n = 1.0 - btts_y
            _o25_d = float(_h2h_adj_final.get("over_25_delta") or 0.0)
            if _o25_d and "over_2_5" in ou_probs:
                new_o25 = max(0.02, min(0.98, ou_probs["over_2_5"] + _o25_d))
                ou_probs["over_2_5"] = round(new_o25, 4)
                ou_probs["under_2_5"] = round(1.0 - new_o25, 4)
            _ht_btts_d = float(_h2h_adj_final.get("ht_btts_delta") or 0.0)
            if _ht_btts_d:
                ht_btts_y = max(0.02, min(0.98, ht_btts_y + _ht_btts_d))
                ht_btts_n = 1.0 - ht_btts_y
    except Exception as _h2h_derived_e:  # noqa: BLE001
        logger.debug("[h2h-derived-markets] skipped: %s", _h2h_derived_e)
    # Team goals
    team_goals = {
        "home_over_0_5": round(_team_goals_over(grid, "home", 0.5), 4),
        "home_over_1_5": round(_team_goals_over(grid, "home", 1.5), 4),
        "home_over_2_5": round(_team_goals_over(grid, "home", 2.5), 4),
        "away_over_0_5": round(_team_goals_over(grid, "away", 0.5), 4),
        "away_over_1_5": round(_team_goals_over(grid, "away", 1.5), 4),
        "away_over_2_5": round(_team_goals_over(grid, "away", 2.5), 4),
    }
    # Clean sheet
    cs_home = _clean_sheet_prob(grid, "home")
    cs_away = _clean_sheet_prob(grid, "away")
    # Comeback
    comeback = _comeback_prob(home_xg, away_xg)
    # First-team-to-score (proportional to xG)
    total_xg = home_xg + away_xg
    fts_home = home_xg / total_xg if total_xg > 0 else 0.5
    fts_away = 1 - fts_home
    fts_none = math.exp(-(home_xg + away_xg))
    fts_home *= (1 - fts_none)
    fts_away *= (1 - fts_none)
    # HT/FT combos (top 3)
    ht_ft = {}
    for ht_side, ht_p in [("H", ht_1x2[0]), ("D", ht_1x2[1]), ("A", ht_1x2[2])]:
        for ft_side, ft_p in [("H", ens_h), ("D", ens_d), ("A", ens_a)]:
            ht_ft[f"{ht_side}/{ft_side}"] = round(ht_p * ft_p, 4)  # independence approximation
    ht_ft_top = sorted(ht_ft.items(), key=lambda x: -x[1])[:3]

    # ── Top factors ──
    factors = []
    if abs(p_elo[0] - 0.5) > 0.1:
        factors.append({"factor": "elo_delta", "value": round(elo_home - elo_away, 1),
                          "direction": "home" if p_elo[0] > 0.5 else "away", "weight": 0.15})
    if form_home["gp"] >= 5:
        factors.append({"factor": "home_form_gf_pm", "value": round(form_home["gf_pm"], 2),
                          "direction": "home" if form_home["gf_pm"] > form_away["gf_pm"] else "away",
                          "weight": 0.10})
    if abs(home_xg - away_xg) > 0.4:
        factors.append({"factor": "xg_edge", "value": round(home_xg - away_xg, 2),
                          "direction": "home" if home_xg > away_xg else "away", "weight": 0.20})
    factors.append({"factor": "monte_carlo_sims", "value": mc["sims"],
                      "direction": top_1x2_label.split()[0].lower(), "weight": 0.20})

    # ── Confidence & risk ──
    confidence = round(top_1x2_prob * 100, 1)
    market_prob = None
    if p_market:
        market_prob = p_market[0] if top_1x2_label == "Home Win" else p_market[1] if top_1x2_label == "Draw" else p_market[2]
    value_score = _value_score(top_1x2_prob, market_prob)
    risk = _risk_rating(confidence)

    # Iter 57 — Data-quality score + veto for the top 1X2 pick.  Dampens
    # (never flips) confidence when supporting evidence is thin, the
    # matchup shows H2H conflict, or the form is over-performing xG.
    _data_quality: Dict[str, Any] = {}
    _veto: Dict[str, Any] = {}
    _lineup_snapshot: Dict[str, Any] = {}
    try:
        from algo_hardening import compute_data_quality, evaluate_prediction_veto
        # Iter 58 — Lineup ingestion (minimal).  Fetches confirmed XI +
        # detects missing key players; feeds the `lineup` component of
        # data-quality (was hardcoded 0.5).  Fails-open if lineups not
        # published yet.
        try:
            from lineups_ingest import evaluate_lineup_quality
            _lineup_snapshot = await evaluate_lineup_quality(
                db, int(fixture_id or 0),
                home_team_id=home_team_id, away_team_id=away_team_id,
            )
        except Exception as _line_e:
            _lineup_snapshot = {"status": "error", "error": str(_line_e), "lineup_quality": 0.5}

        # Iter 59 — Tactical matchup engine.  Uses the formation strings
        # we now ingest (Iter 58) to detect formation-vs-formation
        # clashes and apply bounded ±0.15 goal xG shifts + ±2pp 1X2
        # nudges.  Fails-open when formations aren't classifiable.
        _tactical_snapshot: Dict[str, Any] = {}
        try:
            from tactical_matchup import evaluate_tactical_matchup
            _tactical_snapshot = await evaluate_tactical_matchup(
                db,
                home_team_id=home_team_id, away_team_id=away_team_id,
                home_formation=(_lineup_snapshot or {}).get("formation_home"),
                away_formation=(_lineup_snapshot or {}).get("formation_away"),
            )
            if _tactical_snapshot.get("applied"):
                # Apply xG shift — rebuild DC grid below.
                home_xg = max(0.1, home_xg + float(_tactical_snapshot.get("home_xg_delta") or 0.0))
                away_xg = max(0.1, away_xg + float(_tactical_snapshot.get("away_xg_delta") or 0.0))
                grid_dc = _dixon_coles_grid(home_xg, away_xg)
                # 1X2 nudge
                ens_h = max(0.02, ens_h + float(_tactical_snapshot.get("p_home_delta") or 0.0))
                ens_d = max(0.02, ens_d + float(_tactical_snapshot.get("p_draw_delta") or 0.0))
                ens_a = max(0.02, ens_a + float(_tactical_snapshot.get("p_away_delta") or 0.0))
                _tot = ens_h + ens_d + ens_a
                if _tot > 0:
                    ens_h, ens_d, ens_a = ens_h / _tot, ens_d / _tot, ens_a / _tot
                # BTTS + O2.5 direct nudge (small)
                if "btts_y" in dir():
                    pass  # avoid mutating vars not yet in scope
        except Exception as _tac_e:
            _tactical_snapshot = {"applied": False, "error": str(_tac_e)}

        _dq_payload = {
            "h2h": _h2h_snapshot,
            "scope_form": _scope_snapshot,
            "performance_form": None,  # /gold doesn't ingest per-match xG yet
            "market_odds": None,       # /gold uses market-anchored sub-model
            "_lineup_quality": float(_lineup_snapshot.get("lineup_quality") or 0.5),
        }
        _data_quality = compute_data_quality(_dq_payload)
        _h2h_conflict = bool(((_h2h_snapshot or {}).get("adjustments") or {}).get("conflict_flag"))
        _oad_snap = (_hardening_snapshot or {}).get("opponent_adj_delta") or {}
        _oad_gap = abs(float(_oad_snap.get("p_home_delta") or 0.0)
                        - float(_oad_snap.get("p_away_delta") or 0.0)) * 100.0
        _veto = evaluate_prediction_veto(
            {"confidence": confidence},
            data_quality=_data_quality,
            h2h_conflict=_h2h_conflict,
            opponent_adjusted_gap=_oad_gap,
        )
        if _veto.get("dampen_total_pct", 0) > 0:
            confidence = _veto["adjusted_confidence_pct"]
            risk = _risk_rating(confidence)
    except Exception as _veto_e:  # noqa: BLE001
        logger.debug("[layer-veto] skipped: %s", _veto_e)

    # Iter 270 — Phase D — Real corners / cards / goal-timing / next-goal.
    _stat_markets: Dict[str, Any] = {}
    try:
        from stat_projections import project_all_stat_markets
        _stat_markets = await project_all_stat_markets(
            db,
            home_team_id=int(home_team_id or 0),
            away_team_id=int(away_team_id or 0),
            league_id=int(league_id or 0),
            p_1x2=(ens_h, ens_d, ens_a),
        )
    except Exception as _sm_e:
        logger.debug("[stat-projection] skipped: %s", _sm_e)

    return {
        "fixture_id": fixture_id,
        "inputs": {
            "elo_home": round(elo_home, 1), "elo_away": round(elo_away, 1),
            "home_xg": home_xg, "away_xg": away_xg,
            "form_home_gf_pm": round(form_home["gf_pm"], 2),
            "form_away_gf_pm": round(form_away["gf_pm"], 2),
            "form_home_ga_pm": round(form_home["ga_pm"], 2),
            "form_away_ga_pm": round(form_away["ga_pm"], 2),
            "league_avg_goals": round(league_avg, 2),
        },
        "sub_models": {
            "elo": {"home": round(p_elo[0], 4), "draw": round(p_elo[1], 4), "away": round(p_elo[2], 4)},
            "rule_form_momentum": {"home": round(p_rule[0], 4), "draw": round(p_rule[1], 4), "away": round(p_rule[2], 4)},
            "bivariate_poisson": {"home": round(p_poisson[0], 4), "draw": round(p_poisson[1], 4), "away": round(p_poisson[2], 4)},
            "dixon_coles": {"home": round(p_dc[0], 4), "draw": round(p_dc[1], 4), "away": round(p_dc[2], 4)},
            "monte_carlo": {"home": round(p_mc[0], 4), "draw": round(p_mc[1], 4), "away": round(p_mc[2], 4), "sims": mc["sims"]},
            "market_anchored": {"home": round(p_market[0], 4), "draw": round(p_market[1], 4), "away": round(p_market[2], 4)} if p_market else None,
        },
        "sub_model_weights": active_weights,
        "pitfall_adjustments": _pitfall_notes,
        "referee_adjustments": _referee_notes,
        "referee_bias": _referee_bias_snapshot,
        "context_layers_audit": _context_audit,
        "h2h_intelligence": _h2h_snapshot,
        "scope_intelligence": _scope_snapshot,
        "hardening_intelligence": _hardening_snapshot,
        "data_quality": _data_quality,
        "veto": _veto,
        "lineup_intelligence": _lineup_snapshot,
        "tactical_intelligence": _tactical_snapshot,
        "markets": {
            "1x2": {
                "prediction": top_1x2_label,
                "confidence": confidence,
                "probs": {"home": round(ens_h, 4), "draw": round(ens_d, 4), "away": round(ens_a, 4)},
                "value_score_pp": value_score,
                "risk_rating": risk,
            },
            "double_chance": {
                "1X": round(dc_1x, 4), "12": round(dc_12, 4), "X2": round(dc_x2, 4),
                "recommended": max([("1X", dc_1x), ("12", dc_12), ("X2", dc_x2)], key=lambda x: x[1])[0],
            },
            "draw_no_bet": {"home": round(dnb_h, 4), "away": round(dnb_a, 4),
                             "recommended": "home" if dnb_h > dnb_a else "away"},
            "half_time_result": {
                "home": round(ht_1x2[0], 4), "draw": round(ht_1x2[1], 4), "away": round(ht_1x2[2], 4),
            },
            "half_time_full_time_top3": [{"combo": c, "prob": p} for c, p in ht_ft_top],
            "correct_score_top5": _grid_correct_scores(grid, 5),
            "half_time_correct_score_top3": _grid_correct_scores(ht_grid, 3),
            "over_under": ou_probs,
            "btts": {"yes": round(btts_y, 4), "no": round(btts_n, 4)},
            "half_time_btts": {"yes": round(ht_btts_y, 4), "no": round(ht_btts_n, 4)},
            "team_goals": team_goals,
            "first_team_to_score": {
                "home": round(fts_home, 4), "away": round(fts_away, 4),
                "no_goal": round(fts_none, 4),
            },
            "clean_sheet": {"home": round(cs_home, 4), "away": round(cs_away, 4)},
            "comeback_probability": comeback,
            "first_half_goals": {
                "expected": round(home_xg * 0.42 + away_xg * 0.42, 2),
                "over_0_5": round(_grid_over_under(ht_grid, 0.5)[0], 4),
                "over_1_5": round(_grid_over_under(ht_grid, 1.5)[0], 4),
            },
            "second_half_goals": {
                "expected": round(home_xg * 0.58 + away_xg * 0.58, 2),
            },
            "corners": _stat_markets.get("corners"),
            "cards": _stat_markets.get("cards"),
            "goal_timing": _stat_markets.get("goal_timing"),
            "next_goal": _stat_markets.get("next_goal"),
        },
        "top_factors": factors,
        "confidence_score": confidence,
        "value_bet_score": value_score,
        "risk_rating": risk,
        "engine": "full_market_ensemble_v1",
        "sub_models_active_count": sum(1 for v in sub_probs.values() if v is not None),
    }


# Iter 263 — flatten the full 20-market GOLD prediction into the list-of-
# markets shape the /api/schedule/day payload expects.  This is used by
# the SchedulePage rendered inside GOLD so the schedule surfaces the
# ensemble's picks instead of the standard prediction engine.
def flatten_gold_to_schedule_markets(pred: dict) -> list:
    """Return a list of {market_type, prediction, confidence, risk_level}
    dicts derived from `predict_all_markets`.  Confidence is in %.
    """
    if not pred or not isinstance(pred, dict):
        return []
    markets = pred.get("markets") or {}
    out = []

    def _risk(conf_pct: float) -> str:
        if conf_pct >= 75:
            return "LOW"
        if conf_pct >= 60:
            return "MEDIUM"
        return "HIGH"

    # 1X2
    m1x2 = markets.get("1x2") or {}
    if m1x2.get("prediction"):
        c = float(m1x2.get("confidence") or 0)
        out.append({
            "market_type": "1X2",
            "prediction": m1x2["prediction"],
            "confidence": round(c, 2),
            "risk_level": _risk(c),
            "rationale": "GOLD ensemble (Elo+Poisson+Dixon-Coles+Monte Carlo)",
        })

    # Double Chance
    dc = markets.get("double_chance") or {}
    if dc.get("recommended"):
        rec = dc["recommended"]  # "1X" | "12" | "X2"
        pct = float(dc.get(rec) or 0) * 100
        pretty = {"1X": "Home Win or Draw (1X)", "12": "Home or Away (12)",
                    "X2": "Away Win or Draw (X2)"}.get(rec, rec)
        out.append({
            "market_type": "Double Chance",
            "prediction": pretty,
            "confidence": round(pct, 2),
            "risk_level": _risk(pct),
        })

    # Draw No Bet
    dnb = markets.get("draw_no_bet") or {}
    if dnb.get("recommended"):
        side = dnb["recommended"]
        pct = float(dnb.get(side) or 0) * 100
        out.append({
            "market_type": "DNB",
            "prediction": side.capitalize(),
            "confidence": round(pct, 2),
            "risk_level": _risk(pct),
        })

    # BTTS
    btts = markets.get("btts") or {}
    if btts:
        y, n = float(btts.get("yes") or 0), float(btts.get("no") or 0)
        pick, pct = ("Yes", y) if y >= n else ("No", n)
        out.append({
            "market_type": "BTTS",
            "prediction": pick,
            "confidence": round(pct * 100, 2),
            "risk_level": _risk(pct * 100),
        })

    # HT Result
    ht = markets.get("half_time_result") or {}
    if ht:
        pairs = [("Home Win", float(ht.get("home") or 0)),
                    ("Draw", float(ht.get("draw") or 0)),
                    ("Away Win", float(ht.get("away") or 0))]
        pairs.sort(key=lambda x: -x[1])
        label, p = pairs[0]
        out.append({
            "market_type": "HT Result",
            "prediction": label,
            "confidence": round(p * 100, 2),
            "risk_level": _risk(p * 100),
        })

    # HT BTTS
    htb = markets.get("half_time_btts") or {}
    if htb:
        y, n = float(htb.get("yes") or 0), float(htb.get("no") or 0)
        pick, pct = ("Yes", y) if y >= n else ("No", n)
        out.append({
            "market_type": "HT BTTS",
            "prediction": pick,
            "confidence": round(pct * 100, 2),
            "risk_level": _risk(pct * 100),
        })

    # HT Over/Under
    fh = markets.get("first_half_goals") or {}
    if fh:
        for line in (0.5, 1.5):
            o = float(fh.get(f"over_{str(line).replace('.', '_')}") or 0)
            u = 1 - o
            pick, pct = (f"Over {line}", o) if o >= u else (f"Under {line}", u)
            out.append({
                "market_type": f"HT Over/Under {line}",
                "prediction": pick,
                "confidence": round(pct * 100, 2),
                "risk_level": _risk(pct * 100),
            })

    # Over/Under (FT)
    ou = markets.get("over_under") or {}
    for line in (1.5, 2.5, 3.5):
        key = f"over_{str(line).replace('.', '_')}"
        o = float(ou.get(key) or 0)
        u = 1 - o
        pick, pct = (f"Over {line}", o) if o >= u else (f"Under {line}", u)
        if pct > 0:
            out.append({
                "market_type": f"Over/Under {line}",
                "prediction": pick,
                "confidence": round(pct * 100, 2),
                "risk_level": _risk(pct * 100),
            })

    # Correct Score (Top 5)
    cs_top = markets.get("correct_score_top5") or []
    if cs_top:
        best = cs_top[0]
        if isinstance(best, dict) and best.get("score"):
            p = float(best.get("prob") or 0)
            out.append({
                "market_type": "Correct Score",
                "prediction": best["score"],
                "confidence": round(p * 100, 2),
                "risk_level": _risk(p * 100),
                "top5": [{"score": x.get("score"), "prob": round(float(x.get("prob") or 0) * 100, 2)}
                          for x in cs_top[:5] if isinstance(x, dict)],
            })

    # HT Correct Score (top 1)
    hcs_top = markets.get("half_time_correct_score_top3") or []
    if hcs_top:
        best = hcs_top[0]
        if isinstance(best, dict) and best.get("score"):
            p = float(best.get("prob") or 0)
            out.append({
                "market_type": "HT Correct Score",
                "prediction": best["score"],
                "confidence": round(p * 100, 2),
                "risk_level": _risk(p * 100),
            })

    # HT/FT (top combo)
    htft = markets.get("half_time_full_time_top3") or []
    if htft:
        best = htft[0]
        if isinstance(best, dict) and best.get("combo"):
            p = float(best.get("prob") or 0)
            pretty_map = {"H": "Home", "D": "Draw", "A": "Away"}
            combo = best["combo"]
            try:
                ht_side, ft_side = combo.split("/")
                label = f"{pretty_map.get(ht_side, ht_side)} / {pretty_map.get(ft_side, ft_side)}"
            except Exception:
                label = combo
            out.append({
                "market_type": "HT/FT",
                "prediction": label,
                "confidence": round(p * 100, 2),
                "risk_level": _risk(p * 100),
            })

    # Extra Over/Under lines (0.5 + 4.5) that weren't emitted above
    ou_extra = markets.get("over_under") or {}
    for line in (0.5, 4.5):
        key = f"over_{str(line).replace('.', '_')}"
        o = float(ou_extra.get(key) or 0)
        u = 1 - o
        pick, pct = (f"Over {line}", o) if o >= u else (f"Under {line}", u)
        if pct > 0:
            out.append({
                "market_type": f"Over/Under {line}",
                "prediction": pick,
                "confidence": round(pct * 100, 2),
                "risk_level": _risk(pct * 100),
            })

    # Team Goals (highest-conf side + line pair)
    tg = markets.get("team_goals") or {}
    if tg:
        best_tg = max(tg.items(), key=lambda x: float(x[1]) if isinstance(x[1], (int, float)) else 0)
        key, prob = best_tg
        prob_pct = float(prob) * 100
        # key like home_over_1_5 → "Home Over 1.5"
        parts = key.split("_")
        try:
            side = parts[0].capitalize()
            direction = parts[1].capitalize()
            line = f"{parts[2]}.{parts[3]}"
            label = f"{side} {direction} {line}"
        except Exception:
            label = key
        out.append({
            "market_type": "Team Goals",
            "prediction": label,
            "confidence": round(prob_pct, 2),
            "risk_level": _risk(prob_pct),
        })

    # First Team To Score
    fts = markets.get("first_team_to_score") or {}
    if fts:
        pairs = [("Home", float(fts.get("home") or 0)),
                  ("Away", float(fts.get("away") or 0)),
                  ("No goal", float(fts.get("no_goal") or 0))]
        pairs.sort(key=lambda x: -x[1])
        label, p = pairs[0]
        out.append({
            "market_type": "First Team to Score",
            "prediction": label,
            "confidence": round(p * 100, 2),
            "risk_level": _risk(p * 100),
        })

    # First-half Goals (expected line)
    fh_expected = (markets.get("first_half_goals") or {}).get("expected")
    if fh_expected is not None:
        out.append({
            "market_type": "First-half Goals",
            "prediction": f"~{fh_expected} expected",
            "confidence": 100.0 if fh_expected else 0.0,
            "risk_level": "INFO",
            "informational": True,
        })

    # Second-half Goals (expected line)
    sh_expected = (markets.get("second_half_goals") or {}).get("expected")
    if sh_expected is not None:
        out.append({
            "market_type": "Second-half Goals",
            "prediction": f"~{sh_expected} expected",
            "confidence": 100.0 if sh_expected else 0.0,
            "risk_level": "INFO",
            "informational": True,
        })

    # Clean Sheet
    cs = markets.get("clean_sheet") or {}
    if cs:
        h, a = float(cs.get("home") or 0), float(cs.get("away") or 0)
        side, p = ("Home", h) if h >= a else ("Away", a)
        if p > 0:
            out.append({
                "market_type": "Clean Sheet",
                "prediction": f"{side} clean sheet",
                "confidence": round(p * 100, 2),
                "risk_level": _risk(p * 100),
            })

    # Comeback Probability
    cb = markets.get("comeback_probability")
    if isinstance(cb, dict):
        # Predictor emits {home_comeback_from_deficit, away_comeback_from_deficit}
        h = float(cb.get("home_comeback_from_deficit") or cb.get("home") or 0)
        a = float(cb.get("away_comeback_from_deficit") or cb.get("away") or 0)
        best_side, best_p = ("Home", h) if h >= a else ("Away", a)
        if best_p > 0:
            out.append({
                "market_type": "Comeback",
                "prediction": f"{best_side} · {round(best_p * 100, 1)}%",
                "confidence": round(best_p * 100, 2),
                "risk_level": _risk(best_p * 100),
                "informational": True,
            })
    elif isinstance(cb, (int, float)):
        cb_pct = float(cb) * 100
        out.append({
            "market_type": "Comeback",
            "prediction": f"{round(cb_pct, 1)}% comeback risk",
            "confidence": round(cb_pct, 2),
            "risk_level": _risk(cb_pct),
            "informational": True,
        })

    # Confidence Score (top-level)
    cscore = pred.get("confidence_score")
    if cscore is not None:
        out.append({
            "market_type": "Confidence Score",
            "prediction": f"{round(float(cscore), 1)}%",
            "confidence": round(float(cscore), 2),
            "risk_level": _risk(float(cscore)),
            "informational": True,
        })

    # Value Bet Score (top-level)
    vscore = pred.get("value_bet_score")
    if vscore is not None:
        out.append({
            "market_type": "Value Bet Score",
            "prediction": f"{round(float(vscore), 1)}pp",
            "confidence": min(100.0, max(0.0, round(float(vscore), 2))),
            "risk_level": "INFO",
            "informational": True,
        })

    # Iter 270 — Phase D — Emit real projections for Corners, Cards,
    # Goal Timing and Next Goal instead of "Coming soon" placeholders.
    markets = pred.get("markets") or {}
    _risk_from_conf = lambda c: (  # noqa: E731
        "HIGH" if c >= 65 else "MEDIUM" if c >= 55 else "LOW"
    )
    corners = markets.get("corners")
    if isinstance(corners, dict) and corners.get("recommended_side"):
        conf = float(corners.get("confidence") or 0)
        out.append({
            "market_type": "Corners",
            "prediction": f"{corners.get('recommended_side','over').title()} {corners.get('recommended_line')} "
                          f"(μ {corners.get('mu_total')})",
            "confidence": round(conf, 1),
            "risk_level": _risk_from_conf(conf),
            "source": corners.get("source"),
        })
    cards = markets.get("cards")
    if isinstance(cards, dict) and cards.get("recommended_side"):
        conf = float(cards.get("confidence") or 0)
        out.append({
            "market_type": "Cards",
            "prediction": f"{cards.get('recommended_side','over').title()} {cards.get('recommended_line')} "
                          f"(μ {cards.get('mu_total')})",
            "confidence": round(conf, 1),
            "risk_level": _risk_from_conf(conf),
            "source": cards.get("source"),
        })
    gt = markets.get("goal_timing")
    if isinstance(gt, dict) and gt.get("recommended_bucket"):
        conf = float(gt.get("confidence") or 0)
        out.append({
            "market_type": "Goal Timing",
            "prediction": f"1st goal {gt.get('recommended_bucket')}'",
            "confidence": round(conf, 1),
            "risk_level": _risk_from_conf(conf),
            "source": gt.get("source"),
        })
    ng = markets.get("next_goal")
    if isinstance(ng, dict) and ng.get("recommended_side"):
        conf = float(ng.get("confidence") or 0)
        pretty = {"home": "Home scores first", "away": "Away scores first",
                  "none": "No goal"}
        out.append({
            "market_type": "Next Goal",
            "prediction": pretty.get(ng.get("recommended_side"), ng.get("recommended_side")),
            "confidence": round(conf, 1),
            "risk_level": _risk_from_conf(conf),
            "source": ng.get("source"),
        })

    return out
