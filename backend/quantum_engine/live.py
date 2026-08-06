"""Live betting intelligence — Momentum, Pressure, xG-Flow, Late Goal.

Each metric is a single scalar in [0, 1].  They're computed from the
live-match-state snapshot (`db.live_match_state`) that the existing
fixtures-sync cron already populates.

The Quantum live layer doesn't replace pre-match — it ADJUSTS the
pre-match probabilities once the match is in-play.
"""
from __future__ import annotations

from typing import Any, Dict, Optional


def _safe(a, b, default=0.0):
    if not a and not b:
        return default
    total = (a or 0) + (b or 0)
    if total <= 0:
        return default
    return (a or 0) / total


def live_momentum_index(state: Dict[str, Any]) -> float:
    """0 = full away momentum, 1 = full home momentum, 0.5 = neutral."""
    # Weighted blend of shot quality flow + dangerous attacks + possession
    da_h = state.get("dangerous_attacks_home") or 0
    da_a = state.get("dangerous_attacks_away") or 0
    sot_h = state.get("shots_on_target_home") or 0
    sot_a = state.get("shots_on_target_away") or 0
    pos_h = state.get("possession_home") or 50
    pos_a = state.get("possession_away") or 50

    da_share = _safe(da_h, da_a, 0.5)
    sot_share = _safe(sot_h, sot_a, 0.5)
    pos_share = pos_h / max(1.0, pos_h + pos_a)
    return max(0.0, min(1.0, 0.45 * da_share + 0.35 * sot_share + 0.20 * pos_share))


def corner_pressure_index(state: Dict[str, Any]) -> float:
    """Probability the NEXT corner is for the home side."""
    ch = state.get("corners_home") or 0
    ca = state.get("corners_away") or 0
    da_share = _safe(
        state.get("dangerous_attacks_home"),
        state.get("dangerous_attacks_away"),
        0.5,
    )
    corner_share = _safe(ch, ca, 0.5)
    # Recent dangerous-attack share is a better signal than total corners
    return max(0.0, min(1.0, 0.65 * da_share + 0.35 * corner_share))


def xg_flow_momentum(state: Dict[str, Any]) -> float:
    """Recent xG share — based on last-15-min shot quality (if exposed)."""
    xg_h = state.get("xg_home") or 0.0
    xg_a = state.get("xg_away") or 0.0
    return _safe(xg_h, xg_a, 0.5)


def late_goal_probability(state: Dict[str, Any], base_lam: float = 0.18) -> float:
    """P(at least one more goal before FT) — increases with momentum
    pressure and minute > 75'.

    Inputs:
      * `minute` — current match minute
      * pressure (any of the indices above)
    """
    minute = int(state.get("minute") or 0)
    if minute >= 90:
        # Stoppage time only — small bump
        time_factor = 0.15
    elif minute >= 80:
        time_factor = 0.30
    elif minute >= 70:
        time_factor = 0.45
    elif minute >= 60:
        time_factor = 0.60
    else:
        time_factor = 0.75  # whole 2H left, lots could happen
    momentum = live_momentum_index(state)
    pressure_lift = 1.0 + 0.7 * abs(momentum - 0.5) * 2  # 1.0 → 1.7
    lam = base_lam * time_factor * pressure_lift
    # Convert lambda to "at least one goal" via 1 - e^-lam
    import math
    return max(0.0, min(1.0, 1.0 - math.exp(-lam)))


def live_market_adjustments(
    pre_match: Dict[str, float],
    state: Dict[str, Any],
) -> Dict[str, float]:
    """Blend pre-match market probabilities with live signals.

    Returns the same dict shape as `marginal_probabilities` but
    adjusted by live momentum + match-state.
    """
    minute = int(state.get("minute") or 0)
    if minute <= 0:
        return pre_match  # not in play yet

    # As the match progresses, pre-match prior loses weight
    live_weight = min(0.7, minute / 90.0)
    momentum = live_momentum_index(state)

    out = dict(pre_match)

    # 1X2: tilt by momentum
    base_h = pre_match.get("p_home", 0.33)
    base_a = pre_match.get("p_away", 0.33)
    # Momentum > 0.5 → home gains share from draw + away
    tilt = (momentum - 0.5) * 0.6 * live_weight
    h2 = max(0.01, min(0.99, base_h + tilt))
    a2 = max(0.01, min(0.99, base_a - tilt))
    d2 = max(0.01, 1.0 - h2 - a2)
    norm = h2 + a2 + d2
    out["p_home"] = h2 / norm
    out["p_away"] = a2 / norm
    out["p_draw"] = d2 / norm

    # Over/Under shift by remaining time and current goals
    goals_so_far = int(state.get("goals_home") or 0) + int(state.get("goals_away") or 0)
    lgp = late_goal_probability(state)
    out["p_late_goal"] = lgp
    # Re-derive Over 2.5 etc given goals already scored
    for line in (0.5, 1.5, 2.5, 3.5):
        key_over = f"p_over_{int(line * 10)}"
        if goals_so_far > line:
            out[key_over] = 1.0
            out[f"p_under_{int(line * 10)}"] = 0.0
        elif goals_so_far == int(line):
            # Need next goal to tip over
            out[key_over] = lgp
            out[f"p_under_{int(line * 10)}"] = 1.0 - lgp

    out["_live_momentum"] = momentum
    out["_live_weight"] = live_weight
    out["_corner_pressure_home"] = corner_pressure_index(state)
    out["_xg_flow_home"] = xg_flow_momentum(state)
    return out
