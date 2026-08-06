"""Iter 145x — Halftime league + team reputation engine.

Computes from `db.matches` (settled fixtures with `ht_home`/`ht_away`):

  - Per-league:
      * `ht_btts_rate`   — share where both teams scored in 1H
      * `ht_over_05_rate` — share where any goal was scored in 1H
      * `ht_over_15_rate` — share where ≥2 goals were scored in 1H
      * `ht_goals_per_match` — average HT total goals
  - Per-team (home / away split):
      * `ht_scored_pct`    — % of matches the team scored in 1H
      * `ht_conceded_pct`  — % of matches the team conceded in 1H

Results are cached for 6 hours in `db.halftime_reputation_cache`.
Laplace smoothing (α=2 prior matches at 0.5 base rate) protects against
small-sample noise — a freshly-promoted league with 4 finished fixtures
won't get a "100% HT BTTS" reputation from a single hot streak.
"""
from __future__ import annotations

import logging
from datetime import datetime, timezone, timedelta
from typing import Any, Dict, List, Optional, Tuple

logger = logging.getLogger(__name__)

CACHE_KEY = "ht_reputation_v1"
CACHE_TTL_S = 6 * 3600

# Laplace smoothing — α prior trials at base rate 0.5.
ALPHA = 2.0
BASE_RATE = 0.5


def _smoothed(rate_numer: int, denom: int) -> float:
    return (rate_numer + ALPHA * BASE_RATE) / (denom + ALPHA)


async def compute_ht_reputation(db, *, force: bool = False) -> Dict[str, Any]:
    """Build the league + team HT reputation tables.

    Returns a dict {leagues: {lid: {...}}, teams: {tid: {...}},
    n_matches, computed_at}.
    """
    if not force:
        cached = await db.halftime_reputation_cache.find_one(
            {"key": CACHE_KEY}, {"_id": 0},
        )
        if cached:
            try:
                computed = datetime.fromisoformat(cached.get("computed_at") or "")
                if (datetime.now(timezone.utc) - computed).total_seconds() < CACHE_TTL_S:
                    return cached
            except Exception:
                pass

    leagues: Dict[int, Dict[str, int]] = {}
    teams: Dict[int, Dict[str, int]] = {}

    n_total = 0
    cursor = db.matches.find(
        {
            "status": "FT",
            "ht_home": {"$ne": None},
            "ht_away": {"$ne": None},
        },
        {
            "_id": 0,
            "league.id": 1, "league.name": 1, "league.country": 1,
            "home_team.id": 1, "home_team.name": 1,
            "away_team.id": 1, "away_team.name": 1,
            "ht_home": 1, "ht_away": 1,
        },
    )

    async for m in cursor:
        ht_h = m.get("ht_home")
        ht_a = m.get("ht_away")
        if ht_h is None or ht_a is None:
            continue
        n_total += 1
        ht_total = int(ht_h) + int(ht_a)
        ht_btts = 1 if (int(ht_h) >= 1 and int(ht_a) >= 1) else 0
        ht_o05 = 1 if ht_total >= 1 else 0
        ht_o15 = 1 if ht_total >= 2 else 0

        lid = ((m.get("league") or {}).get("id"))
        if lid:
            ld = leagues.setdefault(int(lid), {
                "league_name": (m.get("league") or {}).get("name"),
                "country": (m.get("league") or {}).get("country"),
                "n": 0, "ht_btts": 0, "ht_o05": 0, "ht_o15": 0, "ht_goals_sum": 0,
            })
            ld["n"] += 1
            ld["ht_btts"] += ht_btts
            ld["ht_o05"] += ht_o05
            ld["ht_o15"] += ht_o15
            ld["ht_goals_sum"] += ht_total

        for role, score_for, score_against in (
            ("home_team", int(ht_h), int(ht_a)),
            ("away_team", int(ht_a), int(ht_h)),
        ):
            tid = (m.get(role) or {}).get("id")
            if not tid:
                continue
            td = teams.setdefault(int(tid), {
                "team_name": (m.get(role) or {}).get("name"),
                "n": 0, "ht_scored": 0, "ht_conceded": 0,
            })
            td["n"] += 1
            if score_for >= 1:
                td["ht_scored"] += 1
            if score_against >= 1:
                td["ht_conceded"] += 1

    # Project to smoothed rates.
    league_rep: Dict[str, Dict[str, Any]] = {}
    for lid, ld in leagues.items():
        n = ld["n"]
        league_rep[str(lid)] = {
            "league_name": ld["league_name"],
            "country": ld["country"],
            "n": n,
            "ht_btts_rate":     round(_smoothed(ld["ht_btts"], n), 4),
            "ht_over_05_rate":  round(_smoothed(ld["ht_o05"], n), 4),
            "ht_over_15_rate":  round(_smoothed(ld["ht_o15"], n), 4),
            "ht_goals_per_match": round(ld["ht_goals_sum"] / max(n, 1), 3),
        }

    team_rep: Dict[str, Dict[str, Any]] = {}
    for tid, td in teams.items():
        n = td["n"]
        team_rep[str(tid)] = {
            "team_name": td["team_name"],
            "n": n,
            "ht_scored_rate":   round(_smoothed(td["ht_scored"], n), 4),
            "ht_conceded_rate": round(_smoothed(td["ht_conceded"], n), 4),
        }

    out = {
        "key": CACHE_KEY,
        "leagues": league_rep,
        "teams": team_rep,
        "n_matches": n_total,
        "computed_at": datetime.now(timezone.utc).isoformat(),
    }
    try:
        await db.halftime_reputation_cache.update_one(
            {"key": CACHE_KEY}, {"$set": out}, upsert=True,
        )
    except Exception as e:
        logger.debug("[ht-rep] cache persist failed: %s", e)
    logger.info("[ht-rep] computed: leagues=%d teams=%d matches=%d", len(league_rep), len(team_rep), n_total)
    return out


def league_alignment(market: str, prediction: str, ht_rep: Dict[str, Any], league_id: Optional[int]) -> Tuple[float, str]:
    """Return (alignment_factor, reason_text) — how strongly the league's
    HT goal pattern supports the picked market/prediction.

    Factor ∈ [0.5, 1.5] applied multiplicatively to the model confidence.
    Reason text is shown in the UI as the "intelligence note".
    """
    if not league_id:
        return 1.0, ""
    lr = (ht_rep.get("leagues") or {}).get(str(int(league_id)))
    if not lr:
        return 1.0, ""

    mt = (market or "").lower()
    pred = (prediction or "").lower()

    def _factor_from_rate(rate: float, want_high: bool) -> Tuple[float, str]:
        # Map rate → [0.7, 1.3] centred on 0.5.
        center = 0.5
        delta = (rate - center) if want_high else (center - rate)
        f = max(0.7, min(1.3, 1.0 + 1.2 * delta))
        return f, f"League HT pattern: {round(rate*100)}% historical hit rate"

    if "btts" in mt:
        rate = lr["ht_btts_rate"]
        return _factor_from_rate(rate, want_high=pred.startswith("yes"))
    if "over" in mt or pred.startswith("over"):
        if "1.5" in (market + " " + prediction):
            rate = lr["ht_over_15_rate"]
        else:
            rate = lr["ht_over_05_rate"]
        return _factor_from_rate(rate, want_high=True)
    if "under" in mt or pred.startswith("under"):
        if "1.5" in (market + " " + prediction):
            rate = lr["ht_over_15_rate"]
        else:
            rate = lr["ht_over_05_rate"]
        return _factor_from_rate(rate, want_high=False)
    return 1.0, ""


def team_alignment(
    market: str, prediction: str,
    ht_rep: Dict[str, Any],
    home_team_id: Optional[int], away_team_id: Optional[int],
) -> Tuple[float, str]:
    """Same idea but for the pair of teams."""
    if not home_team_id or not away_team_id:
        return 1.0, ""
    th = (ht_rep.get("teams") or {}).get(str(int(home_team_id)))
    ta = (ht_rep.get("teams") or {}).get(str(int(away_team_id)))
    if not th or not ta:
        return 1.0, ""

    mt = (market or "").lower()
    pred = (prediction or "").lower()

    # Probability that AT LEAST one team scores in 1H using the
    # complement of "neither scored", treating sides as independent.
    p_home_scores = th["ht_scored_rate"]
    p_away_scores = ta["ht_scored_rate"]
    p_at_least_one = 1.0 - (1.0 - p_home_scores) * (1.0 - p_away_scores)
    p_both_score = p_home_scores * p_away_scores

    def _factor(prob: float, want_high: bool) -> Tuple[float, str]:
        center = 0.5
        delta = (prob - center) if want_high else (center - prob)
        f = max(0.75, min(1.25, 1.0 + 0.9 * delta))
        pct = round(prob * 100)
        return f, f"Team prior: {pct}% probability"

    if "btts" in mt:
        return _factor(p_both_score, want_high=pred.startswith("yes"))
    if "over 0.5" in (mt + " " + pred):
        return _factor(p_at_least_one, want_high=True)
    if "under 0.5" in (mt + " " + pred):
        return _factor(p_at_least_one, want_high=False)
    return 1.0, ""
