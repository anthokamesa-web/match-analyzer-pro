"""
Iter 270 — Phase B — Layer 9 Referee Intelligence.

The GOLD portal already surfaces a `/gold/layer/9/referee/{name}`
endpoint that aggregates per-referee stats from `db.matches`.  What
was missing is the OPPOSITE direction — feeding those stats INTO the
prediction pipeline so that a referee with a strong home/away bias
actually shifts the 1X2 output.

This module provides:

    1. `get_referee_bias(db, referee_name)` — returns a compact,
       cached bias vector for one referee:
           {
               "gp":       int,   # sample size (settled fixtures)
               "home_pct": float, # home-win rate
               "away_pct": float,
               "avg_goals": float,
               "cards_pg": float | None,   # future extension
               "penalty_pg": float | None,
               "bias":     "home" | "away" | "neutral",
           }
    2. `apply_referee_bias(p_1x2, bias)` — nudges the final 1X2
       triple by ≤2 pp toward the ref's bias when the sample is
       trustworthy (>=15 games) and the bias is >55% one side.
    3. `apply_referee_goal_lean(over_probs, bias)` — small nudge on
       O/U 2.5 when the ref averages high or low goals per game.

All adjustments are bounded and best-effort.
"""
from __future__ import annotations

import logging
import re
import time
from typing import Any, Dict, Optional, Tuple

logger = logging.getLogger(__name__)

_CACHE: Dict[str, Any] = {}
CACHE_TTL_SECONDS = 300
MIN_GP_FOR_BIAS = 15
BIAS_STRONG_PCT = 55.0
BIAS_ADJ_CAP = 0.02          # +2 pp max on 1X2
GOAL_LEAN_CAP = 0.03         # +3 pp max on O/U 2.5

# We normalise referee names by lower-casing and collapsing whitespace
# so lookups match regardless of how the fixture provider spelled the
# name across seasons.
def _norm(name: Optional[str]) -> str:
    if not name:
        return ""
    return re.sub(r"\s+", " ", str(name).strip().lower())


async def get_referee_bias(db, referee_name: Optional[str]) -> Optional[Dict[str, Any]]:
    """Aggregate per-referee stats from `db.matches` (cached 5 min)."""
    n = _norm(referee_name)
    if not n or len(n) < 3:
        return None
    cached = _CACHE.get(n)
    if cached and (time.time() - cached["at"]) < CACHE_TTL_SECONDS:
        return cached["v"]

    q = {
        "referee": {"$regex": f"^{re.escape(n)}$", "$options": "i"},
        "status": {"$in": ["FT", "AET", "PEN"]},
    }
    cursor = db["matches"].find(
        q,
        {"_id": 0, "fixture_id": 1, "goals_home": 1, "goals_away": 1},
    ).limit(400)

    gp = home_w = away_w = draws = 0
    goals_total = 0
    async for m in cursor:
        gh = int(m.get("goals_home") or 0)
        ga = int(m.get("goals_away") or 0)
        gp += 1
        goals_total += gh + ga
        if gh > ga: home_w += 1
        elif ga > gh: away_w += 1
        else: draws += 1
    if gp == 0:
        _CACHE[n] = {"at": time.time(), "v": None}
        return None
    home_pct = 100.0 * home_w / gp
    away_pct = 100.0 * away_w / gp
    avg_goals = round(goals_total / gp, 2)
    if home_pct >= BIAS_STRONG_PCT:
        bias = "home"
    elif away_pct >= BIAS_STRONG_PCT:
        bias = "away"
    else:
        bias = "neutral"
    v = {
        "gp": gp,
        "home_pct": round(home_pct, 1),
        "away_pct": round(away_pct, 1),
        "draw_pct": round(100.0 * draws / gp, 1),
        "avg_goals": avg_goals,
        "bias": bias,
        "referee_name": referee_name,
    }
    _CACHE[n] = {"at": time.time(), "v": v}
    return v


def apply_referee_bias(
    p_1x2: Tuple[float, float, float],
    bias: Optional[Dict[str, Any]],
) -> Tuple[Tuple[float, float, float], Optional[str]]:
    """Nudge 1X2 triple by ≤2 pp toward the referee's tendency.

    Skipped when the sample is < MIN_GP_FOR_BIAS or the referee is
    neutral.
    """
    if not bias or (bias.get("gp") or 0) < MIN_GP_FOR_BIAS:
        return p_1x2, None
    b = bias.get("bias")
    if b == "neutral":
        return p_1x2, None
    h, d, a = p_1x2
    if b == "home":
        take = min(BIAS_ADJ_CAP, max(0.0, a - 0.05))
        a -= take
        h += take
        note = f"ref_home_bias:{bias.get('home_pct')}%_+{round(take*100,1)}pp"
    else:  # away
        take = min(BIAS_ADJ_CAP, max(0.0, h - 0.05))
        h -= take
        a += take
        note = f"ref_away_bias:{bias.get('away_pct')}%_+{round(take*100,1)}pp"
    total = h + d + a
    if total > 0:
        h, d, a = h / total, d / total, a / total
    return (h, d, a), note


def apply_referee_goal_lean(
    over_probs: Dict[str, Any],
    bias: Optional[Dict[str, Any]],
    league_avg: float,
) -> Optional[str]:
    """Mutates the `over_probs` dict in-place with a small O/U 2.5
    nudge when the referee's average goals per game diverges from the
    league average by ≥0.4 goals.
    """
    if not bias or (bias.get("gp") or 0) < MIN_GP_FOR_BIAS:
        return None
    ag = bias.get("avg_goals")
    if ag is None:
        return None
    delta = float(ag) - float(league_avg or 2.65)
    if abs(delta) < 0.4:
        return None
    for line_key in ("2.5",):
        line = over_probs.get(line_key) if isinstance(over_probs, dict) else None
        if not isinstance(line, dict):
            continue
        take = min(GOAL_LEAN_CAP, 0.01 * abs(delta) * 3)  # scales with delta
        o = float(line.get("over", 0.5))
        u = float(line.get("under", 0.5))
        if delta > 0:
            u_shift = min(take, max(0.0, u - 0.05))
            u -= u_shift; o += u_shift
        else:
            o_shift = min(take, max(0.0, o - 0.05))
            o -= o_shift; u += o_shift
        line["over"] = round(o, 4)
        line["under"] = round(u, 4)
    direction = "over" if delta > 0 else "under"
    return f"ref_goal_lean_{direction}:avg={ag}vs_league={round(league_avg,2)}"
