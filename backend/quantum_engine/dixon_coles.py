"""Dixon-Coles + Bivariate Poisson goal model.

Dixon-Coles (1997) extends independent Poisson with a correction `tau`
for low-score correlation (the 0-0, 1-0, 0-1, 1-1 cells), making it
materially better at predicting draws and tight games.

Bivariate Poisson adds a shared-cause term `lambda3` that models
correlated scoring (e.g., open game → both teams score more).

Inputs are pre-computed attack/defence strengths (built upstream via
rolling-window weighted regression on the team's last N games — we
keep a simple closed-form approximation here that uses goal averages
from the existing `db.matches` history).
"""
from __future__ import annotations

import math
from typing import Dict, List, Tuple

MAX_GOALS = 8  # 0..7 covers >99.9% of football scorelines


def _poisson(k: int, lam: float) -> float:
    if lam <= 0:
        return 1.0 if k == 0 else 0.0
    return math.exp(-lam) * (lam ** k) / math.factorial(k)


def _dc_tau(home: int, away: int, lam_h: float, lam_a: float, rho: float) -> float:
    """Dixon-Coles low-score correction tau(h, a)."""
    if home == 0 and away == 0:
        return 1.0 - lam_h * lam_a * rho
    if home == 0 and away == 1:
        return 1.0 + lam_h * rho
    if home == 1 and away == 0:
        return 1.0 + lam_a * rho
    if home == 1 and away == 1:
        return 1.0 - rho
    return 1.0


def build_score_matrix(
    lam_home: float,
    lam_away: float,
    rho: float = -0.12,        # default DC correlation (slightly negative)
    bp_lambda3: float = 0.0,   # bivariate-poisson coupling (0 → DC only)
) -> List[List[float]]:
    """Return an (MAX_GOALS x MAX_GOALS) probability matrix.

    Rows = home goals (0..7), cols = away goals (0..7).
    """
    lam_home = max(0.05, min(6.0, float(lam_home)))
    lam_away = max(0.05, min(6.0, float(lam_away)))
    rho = max(-0.5, min(0.3, float(rho)))
    bp = max(0.0, min(1.5, float(bp_lambda3)))

    # Bivariate Poisson decomposition: X = X1 + X3, Y = X2 + X3
    # where X1 ~ Pois(lam_home - bp), X2 ~ Pois(lam_away - bp), X3 ~ Pois(bp).
    lam1 = max(0.01, lam_home - bp)
    lam2 = max(0.01, lam_away - bp)

    matrix: List[List[float]] = [[0.0] * MAX_GOALS for _ in range(MAX_GOALS)]
    for h in range(MAX_GOALS):
        for a in range(MAX_GOALS):
            if bp <= 0:
                p = _poisson(h, lam1) * _poisson(a, lam2)
            else:
                # P(X=h, Y=a) = sum_{k=0}^{min(h,a)} Pois(h-k;lam1)*Pois(a-k;lam2)*Pois(k;bp)
                p = 0.0
                for k in range(min(h, a) + 1):
                    p += _poisson(h - k, lam1) * _poisson(a - k, lam2) * _poisson(k, bp)
            p *= _dc_tau(h, a, lam1, lam2, rho)
            matrix[h][a] = max(0.0, p)

    # Normalise (DC tau can pull total slightly below 1)
    total = sum(p for row in matrix for p in row)
    if total > 0:
        for h in range(MAX_GOALS):
            for a in range(MAX_GOALS):
                matrix[h][a] /= total
    return matrix


def marginal_probabilities(matrix: List[List[float]]) -> Dict[str, float]:
    """Extract every standard market from a score matrix."""
    p_home = p_draw = p_away = 0.0
    p_btts_yes = p_btts_no = 0.0
    over_thresholds = [0.5, 1.5, 2.5, 3.5, 4.5]
    over = {t: 0.0 for t in over_thresholds}
    home_over_05 = 0.0
    away_over_05 = 0.0

    for h, row in enumerate(matrix):
        for a, p in enumerate(row):
            if h > a:
                p_home += p
            elif h == a:
                p_draw += p
            else:
                p_away += p
            if h > 0 and a > 0:
                p_btts_yes += p
            else:
                p_btts_no += p
            if h > 0:
                home_over_05 += p
            if a > 0:
                away_over_05 += p
            total = h + a
            for t in over_thresholds:
                if total > t:
                    over[t] += p

    return {
        "p_home": p_home,
        "p_draw": p_draw,
        "p_away": p_away,
        "p_btts_yes": p_btts_yes,
        "p_btts_no": p_btts_no,
        **{f"p_over_{int(t * 10)}": over[t] for t in over_thresholds},
        **{f"p_under_{int(t * 10)}": 1.0 - over[t] for t in over_thresholds},
        "p_home_over_0_5": home_over_05,
        "p_away_over_0_5": away_over_05,
    }


def most_likely_scorelines(matrix: List[List[float]], top_n: int = 5) -> List[Tuple[int, int, float]]:
    """Return the top-N exact-score predictions sorted by probability."""
    flat: List[Tuple[int, int, float]] = []
    for h, row in enumerate(matrix):
        for a, p in enumerate(row):
            flat.append((h, a, p))
    flat.sort(key=lambda x: x[2], reverse=True)
    return flat[:top_n]
