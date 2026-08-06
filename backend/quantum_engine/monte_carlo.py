"""Monte Carlo simulator (10k+ runs per match) — used for variance
estimates, correct-score distributions, and Asian Handicap pricing.

Sampling is done from the same Bivariate-Poisson kernel used by
`dixon_coles.build_score_matrix`, but generated stochastically so we
can also estimate goal-timing distributions (used by the halftime
specialist).
"""
from __future__ import annotations

import math
import random
from typing import Dict, List, Optional, Tuple


def _sample_poisson(lam: float, rng: random.Random) -> int:
    """Knuth's Poisson sampler — fine for lam < 30."""
    if lam <= 0:
        return 0
    L = math.exp(-lam)
    k = 0
    p = 1.0
    while True:
        k += 1
        p *= rng.random()
        if p < L:
            return k - 1


def simulate(
    lam_home: float,
    lam_away: float,
    n_sims: int = 10000,
    bp_lambda3: float = 0.0,
    seed: Optional[int] = None,
) -> Dict[str, float]:
    """Run `n_sims` matches, return aggregated market probabilities +
    most-likely scores + variance + handicap probabilities.

    Returns dict with all the same keys `marginal_probabilities`
    produces, plus:
      * `mean_home_goals`, `mean_away_goals`
      * `std_total_goals`
      * `top_scores`: list[(h, a, prob)] top 5
      * `ah_-0.5`, `ah_0.5`, ... handicap probabilities
    """
    rng = random.Random(seed)
    bp = max(0.0, min(1.5, float(bp_lambda3)))
    lam1 = max(0.01, lam_home - bp)
    lam2 = max(0.01, lam_away - bp)

    home_wins = draws = away_wins = 0
    btts = 0
    over = {0.5: 0, 1.5: 0, 2.5: 0, 3.5: 0, 4.5: 0}
    ah_lines = {-1.5: 0, -1.0: 0, -0.5: 0, 0.0: 0, 0.5: 0, 1.0: 0, 1.5: 0}
    score_counts: Dict[Tuple[int, int], int] = {}
    sum_h = sum_a = 0
    sum_total_sq = 0

    for _ in range(n_sims):
        x3 = _sample_poisson(bp, rng) if bp > 0 else 0
        h = _sample_poisson(lam1, rng) + x3
        a = _sample_poisson(lam2, rng) + x3
        sum_h += h
        sum_a += a
        total = h + a
        sum_total_sq += total * total
        if h > a:
            home_wins += 1
        elif h == a:
            draws += 1
        else:
            away_wins += 1
        if h > 0 and a > 0:
            btts += 1
        for t in over:
            if total > t:
                over[t] += 1
        # Asian handicap: home + line > away  →  home covers
        for line in ah_lines:
            if (h + line) > a:
                ah_lines[line] += 1
        key = (min(h, 7), min(a, 7))
        score_counts[key] = score_counts.get(key, 0) + 1

    inv = 1.0 / n_sims
    mean_h = sum_h * inv
    mean_a = sum_a * inv
    mean_total = mean_h + mean_a
    var_total = (sum_total_sq * inv) - mean_total * mean_total
    std_total = math.sqrt(max(0.0, var_total))

    top_scores = sorted(score_counts.items(), key=lambda kv: kv[1], reverse=True)[:5]
    top_scores_out: List[Tuple[int, int, float]] = [
        (h, a, c * inv) for (h, a), c in top_scores
    ]

    return {
        "p_home": home_wins * inv,
        "p_draw": draws * inv,
        "p_away": away_wins * inv,
        "p_btts_yes": btts * inv,
        "p_btts_no": 1.0 - btts * inv,
        **{f"p_over_{int(t * 10)}": over[t] * inv for t in over},
        **{f"p_under_{int(t * 10)}": 1.0 - over[t] * inv for t in over},
        "mean_home_goals": mean_h,
        "mean_away_goals": mean_a,
        "std_total_goals": std_total,
        "top_scores": top_scores_out,
        **{f"ah_{line:+g}": ah_lines[line] * inv for line in ah_lines},
        "n_sims": n_sims,
    }
