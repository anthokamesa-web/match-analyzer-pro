"""Halftime specialist — independently parameterised goal model for the
first 45 minutes.

Key insight: HT scoring rates are NOT just full-time / 2.  League and
team profiles matter:
  * EPL averages 1.10 HT goals/game (≈42% of FT)
  * Bundesliga 1.25 HT goals (≈47%)
  * Italian Serie B 0.85 HT goals (≈40%)
  * Open-press teams (Klopp's Liverpool, Conceição's Porto) front-load
    goals to 0-30'.
  * Italian defensive teams suppress 0-30', boom 60-90'.

We build a separate HT score matrix using:
  * `ht_fraction` — share of FT goals scored in 1H for the league/teams.
  * `fast_start_idx` — team-pair-specific 0-15' goal probability multiplier.
"""
from __future__ import annotations

from typing import Any, Dict

from .dixon_coles import build_score_matrix, marginal_probabilities


# League → typical HT fraction of FT goals (calibrated from public data).
LEAGUE_HT_FRACTIONS: Dict[str, float] = {
    "Premier League":     0.44,
    "La Liga":            0.43,
    "Bundesliga":         0.46,
    "Serie A":            0.41,
    "Ligue 1":            0.43,
    "Eredivisie":         0.45,
    "Primeira Liga":      0.42,
    "Championship":       0.43,
    "MLS":                0.44,
    "Brasileirao":        0.40,
    "Liga MX":            0.42,
}
DEFAULT_HT_FRACTION = 0.42


def halftime_lambdas(
    lam_home_ft: float,
    lam_away_ft: float,
    league_name: str = "",
    fast_start_idx: float = 1.0,
) -> tuple:
    """Derive (lam_home_ht, lam_away_ht) from FT expectancy + league
    profile + (optional) fast-start multiplier."""
    frac = LEAGUE_HT_FRACTIONS.get(league_name, DEFAULT_HT_FRACTION)
    fast_start_idx = max(0.5, min(1.8, float(fast_start_idx)))
    return (
        max(0.05, lam_home_ft * frac * fast_start_idx),
        max(0.05, lam_away_ft * frac * fast_start_idx),
    )


def predict_halftime_markets(
    lam_home_ft: float,
    lam_away_ft: float,
    league_name: str = "",
    fast_start_idx: float = 1.0,
    rho: float = -0.10,
) -> Dict[str, Any]:
    """Return every halftime market we publish:

      * HT 1X2, HT Double Chance, HT Draw No Bet
      * HT Over 0.5 / 1.5,  HT Under 0.5 / 1.5
      * HT BTTS yes / no
      * HT home over 0.5 / HT away over 0.5
      * Goal before 30'  (approximated as Over 0.5 with shorter window)
      * Top 5 HT scores
    """
    lam_h_ht, lam_a_ht = halftime_lambdas(
        lam_home_ft, lam_away_ft, league_name, fast_start_idx
    )
    matrix = build_score_matrix(lam_h_ht, lam_a_ht, rho=rho)
    marg = marginal_probabilities(matrix)

    # 30-minute window: scale lambdas by 30/45 = 0.667 and recompute Over 0.5
    lam_h_30 = lam_h_ht * (30.0 / 45.0)
    lam_a_30 = lam_a_ht * (30.0 / 45.0)
    mat30 = build_score_matrix(lam_h_30, lam_a_30, rho=rho)
    marg30 = marginal_probabilities(mat30)

    # 15-minute window for goal-before-15
    lam_h_15 = lam_h_ht * (15.0 / 45.0)
    lam_a_15 = lam_a_ht * (15.0 / 45.0)
    mat15 = build_score_matrix(lam_h_15, lam_a_15, rho=rho)
    marg15 = marginal_probabilities(mat15)

    # Top scores
    from .dixon_coles import most_likely_scorelines
    top = most_likely_scorelines(matrix, top_n=5)

    return {
        # 1X2
        "ht_p_home": marg["p_home"],
        "ht_p_draw": marg["p_draw"],
        "ht_p_away": marg["p_away"],
        # Double chance
        "ht_p_1x": marg["p_home"] + marg["p_draw"],
        "ht_p_12": marg["p_home"] + marg["p_away"],
        "ht_p_x2": marg["p_draw"] + marg["p_away"],
        # DNB
        "ht_p_dnb_home": marg["p_home"] / max(0.001, marg["p_home"] + marg["p_away"]),
        "ht_p_dnb_away": marg["p_away"] / max(0.001, marg["p_home"] + marg["p_away"]),
        # Totals
        "ht_p_over_0_5": marg["p_over_5"],
        "ht_p_under_0_5": marg["p_under_5"],
        "ht_p_over_1_5": marg["p_over_15"],
        "ht_p_under_1_5": marg["p_under_15"],
        # Team totals
        "ht_p_home_over_0_5": marg["p_home_over_0_5"],
        "ht_p_away_over_0_5": marg["p_away_over_0_5"],
        # BTTS HT
        "ht_p_btts_yes": marg["p_btts_yes"],
        "ht_p_btts_no": marg["p_btts_no"],
        # Specials
        "p_goal_before_30": marg30["p_over_5"],
        "p_goal_before_15": marg15["p_over_5"],
        "p_no_goal_first_30": marg30["p_under_5"],
        # xG projections
        "ht_xg_home": lam_h_ht,
        "ht_xg_away": lam_a_ht,
        "ht_xg_total": lam_h_ht + lam_a_ht,
        # Top scores
        "ht_top_scores": [(h, a, round(p, 4)) for h, a, p in top],
    }
