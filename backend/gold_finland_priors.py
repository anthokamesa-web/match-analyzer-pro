"""
Iter 205e — Pre-match priors loader for the Gold Finland engine.

The live engine has historically used only in-play stats (xG, SOT,
dangerous attacks) to compute its remaining-goal λ.  This module layers
on top three pre-match factors the user asked us to honour:

* **Venue-specific form**     — home team's goals-per-game in home
                                fixtures, away team's goals-per-game in
                                away fixtures.
* **Recent form**             — the API-Sports `form` string (e.g.
                                "WWDLW") collapsed to a 0–100 score.
* **Head-to-head scoring**    — share of goals each team scored across
                                their last meetings.

Results are cached for 6 hours per (team_id, league_id, season) and per
(team_a_id, team_b_id) pair to keep our RapidAPI quota safe — Finnish
season stats don't move minute-to-minute.

The output ships as two extra keys grafted onto each team's stats block
read by ``gold_finland_engine._lambda_remaining``:

    {
        "prior_goals_per_min":  float,    # venue-aware scoring rate
        "h2h_scoring_share":    float,    # 0..1, share of this team's goals in H2H
        "form_score":           float,    # 0..100 collapsed form
        "venue_role":           "home" | "away",
    }
"""
from __future__ import annotations

import logging
import os
import time
from typing import Any, Dict, Optional, Tuple

logger = logging.getLogger(__name__)

# 6-hour TTL — Finland season stats and H2H change daily at most.
PRIOR_TTL_SEC = 6 * 3600

_TEAM_PRIORS: Dict[Tuple[int, int], Dict[str, Any]] = {}   # (team_id, league_id) → {expires, payload}
_H2H_PRIORS: Dict[Tuple[int, int], Dict[str, Any]] = {}    # (sorted (a_id, b_id)) → {expires, payload}

# Goals-per-90 fallback when API-Sports has no stats yet (e.g. start of
# season, lower-tier coverage gaps).  Tuned to Finland's typical scoring
# baseline (~2.7 goals/game total → 1.35 per side).
DEFAULT_GOALS_PER_GAME = 1.35


def _now_ts() -> float:
    return time.time()


def _fetch_team_stats(api_key: str, team_id: int, league_id: int,
                      season: int) -> Optional[Dict[str, Any]]:
    """Pull `/teams/statistics` for one (team, league, season) and
    distill the venue-specific scoring fields we need."""
    try:
        from team_statistics import TeamStatisticsAnalyzer
        analyzer = TeamStatisticsAnalyzer(api_key)
        stats = analyzer.get_team_statistics(team_id, league_id, season)
        if not stats:
            return None
        # Already-extracted fields from team_statistics.py:
        # home_goals_for_avg, away_goals_for_avg, form_score
        return {
            "home_goals_for_avg":     float(stats.get("home_goals_for_avg") or 0),
            "home_goals_against_avg": float(stats.get("home_goals_against_avg") or 0),
            "away_goals_for_avg":     float(stats.get("away_goals_for_avg") or 0),
            "away_goals_against_avg": float(stats.get("away_goals_against_avg") or 0),
            "avg_goals_for":          float(stats.get("avg_goals_for") or 0),
            "avg_goals_against":      float(stats.get("avg_goals_against") or 0),
            "form_score":             float(stats.get("form_score") or 50),
            "form_string":            stats.get("form_string") or "",
            "matches_played":         int(stats.get("matches_played") or 0),
            "gf_2h_share":            float(stats.get("gf_2h_share") or 0.5),
        }
    except Exception as e:
        logger.debug(f"team-priors fetch failed (team={team_id} league={league_id}): {e}")
        return None


def _fetch_h2h(api_key: str, team_a_id: int, team_b_id: int) -> Optional[Dict[str, Any]]:
    """Pull the last 6 H2H meetings between two teams and compute each
    team's scoring share.  Returns ``None`` when API-Sports has no H2H
    history (very common for lower-tier Finnish reserve / youth sides).
    """
    import requests
    try:
        r = requests.get(
            "https://v3.football.api-sports.io/fixtures/headtohead",
            headers={"x-apisports-key": api_key},
            params={"h2h": f"{team_a_id}-{team_b_id}", "last": 6},
            timeout=12,
        )
        if r.status_code != 200:
            return None
        data = r.json() or {}
        meetings = data.get("response") or []
        if not meetings:
            return None
        a_goals = 0
        b_goals = 0
        played = 0
        for fx in meetings:
            home = (fx.get("teams") or {}).get("home") or {}
            away = (fx.get("teams") or {}).get("away") or {}
            gh = (fx.get("goals") or {}).get("home")
            ga = (fx.get("goals") or {}).get("away")
            if gh is None or ga is None:
                continue
            played += 1
            if home.get("id") == team_a_id:
                a_goals += int(gh); b_goals += int(ga)
            elif away.get("id") == team_a_id:
                a_goals += int(ga); b_goals += int(gh)
        if played == 0:
            return None
        total = max(a_goals + b_goals, 1)
        return {
            "played": played,
            "a_goals": a_goals,
            "b_goals": b_goals,
            "a_scoring_share": a_goals / total,
            "b_scoring_share": b_goals / total,
            "a_per_game":      a_goals / played,
            "b_per_game":      b_goals / played,
        }
    except Exception as e:
        logger.debug(f"H2H fetch failed ({team_a_id} vs {team_b_id}): {e}")
        return None


def _cached_team(api_key: str, team_id: int, league_id: int,
                 season: int) -> Optional[Dict[str, Any]]:
    key = (team_id, league_id)
    now = _now_ts()
    entry = _TEAM_PRIORS.get(key)
    if entry and entry["expires"] > now:
        return entry["payload"]
    fresh = _fetch_team_stats(api_key, team_id, league_id, season)
    _TEAM_PRIORS[key] = {"expires": now + PRIOR_TTL_SEC, "payload": fresh}
    return fresh


def _cached_h2h(api_key: str, team_a_id: int, team_b_id: int) -> Optional[Dict[str, Any]]:
    key = tuple(sorted([int(team_a_id), int(team_b_id)]))
    now = _now_ts()
    entry = _H2H_PRIORS.get(key)
    if entry and entry["expires"] > now:
        # The cached payload was computed with a specific (a, b) ordering
        # — rotate it if the caller requested the opposite ordering.
        payload = entry["payload"]
        if payload and key != (int(team_a_id), int(team_b_id)):
            return {
                "played":          payload["played"],
                "a_goals":         payload["b_goals"],
                "b_goals":         payload["a_goals"],
                "a_scoring_share": payload["b_scoring_share"],
                "b_scoring_share": payload["a_scoring_share"],
                "a_per_game":      payload["b_per_game"],
                "b_per_game":      payload["a_per_game"],
            }
        return payload
    # Always fetch in the sorted order so cache keys collide cleanly.
    a_for_fetch, b_for_fetch = key
    fresh = _fetch_h2h(api_key, a_for_fetch, b_for_fetch)
    _H2H_PRIORS[key] = {"expires": now + PRIOR_TTL_SEC, "payload": fresh}
    if fresh and key != (int(team_a_id), int(team_b_id)):
        return {
            "played":          fresh["played"],
            "a_goals":         fresh["b_goals"],
            "b_goals":         fresh["a_goals"],
            "a_scoring_share": fresh["b_scoring_share"],
            "b_scoring_share": fresh["a_scoring_share"],
            "a_per_game":      fresh["b_per_game"],
            "b_per_game":      fresh["a_per_game"],
        }
    return fresh


def load_priors(
    *, api_key: Optional[str],
    home_team_id: Optional[int],
    away_team_id: Optional[int],
    league_id: Optional[int],
    season: int = 2025,
) -> Dict[str, Dict[str, Any]]:
    """Return ``{"home": {...}, "away": {...}}`` blocks to be grafted
    onto each team's live stats dict.  Always returns both keys — falls
    back to baseline values when the providers have nothing.
    """
    home_prior: Dict[str, Any] = {
        "prior_goals_per_min": DEFAULT_GOALS_PER_GAME / 90.0,
        "h2h_scoring_share":   0.5,
        "form_score":          50.0,
        "venue_role":          "home",
        "venue_for_avg":       None,
        "venue_against_avg":   None,
    }
    away_prior: Dict[str, Any] = {
        "prior_goals_per_min": DEFAULT_GOALS_PER_GAME / 90.0,
        "h2h_scoring_share":   0.5,
        "form_score":          50.0,
        "venue_role":          "away",
        "venue_for_avg":       None,
        "venue_against_avg":   None,
    }

    if not api_key or not home_team_id or not away_team_id or not league_id:
        return {"home": home_prior, "away": away_prior}

    # Venue-specific scoring rates.  Home team uses its HOME splits; away
    # team uses its AWAY splits.  The defensive number (opponent's
    # conceded rate at the venue) bumps the prior — a 0.6/0.6 average
    # against a side that concedes 1.8 at the venue should be ~1.2.
    h_stats = _cached_team(api_key, home_team_id, league_id, season)
    a_stats = _cached_team(api_key, away_team_id, league_id, season)
    if h_stats:
        home_for = h_stats.get("home_goals_for_avg") or h_stats.get("avg_goals_for") or DEFAULT_GOALS_PER_GAME
        home_prior["venue_for_avg"] = home_for
        # Blend with the opponent's away-conceded rate when known.
        if a_stats and a_stats.get("away_goals_against_avg") is not None:
            opp_against = a_stats["away_goals_against_avg"] or DEFAULT_GOALS_PER_GAME
            home_for = 0.5 * (home_for + opp_against)
        home_prior["prior_goals_per_min"] = home_for / 90.0
        home_prior["form_score"] = h_stats.get("form_score") or 50.0
    if a_stats:
        away_for = a_stats.get("away_goals_for_avg") or a_stats.get("avg_goals_for") or DEFAULT_GOALS_PER_GAME
        away_prior["venue_for_avg"] = away_for
        if h_stats and h_stats.get("home_goals_against_avg") is not None:
            opp_against = h_stats["home_goals_against_avg"] or DEFAULT_GOALS_PER_GAME
            away_for = 0.5 * (away_for + opp_against)
        away_prior["prior_goals_per_min"] = away_for / 90.0
        away_prior["form_score"] = a_stats.get("form_score") or 50.0
    # Opponent venue-against averages for the UI scouting note.
    if a_stats:
        home_prior["venue_against_avg"] = a_stats.get("away_goals_against_avg")
    if h_stats:
        away_prior["venue_against_avg"] = h_stats.get("home_goals_against_avg")

    # H2H scoring share.
    h2h = _cached_h2h(api_key, home_team_id, away_team_id)
    if h2h:
        # The cached payload is in (sorted) order; rotate if needed so
        # 'a_scoring_share' aligns with the HOME team in this call.
        if int(home_team_id) <= int(away_team_id):
            home_prior["h2h_scoring_share"] = float(h2h["a_scoring_share"])
            away_prior["h2h_scoring_share"] = float(h2h["b_scoring_share"])
        else:
            home_prior["h2h_scoring_share"] = float(h2h["b_scoring_share"])
            away_prior["h2h_scoring_share"] = float(h2h["a_scoring_share"])
        home_prior["h2h_played"] = h2h["played"]
        away_prior["h2h_played"] = h2h["played"]
        home_prior["h2h_goals_for"] = (
            h2h["a_goals"] if int(home_team_id) <= int(away_team_id) else h2h["b_goals"]
        )
        away_prior["h2h_goals_for"] = (
            h2h["b_goals"] if int(home_team_id) <= int(away_team_id) else h2h["a_goals"]
        )

    return {"home": home_prior, "away": away_prior}


def reset_caches() -> None:
    """Test hook — clear in-memory caches."""
    _TEAM_PRIORS.clear()
    _H2H_PRIORS.clear()
