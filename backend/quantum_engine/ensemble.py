"""Ensemble — combines Dixon-Coles + Bivariate Poisson + Monte Carlo
with Bayesian calibration into the unified Quantum Ensemble output.

Public entry point:
    build_quantum_markets(team_a, team_b, context) -> list[market_dict]

Each market dict is shape-compatible with the existing engine's output
so the rest of the pipeline (UI, ranking, betslip builder) works
unchanged.
"""
from __future__ import annotations

from typing import Any, Dict, List, Optional

from .bayesian import (
    bayesian_update,
    confidence_to_risk_tier,
    implied_prob_from_decimal,
    kelly_fraction,
    shrink_to_market_average,
)
from .dixon_coles import build_score_matrix, marginal_probabilities, most_likely_scorelines
from .elo import derive_expected_goals_from_elo
from .monte_carlo import simulate

ENGINE_VERSION = "quantum-1.0.0"


def _market_dict(
    market_type: str,
    prediction: str,
    p: float,
    rationale: str = "",
    odds: Optional[float] = None,
    engine_extras: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    confidence = round(p * 100, 1)
    out = {
        "market_type": market_type,
        "prediction": prediction,
        "confidence": confidence,
        "raw_confidence": confidence,
        "risk_level": confidence_to_risk_tier(p),
        "rationale": rationale,
        "_engine": "quantum",
        "_engine_version": ENGINE_VERSION,
    }
    if odds is not None:
        out["odds"] = round(float(odds), 2)
        out["implied_prob"] = round(implied_prob_from_decimal(float(odds)), 4)
        out["value_edge"] = round((p - implied_prob_from_decimal(float(odds))) * 100, 2)
        out["expected_roi_pct"] = round(kelly_fraction(p, float(odds), 0.25) * 100, 2)
    if engine_extras:
        out.update(engine_extras)
    return out


def build_quantum_markets(
    *,
    home_elo: float,
    away_elo: float,
    league_avg_goals: float = 2.6,
    league_name: str = "",
    home_form_adj: float = 0.0,
    away_form_adj: float = 0.0,
    fast_start_idx: float = 1.0,
    market_odds: Optional[Dict[str, float]] = None,
    historical_calibration: Optional[Dict[str, Dict[str, float]]] = None,
    n_sims: int = 10000,
    hfa_override: Optional[float] = None,
) -> Dict[str, Any]:
    """Run the full Quantum pipeline for a single match.

    Returns a dict with:
      * `markets`: list[market_dict] — the rankable prediction list
      * `ht_markets`: list[market_dict] — halftime sub-engine output
      * `meta`: lambdas, top scores, simulation variance, etc.

    ``hfa_override`` — when at least one Elo rating is missing from
    the persisted store the caller passes a reduced value (10-30 pts
    instead of the default 60) so the engine doesn't favour home on
    every unseen fixture.  See 2026-11 fix in ``predictor.py``.
    """
    # 1. Derive expected goals from Elo, then apply form adjustments
    from .elo import HFA as _DEFAULT_HFA
    hfa_used = _DEFAULT_HFA if hfa_override is None else float(hfa_override)
    lam_h, lam_a = derive_expected_goals_from_elo(
        home_elo, away_elo, league_avg_goals, hfa=hfa_used,
    )
    lam_h = max(0.1, lam_h + home_form_adj)
    lam_a = max(0.1, lam_a + away_form_adj)

    # 2. Build the score matrix (Dixon-Coles + light bivariate coupling)
    # Iter 145bq (F6) — Per-league rho scaling.  Low-scoring leagues
    # (e.g. defensive cup ties, knockout legs) have stronger draw
    # correlation; high-scoring leagues weaker.  Anchored at 2.6 g/g
    # league avg = baseline rho = -0.10.
    rho_league = -0.10 * (2.6 / max(1.0, league_avg_goals))
    rho_league = max(-0.25, min(-0.04, rho_league))
    matrix = build_score_matrix(lam_h, lam_a, rho=rho_league, bp_lambda3=0.10)
    marg = marginal_probabilities(matrix)
    top_scores = most_likely_scorelines(matrix, top_n=5)

    # 3. Monte Carlo for variance + AH
    mc = simulate(lam_h, lam_a, n_sims=n_sims, bp_lambda3=0.10, seed=42)

    # 4. Bayesian blend — Iter 145bq (F4) — MC-dominant blend.
    # MC (10k samples) carries 3× the weight of the analytic DC prior
    # so the posterior reflects empirical variance rather than the
    # analytic mean.  This reduces under-confidence on BTTS/1X2 markets
    # where DC's mean-only output collapses toward 50/50.
    blended: Dict[str, float] = {}
    for k, v in marg.items():
        mc_v = mc.get(k, v)
        blended[k] = bayesian_update(v, 1.0, [(mc_v, 3.0)])

    # 5. Optional shrink-toward-market-odds (vig-adjusted)
    if market_odds:
        for k, ks in (
            ("p_home", "h2h_home"),
            ("p_draw", "h2h_draw"),
            ("p_away", "h2h_away"),
            ("p_over_25", "over_25"),
            ("p_under_25", "under_25"),
            ("p_btts_yes", "btts_yes"),
            ("p_btts_no", "btts_no"),
        ):
            if market_odds.get(ks):
                p_market = implied_prob_from_decimal(market_odds[ks])
                blended[k] = shrink_to_market_average(blended[k], p_market, market_weight=0.20)

    # 6. Apply historical calibration if provided
    if historical_calibration:
        for k, mt in (
            ("p_home", "1X2 Home"),
            ("p_draw", "1X2 Draw"),
            ("p_away", "1X2 Away"),
            ("p_over_25", "Over 2.5"),
            ("p_under_25", "Under 2.5"),
            ("p_btts_yes", "BTTS Yes"),
            ("p_btts_no", "BTTS No"),
        ):
            cal = historical_calibration.get(mt)
            if cal and cal.get("samples", 0) >= 25:
                blended[k] = (1.0 - 0.4) * blended[k] + 0.4 * cal["hit_rate"]

    # 7. Build market list
    rho_btts = blended["p_btts_yes"]
    markets: List[Dict[str, Any]] = []

    # 1X2
    one_x_two = [(blended["p_home"], "Home Win", "1"),
                 (blended["p_draw"], "Draw", "X"),
                 (blended["p_away"], "Away Win", "2")]
    p, label, _ = max(one_x_two, key=lambda x: x[0])
    markets.append(_market_dict(
        "1X2", label, p,
        rationale=f"Elo gap → λ {lam_h:.2f}-{lam_a:.2f}; DC matrix + Bayesian blend.",
        odds=(market_odds or {}).get({"Home Win": "h2h_home", "Draw": "h2h_draw", "Away Win": "h2h_away"}.get(label)),
    ))

    # Double Chance
    dc_options = [
        (blended["p_home"] + blended["p_draw"], "Home or Draw (1X)"),
        (blended["p_home"] + blended["p_away"], "Home or Away (12)"),
        (blended["p_draw"] + blended["p_away"], "Draw or Away (X2)"),
    ]
    p, label = max(dc_options, key=lambda x: x[0])
    markets.append(_market_dict("Double Chance", label, p,
                                rationale="Sum of two 1X2 outcomes."))

    # Draw No Bet
    norm_dnb = max(0.001, blended["p_home"] + blended["p_away"])
    p_dnb_h = blended["p_home"] / norm_dnb
    p_dnb_a = blended["p_away"] / norm_dnb
    if p_dnb_h >= p_dnb_a:
        markets.append(_market_dict("Draw No Bet (DNB)", "Home Win (Draw Refunded)", p_dnb_h,
                                    rationale="Excludes draws — stake refunded if drawn."))
    else:
        markets.append(_market_dict("Draw No Bet (DNB)", "Away Win (Draw Refunded)", p_dnb_a,
                                    rationale="Excludes draws — stake refunded if drawn."))

    # Over/Under — Iter 145bq (F3) — O/U 3.5 is structurally
    # overconfident (44.7% actual vs 50.8% said over last 30d) so it
    # ships but is flagged non-headline so the daily-slip ranker
    # skips it as a headline pick.
    for line, key, label_over, label_under in (
        (1.5, "_15", "Over 1.5 Goals", "Under 1.5 Goals"),
        (2.5, "_25", "Over 2.5 Goals", "Under 2.5 Goals"),
        (3.5, "_35", "Over 3.5 Goals", "Under 3.5 Goals"),
    ):
        p_over = blended[f"p_over{key}"]
        extras = {"_headline_eligible": False} if line == 3.5 else None
        if p_over >= 0.5:
            markets.append(_market_dict(f"Over/Under {line}", label_over, p_over,
                                        rationale=f"E[goals]={lam_h + lam_a:.2f} (DC + MC).",
                                        engine_extras=extras))
        else:
            markets.append(_market_dict(f"Over/Under {line}", label_under, 1 - p_over,
                                        rationale=f"E[goals]={lam_h + lam_a:.2f} (DC + MC).",
                                        engine_extras=extras))

    # BTTS
    if rho_btts >= 0.5:
        markets.append(_market_dict("Both Teams to Score (BTTS)", "Yes - Both Teams Will Score", rho_btts,
                                    rationale="BTTS Yes via Bivariate Poisson cell sum."))
    else:
        markets.append(_market_dict("Both Teams to Score (BTTS)", "No - Both Teams Won't Score", 1 - rho_btts,
                                    rationale="At least one team's λ too low for BTTS Yes."))

    # Iter 145bq (F1) — Correct Score REMOVED from rankable markets list
    # (9.9% historical hit-rate dragged Quantum's overall accuracy).
    # Top-5 scorelines remain available in meta.top_scores for the
    # match-analysis modal.

    # Asian Handicap — pick the line closest to 50/50 from the MC table
    ah_lines = {k: v for k, v in mc.items() if k.startswith("ah_")}
    if ah_lines:
        # Find the line with highest probability *and* above 0.55 (safe pick)
        best_ah_label, best_ah_p = max(ah_lines.items(), key=lambda kv: kv[1])
        line_val = float(best_ah_label.split("_")[1])
        if best_ah_p >= 0.55:
            markets.append(_market_dict(
                "Asian Handicap",
                f"Home {line_val:+g}",
                best_ah_p,
                rationale=f"MC: home covers {line_val:+g} in {best_ah_p:.1%} of {n_sims:,} sims.",
            ))

    return {
        "markets": markets,
        "meta": {
            "engine_version": ENGINE_VERSION,
            "lam_home": round(lam_h, 3),
            "lam_away": round(lam_a, 3),
            "expected_total_goals": round(lam_h + lam_a, 3),
            "league_avg_goals": league_avg_goals,
            "league_name": league_name,
            "home_elo": round(home_elo, 1),
            "away_elo": round(away_elo, 1),
            "rho_league": round(rho_league, 3),
            "hfa_used": round(hfa_used, 1),
            "probs_1x2": {
                "home": round(blended["p_home"], 4),
                "draw": round(blended["p_draw"], 4),
                "away": round(blended["p_away"], 4),
            },
            "top_scores": [(h, a, round(p, 4)) for h, a, p in top_scores],
            "mc_std_total_goals": round(mc["std_total_goals"], 3),
            "n_sims": n_sims,
        },
    }
