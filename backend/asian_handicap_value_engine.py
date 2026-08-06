"""
NDAKUBET — Asian Handicap Value Engine (Iter 204a).

Goal
====

Predict the **true goal difference** between two teams and identify
mispriced Asian Handicap lines before the market adjusts.  We do NOT
optimise for winner-prediction accuracy — we optimise for long-term ROI
through value detection.

Pipeline
========

    expected_goals (λ_home, λ_away)
        │
        ▼
    bivariate-Poisson score matrix  (analytic, exact)
        │
        ├──► margin distribution      P(home − away = k)
        │       for k ∈ {-3-, -2, -1, 0, 1, 2, 3+}
        │
        ├──► 50 000 Monte Carlo paths (narrative + tail validation)
        │
        ├──► cover probability for every AH line in
        │       {-1.25, -1.00, -0.75, -0.50, -0.25, 0,
        │        +0.25, +0.50, +0.75, +1.00, +1.25}
        │       (quarter lines split 50/50 across the two adjacent
        │        half-lines per FIBA/handicap industry rules).
        │
        ├──► fair_odds = 1 / cover_probability
        │
        ├──► edge_pct  = (cover_probability × market_odds) − 1
        │
        ├──► confidence  (dispersion of margin distribution + edge size)
        │
        ├──► risk_tier   (A+/A/B+/B/C from edge × confidence)
        │
        └──► best_bet OR  "NO BET — MARKET EFFICIENT"

Public API
==========

    AsianHandicapValueEngine.analyse(...)  ->  AHAnalysis (dataclass)
    settle_bet(actual_home_goals, actual_away_goals, line, pick)
                                            ->  settle outcome

Performance tracking lives in :pyfile:`routes/asian_handicap_routes.py`
on top of the ``ah_value_history`` collection.
"""
from __future__ import annotations

import math
import random
from dataclasses import dataclass, field, asdict
from typing import Any, Dict, List, Optional, Tuple

# ── Constants ───────────────────────────────────────────────────────────

AH_LINES: Tuple[float, ...] = (
    -1.25, -1.00, -0.75, -0.50, -0.25, 0.00,
    0.25, 0.50, 0.75, 1.00, 1.25,
)

# Margin distribution bucket labels (relative to HOME team).
MARGIN_BUCKETS: Tuple[str, ...] = (
    "lose_by_2_plus", "lose_by_1", "draw",
    "win_by_1", "win_by_2", "win_by_3_plus",
)

# Edge thresholds.  An EV of +3% or better is considered actionable; below
# that we surface "NO BET — MARKET EFFICIENT" so we don't pollute the
# ledger with grinder bets.
EDGE_NO_BET_PCT = 3.0
EDGE_TIER_BREAKS = [
    (12.0, "A+"),   # ≥ +12% EV
    (8.0,  "A"),    # ≥ +8%
    (5.0,  "B+"),   # ≥ +5%
    (3.0,  "B"),    # ≥ +3%
    (0.0,  "C"),    # below threshold but positive
]

DEFAULT_MC_ITERATIONS = 50_000
SCORE_MATRIX_CAP = 7   # 8x8 matrix — covers 99.8% of mass for typical λ.


# ── Data structures ─────────────────────────────────────────────────────

@dataclass
class AHLineEvaluation:
    """Per-line cover probability + value metrics."""
    line: float                       # e.g. -0.5  (negative ⇒ home favoured)
    side: str                         # "home" or "away" — the value side
    cover_probability: float          # P(side covers the AH line)
    fair_odds: float                  # 1 / cover_probability (decimal)
    market_odds: Optional[float] = None
    edge_pct: Optional[float] = None  # (cover_prob × market_odds − 1) × 100
    push_probability: float = 0.0     # share of mass that pushes (only
                                      # non-zero for whole-/half-handicap)


@dataclass
class AHAnalysis:
    """Full per-fixture analysis output."""
    home_team: str
    away_team: str
    league: str
    lambda_home: float
    lambda_away: float
    expected_goal_difference: float        # λ_home − λ_away (xGD)
    margin_probabilities: Dict[str, float]
    most_likely_margin: str
    most_likely_margin_pct: float
    fair_handicap_line: float              # AH line where cover ≈ 0.5 (home)
    line_evaluations: List[AHLineEvaluation]
    best_bet: Optional[Dict[str, Any]]     # None ⇒ "NO BET" verdict
    no_bet_reason: Optional[str]
    confidence_pct: float                  # 0–100
    expected_roi_pct: Optional[float]      # of best bet (None if no bet)
    risk_tier: str                         # A+ / A / B+ / B / C / NO BET
    monte_carlo_iterations: int
    monte_carlo_xgd: float                 # MC-estimated mean GD
    monte_carlo_margin_pct: Dict[str, float]  # MC validation of analytic dist.
    engine_version: str = "ah-value-v1.0.0"

    def to_dict(self) -> Dict[str, Any]:
        d = asdict(self)
        return d


# ── Engine ──────────────────────────────────────────────────────────────

class AsianHandicapValueEngine:
    """Analyse a fixture from Poisson rates → handicap value verdict."""

    def __init__(self, *, mc_iterations: int = DEFAULT_MC_ITERATIONS,
                 rng_seed: Optional[int] = None):
        self.mc_iterations = mc_iterations
        self._rng = random.Random(rng_seed)

    # ── Public ----------------------------------------------------------

    def analyse(
        self,
        *,
        home_team: str,
        away_team: str,
        league: str,
        lambda_home: float,
        lambda_away: float,
        rho: float = 0.10,
        market_lines: Optional[Dict[float, Dict[str, float]]] = None,
    ) -> AHAnalysis:
        """Run the full pipeline.

        ``market_lines`` maps an AH line (negative ⇒ home is favourite)
        to ``{"home_odds": float, "away_odds": float}``.  If missing,
        edge/EV metrics are omitted from the per-line evaluation and
        ``best_bet`` will only be picked when the fair handicap line
        diverges meaningfully from the user-implied break-even line.
        """
        market_lines = market_lines or {}
        lambda_home = max(0.05, float(lambda_home))
        lambda_away = max(0.05, float(lambda_away))

        matrix = _bivariate_poisson_matrix(lambda_home, lambda_away, rho)
        margin_dist = _margin_distribution(matrix)
        most_likely_margin, most_likely_pct = _argmax_margin(margin_dist)

        # Cover probabilities for every AH line (home & away perspectives).
        line_evals: List[AHLineEvaluation] = []
        for line in AH_LINES:
            cover_home, push = _ah_cover_probability(matrix, line, side="home")
            cover_away, _    = _ah_cover_probability(matrix, line, side="away")
            home_mkt = (market_lines.get(line) or {}).get("home_odds")
            away_mkt = (market_lines.get(line) or {}).get("away_odds")
            line_evals.append(_make_eval(line, "home", cover_home, push, home_mkt))
            line_evals.append(_make_eval(line, "away", cover_away, push, away_mkt))

        fair_line = _fair_handicap_line(matrix)

        # Pick the best bet by EV; reject if below NO-BET threshold.
        best_bet, no_bet_reason = _pick_best_bet(line_evals)

        # Confidence factors in margin-dist dispersion + edge magnitude.
        confidence = _confidence(margin_dist, best_bet)
        roi = best_bet["edge_pct"] if best_bet and best_bet.get("edge_pct") is not None else None
        tier = _tier_for(best_bet, confidence)

        # Monte Carlo path — validation + narrative (xGD ≈ analytic xGD).
        mc_xgd, mc_dist = self._monte_carlo(lambda_home, lambda_away, rho)

        return AHAnalysis(
            home_team=home_team,
            away_team=away_team,
            league=league,
            lambda_home=round(lambda_home, 3),
            lambda_away=round(lambda_away, 3),
            expected_goal_difference=round(lambda_home - lambda_away, 3),
            margin_probabilities={k: round(v * 100, 2) for k, v in margin_dist.items()},
            most_likely_margin=most_likely_margin,
            most_likely_margin_pct=round(most_likely_pct * 100, 2),
            fair_handicap_line=fair_line,
            line_evaluations=line_evals,
            best_bet=best_bet,
            no_bet_reason=no_bet_reason,
            confidence_pct=round(confidence, 1),
            expected_roi_pct=round(roi, 2) if roi is not None else None,
            risk_tier=tier,
            monte_carlo_iterations=self.mc_iterations,
            monte_carlo_xgd=round(mc_xgd, 3),
            monte_carlo_margin_pct={k: round(v * 100, 2) for k, v in mc_dist.items()},
        )

    # ── Monte Carlo -----------------------------------------------------

    def _monte_carlo(self, lh: float, la: float, rho: float
                     ) -> Tuple[float, Dict[str, float]]:
        """Simulate ``self.mc_iterations`` matches via shared-Poisson MC.

        The Karlis/Ntzoufras bivariate-Poisson construction:
            X_home = X1 + X3,   X_away = X2 + X3
            where X1 ~ Poisson(λ_h − ρ), X2 ~ Poisson(λ_a − ρ), X3 ~ Poisson(ρ)
        ρ controls the marginal dependence.  ρ = 0 collapses to two
        independent Poissons.
        """
        rng = self._rng
        rho_eff = max(0.0, min(rho, lh - 0.001, la - 0.001))
        l1 = max(0.0, lh - rho_eff)
        l2 = max(0.0, la - rho_eff)
        bucket_counts = {k: 0 for k in MARGIN_BUCKETS}
        total_gd = 0.0
        N = self.mc_iterations
        for _ in range(N):
            x1 = _poisson_rng(rng, l1)
            x2 = _poisson_rng(rng, l2)
            x3 = _poisson_rng(rng, rho_eff)
            home_goals = x1 + x3
            away_goals = x2 + x3
            gd = home_goals - away_goals
            total_gd += gd
            bucket_counts[_margin_bucket(gd)] += 1
        return total_gd / max(N, 1), {k: v / max(N, 1) for k, v in bucket_counts.items()}


# ── Settlement helpers ──────────────────────────────────────────────────

def settle_ah_bet(actual_home_goals: int, actual_away_goals: int,
                  line: float, side: str) -> Dict[str, Any]:
    """Settle a single AH leg.

    Returns ``{"status": "won"|"lost"|"half_won"|"half_lost"|"push",
              "stake_return": float}`` where ``stake_return`` is the
    multiplier on the staked unit (1.0 = push refund, 0.5 = half-stake
    refund, 0 = full loss, ``odds`` = full win paid by caller).
    """
    gd = actual_home_goals - actual_away_goals
    # Quarter handicap: split bet across the two surrounding half-lines.
    if (line * 4) % 1 != 0:
        raise ValueError(f"Unrecognised AH line: {line!r}")
    half_step = (line * 4) % 4   # 0 → integer line, 1/3 → quarter line, 2 → half line
    if half_step in (0, 2):
        return _settle_simple_ah(gd, line, side)
    # Quarter line — average two adjacent half-lines.
    a_line = line - 0.25
    b_line = line + 0.25
    a = _settle_simple_ah(gd, a_line, side)
    b = _settle_simple_ah(gd, b_line, side)
    return _combine_quarter(a, b)


def _settle_simple_ah(gd: int, line: float, side: str) -> Dict[str, Any]:
    """Settle integer or half-step AH lines (line × 2 is an integer)."""
    adjusted = gd + line if side == "home" else (-gd) + line
    # adjusted > 0 → win, adjusted < 0 → loss, adjusted = 0 → push.
    if adjusted > 0.001:
        return {"status": "won", "stake_return": 0.0}
    if adjusted < -0.001:
        return {"status": "lost", "stake_return": 0.0}
    return {"status": "push", "stake_return": 1.0}


def _combine_quarter(a: Dict[str, Any], b: Dict[str, Any]) -> Dict[str, Any]:
    if a["status"] == "won" and b["status"] == "won":
        return {"status": "won", "stake_return": 0.0}
    if a["status"] == "lost" and b["status"] == "lost":
        return {"status": "lost", "stake_return": 0.0}
    if a["status"] == "won" and b["status"] == "push":
        return {"status": "half_won", "stake_return": 0.5}
    if a["status"] == "push" and b["status"] == "won":
        return {"status": "half_won", "stake_return": 0.5}
    if a["status"] == "lost" and b["status"] == "push":
        return {"status": "half_lost", "stake_return": 0.5}
    if a["status"] == "push" and b["status"] == "lost":
        return {"status": "half_lost", "stake_return": 0.5}
    if a["status"] == "push" and b["status"] == "push":
        return {"status": "push", "stake_return": 1.0}
    # Mixed win/loss across the two halves (impossible with consistent
    # side, but defensive).
    return {"status": "push", "stake_return": 1.0}


# ── Internal — analytic math ────────────────────────────────────────────

def _bivariate_poisson_matrix(lh: float, la: float, rho: float,
                              cap: int = SCORE_MATRIX_CAP):
    """Karlis-Ntzoufras bivariate Poisson PMF matrix M[g, h]."""
    import numpy as np
    M = np.zeros((cap + 1, cap + 1))
    rho_eff = max(0.0, min(rho, lh - 0.001, la - 0.001))
    e_term = math.exp(-(lh + la - rho_eff))
    for g in range(cap + 1):
        for h in range(cap + 1):
            s = 0.0
            for k in range(min(g, h) + 1):
                s += ((lh - rho_eff) ** (g - k) / math.factorial(g - k)) \
                   * ((la - rho_eff) ** (h - k) / math.factorial(h - k)) \
                   * (rho_eff ** k / math.factorial(k))
            M[g, h] = e_term * s
    total = M.sum()
    if total > 0:
        M = M / total
    return M


def _margin_distribution(M) -> Dict[str, float]:
    cap = M.shape[0] - 1
    dist = {k: 0.0 for k in MARGIN_BUCKETS}
    for g in range(cap + 1):
        for h in range(cap + 1):
            dist[_margin_bucket(g - h)] += float(M[g, h])
    return dist


def _margin_bucket(gd: int) -> str:
    if gd <= -2:
        return "lose_by_2_plus"
    if gd == -1:
        return "lose_by_1"
    if gd == 0:
        return "draw"
    if gd == 1:
        return "win_by_1"
    if gd == 2:
        return "win_by_2"
    return "win_by_3_plus"


def _argmax_margin(dist: Dict[str, float]) -> Tuple[str, float]:
    label, p = max(dist.items(), key=lambda kv: kv[1])
    return label, p


def _ah_cover_probability(M, line: float, side: str) -> Tuple[float, float]:
    """Compute P(side covers AH line).  Returns (cover_prob, push_prob).

    For a HOME bet on line ``line`` (Asian convention: negative ⇒ home
    is favoured by |line|, positive ⇒ home receives the headstart):
        adjusted_gd = (home_goals − away_goals) + line
        cover  iff adjusted_gd > 0
        push   iff adjusted_gd == 0  (only on whole-number lines)

    Quarter lines (×.25 / ×.75) split 50/50 across the two adjacent
    half-lines.
    """
    cap = M.shape[0] - 1
    if (line * 4) % 1 != 0:
        raise ValueError(f"Unrecognised AH line: {line!r}")
    half_step = (line * 4) % 4
    if half_step in (0, 2):
        return _ah_simple_cover(M, line, side, cap)
    a, _ = _ah_simple_cover(M, line - 0.25, side, cap)
    b, _ = _ah_simple_cover(M, line + 0.25, side, cap)
    return (a + b) / 2.0, 0.0


def _ah_simple_cover(M, line: float, side: str, cap: int) -> Tuple[float, float]:
    win = 0.0
    push = 0.0
    for g in range(cap + 1):
        for h in range(cap + 1):
            gd = g - h
            adjusted = gd + line if side == "home" else (-gd) + line
            p = float(M[g, h])
            if adjusted > 0.001:
                win += p
            elif adjusted < -0.001:
                pass
            else:
                push += p
    # On pushes the stake is refunded — equivalent to half-win for EV
    # purposes (price-neutral).  We surface push separately so callers
    # can split the staking decision.
    return win + 0.5 * push, push


def _make_eval(line: float, side: str, cover: float, push: float,
               market_odds: Optional[float]) -> AHLineEvaluation:
    fair = 1.0 / cover if cover > 0 else float("inf")
    edge = None
    if market_odds is not None and market_odds > 0:
        edge = (cover * market_odds - 1.0) * 100.0
    return AHLineEvaluation(
        line=line, side=side, cover_probability=round(cover, 4),
        fair_odds=round(fair, 3) if fair != float("inf") else 999.0,
        market_odds=market_odds,
        edge_pct=round(edge, 2) if edge is not None else None,
        push_probability=round(push, 4),
    )


def _fair_handicap_line(M) -> float:
    """Return the AH line whose HOME cover probability is closest to 0.5
    among the standard AH set."""
    best_line = 0.0
    best_diff = 999.0
    for line in AH_LINES:
        c, _ = _ah_cover_probability(M, line, "home")
        diff = abs(c - 0.5)
        if diff < best_diff:
            best_diff = diff
            best_line = line
    return best_line


def _pick_best_bet(evals: List[AHLineEvaluation]) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
    """Return the highest-EV bet, or ``(None, reason)`` if no value."""
    priced = [e for e in evals if e.edge_pct is not None]
    if not priced:
        # Iter 208 — clarified message: engine auto-fetches from
        # API-Sports → BetsAPI before computing edges.  Reaching here
        # means BOTH providers returned no AH market for the fixture.
        return None, (
            "No Asian Handicap odds available from API-Sports or BetsAPI "
            "for this fixture — fair line shown above is the engine's "
            "model output, but no live market edge can be scored."
        )
    top = max(priced, key=lambda e: e.edge_pct)
    if top.edge_pct < EDGE_NO_BET_PCT:
        return None, f"Best edge {top.edge_pct:.2f}% < {EDGE_NO_BET_PCT:.0f}% threshold — NO BET, MARKET EFFICIENT."
    return {
        "line": top.line,
        "side": top.side,
        "cover_probability": top.cover_probability,
        "fair_odds": top.fair_odds,
        "market_odds": top.market_odds,
        "edge_pct": top.edge_pct,
    }, None


def _confidence(margin_dist: Dict[str, float],
                best_bet: Optional[Dict[str, Any]]) -> float:
    """Confidence (0–100) is a function of:

      • Dispersion of the margin distribution — a sharp peak on one
        bucket means we're more sure about the goal-difference.
      • Magnitude of the edge for the best bet (gradient towards 100
        as edge climbs).

    No-bet cases get 50 (neutral) regardless of edge sign.
    """
    # Shannon entropy normalised to [0, 1] then inverted.
    import math
    p_vals = [p for p in margin_dist.values() if p > 0]
    if not p_vals:
        return 50.0
    entropy = -sum(p * math.log(p) for p in p_vals)
    max_entropy = math.log(len(MARGIN_BUCKETS))
    sharpness = 1.0 - (entropy / max_entropy)   # 0 = flat, 1 = pointy
    base = 40 + 30 * sharpness                   # 40 (flat) → 70 (pointy)
    if best_bet is None:
        return round(base * 0.7, 1)              # neutral / NO-BET damp
    edge = max(0.0, best_bet["edge_pct"])
    bonus = min(30.0, edge * 2.0)                # +2 per edge-% capped 30
    return min(99.0, base + bonus)


def _tier_for(best_bet: Optional[Dict[str, Any]], confidence: float) -> str:
    if best_bet is None:
        return "NO BET"
    edge = best_bet["edge_pct"]
    # Apply confidence discount — high edge with low confidence drops a tier.
    effective = edge * (confidence / 75.0)
    for threshold, label in EDGE_TIER_BREAKS:
        if effective >= threshold:
            return label
    return "C"


# ── Sampling utilities ──────────────────────────────────────────────────

def _poisson_rng(rng: random.Random, mean: float) -> int:
    """Knuth's algorithm — fine for the small λ we deal with (typically
    < 4).  Re-implemented to avoid a numpy.random dependency in the
    Monte Carlo hot loop."""
    if mean <= 0.0:
        return 0
    L = math.exp(-mean)
    k = 0
    p = 1.0
    while True:
        k += 1
        p *= rng.random()
        if p <= L:
            return k - 1
