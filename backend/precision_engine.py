"""
Precision Engine (Iter 92)
==========================

Layers five high-impact mathematical refinements on top of the
existing ELO + Bivariate Poisson + B365 odds blend.  Each factor
returns a multiplicative adjustment (centred on 1.0) so they compose
cleanly: `final_prob = base_prob × factor1 × factor2 × …`.

The factors:

1. **Recency-decay form** — exponential decay with half-life = 5
   matches.  A team's most recent 5 results carry ~50% of the
   weight; results 10 matches old carry ~25%.  Replaces the
   current linear weighting in `team_statistics._calculate_form_score`.

2. **Strength-of-schedule (SoS) adjustment** — weight each result
   by the opponent's ELO rating relative to the league mean.  A
   3-0 win against a top-quartile opponent counts more than a
   3-0 win against a bottom-quartile opponent.

3. **Rest-days fatigue** — exponential penalty for short turn-around
   between matches.  3-day turn-around (~72h) ⇒ ~6% goal-rate fade;
   sub-2-day ⇒ up to 12%.  Symmetric: extra rest gets a tiny boost.

4. **Goal-difference quality** — winning by 4 goals shows a
   different latent strength than winning by 1.  Each match
   contributes a "dominance score" = `tanh(goal_diff / 2)`.

5. **Home/away split** — separate average xG and conceded xG for
   home vs away contexts.  At a venue, the team's home-context
   metrics matter ~70%, overall metrics 30%, opposite for away.

All factors are pure functions over the team's recent-match
history (passed as a list of dicts).  No DB writes, no I/O.

Output:
    apply_precision(match, base_prediction, home_history, away_history)
        -> { precision_score, factors: {...}, adjusted_prob,
             confidence_delta_pp }
"""

from __future__ import annotations

import logging
import math
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

try:  # Iter 275n — defensive import to auto-tag ctx weight when caller bypasses
    from competition_context import (
        classify_context as _competition_classify_context,
        relevance_weight as _competition_relevance_weight,
    )
except Exception:  # pragma: no cover — competition_context is always present in prod
    def _competition_classify_context(_m): return "LEAGUE"
    def _competition_relevance_weight(_a, _b): return 1.0

logger = logging.getLogger(__name__)

# ---- Tuning constants (centralised so they're easy to retune) -------------
RECENCY_HALFLIFE_MATCHES = 5.0
SOS_LEAGUE_MEAN_ELO = 1500.0
SOS_ELO_SCALE = 200.0          # ±200 ELO ≈ ±15-20% expected goal-diff
REST_DAYS_REFERENCE = 5.0      # 5 days = neutral
REST_DAYS_DECAY_PER_DAY = 0.04 # 4% per day of deficit
DOM_TANH_SCALE = 2.0           # tanh(gd / 2) — 2-goal margin → 0.76
HOME_AWAY_CONTEXT_WEIGHT = 0.70  # 70% context-specific, 30% overall
PRECISION_ADJUST_CAP = 0.15      # adjusted prob can move ±15pp max


# ---------------------------------------------------------------------------
# 1. Recency-decay form
# ---------------------------------------------------------------------------
def recency_weighted_form_score(
    matches: List[Dict[str, Any]],
    *,
    half_life: float = RECENCY_HALFLIFE_MATCHES,
    upcoming_ctx: Optional[str] = None,
) -> float:
    """
    Exponentially-weighted form, normalised to [0, 1].

    Each match contributes 3/1/0 points (W/D/L).  The most recent
    match has weight 1.0; weight halves every `half_life` matches.

    Iter 275n — Additionally scales each match's contribution by
    `_form_weight` if the caller tagged it (competition-context
    filter).  A friendly with weight 0.15 vs a league upcoming will
    therefore contribute at ~15% of its raw recency weight, keeping
    the form score anchored to competitive fixtures.  Falls back to
    the classic behaviour when no tags are present.

    If `upcoming_ctx` is supplied and a match lacks a pre-tagged
    `_form_weight`, the weight is computed on-the-fly via
    `competition_context.classify_context` + `relevance_weight`, so
    callers that bypass `filter_relevant_matches` still get the
    competition-aware treatment (defensive choke-point per iter 54
    testing-agent review).

    `matches` is a list ordered most-recent-first; each item has
    a `result` key in {"W", "D", "L"}.  Returns 0.5 when the input
    is empty (no information).
    """
    if not matches:
        return 0.5
    decay = math.log(2) / max(half_life, 1.0)
    num = 0.0
    den = 0.0
    for i, m in enumerate(matches[:20]):
        w = math.exp(-decay * i)
        ctx_w = m.get("_form_weight")
        if ctx_w is None and upcoming_ctx:
            try:
                ctx_w = _competition_relevance_weight(
                    _competition_classify_context(m), upcoming_ctx
                )
            except Exception:
                ctx_w = None
        if ctx_w is not None:
            try:
                w *= max(0.0, min(1.0, float(ctx_w)))
            except (TypeError, ValueError):
                pass
        r = (m.get("result") or "").upper()
        pts = 3.0 if r == "W" else (1.0 if r == "D" else 0.0)
        num += w * pts
        den += w * 3.0  # max possible
    return num / den if den > 0 else 0.5


# ---------------------------------------------------------------------------
# 2. Strength-of-schedule
# ---------------------------------------------------------------------------
def strength_of_schedule_factor(
    matches: List[Dict[str, Any]],
    *,
    league_mean_elo: float = SOS_LEAGUE_MEAN_ELO,
    scale: float = SOS_ELO_SCALE,
) -> float:
    """
    Multiplier centred at 1.0.  A team that recently played
    above-average opponents gets a boost (their results are
    "harder-earned"); a team coasting against weak opponents gets
    faded.

    Each match contributes (opponent_elo - league_mean) / scale.
    Mean over the recent window → mapped through `1 + 0.10 * mean`
    so a +200-ELO opponent average yields a 1.10× factor.
    """
    if not matches:
        return 1.0
    diffs = []
    for m in matches[:10]:
        oe = m.get("opponent_elo")
        if oe is None:
            continue
        diffs.append((float(oe) - league_mean_elo) / scale)
    if not diffs:
        return 1.0
    avg = sum(diffs) / len(diffs)
    return max(0.85, min(1 + 0.10 * avg, 1.15))


# ---------------------------------------------------------------------------
# 3. Rest-days fatigue
# ---------------------------------------------------------------------------
def rest_days_factor(
    last_match_ts: Optional[float],
    fixture_ts: Optional[float],
    *,
    reference: float = REST_DAYS_REFERENCE,
    decay: float = REST_DAYS_DECAY_PER_DAY,
) -> float:
    """
    Multiplier centred at 1.0.  Less rest than `reference` days
    fades expected output exponentially; more rest gives a tiny boost.

    last_match_ts and fixture_ts are unix timestamps (seconds).
    """
    if last_match_ts is None or fixture_ts is None:
        return 1.0
    days = max((fixture_ts - last_match_ts) / 86400.0, 0.5)  # min 0.5 day
    diff = days - reference
    factor = math.exp(decay * diff * 0.6)  # softer for surplus rest
    return max(0.80, min(factor, 1.06))


# ---------------------------------------------------------------------------
# 4. Goal-difference quality
# ---------------------------------------------------------------------------
def dominance_score(matches: List[Dict[str, Any]]) -> float:
    """
    Returns the average `tanh((goals_for - goals_against) / 2)`
    over the recent window.  Range [-1, +1].  +1 = consistent
    blow-out wins, 0 = mixed bag, -1 = consistent heavy losses.

    We use this to scale the model's `prob_strong_team_wins`.
    """
    if not matches:
        return 0.0
    scores = []
    for m in matches[:10]:
        gf = m.get("goals_for")
        ga = m.get("goals_against")
        if gf is None or ga is None:
            continue
        gd = float(gf) - float(ga)
        scores.append(math.tanh(gd / DOM_TANH_SCALE))
    return sum(scores) / len(scores) if scores else 0.0


def dominance_factor(home_score: float, away_score: float) -> float:
    """Multiplier centred at 1.0 — boost when the side projected
    to win has a significantly higher dominance signal."""
    diff = home_score - away_score
    return max(0.92, min(1.0 + 0.08 * diff, 1.08))


# ---------------------------------------------------------------------------
# 5. Home/Away split
# ---------------------------------------------------------------------------
def split_strength(
    matches: List[Dict[str, Any]],
    venue: str,  # "home" or "away"
    *,
    overall_xg_for: float = 1.4,
    overall_xg_against: float = 1.4,
    weight_context: float = HOME_AWAY_CONTEXT_WEIGHT,
) -> Dict[str, float]:
    """
    Returns dict with `xg_for` and `xg_against` blended from the
    team's venue-specific recent matches and their overall recent
    average.  Falls back to the overall numbers when context-history
    is empty.
    """
    venue_matches = [m for m in matches if (m.get("venue") or "").lower() == venue]
    if not venue_matches:
        return {"xg_for": overall_xg_for, "xg_against": overall_xg_against}
    n = len(venue_matches)
    ctx_for = sum(float(m.get("goals_for") or 0) for m in venue_matches) / n
    ctx_against = sum(float(m.get("goals_against") or 0) for m in venue_matches) / n
    return {
        "xg_for": weight_context * ctx_for + (1 - weight_context) * overall_xg_for,
        "xg_against": weight_context * ctx_against + (1 - weight_context) * overall_xg_against,
    }


# ---------------------------------------------------------------------------
# Composer — apply all 5 to a base prediction
# ---------------------------------------------------------------------------
def apply_precision(
    *,
    base_probability: float,
    home_history: List[Dict[str, Any]],
    away_history: List[Dict[str, Any]],
    home_last_match_ts: Optional[float] = None,
    away_last_match_ts: Optional[float] = None,
    fixture_ts: Optional[float] = None,
    league_mean_elo: float = SOS_LEAGUE_MEAN_ELO,
    overall_home_xg_for: float = 1.4,
    overall_home_xg_against: float = 1.4,
    overall_away_xg_for: float = 1.4,
    overall_away_xg_against: float = 1.4,
) -> Dict[str, Any]:
    """
    Compose all five factors and return the adjusted probability for
    a "home-favoured" market (e.g. P(home wins) or P(home has more
    goals than away)).  The same function works for any binary
    market by interpreting `base_probability` consistently.

    Output:
        {
            base_probability: <input>,
            adjusted_probability: <0..1>,
            precision_score: <0..1, model confidence in the adjustment>,
            factors: {
                home_form, away_form, sos_home, sos_away,
                rest_home, rest_away, dominance_home, dominance_away,
                home_split, away_split,
            },
            confidence_delta_pp: <signed integer percentage points>,
        }
    """
    # 1. Recency form
    home_form = recency_weighted_form_score(home_history)
    away_form = recency_weighted_form_score(away_history)

    # 2. SoS
    sos_home = strength_of_schedule_factor(home_history, league_mean_elo=league_mean_elo)
    sos_away = strength_of_schedule_factor(away_history, league_mean_elo=league_mean_elo)

    # 3. Rest days
    rest_home = rest_days_factor(home_last_match_ts, fixture_ts)
    rest_away = rest_days_factor(away_last_match_ts, fixture_ts)

    # 4. Dominance
    dom_home = dominance_score(home_history)
    dom_away = dominance_score(away_history)
    dom_factor = dominance_factor(dom_home, dom_away)

    # 5. Home/Away split
    h_split = split_strength(
        home_history, venue="home",
        overall_xg_for=overall_home_xg_for, overall_xg_against=overall_home_xg_against,
    )
    a_split = split_strength(
        away_history, venue="away",
        overall_xg_for=overall_away_xg_for, overall_xg_against=overall_away_xg_against,
    )
    # Blend the home/away xG into a "side advantage" factor:
    home_attack_vs_away_def = (h_split["xg_for"] + 0.6) / max(a_split["xg_against"] + 0.6, 0.4)
    away_attack_vs_home_def = (a_split["xg_for"] + 0.6) / max(h_split["xg_against"] + 0.6, 0.4)
    split_factor = max(0.85, min(home_attack_vs_away_def / max(away_attack_vs_home_def, 0.6), 1.18))

    # ------ Compose ------
    # Form differential as a multiplier centred at 1.0
    form_factor = max(0.88, min(1.0 + 0.20 * (home_form - away_form), 1.12))

    sos_combined = (sos_home / sos_away) if sos_away > 0 else 1.0
    rest_combined = (rest_home / rest_away) if rest_away > 0 else 1.0

    # Map base_probability to log-odds, add the log of the combined
    # multiplier, map back.  Keeps result a valid probability and
    # composes additively in log-odds space (the "right" way to
    # blend independent signals).
    p = max(min(base_probability, 0.98), 0.02)
    base_lo = math.log(p / (1 - p))
    delta_lo = (
        math.log(form_factor)
        + math.log(sos_combined)
        + math.log(rest_combined)
        + math.log(dom_factor)
        + math.log(split_factor)
    )
    # Cap the log-odds delta so a noisy factor stack doesn't swing
    # the prediction wildly.  ±0.7 in log-odds ≈ ±15pp around 50%.
    delta_lo = max(-0.7, min(delta_lo, 0.7))
    adjusted_lo = base_lo + delta_lo
    adjusted_p = 1.0 / (1.0 + math.exp(-adjusted_lo))
    adjusted_p = max(min(adjusted_p, 0.98), 0.02)

    # Cap the probability move to PRECISION_ADJUST_CAP so we don't
    # leapfrog the base model.
    if adjusted_p - p > PRECISION_ADJUST_CAP:
        adjusted_p = p + PRECISION_ADJUST_CAP
    elif p - adjusted_p > PRECISION_ADJUST_CAP:
        adjusted_p = p - PRECISION_ADJUST_CAP

    # Precision score: 1.0 when we have full data, drops with thin history
    h_n = min(len(home_history), 10)
    a_n = min(len(away_history), 10)
    precision_score = round(((h_n + a_n) / 20.0) ** 0.5, 3)

    return {
        "base_probability": round(p, 4),
        "adjusted_probability": round(adjusted_p, 4),
        "precision_score": precision_score,
        "confidence_delta_pp": round((adjusted_p - p) * 100, 1),
        "factors": {
            "home_form": round(home_form, 3),
            "away_form": round(away_form, 3),
            "form_factor": round(form_factor, 4),
            "sos_home": round(sos_home, 4),
            "sos_away": round(sos_away, 4),
            "sos_combined": round(sos_combined, 4),
            "rest_home": round(rest_home, 4),
            "rest_away": round(rest_away, 4),
            "rest_combined": round(rest_combined, 4),
            "dominance_home": round(dom_home, 3),
            "dominance_away": round(dom_away, 3),
            "dominance_factor": round(dom_factor, 4),
            "home_split_xg_for": round(h_split["xg_for"], 3),
            "home_split_xg_against": round(h_split["xg_against"], 3),
            "away_split_xg_for": round(a_split["xg_for"], 3),
            "away_split_xg_against": round(a_split["xg_against"], 3),
            "split_factor": round(split_factor, 4),
        },
    }
