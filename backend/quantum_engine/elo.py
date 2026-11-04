"""Dynamic Elo with home advantage + league strength adjustment.

Standard Elo gives:
    expected_home = 1 / (1 + 10^((R_away - R_home - HFA) / 400))

We extend it with:
  * **Home Field Advantage** — fixed 60 Elo pts (≈ +0.5 goal/match).
  * **League scaling** — lower-tier leagues get a smaller K-factor so
    a single shock doesn't churn the rating.
  * **Margin-of-victory K** — Elo update is scaled by goal-difference
    so 5-0 moves more than 1-0 (FIFA spec).
  * **Recent form decay** — older results contribute exponentially
    less to the current rating.
"""
from __future__ import annotations

import math
from datetime import datetime, timezone
from typing import Dict, List, Optional, Tuple

DEFAULT_RATING = 1500.0
HFA = 60.0  # home-field advantage in Elo pts
BASE_K = 24.0
TIER_K_MULT = {
    "top": 1.0,
    "second": 0.85,
    "mid": 0.7,
    "lower": 0.55,
}


def expected_score(r_home: float, r_away: float, hfa: float = HFA) -> float:
    """Probability of a 'home win' (treating draw as 0.5)."""
    return 1.0 / (1.0 + 10 ** ((r_away - r_home - hfa) / 400.0))


def k_factor(goal_diff: int, tier: str = "top") -> float:
    """FIFA-style multiplier for margin of victory."""
    mult = TIER_K_MULT.get(tier, 1.0)
    if goal_diff <= 1:
        return BASE_K * mult
    if goal_diff == 2:
        return BASE_K * mult * 1.5
    return BASE_K * mult * (1.75 + (goal_diff - 3) / 8.0)


def update_ratings(
    r_home: float,
    r_away: float,
    home_goals: int,
    away_goals: int,
    tier: str = "top",
) -> Tuple[float, float]:
    """Return updated (r_home, r_away) after a result."""
    if home_goals > away_goals:
        actual = 1.0
    elif home_goals < away_goals:
        actual = 0.0
    else:
        actual = 0.5
    exp = expected_score(r_home, r_away)
    gd = abs(home_goals - away_goals)
    k = k_factor(gd, tier)
    delta = k * (actual - exp)
    return r_home + delta, r_away - delta


def derive_expected_goals_from_elo(
    r_home: float,
    r_away: float,
    league_avg_goals: float = 2.6,
    hfa: float = HFA,
) -> Tuple[float, float]:
    """Map Elo gap → expected-goals split for the Dixon-Coles model.

    A 100-point Elo edge maps to ≈ +0.4 goal differential.  The split
    is anchored on `league_avg_goals` (default 2.6, EPL-ish) so totals
    stay realistic when both teams are strong.

    ``hfa`` defaults to the module's 60-pt constant; callers that
    detect missing ratings can pass a smaller value so the engine
    doesn't lean on an unearned home-field edge.
    """
    p_home = expected_score(r_home, r_away, hfa=hfa)
    # Goal-difference proxy: linearised
    gd_expected = (p_home - 0.5) * 2.5
    # Total goals: low for two defensive sides, high for two attacking
    total = max(1.0, min(4.5, league_avg_goals))
    lam_home = (total + gd_expected) / 2.0
    lam_away = (total - gd_expected) / 2.0
    return max(0.1, lam_home), max(0.1, lam_away)


def build_ratings_from_history(
    matches: List[Dict],
    initial_rating: float = DEFAULT_RATING,
    tier: str = "top",
    half_life_days: float = 180.0,
    as_of: Optional[datetime] = None,
) -> Dict[int, float]:
    """Build a {team_id → Elo} dict by walking a history of finished matches.

    `matches` items must have: `home_id`, `away_id`, `home_goals`,
    `away_goals`, optional `kickoff` (ISO).  Time-decay halves the K
    every `half_life_days`.
    """
    ratings: Dict[int, float] = {}
    if as_of is None:
        as_of = datetime.now(timezone.utc)
    for m in matches:
        try:
            hid, aid = int(m["home_id"]), int(m["away_id"])
            hg, ag = int(m["home_goals"]), int(m["away_goals"])
        except Exception:
            continue
        ratings.setdefault(hid, initial_rating)
        ratings.setdefault(aid, initial_rating)
        # Time-decay K
        weight = 1.0
        if m.get("kickoff"):
            try:
                ko = datetime.fromisoformat(str(m["kickoff"]).replace("Z", "+00:00"))
                age_d = max(0.0, (as_of - ko).total_seconds() / 86400.0)
                weight = math.exp(-age_d * math.log(2) / half_life_days)
            except Exception:
                pass
        if weight < 0.05:
            continue  # contributing < 5%, skip
        old_h, old_a = ratings[hid], ratings[aid]
        # Apply rating delta scaled by decay weight
        new_h, new_a = update_ratings(old_h, old_a, hg, ag, tier=tier)
        ratings[hid] = old_h + (new_h - old_h) * weight
        ratings[aid] = old_a + (new_a - old_a) * weight
    return ratings
