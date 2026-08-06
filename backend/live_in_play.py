"""
Live In-Play Predictions (Iter 81)

Builds on halftime_lmi.py to surface forward-looking predictions while
a match is in progress:

- **Momentum**: rolling indicator from attacks + dangerous attacks +
  shots differential, normalised to [-1, +1] where +1 = Home dominating.
- **Pressure**: raw pressure gauge per team (0..1) — who's currently
  threatening the goal.
- **Next team to score**: probability split {home, away, none_before_ft}
  derived from pressure × expected-goals-per-minute × time remaining.
- **Another goal coming?**: Yes/No with confidence, plus the implied
  FT over/under line relative to the current scoreline.

Pure math — no DB writes, safe to call on every poll tick.
"""

import logging
import math
from typing import Any, Dict, Optional, Tuple

logger = logging.getLogger(__name__)

# Minutes after kickoff at which elapsed = stat minute.  Accounts for
# injury time creeping past 90.
MATCH_MINUTES = 90.0
# Weights for the momentum composite.
# Iter 110 — Re-balanced because API-Sports `/fixtures/statistics`
# does NOT expose "Dangerous Attacks" or "Attacks" (that's a
# SofaScore-only field).  Previously we put 40% weight on `da` which
# was always 0 → momentum collapsed for every API-Sports match.
# When `da` is zero we transparently fall back to a SOT-heavy
# composite via `_team_momentum`.
W_DA = 0.30  # dangerous attacks (API-Sports rarely supplies this)
W_SOT = 0.40  # shots on target
W_TS = 0.20  # total shots
W_POSS = 0.10  # ball possession

# Fallback weights when the API didn't supply dangerous_attacks at all
# — re-distribute that weight across the SOT/TS/POSS signals.
W_SOT_FB = 0.55
W_TS_FB = 0.30
W_POSS_FB = 0.15


def _safe_int(v: Any, default: int = 0) -> int:
    try:
        if v is None:
            return default
        if isinstance(v, str) and v.endswith("%"):
            return int(v.rstrip("%"))
        return int(float(v))
    except Exception:
        return default


def _extract_stats(team_stats: Dict) -> Dict[str, int]:
    """Normalise the raw stats dict returned by /fixtures/statistics."""
    return {
        "dangerous_attacks": _safe_int(team_stats.get("dangerous_attacks")),
        "attacks": _safe_int(team_stats.get("attacks")),
        "shots_on_target": _safe_int(
            team_stats.get("shots_on_goal") or team_stats.get("shots_on_target")
        ),
        "shots_off_target": _safe_int(team_stats.get("shots_off_goal") or team_stats.get("shots_off_target")),
        "total_shots": _safe_int(team_stats.get("total_shots")),
        "blocked_shots": _safe_int(team_stats.get("blocked_shots")),
        "ball_possession": _safe_int(team_stats.get("ball_possession"), 0),
        "corner_kicks": _safe_int(team_stats.get("corner_kicks")),
        "fouls": _safe_int(team_stats.get("fouls")),
        "yellow_cards": _safe_int(team_stats.get("yellow_cards")),
        "red_cards": _safe_int(team_stats.get("red_cards")),
        "expected_goals": _safe_int(team_stats.get("expected_goals")),
    }


def _elapsed_minute(status: str, minute: Optional[int]) -> float:
    """Approximate match-minute elapsed for pace calculations.
    Halftime counts as 45, full-time as 90."""
    if not minute:
        if status in ("HT",):
            return 45.0
        if status in ("FT", "AET", "PEN"):
            return 90.0
        return 1.0
    m = float(minute)
    # Cap at 90 for pace math; stoppage is already baked into event counts.
    return max(1.0, min(m, 95.0))


def _minutes_remaining(status: str, minute: Optional[int]) -> float:
    elapsed = _elapsed_minute(status, minute)
    if status in ("FT", "AET", "PEN"):
        return 0.0
    if status == "HT":
        return 45.0
    return max(0.0, MATCH_MINUTES - elapsed)


def _team_momentum(stats: Dict[str, int]) -> float:
    """Per-team 0..1 momentum score (not yet differential).

    Iter 110 — When `dangerous_attacks` is zero (API-Sports doesn't
    expose this field), we re-weight to a SOT-heavy composite so the
    momentum signal isn't artificially flattened.
    """
    da_val = stats.get("dangerous_attacks", 0) or 0
    sot = min(stats["shots_on_target"] / 8.0, 1.0)
    ts = min(stats["total_shots"] / 15.0, 1.0)
    poss = stats["ball_possession"] / 100.0

    if da_val <= 0:
        # Fallback path — no dangerous_attacks → recompute without it.
        return W_SOT_FB * sot + W_TS_FB * ts + W_POSS_FB * poss

    da = min(da_val / 80.0, 1.0)
    return W_DA * da + W_SOT * sot + W_TS * ts + W_POSS * poss


def _team_pressure(stats: Dict[str, int], minutes_played: float) -> float:
    """0..1 pressure gauge — attacking intensity per minute played.
    Heavy weight on dangerous-attacks-per-minute and shots-on-target-per-minute."""
    mp = max(minutes_played, 1.0)
    da_per_min = stats["dangerous_attacks"] / mp  # typical 0..2.5
    sot_per_min = stats["shots_on_target"] / mp   # typical 0..0.2
    ts_per_min = stats["total_shots"] / mp       # typical 0..0.3
    corners_per_min = stats["corner_kicks"] / mp  # typical 0..0.15

    pressure = (
        0.45 * min(da_per_min / 1.5, 1.0)
        + 0.30 * min(sot_per_min / 0.12, 1.0)
        + 0.15 * min(ts_per_min / 0.20, 1.0)
        + 0.10 * min(corners_per_min / 0.10, 1.0)
    )
    return min(max(pressure, 0.0), 1.0)


def _base_goal_rate(home_stats: Dict[str, int], away_stats: Dict[str, int]) -> Tuple[float, float]:
    """Estimate goals-per-minute for each side based on attacking output.
    Blended from shots-on-target + dangerous attacks rates."""
    # Empirically, ~10-14% of SoT convert to goals.
    h_sot = home_stats["shots_on_target"]
    a_sot = away_stats["shots_on_target"]
    # Dangerous attacks loosely correlate with 1.5-2% goal rate per DA.
    h_da = home_stats["dangerous_attacks"]
    a_da = away_stats["dangerous_attacks"]
    # Blend: 0.12 * SoT + 0.018 * DA as expected goals so far (rough).
    h_xg_so_far = 0.12 * h_sot + 0.018 * h_da
    a_xg_so_far = 0.12 * a_sot + 0.018 * a_da
    return h_xg_so_far, a_xg_so_far


def compute_live_prediction(
    live: Dict,
    stats_by_team: Dict[int, Dict],
    home_team_id: Optional[int],
    away_team_id: Optional[int],
    season_stats: Optional[Dict[int, Dict]] = None,
) -> Dict[str, Any]:
    """
    Main entry point.  Returns the full live-in-play prediction payload
    for embedding on the MatchDetailsPage.

    `live` — the API-Sports fixture payload (fixture.status.short,
    fixture.status.elapsed, goals.home, goals.away, ...).

    `stats_by_team` — {team_id: raw stats dict} from
    `_fetch_fixture_statistics`.

    `season_stats` — Iter 108. Optional {team_id: {avg_goals_for,
    avg_goals_against, matches_played}} from `team_statistics.py`.
    When provided, the another-goal model blends live pace with the
    season prior using a Bayesian shrink — early in a match we trust
    the season baseline; late in a match we trust the live signal.
    Without it the model falls back to live-only behaviour (legacy).

    Output keys:
      - status, minute, score_home, score_away
      - home_stats, away_stats (normalised)
      - momentum: {home, away, differential}  (differential in [-1,+1])
      - pressure: {home, away}
      - next_goal: {home_pct, away_pct, no_goal_pct, pick, confidence}
      - another_goal: {yes_pct, no_pct, pick, confidence,
                       line_over_under, projected_total}
    """
    fixture = (live or {}).get("fixture") or {}
    goals = (live or {}).get("goals") or {}
    status = ((fixture.get("status") or {}).get("short") or "").upper()
    minute = (fixture.get("status") or {}).get("elapsed")
    score_home = _safe_int(goals.get("home"))
    score_away = _safe_int(goals.get("away"))
    current_total = score_home + score_away

    home_raw = stats_by_team.get(home_team_id or 0, {}) if home_team_id else {}
    away_raw = stats_by_team.get(away_team_id or 0, {}) if away_team_id else {}
    home = _extract_stats(home_raw)
    away = _extract_stats(away_raw)

    minutes_played = _elapsed_minute(status, minute)
    minutes_left = _minutes_remaining(status, minute)

    # --- Momentum & Pressure ---
    h_mom = _team_momentum(home)
    a_mom = _team_momentum(away)
    denom = (h_mom + a_mom) or 1.0
    mom_diff = (h_mom - a_mom) / denom  # [-1, +1]

    h_press = _team_pressure(home, minutes_played)
    a_press = _team_pressure(away, minutes_played)

    # --- Expected remaining goals per side ---
    # Iter 108 — Bayesian-blended pace.
    #   live_pace = goals (xG-equiv)/min derived from this match's
    #               shots-on-target + dangerous attacks.
    #   season_pace = midpoint of (this team's offensive avg) and
    #                 (opponent's defensive concession avg) — both
    #                 scaled to per-minute.
    #   blended_pace = α * live_pace + (1-α) * season_pace,
    #   where α grows from 0.15 (5'  in) to 0.85 (85' in) — early
    #   minutes trust the prior; late minutes trust live signal.
    h_xg_so_far, a_xg_so_far = _base_goal_rate(home, away)
    h_live_pace = (h_xg_so_far / minutes_played) if minutes_played > 0 else 0.0
    a_live_pace = (a_xg_so_far / minutes_played) if minutes_played > 0 else 0.0

    season_stats = season_stats or {}
    h_season = season_stats.get(home_team_id or 0, {}) if home_team_id else {}
    a_season = season_stats.get(away_team_id or 0, {}) if away_team_id else {}

    def _season_pace(team_season: dict, opp_season: dict) -> float:
        """Per-minute goal expectation = avg of (team's offensive
        rate) and (opponent's conceded rate), scaled to /min."""
        if not team_season:
            return 0.0
        gf = float(team_season.get("avg_goals_for", 0) or 0)
        ga_opp = float(opp_season.get("avg_goals_against", 0) or 0) if opp_season else 0
        denom = 2 if (gf and ga_opp) else max(1, int(bool(gf)) + int(bool(ga_opp)))
        return ((gf + ga_opp) / denom) / MATCH_MINUTES if denom else 0.0

    h_season_pace = _season_pace(h_season, a_season)
    a_season_pace = _season_pace(a_season, h_season)

    # Trust factor — grows linearly from 0.15 at minute 5 to 0.85 at 85.
    if h_season_pace > 0 or a_season_pace > 0:
        alpha = max(0.15, min(0.85, (minutes_played - 5) / 80.0)) if minutes_played > 5 else 0.15
    else:
        alpha = 1.0  # no prior — fall back to live-only

    h_pace = alpha * h_live_pace + (1 - alpha) * h_season_pace
    a_pace = alpha * a_live_pace + (1 - alpha) * a_season_pace

    # Score-only fallback — when API-Sports returns no per-team stats
    # (common for lower-tier leagues), use the actual goals scored so
    # far to derive a baseline pace.  Otherwise the no-stats case
    # always predicts "No goal" which is unhelpful.
    if not home_raw and not away_raw:
        league_avg_goals_per_min = 2.7 / 90.0  # ~3 goals/match baseline
        # Split by current scoreline (with mild prior toward home)
        scored_total = max(score_home + score_away, 0)
        if scored_total > 0:
            h_share = (score_home + 0.5) / (scored_total + 1.0)
        else:
            h_share = 0.55
        h_pace = league_avg_goals_per_min * h_share
        a_pace = league_avg_goals_per_min * (1 - h_share)

    # Iter 108 — Dangerous-attacks short-window boost.
    # If a team is currently piling on dangerous attacks (DA per minute
    # over their match average + 50%), the model gets a +20% bump.
    # This catches the "they're about to score" feel that pure
    # cumulative pace misses.
    def _da_burst_boost(stats: Dict[str, int], mp: float) -> float:
        if mp < 8:
            return 1.0
        cur_rate = stats["dangerous_attacks"] / max(mp, 1.0)
        # League-typical sustained DA rate is ~1.0-1.3 per minute.
        if cur_rate >= 1.8:
            return 1.20
        if cur_rate >= 1.5:
            return 1.10
        return 1.0

    h_da_boost = _da_burst_boost(home, minutes_played)
    a_da_boost = _da_burst_boost(away, minutes_played)

    # Pressure multiplier: 0.7 at pressure=0, 1.3 at pressure=1
    h_boost = (0.7 + 0.6 * h_press) * h_da_boost
    a_boost = (0.7 + 0.6 * a_press) * a_da_boost

    h_expected_remaining = h_pace * minutes_left * h_boost
    a_expected_remaining = a_pace * minutes_left * a_boost

    # Red-card dampener
    if home["red_cards"] >= 1:
        h_expected_remaining *= max(0.45, 1.0 - 0.25 * home["red_cards"])
        a_expected_remaining *= 1.15
    if away["red_cards"] >= 1:
        a_expected_remaining *= max(0.45, 1.0 - 0.25 * away["red_cards"])
        h_expected_remaining *= 1.15

    # --- Next team to score (prob of first future goal by each side) ---
    # If no team scores again: e^-(h+a) probability (Poisson no-goal).
    lam_total = h_expected_remaining + a_expected_remaining
    no_goal_prob = math.exp(-lam_total) if lam_total > 0 else 1.0
    any_goal_prob = 1.0 - no_goal_prob
    if lam_total > 0:
        home_share = h_expected_remaining / lam_total
    else:
        home_share = 0.5
    home_next_pct = round(any_goal_prob * home_share * 100, 1)
    away_next_pct = round(any_goal_prob * (1 - home_share) * 100, 1)
    no_goal_pct = round(no_goal_prob * 100, 1)

    # Normalise so rounding errors don't sum over 100
    total = home_next_pct + away_next_pct + no_goal_pct
    if total > 0:
        home_next_pct = round(home_next_pct * 100 / total, 1)
        away_next_pct = round(away_next_pct * 100 / total, 1)
        no_goal_pct = round(100 - home_next_pct - away_next_pct, 1)

    # Pick the highest
    choices = [("Home", home_next_pct), ("Away", away_next_pct), ("No goal", no_goal_pct)]
    choices.sort(key=lambda x: x[1], reverse=True)
    next_pick, next_conf = choices[0]

    # --- Another goal coming? (binary Yes/No, projected total) ---
    another_yes_pct = round(any_goal_prob * 100, 1)
    another_no_pct = round(no_goal_prob * 100, 1)
    another_pick = "Yes" if another_yes_pct >= another_no_pct else "No"
    another_conf = max(another_yes_pct, another_no_pct)

    projected_total = current_total + lam_total
    # Pick a rounded over/under line near the projected total
    ou_line = math.floor(projected_total) + 0.5
    over_prob_yes = 1.0 - _poisson_cdf(int(ou_line + 0.5) - 1 - current_total, lam_total)
    # over_prob_yes clamped to reasonable range
    over_prob_yes = min(max(over_prob_yes, 0.01), 0.99)

    return {
        "status": status,
        "minute": minute,
        "minutes_played": round(minutes_played, 1),
        "minutes_remaining": round(minutes_left, 1),
        "score_home": score_home,
        "score_away": score_away,
        "home_stats": home,
        "away_stats": away,
        "momentum": {
            "home": round(h_mom, 3),
            "away": round(a_mom, 3),
            "differential": round(mom_diff, 3),
            "leader": "Home" if mom_diff > 0.08 else ("Away" if mom_diff < -0.08 else "Balanced"),
        },
        "pressure": {
            "home": round(h_press, 3),
            "away": round(a_press, 3),
        },
        "expected_remaining_goals": {
            "home": round(h_expected_remaining, 2),
            "away": round(a_expected_remaining, 2),
            "total": round(lam_total, 2),
        },
        "next_goal": {
            "home_pct": home_next_pct,
            "away_pct": away_next_pct,
            "no_goal_pct": no_goal_pct,
            "pick": next_pick,
            "confidence": round(next_conf, 1),
        },
        "another_goal": {
            "yes_pct": another_yes_pct,
            "no_pct": another_no_pct,
            "pick": another_pick,
            "confidence": round(another_conf, 1),
            "projected_total": round(projected_total, 2),
            "line_over_under": ou_line,
            "over_line_yes_pct": round(over_prob_yes * 100, 1),
            # Iter 108 — surface the model factors so the WhyPanel /
            # rationale chip can show what drove the pick.
            "factors": {
                "minutes_remaining": round(minutes_left, 1),
                "live_pace_total": round(h_live_pace + a_live_pace, 4),
                "season_pace_total": round(h_season_pace + a_season_pace, 4),
                "live_vs_season_alpha": round(alpha, 3),
                "home_da_burst_boost": round(h_da_boost, 2),
                "away_da_burst_boost": round(a_da_boost, 2),
                "home_dangerous_attacks": home["dangerous_attacks"],
                "away_dangerous_attacks": away["dangerous_attacks"],
                "home_season_avg_for": float(h_season.get("avg_goals_for", 0) or 0),
                "away_season_avg_for": float(a_season.get("avg_goals_for", 0) or 0),
                "home_season_avg_against": float(h_season.get("avg_goals_against", 0) or 0),
                "away_season_avg_against": float(a_season.get("avg_goals_against", 0) or 0),
            },
        },
    }


def _poisson_cdf(k: int, lam: float) -> float:
    """P(X <= k) for Poisson(lambda)."""
    if lam <= 0:
        return 1.0 if k >= 0 else 0.0
    if k < 0:
        return 0.0
    total = 0.0
    for i in range(k + 1):
        total += (lam ** i) * math.exp(-lam) / math.factorial(i)
    return min(max(total, 0.0), 1.0)
