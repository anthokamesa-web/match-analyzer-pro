"""
Shared prediction math — used across all market generators to guarantee
cross-market consistency (1X2 / DNB / Double Chance / Enhanced Match Result
all agree) and to enforce sane confidence caps + risk labels.
"""

from __future__ import annotations
from typing import Dict, List, Tuple, Optional
import math

# Global sanity
# CONF_FLOOR was 45 for a long time which silently rounded every "close"
# fixture's 1X2 / Over-Under / BTTS confidence UP to 45%.  Effect: every
# tight Premier-League / Champions-League fixture displayed identical
# AVG CONFIDENCE 45.0%, masking real per-fixture variance.  Lowered to
# 30 so that honest "we lean home but it's close" picks show their
# actual model probability (e.g. 38%) instead of a misleading flat 45%.
CONF_FLOOR = 30.0  # never publish a sub-30% pick (≈ random-3-way baseline)
CONF_CEIL = 90.0   # cap bragging — no 97% claims


def cap_confidence(c: float, floor: float = CONF_FLOOR, ceil: float = CONF_CEIL) -> float:
    """Clamp a confidence score into the publishable range."""
    if c is None or math.isnan(c):
        return floor
    return round(max(floor, min(ceil, float(c))), 1)


def risk_from_confidence(c: float) -> str:
    """Strict band mapping — confidence and risk labels never disagree."""
    if c >= 75:
        return "Low"
    if c >= 60:
        return "Medium"
    return "High"


def _momentum_to_prob(home_mom: float, away_mom: float, home_advantage: float = 0.12) -> Tuple[float, float, float]:
    """
    Convert two 0-100 momentum scores into (p_home, p_draw, p_away) that sum to 1.
    home_advantage = extra bonus applied to the home side (0.12 ≈ standard ~0.4 goals).
    """
    # Normalise each to 0..1 strength with a soft sigmoid
    def s(x):
        return 1 / (1 + math.exp(-(x - 50) / 15))

    h = s(home_mom) + home_advantage
    a = s(away_mom)
    # Draw-mass grows when the two sides are close.
    # Iter 248 audit — previous floor of 0.15 over-produced draws in
    # lopsided fixtures (empirical draw rate at |elo_gap|>200 is ≈8%,
    # not 15%).  Also tightened the peak-tight-match draw prior from
    # 0.32 → 0.28 (historical top-flight baseline ≈26-28%).
    gap = abs(h - a)
    d_raw = max(0.08, 0.28 - gap * 0.35)

    # Renormalise
    total_ha = h + a
    # Give win mass (1 - d_raw) proportionally to h vs a
    h_share = h / total_ha
    a_share = a / total_ha

    p_home = (1 - d_raw) * h_share
    p_away = (1 - d_raw) * a_share
    p_draw = d_raw

    # Final renormalisation (safety)
    total = p_home + p_draw + p_away
    return p_home / total, p_draw / total, p_away / total


def compute_win_probs(
    home_form: Dict,
    away_form: Dict,
    h2h: Dict,
    odds: Optional[Dict] = None,
) -> Optional[Tuple[float, float, float]]:
    """
    Canonical (home_win, draw, away_win) probability triple.
    Blends momentum + H2H skew + market odds (if real). Always sums to 1.

    Iter 207b — returns None when BOTH teams are missing a real
    `momentum.momentum_score` value AND no real market odds are
    available.  Previously the function defaulted both momentum scores
    to 50, collapsed to a 50-50-ish prior, and shipped a fake 1X2
    prediction driven entirely by tiny H2H skews.
    """
    home_mom_real = (home_form.get("momentum") or {}).get("momentum_score")
    away_mom_real = (away_form.get("momentum") or {}).get("momentum_score")
    has_real_odds = bool(
        odds and odds.get("source") == "api-sports"
        and (odds.get("1X2_odds") or {}).get("home_win")
        and (odds.get("1X2_odds") or {}).get("draw")
        and (odds.get("1X2_odds") or {}).get("away_win")
    )
    if home_mom_real is None and away_mom_real is None and not has_real_odds:
        return None

    # Single-side missing → use 50 mid baseline for that side only; the
    # other side carries real signal, which is honest enough to compute.
    home_mom = 50 if home_mom_real is None else home_mom_real
    away_mom = 50 if away_mom_real is None else away_mom_real

    p_h, p_d, p_a = _momentum_to_prob(home_mom, away_mom)

    # ── H2H skew — Iter 55 rewrite ────────────────────────────────
    # Prefer the rich H2H adjustment payload from `h2h_engine`
    # (attached via `analyze_h2h_deep` when team IDs are known). Falls
    # back to the classic small L5 skew for legacy callers that pass
    # a bare `last_5_meetings` dict.
    h2h_adj = (h2h or {}).get("h2h_adjustments")
    if isinstance(h2h_adj, dict):
        p_h += float(h2h_adj.get("p_home_delta") or 0.0)
        p_d += float(h2h_adj.get("p_draw_delta") or 0.0)
        p_a += float(h2h_adj.get("p_away_delta") or 0.0)
    else:
        # Legacy fallback — modest ±4pp cap on the L5 dominance skew.
        l5 = (h2h or {}).get("last_5_meetings") or {}
        hw, aw = l5.get("home_wins", 0), l5.get("away_wins", 0)
        h2h_skew = (hw - aw) * 0.008
        p_h += h2h_skew
        p_a -= h2h_skew

    # Real odds, if present — Iter 248 audit reversed the blend.
    # Sharp bookmaker odds (post-vig implied probabilities) are the single
    # most accurate pre-match predictor available.  Prior 60/40 model/market
    # bias gave the noisy form-only model too much say.  40/60 lets the
    # market anchor the estimate while our model still contributes edge.
    if odds and odds.get("source") == "api-sports":
        oh = odds.get("1X2_odds", {}).get("home_win")
        od = odds.get("1X2_odds", {}).get("draw")
        oa = odds.get("1X2_odds", {}).get("away_win")
        if oh and od and oa:
            imp_h, imp_d, imp_a = 1 / oh, 1 / od, 1 / oa
            s = imp_h + imp_d + imp_a
            mh, md, ma = imp_h / s, imp_d / s, imp_a / s
            p_h = 0.4 * p_h + 0.6 * mh
            p_d = 0.4 * p_d + 0.6 * md
            p_a = 0.4 * p_a + 0.6 * ma

    # Clamp + renormalise.  Iter 248 audit — draw ceiling was 0.45 which
    # is not empirically supported (top-flight draws top out around
    # 0.32-0.34 even for near-identical teams).  Tightened to 0.34.
    p_h = max(0.05, min(0.85, p_h))
    p_d = max(0.08, min(0.34, p_d))
    p_a = max(0.05, min(0.85, p_a))
    total = p_h + p_d + p_a
    return p_h / total, p_d / total, p_a / total


def match_result_pick(p_home: float, p_draw: float, p_away: float) -> Tuple[str, float]:
    """Return (prediction_text, raw_confidence_0_100) for the strongest 1X2 side."""
    winner = max(("Home Win", p_home), ("Draw", p_draw), ("Away Win", p_away), key=lambda kv: kv[1])
    return winner[0], round(winner[1] * 100, 1)


def dnb_pick(p_home: float, p_draw: float, p_away: float) -> Tuple[str, float]:
    """Draw No Bet = win prob / (win + other win), ignoring draw."""
    if p_home >= p_away:
        base = p_home / (p_home + p_away) if (p_home + p_away) else 0.5
        return "Home Win (Draw Refunded)", round(base * 100, 1)
    base = p_away / (p_home + p_away) if (p_home + p_away) else 0.5
    return "Away Win (Draw Refunded)", round(base * 100, 1)


def double_chance_pick(p_home: float, p_draw: float, p_away: float) -> Tuple[str, float]:
    """
    Double Chance — always aligned with the 1X2 pick side (never pick '12' which
    hedges AWAY from the draw but confuses users). For Draw-pick fixtures, pick
    the stronger win side paired with the draw.
    """
    # Align with strongest single outcome first
    if p_home >= p_away and p_home >= p_draw:
        return "Home Win or Draw", round((p_home + p_draw) * 100, 1)
    if p_away >= p_home and p_away >= p_draw:
        return "Away Win or Draw", round((p_away + p_draw) * 100, 1)
    # Draw is strongest — pair it with the stronger win side
    if p_home >= p_away:
        return "Home Win or Draw", round((p_home + p_draw) * 100, 1)
    return "Away Win or Draw", round((p_away + p_draw) * 100, 1)


def enforce_hierarchy(c_1x2: float, c_dnb: float, c_dc: float) -> Tuple[float, float, float]:
    """
    Guarantee Double Chance ≥ DNB ≥ 1X2 (mathematical invariant).
    If the raw calc violates this (rare due to rounding/hedging), tighten the floors.
    """
    c_dnb = max(c_dnb, c_1x2 + 1)  # DNB always at least a hair stronger than 1X2
    c_dc = max(c_dc, c_dnb + 1)    # DC always at least a hair stronger than DNB
    return c_1x2, c_dnb, c_dc


def poisson_score_grid(home_xg: float, away_xg: float, max_goals: int = 6) -> List[List[float]]:
    """
    Build a (max_goals+1) x (max_goals+1) matrix where cell[i][j] = P(home=i, away=j)
    under independent Poisson assumption with means home_xg / away_xg.
    """
    home_xg = max(0.25, min(4.5, float(home_xg or 1.4)))
    away_xg = max(0.25, min(4.5, float(away_xg or 1.2)))

    def pois(k: int, lam: float) -> float:
        return (lam ** k) * math.exp(-lam) / math.factorial(k)

    grid = [[pois(i, home_xg) * pois(j, away_xg) for j in range(max_goals + 1)]
            for i in range(max_goals + 1)]
    return grid


def top_correct_scores(home_xg: float, away_xg: float, top_n: int = 3) -> List[Dict]:
    """Top-N most likely scorelines from a Poisson grid."""
    grid = poisson_score_grid(home_xg, away_xg)
    cells = []
    for i, row in enumerate(grid):
        for j, p in enumerate(row):
            cells.append((i, j, p))
    cells.sort(key=lambda c: c[2], reverse=True)
    return [
        {"score": f"{i}-{j}", "prob": round(p, 4), "confidence": round(p * 100, 1)}
        for i, j, p in cells[:top_n]
    ]


# ─────────────────────────────────────────────────────────────────────
# Iter 248 audit — market probabilities via Poisson integrals.
# Replaces the old boolean-heuristic O/U and BTTS logic that averaged
# 6 binary factors (which collapsed to nearly-identical outputs whenever
# xG or H2H data was missing, causing the "uniform BTTS" bug).
# ─────────────────────────────────────────────────────────────────────
def over_under_probs(home_xg: float, away_xg: float, line: float = 2.5) -> Tuple[float, float]:
    """
    Return (P(over line), P(under line)) using independent Poisson
    marginals with clamped means.  Standard football markets use the
    ½-goal lines (0.5, 1.5, 2.5, 3.5) so `total > line` collapses to
    `total ≥ ceil(line)`.
    """
    grid = poisson_score_grid(home_xg, away_xg)
    threshold = int(math.ceil(line))
    p_over = 0.0
    for i, row in enumerate(grid):
        for j, p in enumerate(row):
            if i + j >= threshold:
                p_over += p
    p_over = max(0.02, min(0.98, p_over))
    return p_over, 1.0 - p_over


def btts_probs(home_xg: float, away_xg: float) -> Tuple[float, float]:
    """
    Return (P(both teams score), P(no BTTS)) under independent Poisson.
    Uses the closed-form  P(BTTS) = (1 - e^-λh)(1 - e^-λa)  rather than
    a grid sum — same answer, no discretisation error.
    """
    lam_h = max(0.25, min(4.5, float(home_xg or 1.4)))
    lam_a = max(0.25, min(4.5, float(away_xg or 1.2)))
    p_home_scores = 1.0 - math.exp(-lam_h)
    p_away_scores = 1.0 - math.exp(-lam_a)
    p_btts = p_home_scores * p_away_scores
    p_btts = max(0.02, min(0.98, p_btts))
    return p_btts, 1.0 - p_btts
