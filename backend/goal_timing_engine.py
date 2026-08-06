"""
NDAKUBET — Goal Timing & Quarter Analysis Engine (Iter 204b).

Goal
====

Predict **when** goals occur, not just how many.  Split every match into
six 15-minute quarters (0–15, 16–30, 31–45+, 46–60, 61–75, 76–90+) and
generate:

  • Probability a goal lands in each quarter (sum to ≤ 1; remainder ⇒
    the quarter ends goalless).
  • First-half / second-half expected goals.
  • Survival probabilities: "Goal before 15'", "Goal before 30'",
    "Goal before HT", "Goal after 75'", "No goal first 30'",
    "No goal first half".
  • HT markets: Over 0.5 / 1.0 / 1.5 HT, Under 0.5 HT, HT BTTS,
    HT Draw, HT Winner, Goal-before-30, Goal-before-15.
  • SH markets: Over 0.5 / 1.5 SH, late goal (76+), highest-scoring
    half.
  • Team timing-style classification (Fast Starter / Late Scorer /
    First-Half Dominant / Second-Half Dominant / Aggressive Press /
    Counterattacking / Defensive Opener / Slow Starter).
  • Most-dangerous-quarter + 2nd-most ranking.
  • 50 000 Monte Carlo simulations for tail validation + value
    detection across all timing markets (with market-line input).
  • "NO BET — MARKET EFFICIENT" verdict when no value exists.

Math
====

Per-team scoring rate λ is split across six quarters by a weight
vector ``w = (w₀, w₁, w₂, w₃, w₄, w₅)`` that sums to 1.0.  The default
weights follow empirical league-average distribution:

    [0.10, 0.13, 0.20, 0.16, 0.18, 0.23]
              31-45+ uptick ─┘            └─ 76-90+ uptick

Team-style overrides modify the weight vector (e.g. Fast Starter shifts
mass to quarters 0-1).  Goals per quarter ~ Poisson(λ × w_q).  Total HT
goals = sum across quarters 0-2; SH = quarters 3-5.  Quarter-arrival
probability = 1 − exp(−λ × w_q).

Time-uniform hazard within each quarter ⇒ survival up to minute t in
quarter q has rate ``(λ × w_q) × (t / 15)``.

Confidence / risk tier mirrors the Asian Handicap engine so the two
modules feel cohesive in the UI.
"""
from __future__ import annotations

import math
import random
from dataclasses import dataclass, asdict, field
from typing import Any, Dict, List, Optional, Tuple

# ── Constants ───────────────────────────────────────────────────────────

QUARTERS: Tuple[str, ...] = (
    "0-15", "16-30", "31-45+", "46-60", "61-75", "76-90+",
)
QUARTER_MIDPOINTS: Tuple[float, ...] = (7.5, 22.5, 38.0, 52.5, 67.5, 83.0)
QUARTER_BOUNDS: Tuple[Tuple[int, int], ...] = (
    (0, 15), (15, 30), (30, 47), (45, 60), (60, 75), (75, 95),
)
FIRST_HALF_QUARTERS: Tuple[int, ...] = (0, 1, 2)
SECOND_HALF_QUARTERS: Tuple[int, ...] = (3, 4, 5)

# Empirical league-average quarter weights — lifted from public
# UEFA / Opta goal-timing studies; tweak per league if hard data
# becomes available.
DEFAULT_QUARTER_WEIGHTS: Tuple[float, ...] = (
    0.10, 0.13, 0.20, 0.16, 0.18, 0.23,
)

# Style → weight multipliers applied component-wise then re-normalised.
STYLE_WEIGHT_OVERRIDES: Dict[str, Tuple[float, ...]] = {
    "fast_starter":            (1.6, 1.3, 1.0, 0.9, 0.9, 0.9),
    "slow_starter":            (0.5, 0.7, 1.0, 1.2, 1.2, 1.3),
    "first_half_dominant":     (1.3, 1.4, 1.3, 0.8, 0.8, 0.7),
    "second_half_dominant":    (0.7, 0.7, 0.8, 1.3, 1.3, 1.4),
    "late_scorer":             (0.6, 0.7, 0.9, 1.0, 1.2, 1.7),
    "defensive_opener":        (0.4, 0.6, 0.9, 1.1, 1.2, 1.3),
    "aggressive_press":        (1.4, 1.3, 1.2, 1.0, 0.9, 0.9),
    "counterattacking":        (0.9, 1.0, 1.2, 1.0, 1.2, 1.3),
}

# Edge / tier thresholds — kept aligned with the AH engine.
EDGE_NO_BET_PCT = 3.0
EDGE_TIER_BREAKS = [
    (12.0, "A+"), (8.0, "A"), (5.0, "B+"), (3.0, "B"), (0.0, "C"),
]

DEFAULT_MC_ITERATIONS = 50_000


# ── Dataclasses ─────────────────────────────────────────────────────────

@dataclass
class MarketEvaluation:
    market: str
    selection: str
    fair_probability: float          # 0..1
    fair_odds: float                 # 1 / fair_probability (decimal)
    market_odds: Optional[float] = None
    edge_pct: Optional[float] = None  # (fair_prob × market_odds − 1) × 100


@dataclass
class GoalTimingAnalysis:
    home_team: str
    away_team: str
    league: str
    lambda_home: float
    lambda_away: float

    home_style: str
    away_style: str

    quarter_probabilities: Dict[str, float]   # union (home OR away scores in quarter)
    quarter_ranking: List[str]                # most → least dangerous

    first_half_expected_goals: float
    second_half_expected_goals: float
    highest_scoring_half: str                 # "first" | "second" | "tie"

    survival_probabilities: Dict[str, float]  # see SURVIVAL_LABELS below

    ht_markets: List[MarketEvaluation]
    sh_markets: List[MarketEvaluation]

    best_timing_market: Optional[Dict[str, Any]]
    best_first_half_market: Optional[Dict[str, Any]]
    best_late_goal_market: Optional[Dict[str, Any]]

    confidence_pct: float
    expected_roi_pct: Optional[float]
    risk_tier: str

    monte_carlo_iterations: int
    monte_carlo_quarter_pct: Dict[str, float]
    monte_carlo_ht_mean: float
    monte_carlo_sh_mean: float

    no_bet_reason: Optional[str] = None
    engine_version: str = "goal-timing-v1.0.0"

    def to_dict(self) -> Dict[str, Any]:
        d = asdict(self)
        return d


# ── Engine ──────────────────────────────────────────────────────────────

class GoalTimingEngine:
    def __init__(self, *, mc_iterations: int = DEFAULT_MC_ITERATIONS,
                 rng_seed: Optional[int] = None):
        self.mc_iterations = mc_iterations
        self._rng = random.Random(rng_seed)

    def analyse(
        self, *,
        home_team: str, away_team: str, league: str,
        lambda_home: float, lambda_away: float,
        home_style: str = "balanced", away_style: str = "balanced",
        custom_home_weights: Optional[Tuple[float, ...]] = None,
        custom_away_weights: Optional[Tuple[float, ...]] = None,
        market_lines: Optional[Dict[str, Dict[str, float]]] = None,
    ) -> GoalTimingAnalysis:
        """Run the full pipeline.

        ``market_lines`` is keyed by *internal market id* (see
        :pyattr:`HT_MARKET_IDS` / :pyattr:`SH_MARKET_IDS`) and maps to
        ``{"odds": float}`` so edge can be scored.  Without it, every
        market is reported in informational form only and ``best_*``
        fields pick by highest probability.
        """
        lambda_home = max(0.05, float(lambda_home))
        lambda_away = max(0.05, float(lambda_away))

        w_h = _normalised_weights(custom_home_weights or _style_weights(home_style))
        w_a = _normalised_weights(custom_away_weights or _style_weights(away_style))

        # Per-team per-quarter Poisson rates.
        rates_h = [lambda_home * w for w in w_h]
        rates_a = [lambda_away * w for w in w_a]

        # Quarter probabilities — P(at least one goal from either team).
        quarter_probs = [_quarter_goal_prob(rates_h[q], rates_a[q]) for q in range(6)]
        quarter_dict = {QUARTERS[q]: quarter_probs[q] for q in range(6)}
        quarter_ranking = [QUARTERS[i] for i, _ in
                           sorted(enumerate(quarter_probs), key=lambda kv: kv[1], reverse=True)]

        # Half splits.
        ht_lambda = sum(rates_h[q] + rates_a[q] for q in FIRST_HALF_QUARTERS)
        sh_lambda = sum(rates_h[q] + rates_a[q] for q in SECOND_HALF_QUARTERS)
        highest = "first" if ht_lambda > sh_lambda + 0.05 else \
                  "second" if sh_lambda > ht_lambda + 0.05 else "tie"

        # Survival probabilities (cumulative rates).
        cum_rates = _cumulative_rates(rates_h, rates_a)
        survival = {
            "goal_before_15":        1.0 - math.exp(-cum_rates[15]),
            "goal_before_30":        1.0 - math.exp(-cum_rates[30]),
            "goal_before_ht":        1.0 - math.exp(-cum_rates[45]),
            "goal_after_75":         _goal_after_75_prob(rates_h, rates_a),
            "no_goal_first_30":      math.exp(-cum_rates[30]),
            "no_goal_first_half":    math.exp(-cum_rates[45]),
        }

        # HT / SH markets — analytic probabilities + optional edge.
        ht_markets = _ht_market_evaluations(rates_h, rates_a, market_lines)
        sh_markets = _sh_market_evaluations(rates_h, rates_a, market_lines)
        all_markets = ht_markets + sh_markets

        # Best-by-category — value-aware when market odds present.
        best_timing  = _best_by_category(all_markets, prefer_edge=True)
        best_first   = _best_by_category(ht_markets,  prefer_edge=True)
        best_late    = _best_late_goal(sh_markets, prefer_edge=True)

        # Confidence + tier.
        confidence = _confidence(quarter_probs, best_timing)
        roi = best_timing["edge_pct"] if best_timing and best_timing.get("edge_pct") is not None else None
        tier = _tier_for(best_timing, confidence)
        no_bet_reason = None
        if best_timing is None:
            if any(m.market_odds for m in all_markets):
                no_bet_reason = "Best edge < threshold — NO BET, MARKET EFFICIENT."
            else:
                # Iter 208 — honest message: engine auto-fetches odds
                # from API-Sports → BetsAPI before scoring edges.
                no_bet_reason = (
                    "No HT/SH goal-timing odds available from API-Sports or "
                    "BetsAPI for this fixture — quarter probabilities above "
                    "are the engine's model output, but no live market edge "
                    "can be scored."
                )

        # Monte Carlo path.
        mc_q, mc_ht, mc_sh = self._monte_carlo(rates_h, rates_a)

        return GoalTimingAnalysis(
            home_team=home_team, away_team=away_team, league=league,
            lambda_home=round(lambda_home, 3), lambda_away=round(lambda_away, 3),
            home_style=home_style, away_style=away_style,
            quarter_probabilities={k: round(v * 100, 2) for k, v in quarter_dict.items()},
            quarter_ranking=quarter_ranking,
            first_half_expected_goals=round(ht_lambda, 3),
            second_half_expected_goals=round(sh_lambda, 3),
            highest_scoring_half=highest,
            survival_probabilities={k: round(v * 100, 2) for k, v in survival.items()},
            ht_markets=ht_markets,
            sh_markets=sh_markets,
            best_timing_market=best_timing,
            best_first_half_market=best_first,
            best_late_goal_market=best_late,
            confidence_pct=round(confidence, 1),
            expected_roi_pct=round(roi, 2) if roi is not None else None,
            risk_tier=tier,
            no_bet_reason=no_bet_reason,
            monte_carlo_iterations=self.mc_iterations,
            monte_carlo_quarter_pct={k: round(v * 100, 2) for k, v in mc_q.items()},
            monte_carlo_ht_mean=round(mc_ht, 3),
            monte_carlo_sh_mean=round(mc_sh, 3),
        )

    # ── Monte Carlo -----------------------------------------------------

    def _monte_carlo(self, rates_h: List[float], rates_a: List[float]
                     ) -> Tuple[Dict[str, float], float, float]:
        rng = self._rng
        N = self.mc_iterations
        q_hits = {QUARTERS[q]: 0 for q in range(6)}
        ht_total = 0.0
        sh_total = 0.0
        for _ in range(N):
            ht = sh = 0
            for q in range(6):
                gh = _poisson_rng(rng, rates_h[q])
                ga = _poisson_rng(rng, rates_a[q])
                if gh + ga > 0:
                    q_hits[QUARTERS[q]] += 1
                if q in FIRST_HALF_QUARTERS:
                    ht += gh + ga
                else:
                    sh += gh + ga
            ht_total += ht
            sh_total += sh
        return ({k: v / max(N, 1) for k, v in q_hits.items()},
                ht_total / max(N, 1), sh_total / max(N, 1))


# ── Style classifier ────────────────────────────────────────────────────

def classify_style(weights: Tuple[float, ...]) -> str:
    """Best-fit style label for an empirical quarter-weight vector."""
    if not weights or len(weights) != 6:
        return "balanced"
    nw = _normalised_weights(weights)
    fh = sum(nw[q] for q in FIRST_HALF_QUARTERS)
    sh = sum(nw[q] for q in SECOND_HALF_QUARTERS)
    if nw[0] >= 0.18:                       # Q1 mass ≥ 18 % ⇒ extremely fast.
        return "fast_starter"
    if nw[5] >= 0.28:                       # Final quarter dominant ⇒ check before SH-dominant.
        return "late_scorer"
    if nw[0] <= 0.05 and nw[1] <= 0.08:    # Both opening quarters are quiet.
        return "defensive_opener" if nw[5] >= 0.20 else "slow_starter"
    if fh >= 0.55:
        return "first_half_dominant"
    if sh >= 0.62:
        return "second_half_dominant"
    return "balanced"


# ── Internal math ───────────────────────────────────────────────────────

def _style_weights(style: str) -> Tuple[float, ...]:
    if style == "balanced":
        return DEFAULT_QUARTER_WEIGHTS
    override = STYLE_WEIGHT_OVERRIDES.get(style)
    if not override:
        return DEFAULT_QUARTER_WEIGHTS
    return tuple(DEFAULT_QUARTER_WEIGHTS[i] * override[i] for i in range(6))


def _normalised_weights(w: Tuple[float, ...]) -> Tuple[float, ...]:
    total = sum(w)
    if total <= 0:
        return DEFAULT_QUARTER_WEIGHTS
    return tuple(v / total for v in w)


def _quarter_goal_prob(rate_home: float, rate_away: float) -> float:
    """P(at least one goal from either team) = 1 − e^{−(λ_h + λ_a)}."""
    return 1.0 - math.exp(-(rate_home + rate_away))


def _cumulative_rates(rates_h: List[float], rates_a: List[float]) -> Dict[int, float]:
    """Cumulative scoring rate Λ(t) at minute t = 15, 30, 45, 60, 75, 90.
    Linearly interpolates inside each quarter via QUARTER_BOUNDS."""
    cum = {0: 0.0}
    running = 0.0
    boundaries = [15, 30, 45, 60, 75, 90]
    for q in range(6):
        running += rates_h[q] + rates_a[q]
        cum[boundaries[q]] = running
    return cum


def _goal_after_75_prob(rates_h: List[float], rates_a: List[float]) -> float:
    """P(at least one goal in minute 75+) = 1 − e^{−(λ_h5 + λ_a5)}."""
    return 1.0 - math.exp(-(rates_h[5] + rates_a[5]))


# ── HT / SH market evaluation ───────────────────────────────────────────

def _poisson_pmf(k: int, lam: float) -> float:
    if lam <= 0:
        return 1.0 if k == 0 else 0.0
    return math.exp(-lam) * (lam ** k) / math.factorial(k)


def _ht_market_evaluations(rates_h: List[float], rates_a: List[float],
                           market_lines: Optional[Dict[str, Dict[str, float]]]
                           ) -> List[MarketEvaluation]:
    lh = sum(rates_h[q] for q in FIRST_HALF_QUARTERS)
    la = sum(rates_a[q] for q in FIRST_HALF_QUARTERS)
    total = lh + la

    # Total goals — Poisson on (lh + la).
    p_under_05 = _poisson_pmf(0, total)
    p_over_05  = 1.0 - p_under_05
    p_under_10 = _poisson_pmf(0, total) + _poisson_pmf(1, total)
    p_over_10  = 1.0 - p_under_10
    p_under_15 = p_under_10                     # same threshold (≤1) for line 1.5.
    p_over_15  = 1.0 - p_under_15

    # BTTS HT — each side scores at least once independently in first half.
    p_btts_ht = (1.0 - math.exp(-lh)) * (1.0 - math.exp(-la))

    # Draw / 1X2 HT — convolve home / away Poisson goals.
    p_ht_draw, p_ht_home, p_ht_away = _convolve_outcome(lh, la, cap=6)

    # Goal-before-15 / 30 (using cumulative rates within first half).
    cum_15 = sum((rates_h[q] + rates_a[q]) for q in [0])      # 0-15.
    cum_30 = sum((rates_h[q] + rates_a[q]) for q in [0, 1])   # 0-30.
    p_g15 = 1.0 - math.exp(-cum_15)
    p_g30 = 1.0 - math.exp(-cum_30)

    raw = [
        ("Over 0.5 HT", "Over", p_over_05),
        ("Over 1.0 HT", "Over", p_over_10),
        ("Over 1.5 HT", "Over", p_over_15),
        ("Under 0.5 HT", "Under", p_under_05),
        ("HT BTTS", "Yes", p_btts_ht),
        ("HT Result", "Draw", p_ht_draw),
        ("HT Result", "Home", p_ht_home),
        ("HT Result", "Away", p_ht_away),
        ("Goal before 30'", "Yes", p_g30),
        ("Goal before 15'", "Yes", p_g15),
    ]
    return [_make_market(m, s, p, market_lines) for (m, s, p) in raw]


def _sh_market_evaluations(rates_h: List[float], rates_a: List[float],
                           market_lines: Optional[Dict[str, Dict[str, float]]]
                           ) -> List[MarketEvaluation]:
    lh = sum(rates_h[q] for q in SECOND_HALF_QUARTERS)
    la = sum(rates_a[q] for q in SECOND_HALF_QUARTERS)
    total = lh + la

    p_under_05 = _poisson_pmf(0, total)
    p_over_05  = 1.0 - p_under_05
    p_under_15 = _poisson_pmf(0, total) + _poisson_pmf(1, total)
    p_over_15  = 1.0 - p_under_15

    # Late goal — 76+ minute.
    cum_75 = sum(rates_h[q] + rates_a[q] for q in [3, 4])
    cum_90 = sum(rates_h[q] + rates_a[q] for q in [3, 4, 5])
    p_late_goal = 1.0 - math.exp(-(cum_90 - cum_75))

    # Team scores in SH.
    p_home_scores_sh = 1.0 - math.exp(-lh)
    p_away_scores_sh = 1.0 - math.exp(-la)

    raw = [
        ("Over 0.5 SH", "Over", p_over_05),
        ("Over 1.5 SH", "Over", p_over_15),
        ("Home scores SH", "Yes", p_home_scores_sh),
        ("Away scores SH", "Yes", p_away_scores_sh),
        ("Late goal (76+)", "Yes", p_late_goal),
    ]
    return [_make_market(m, s, p, market_lines) for (m, s, p) in raw]


def _convolve_outcome(lh: float, la: float, cap: int = 9
                      ) -> Tuple[float, float, float]:
    """Return (P(draw), P(home wins), P(away wins)) given independent
    Poisson goal counts."""
    p_draw = p_home = p_away = 0.0
    for h in range(cap + 1):
        for a in range(cap + 1):
            pp = _poisson_pmf(h, lh) * _poisson_pmf(a, la)
            if h > a:
                p_home += pp
            elif a > h:
                p_away += pp
            else:
                p_draw += pp
    return p_draw, p_home, p_away


def _make_market(market: str, selection: str, fair_prob: float,
                 lines: Optional[Dict[str, Dict[str, float]]]) -> MarketEvaluation:
    fair = 1.0 / fair_prob if fair_prob > 0 else 999.0
    key = f"{market}|{selection}"
    market_odds = None
    edge = None
    if lines and key in lines:
        market_odds = float(lines[key].get("odds") or 0)
        if market_odds > 1.0:
            edge = (fair_prob * market_odds - 1.0) * 100.0
    return MarketEvaluation(
        market=market, selection=selection,
        fair_probability=round(fair_prob, 4),
        fair_odds=round(fair, 3),
        market_odds=market_odds,
        edge_pct=round(edge, 2) if edge is not None else None,
    )


def _best_by_category(items: List[MarketEvaluation], *, prefer_edge: bool
                      ) -> Optional[Dict[str, Any]]:
    priced = [m for m in items if m.edge_pct is not None]
    if priced:
        top = max(priced, key=lambda m: m.edge_pct)
        if top.edge_pct < EDGE_NO_BET_PCT:
            return None
        return _market_to_dict(top)
    if prefer_edge:
        return None
    # Informational fallback — most probable outcome.
    top = max(items, key=lambda m: m.fair_probability)
    return _market_to_dict(top)


def _best_late_goal(items: List[MarketEvaluation], *, prefer_edge: bool
                    ) -> Optional[Dict[str, Any]]:
    late = [m for m in items if "Late" in m.market or "76+" in m.market]
    return _best_by_category(late, prefer_edge=prefer_edge)


def _market_to_dict(m: MarketEvaluation) -> Dict[str, Any]:
    return {
        "market": m.market, "selection": m.selection,
        "fair_probability": m.fair_probability,
        "fair_odds": m.fair_odds,
        "market_odds": m.market_odds,
        "edge_pct": m.edge_pct,
    }


def _confidence(quarter_probs: List[float], best: Optional[Dict[str, Any]]) -> float:
    # Sharpness of quarter distribution — Shannon entropy normalised.
    p_norm = [p for p in quarter_probs if p > 0]
    if not p_norm:
        return 50.0
    total = sum(p_norm)
    if total <= 0:
        return 50.0
    p_norm = [p / total for p in p_norm]
    entropy = -sum(p * math.log(p) for p in p_norm)
    max_entropy = math.log(len(quarter_probs))
    sharpness = 1.0 - (entropy / max_entropy if max_entropy > 0 else 0)
    base = 40 + 30 * sharpness
    if best is None:
        return round(base * 0.7, 1)
    edge = max(0.0, best.get("edge_pct") or 0.0)
    return min(99.0, base + min(30.0, edge * 2.0))


def _tier_for(best: Optional[Dict[str, Any]], confidence: float) -> str:
    if best is None:
        return "NO BET"
    edge = best.get("edge_pct") or 0.0
    effective = edge * (confidence / 75.0)
    for threshold, label in EDGE_TIER_BREAKS:
        if effective >= threshold:
            return label
    return "C"


# ── Settlement ──────────────────────────────────────────────────────────

# Map of market id (case-insensitive) → predicate over goal-events.
# A goal_events item is ``{"team": "home"|"away", "minute": int}``.

def settle_goal_timing_bet(*, market: str, selection: str,
                           goal_events: List[Dict[str, Any]],
                           ht_goals_home: int, ht_goals_away: int,
                           ft_goals_home: int, ft_goals_away: int) -> str:
    """Return one of ``"won"`` / ``"lost"`` for the given goal-timing leg.

    ``goal_events`` is a list of ``{"team", "minute"}`` items.  When you
    only have FT + HT scores (the common case), goal events default to
    ``[]`` which is enough to settle the totals / 1X2 / BTTS markets
    via ``ht_goals_*`` / ``ft_goals_*``.  Time-bound markets (goal
    before 15', late goal) require ``goal_events``.
    """
    market = (market or "").strip()
    selection = (selection or "").strip().lower()
    ht_total = ht_goals_home + ht_goals_away
    sh_total = (ft_goals_home - ht_goals_home) + (ft_goals_away - ht_goals_away)

    if market == "Over 0.5 HT":
        return "won" if (selection == "over" and ht_total >= 1) or (selection == "under" and ht_total < 1) else "lost"
    if market == "Over 1.0 HT":
        return "won" if (selection == "over" and ht_total > 1) or (selection == "under" and ht_total <= 1) else "lost"
    if market == "Over 1.5 HT":
        return "won" if (selection == "over" and ht_total >= 2) or (selection == "under" and ht_total < 2) else "lost"
    if market == "Under 0.5 HT":
        return "won" if ht_total == 0 else "lost"
    if market == "HT BTTS":
        both = ht_goals_home >= 1 and ht_goals_away >= 1
        return "won" if (selection == "yes" and both) or (selection == "no" and not both) else "lost"
    if market == "HT Result":
        actual = ("home" if ht_goals_home > ht_goals_away else
                  "away" if ht_goals_away > ht_goals_home else "draw")
        return "won" if selection == actual else "lost"
    if market in ("Goal before 30'", "Goal before 15'"):
        cutoff = 30 if "30" in market else 15
        first = min((g["minute"] for g in goal_events or []), default=999)
        return "won" if (selection == "yes" and first <= cutoff) or (selection == "no" and first > cutoff) else "lost"
    if market == "Over 0.5 SH":
        return "won" if (selection == "over" and sh_total >= 1) or (selection == "under" and sh_total < 1) else "lost"
    if market == "Over 1.5 SH":
        return "won" if (selection == "over" and sh_total >= 2) or (selection == "under" and sh_total < 2) else "lost"
    if market == "Home scores SH":
        scored = (ft_goals_home - ht_goals_home) >= 1
        return "won" if (selection == "yes" and scored) or (selection == "no" and not scored) else "lost"
    if market == "Away scores SH":
        scored = (ft_goals_away - ht_goals_away) >= 1
        return "won" if (selection == "yes" and scored) or (selection == "no" and not scored) else "lost"
    if market == "Late goal (76+)":
        late = any((g.get("minute") or 0) >= 76 for g in goal_events or [])
        return "won" if (selection == "yes" and late) or (selection == "no" and not late) else "lost"
    raise ValueError(f"Unsupported goal-timing market: {market!r}")


# ── Sampling helper ─────────────────────────────────────────────────────

def _poisson_rng(rng: random.Random, mean: float) -> int:
    if mean <= 0:
        return 0
    L = math.exp(-mean)
    k = 0
    p = 1.0
    while True:
        k += 1
        p *= rng.random()
        if p <= L:
            return k - 1
