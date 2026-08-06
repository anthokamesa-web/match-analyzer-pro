"""
Iter 203f — Settled-fixture finder.

When a Betway slip leg references a match that is **no longer live** (API-Sports
has dropped it from the in-play list and BetsAPI from `/events/inplay`), the
Bet Coach previously fell through to a "WATCH — no live prediction available"
verdict.  That's wrong for matches that have finished: the slip leg is already
won or lost — we just need the final score (and the half-time score for 1H
sub-markets).

This module fetches today's fixtures from API-Sports (already-paid endpoint,
covers FT/AET/PEN finishes too) and exposes a tiny resolver:

    >>> from settled_fixture_finder import find_settled_fixture
    >>> find_settled_fixture("Wydad Casablanca", "Olympic Safi")
    {"status": "FT", "minute": 90,
     "score": {"home": 1, "away": 0}, "ht_score": {"home": 0, "away": 0}, ...}

The result is shaped to look like a "live prediction" so the existing engine
(`betway_coach_engine.market_probability_remaining` + the 1st-half settlement
shortcut) settles BTTS / O-U / 1X2 / DC / DNB legs definitively from the
final-time and half-time scores.

A 5-minute in-process cache (`_DATE_CACHE`) avoids hammering API-Sports — daily
fixtures rarely change once they're FT, and the cache key includes the
``YYYY-MM-DD`` date so a new day blows the cache automatically.
"""
from __future__ import annotations

import logging
import os
import time
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Tuple

import requests

logger = logging.getLogger(__name__)

API_SPORTS_BASE = "https://v3.football.api-sports.io"
_DATE_CACHE: Dict[str, Tuple[float, List[Dict[str, Any]]]] = {}
_CACHE_TTL_S = 300  # 5 min

# Statuses where the score is final and the leg can be settled.
FT_STATUSES = {"FT", "AET", "PEN", "AWD", "WO"}


def _api_key() -> str:
    return os.environ.get("RAPIDAPI_KEY") or os.environ.get("API_SPORTS_KEY") or ""


def _fetch_fixtures_for_date(date_str: str) -> List[Dict[str, Any]]:
    """Fetch all football fixtures for a single calendar date (UTC)."""
    cached = _DATE_CACHE.get(date_str)
    if cached and (time.time() - cached[0]) < _CACHE_TTL_S:
        return cached[1]
    key = _api_key()
    if not key:
        return []
    try:
        r = requests.get(
            f"{API_SPORTS_BASE}/fixtures",
            params={"date": date_str},
            headers={"x-apisports-key": key},
            timeout=15,
        )
        if r.status_code != 200:
            logger.warning(f"API-Sports fixtures?date={date_str} returned {r.status_code}")
            return []
        data = r.json() or {}
        fixtures = data.get("response") or []
        _DATE_CACHE[date_str] = (time.time(), fixtures)
        return fixtures
    except Exception as e:
        logger.warning(f"API-Sports fixtures?date={date_str} fetch failed: {e}")
        return []


def _norm(name: str) -> str:
    # Kept for backwards compat with any external imports — canonical
    # implementation now lives in ``team_name_matching``.
    from team_name_matching import name_norm
    return name_norm(name)


def _name_match(a: str, b: str) -> bool:
    """Iter 203h — delegates to the shared fuzzy matcher so all three
    pipelines (live BetsAPI, ended-fixture finder, coach slip lookup)
    agree on what counts as the "same team"."""
    from team_name_matching import name_match
    return name_match(a, b)


def _candidate_dates() -> List[str]:
    """Today + previous 5 days (UTC) — covers matches that finished
    earlier in the week and that the user only now wants to see settled
    on their slip (e.g. midweek fixtures referenced by a multi-day
    parlay)."""
    now = datetime.now(timezone.utc)
    return [(now - timedelta(days=d)).strftime("%Y-%m-%d") for d in range(6)]


def find_settled_fixture(home_name: str, away_name: str) -> Optional[Dict[str, Any]]:
    """Locate a fixture on today/yesterday matching the two team names.

    Returns a *prediction-shaped* dict on success (status, minute, score,
    ht_score, settled flag), or ``None`` if the match isn't found OR the
    match has not yet finished (in which case the live pipeline should
    handle it, not this fallback).
    """
    home_name = home_name or ""
    away_name = away_name or ""
    if not home_name or not away_name:
        return None

    for date_str in _candidate_dates():
        for fx in _fetch_fixtures_for_date(date_str):
            teams = fx.get("teams") or {}
            h = (teams.get("home") or {}).get("name", "")
            a = (teams.get("away") or {}).get("name", "")
            forward = _name_match(home_name, h) and _name_match(away_name, a)
            reversed_ = _name_match(home_name, a) and _name_match(away_name, h)
            if not (forward or reversed_):
                continue

            status = ((fx.get("fixture") or {}).get("status") or {}).get("short") or ""
            if status not in FT_STATUSES:
                # Match is scheduled or in-play — the live pipeline owns it.
                return None

            elapsed = ((fx.get("fixture") or {}).get("status") or {}).get("elapsed") or 90
            ht = (fx.get("score") or {}).get("halftime") or {}
            ft = (fx.get("score") or {}).get("fulltime") or fx.get("goals") or {}

            score = {
                "home": int(ft.get("home") or 0),
                "away": int(ft.get("away") or 0),
            }
            ht_score: Optional[Dict[str, int]] = None
            if ht.get("home") is not None and ht.get("away") is not None:
                try:
                    ht_score = {"home": int(ht["home"]), "away": int(ht["away"])}
                except (TypeError, ValueError):
                    ht_score = None

            if reversed_:
                score = {"home": score["away"], "away": score["home"]}
                if ht_score is not None:
                    ht_score = {"home": ht_score["away"], "away": ht_score["home"]}

            return {
                "fixture_id": (fx.get("fixture") or {}).get("id"),
                "status": status,
                "minute": int(elapsed),
                "score": score,
                "ht_score": ht_score,
                "settled": True,
                "data_source": "api_sports_settled",
                "ft_score_prediction": {
                    "most_likely": f"{score['home']}-{score['away']}",
                    "most_likely_pct": 100,
                    "outcome_probabilities": {
                        "home_win_pct": 100 if score["home"] > score["away"] else 0,
                        "draw_pct": 100 if score["home"] == score["away"] else 0,
                        "away_win_pct": 100 if score["away"] > score["home"] else 0,
                    },
                    "any_more_goals": {
                        "p_at_least_one_more_pct": 0,
                        "p_no_more_goals_pct": 100,
                        "expected_remaining_goals": 0.0,
                    },
                    "alternatives": [],
                },
            }
    return None
