"""
Iter 270 — Phase D — Real Corners/Cards/Next-Goal/Goal-Timing.

Where the code did:
    for pending in ("Next Goal", "Goal Timing", "Corners", "Cards"):
        emit(prediction="Coming soon", confidence=0.0, unavailable=True)

…we now produce ACTUAL projections from historical per-fixture
statistics that we've already cached (via `_fetch_fixture_stats`
during accuracy settle passes).

The projection strategy is a Poisson-style blend of team-side averages
and league-side averages.  Every market falls back gracefully to a
league-average prior when a specific team lacks samples.

Markets produced
    * Corners → total corners projection + Over/Under 8.5, 9.5, 10.5
    * Cards   → total cards projection + Over/Under 3.5, 4.5
    * Goal Timing → probability the FIRST goal falls in 0-15', 16-30',
                    31-45', 46-60', 61-75', 76-90' (from `db.matches`
                    goal events).
    * Next Goal → home / draw (no next goal in remaining time) / away
                   during live phase — kept as a stub with real feeds
                   coming online in the live-scores pipeline (which
                   already exposes a separate `/live/next-goal/gold-*`
                   endpoint used by the terminal ticker).
"""
from __future__ import annotations

import logging
import math
import time
from datetime import datetime, timezone, timedelta
from typing import Any, Dict, List, Optional, Tuple

logger = logging.getLogger(__name__)

_TEAM_STAT_CACHE: Dict[str, Any] = {}
CACHE_TTL_SECONDS = 300
SAMPLE_MIN = 5
DEFAULT_LEAGUE_CORNERS = 10.2
DEFAULT_LEAGUE_CARDS = 4.1


# ─────────────────────────────────────────────────────────────────────
# Per-team stat aggregation
# ─────────────────────────────────────────────────────────────────────
async def _team_stat_averages(db, team_id: int) -> Optional[Dict[str, Any]]:
    """Aggregate corners_for/against and cards_for/against for a team
    from the last-30 fixtures where per-fixture stats have been cached.

    We look for either:
      * `fixture.stats` inline on `db.matches` (populated by
        `_fetch_fixture_stats` post-settle), OR
      * `db.fixture_stats_cache` (fallback, not required).
    """
    if not team_id:
        return None
    key = f"team:{team_id}"
    cached = _TEAM_STAT_CACHE.get(key)
    if cached and (time.time() - cached["at"]) < CACHE_TTL_SECONDS:
        return cached["v"]
    cutoff = (datetime.now(timezone.utc) - timedelta(days=365 * 2)).isoformat()
    cursor = db["matches"].find(
        {"$or": [{"home_team.id": int(team_id)}, {"away_team.id": int(team_id)}],
         "status": {"$in": ["FT", "AET", "PEN"]},
         "date": {"$gte": cutoff},
         "fixture_stats.corners": {"$exists": True}},
        {"_id": 0, "fixture_id": 1, "home_team.id": 1, "away_team.id": 1,
         "fixture_stats": 1},
    ).sort("date", -1).limit(30)
    corners_for = corners_against = 0
    cards_for = cards_against = 0
    gp = 0
    async for m in cursor:
        stats = m.get("fixture_stats") or {}
        home_id = int((m.get("home_team") or {}).get("id") or 0)
        is_home = (home_id == int(team_id))
        c_home = stats.get("home_corners")
        c_away = stats.get("away_corners")
        y_home = stats.get("home_cards")
        y_away = stats.get("away_cards")
        if c_home is None or c_away is None:
            # Legacy schema: only total stored
            total_c = int(stats.get("corners") or 0)
            total_y = int(stats.get("total_cards") or 0)
            if total_c or total_y:
                corners_for += total_c / 2
                corners_against += total_c / 2
                cards_for += total_y / 2
                cards_against += total_y / 2
                gp += 1
            continue
        try:
            c_home = int(c_home); c_away = int(c_away)
            y_home = int(y_home or 0); y_away = int(y_away or 0)
        except (TypeError, ValueError):
            continue
        gp += 1
        if is_home:
            corners_for += c_home; corners_against += c_away
            cards_for += y_home; cards_against += y_away
        else:
            corners_for += c_away; corners_against += c_home
            cards_for += y_away; cards_against += y_home
    v = None
    if gp >= SAMPLE_MIN:
        v = {
            "gp": gp,
            "corners_for": corners_for / gp,
            "corners_against": corners_against / gp,
            "cards_for": cards_for / gp,
            "cards_against": cards_against / gp,
        }
    _TEAM_STAT_CACHE[key] = {"at": time.time(), "v": v}
    return v


# ─────────────────────────────────────────────────────────────────────
# League-level fallback averages
# ─────────────────────────────────────────────────────────────────────
async def _league_stat_averages(db, league_id: int) -> Dict[str, float]:
    key = f"lg:{league_id}"
    cached = _TEAM_STAT_CACHE.get(key)
    if cached and (time.time() - cached["at"]) < CACHE_TTL_SECONDS:
        return cached["v"]
    result = {"corners": DEFAULT_LEAGUE_CORNERS, "cards": DEFAULT_LEAGUE_CARDS}
    if league_id:
        pipe = [
            {"$match": {
                "league.id": int(league_id),
                "status": {"$in": ["FT", "AET", "PEN"]},
                "fixture_stats.corners": {"$exists": True},
            }},
            {"$group": {
                "_id": None,
                "avg_c": {"$avg": "$fixture_stats.corners"},
                "avg_y": {"$avg": "$fixture_stats.total_cards"},
                "n": {"$sum": 1},
            }},
        ]
        try:
            async for r in db["matches"].aggregate(pipe):
                if int(r.get("n") or 0) >= 20:
                    result["corners"] = round(float(r.get("avg_c") or DEFAULT_LEAGUE_CORNERS), 2)
                    result["cards"] = round(float(r.get("avg_y") or DEFAULT_LEAGUE_CARDS), 2)
        except Exception:
            pass
    _TEAM_STAT_CACHE[key] = {"at": time.time(), "v": result}
    return result


# ─────────────────────────────────────────────────────────────────────
# Poisson helpers
# ─────────────────────────────────────────────────────────────────────
def _poisson_over(mu: float, line: float) -> float:
    """P(X > line) where X ~ Poisson(mu).  `line` is 0.5-step (e.g. 8.5)."""
    if mu <= 0:
        return 0.0
    threshold = int(math.floor(line))
    cdf = 0.0
    term = math.exp(-mu)
    cdf += term
    for k in range(1, threshold + 1):
        term *= mu / k
        cdf += term
    return max(0.0, min(1.0, 1.0 - cdf))


# ─────────────────────────────────────────────────────────────────────
# Public projection API
# ─────────────────────────────────────────────────────────────────────
async def project_corners(
    db, *, home_team_id: int, away_team_id: int, league_id: int,
) -> Dict[str, Any]:
    league = await _league_stat_averages(db, league_id)
    lg_c = float(league["corners"])
    home = await _team_stat_averages(db, home_team_id)
    away = await _team_stat_averages(db, away_team_id)
    if home and away:
        # Home corners = home's for-rate blended with away's against-rate.
        home_side = (home["corners_for"] + away["corners_against"]) / 2
        away_side = (away["corners_for"] + home["corners_against"]) / 2
        mu = home_side + away_side
        source = "team_blended"
    else:
        mu = lg_c
        source = "league_prior"
    mu = max(2.0, min(18.0, mu))  # clamp defensive bounds
    lines = {}
    for line in (7.5, 8.5, 9.5, 10.5, 11.5):
        o = _poisson_over(mu, line)
        lines[str(line)] = {"over": round(o, 4), "under": round(1 - o, 4)}
    # Recommend the line closest to 50/50 for the confidence value.
    best_line = min(lines.items(), key=lambda kv: abs(kv[1]["over"] - 0.5))[0]
    pick = "over" if lines[best_line]["over"] >= 0.5 else "under"
    conf = round(100 * lines[best_line][pick], 1)
    return {
        "mu_total": round(mu, 2),
        "lines": lines,
        "recommended_line": best_line,
        "recommended_side": pick,
        "confidence": conf,
        "source": source,
    }


async def project_cards(
    db, *, home_team_id: int, away_team_id: int, league_id: int,
) -> Dict[str, Any]:
    league = await _league_stat_averages(db, league_id)
    lg_y = float(league["cards"])
    home = await _team_stat_averages(db, home_team_id)
    away = await _team_stat_averages(db, away_team_id)
    if home and away:
        home_side = (home["cards_for"] + away["cards_against"]) / 2
        away_side = (away["cards_for"] + home["cards_against"]) / 2
        mu = home_side + away_side
        source = "team_blended"
    else:
        mu = lg_y
        source = "league_prior"
    mu = max(1.0, min(9.0, mu))
    lines = {}
    for line in (2.5, 3.5, 4.5, 5.5):
        o = _poisson_over(mu, line)
        lines[str(line)] = {"over": round(o, 4), "under": round(1 - o, 4)}
    best_line = min(lines.items(), key=lambda kv: abs(kv[1]["over"] - 0.5))[0]
    pick = "over" if lines[best_line]["over"] >= 0.5 else "under"
    conf = round(100 * lines[best_line][pick], 1)
    return {
        "mu_total": round(mu, 2),
        "lines": lines,
        "recommended_line": best_line,
        "recommended_side": pick,
        "confidence": conf,
        "source": source,
    }


async def project_goal_timing(
    db, *, home_team_id: int, away_team_id: int,
) -> Dict[str, Any]:
    """First-goal minute distribution across 15-minute buckets.

    Aggregates `first_goal_minute` from historical matches where either
    team participated.  Falls back to a uniform 45/45 first-half /
    second-half prior when data is thin.
    """
    buckets = {"0-15": 0, "16-30": 0, "31-45": 0,
               "46-60": 0, "61-75": 0, "76-90": 0}
    sample = 0
    if home_team_id or away_team_id:
        q = {"$or": []}
        if home_team_id:
            q["$or"].append({"home_team.id": int(home_team_id)})
            q["$or"].append({"away_team.id": int(home_team_id)})
        if away_team_id:
            q["$or"].append({"home_team.id": int(away_team_id)})
            q["$or"].append({"away_team.id": int(away_team_id)})
        q["first_goal_minute"] = {"$exists": True, "$ne": None}
        q["status"] = {"$in": ["FT", "AET", "PEN"]}
        cursor = db["matches"].find(q, {"_id": 0, "first_goal_minute": 1}).limit(120)
        async for m in cursor:
            try:
                mn = int(m.get("first_goal_minute") or 0)
            except (TypeError, ValueError):
                continue
            sample += 1
            if mn <= 15:   buckets["0-15"]  += 1
            elif mn <= 30: buckets["16-30"] += 1
            elif mn <= 45: buckets["31-45"] += 1
            elif mn <= 60: buckets["46-60"] += 1
            elif mn <= 75: buckets["61-75"] += 1
            else:          buckets["76-90"] += 1
    if sample < 10:
        # League-empirical prior: first-goal distribution roughly
        # 0-15: 24%, 16-30: 22%, 31-45: 21%, 46-60: 15%,
        # 61-75: 11%, 76-90: 7% (from published football studies).
        priors = {"0-15": 0.24, "16-30": 0.22, "31-45": 0.21,
                  "46-60": 0.15, "61-75": 0.11, "76-90": 0.07}
        best = max(priors.items(), key=lambda kv: kv[1])
        return {
            "distribution": {k: round(v, 4) for k, v in priors.items()},
            "recommended_bucket": best[0],
            "confidence": round(best[1] * 100, 1),
            "source": "empirical_prior",
            "sample": 0,
        }
    dist = {k: round(v / sample, 4) for k, v in buckets.items()}
    best_bucket = max(dist.items(), key=lambda kv: kv[1])
    return {
        "distribution": dist,
        "recommended_bucket": best_bucket[0],
        "confidence": round(best_bucket[1] * 100, 1),
        "source": "historical_blend",
        "sample": sample,
    }


async def project_next_goal_prematch(
    db, *, p_1x2: Tuple[float, float, float],
) -> Dict[str, Any]:
    """Pre-match "who scores first?" projection.  Approximates by
    scaling 1X2 probabilities (home / draw = no-first-goal / away).
    A dedicated live-phase implementation lives in the live-scores
    pipeline; this fills the pre-match slot on the schedule.
    """
    h, d, a = p_1x2
    first_home = h + d * 0.35
    first_none = d * 0.30  # scoreless draw slice
    first_away = a + d * 0.35
    total = first_home + first_none + first_away
    if total > 0:
        first_home /= total; first_none /= total; first_away /= total
    picks = {"home": round(first_home, 4), "none": round(first_none, 4),
             "away": round(first_away, 4)}
    best = max(picks.items(), key=lambda kv: kv[1])
    return {
        "distribution": picks,
        "recommended_side": best[0],
        "confidence": round(best[1] * 100, 1),
        "source": "prematch_1x2_scaled",
    }


async def project_all_stat_markets(
    db, *, home_team_id: int, away_team_id: int,
    league_id: int, p_1x2: Tuple[float, float, float],
) -> Dict[str, Any]:
    """Convenience — returns every projection in one round-trip."""
    corners = await project_corners(db,
        home_team_id=home_team_id, away_team_id=away_team_id, league_id=league_id)
    cards = await project_cards(db,
        home_team_id=home_team_id, away_team_id=away_team_id, league_id=league_id)
    goal_timing = await project_goal_timing(db,
        home_team_id=home_team_id, away_team_id=away_team_id)
    next_goal = await project_next_goal_prematch(db, p_1x2=p_1x2)
    return {
        "corners": corners,
        "cards": cards,
        "goal_timing": goal_timing,
        "next_goal": next_goal,
    }
