"""
Iter 249 · Phase A — Dynamic team ELO ratings, persisted in MongoDB.

Fixes the Iter 248 audit finding that every team's ELO was permanently
1500 in memory (never updated, never persisted).  With this module,
ratings live in the `team_ratings` collection and are updated after
each settled fixture using the standard chess-derived Elo formula with
a goal-difference multiplier (Silver / FiveThirtyEight style):

    K_effective = K * ln(GD + 1) * ((2.2) / (elo_diff * 0.001 + 2.2))
    expected_home = 1 / (1 + 10^((elo_away - elo_home - HOME_ADV) / 400))
    delta = K_effective * (result - expected_home)

Config
------
    ELO_BASE          = 1500        # league-agnostic default for a new team
    ELO_K             = 20          # base K-factor (moderate volatility)
    ELO_HOME_ADV      = 55          # ~55 elo points equivalent to 55/400 => +14% win rate
    ELO_MIN, ELO_MAX  = 1200, 2200  # sanity clamps

Mongo schema  (collection `team_ratings`)
-----------------------------------------
    {
      "_id":         ObjectId,
      "team_id":     int,               # API-Sports team id (primary key)
      "team_name":   str,
      "league_id":   int | null,        # for future league-specific ratings
      "elo":         float,             # current rating
      "matches":     int,               # count of settled matches used
      "last_update": datetime (UTC),
      "history":     [ {date, elo, delta} ]  # last 20 changes for auditing
    }
"""
from __future__ import annotations

import logging
import math
from datetime import datetime, timezone
from typing import Dict, List, Optional, Tuple

logger = logging.getLogger("dynamic_ratings")

ELO_BASE = 1500.0
ELO_K = 20.0
ELO_HOME_ADV = 55.0
ELO_MIN = 1200.0
ELO_MAX = 2200.0
HISTORY_LIMIT = 20


def expected_score(elo_home: float, elo_away: float) -> float:
    """Standard Elo expected score for the home team, factoring in home advantage."""
    diff = (elo_away - elo_home - ELO_HOME_ADV) / 400.0
    return 1.0 / (1.0 + 10.0 ** diff)


def _result_from_goals(home_goals: int, away_goals: int) -> float:
    if home_goals > away_goals:
        return 1.0
    if home_goals < away_goals:
        return 0.0
    return 0.5


def _gd_multiplier(home_goals: int, away_goals: int, elo_diff: float) -> float:
    """
    FiveThirtyEight-style goal-difference K multiplier — bigger wins
    swing rating more, but the multiplier is dampened when a strong
    favourite crushes a weak opponent (they were expected to).
    """
    gd = abs(home_goals - away_goals)
    if gd <= 1:
        return 1.0
    return math.log(gd + 1) * (2.2 / (abs(elo_diff) * 0.001 + 2.2))


class TeamRatingStore:
    """
    MongoDB-backed store for team Elo ratings.  All methods are async
    because the platform uses Motor.

    Usage:
        store = TeamRatingStore(db)
        elo_home = await store.get(team_id_home)
        elo_away = await store.get(team_id_away)
        await store.apply_result(
            home_team_id=..., home_team_name="...",
            away_team_id=..., away_team_name="...",
            home_goals=2, away_goals=1,
            league_id=39,
            fixture_id=1234,
            match_date=datetime(...),
        )
    """

    def __init__(self, db):
        self.db = db
        self.col = db["team_ratings"]

    # ─── Reads ───────────────────────────────────────────────────
    async def get(self, team_id: int) -> float:
        doc = await self.col.find_one({"team_id": int(team_id)})
        if not doc:
            return ELO_BASE
        return float(doc.get("elo", ELO_BASE))

    async def get_pair(self, home_id: int, away_id: int) -> Tuple[float, float]:
        cursor = self.col.find({"team_id": {"$in": [int(home_id), int(away_id)]}})
        elos: Dict[int, float] = {}
        async for doc in cursor:
            elos[int(doc["team_id"])] = float(doc.get("elo", ELO_BASE))
        return (
            elos.get(int(home_id), ELO_BASE),
            elos.get(int(away_id), ELO_BASE),
        )

    async def top_n(self, league_id: Optional[int] = None, limit: int = 25) -> List[Dict]:
        q = {"league_id": int(league_id)} if league_id is not None else {}
        cursor = self.col.find(q).sort("elo", -1).limit(limit)
        out = []
        async for doc in cursor:
            out.append({
                "team_id": doc.get("team_id"),
                "team_name": doc.get("team_name"),
                "elo": round(float(doc.get("elo", ELO_BASE)), 1),
                "matches": int(doc.get("matches", 0)),
            })
        return out

    # ─── Writes ──────────────────────────────────────────────────
    async def apply_result(
        self,
        *,
        home_team_id: int,
        home_team_name: str,
        away_team_id: int,
        away_team_name: str,
        home_goals: int,
        away_goals: int,
        league_id: Optional[int] = None,
        fixture_id: Optional[int] = None,
        match_date: Optional[datetime] = None,
    ) -> Dict:
        """
        Update home + away ratings after a settled result.
        Idempotent by (fixture_id) — replays don't double-count.
        Returns the delta applied to the home team (away gets -delta).
        """
        if match_date is None:
            match_date = datetime.now(timezone.utc)

        # Idempotency: skip if this fixture was already processed
        if fixture_id is not None:
            already = await self.col.find_one(
                {"history.fixture_id": int(fixture_id)},
                projection={"_id": 1},
            )
            if already:
                logger.debug("[elo] fixture %s already applied, skipping", fixture_id)
                return {"skipped": True}

        elo_home, elo_away = await self.get_pair(home_team_id, away_team_id)
        expected_h = expected_score(elo_home, elo_away)
        result = _result_from_goals(home_goals, away_goals)
        mult = _gd_multiplier(home_goals, away_goals, elo_home - elo_away)
        k_eff = ELO_K * mult
        delta = k_eff * (result - expected_h)

        new_home = max(ELO_MIN, min(ELO_MAX, elo_home + delta))
        new_away = max(ELO_MIN, min(ELO_MAX, elo_away - delta))

        hist_entry_home = {
            "date": match_date,
            "fixture_id": int(fixture_id) if fixture_id is not None else None,
            "opp_id": int(away_team_id),
            "elo_before": round(elo_home, 1),
            "elo_after": round(new_home, 1),
            "delta": round(delta, 2),
            "result": "W" if result == 1.0 else ("D" if result == 0.5 else "L"),
            "score": f"{home_goals}-{away_goals}",
        }
        hist_entry_away = {**hist_entry_home}
        hist_entry_away["opp_id"] = int(home_team_id)
        hist_entry_away["elo_before"] = round(elo_away, 1)
        hist_entry_away["elo_after"] = round(new_away, 1)
        hist_entry_away["delta"] = round(-delta, 2)
        hist_entry_away["result"] = "L" if result == 1.0 else ("D" if result == 0.5 else "W")

        # Upsert home
        await self.col.update_one(
            {"team_id": int(home_team_id)},
            {
                "$set": {
                    "team_name": home_team_name,
                    "league_id": int(league_id) if league_id is not None else None,
                    "elo": new_home,
                    "last_update": match_date,
                },
                "$inc": {"matches": 1},
                "$push": {"history": {"$each": [hist_entry_home], "$slice": -HISTORY_LIMIT}},
            },
            upsert=True,
        )
        # Upsert away
        await self.col.update_one(
            {"team_id": int(away_team_id)},
            {
                "$set": {
                    "team_name": away_team_name,
                    "league_id": int(league_id) if league_id is not None else None,
                    "elo": new_away,
                    "last_update": match_date,
                },
                "$inc": {"matches": 1},
                "$push": {"history": {"$each": [hist_entry_away], "$slice": -HISTORY_LIMIT}},
            },
            upsert=True,
        )

        logger.info(
            "[elo] %s (%.1f→%.1f, %+.2f) vs %s (%.1f→%.1f, %+.2f) — %d-%d",
            home_team_name, elo_home, new_home, delta,
            away_team_name, elo_away, new_away, -delta,
            home_goals, away_goals,
        )
        return {
            "home_before": elo_home, "home_after": new_home,
            "away_before": elo_away, "away_after": new_away,
            "delta": delta,
        }

    async def backfill_from_matches(self, matches_iter, *, limit: int = 5000) -> Dict:
        """
        Bulk-hydrate ratings by replaying a sequence of settled matches
        in chronological order.  `matches_iter` is any async iterator
        yielding dicts with the schema expected by `apply_result`.
        """
        applied = 0
        skipped = 0
        async for m in matches_iter:
            if applied >= limit:
                break
            res = await self.apply_result(**m)
            if res.get("skipped"):
                skipped += 1
            else:
                applied += 1
        return {"applied": applied, "skipped": skipped}
