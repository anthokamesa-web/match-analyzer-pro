"""
quantum_elo_persistence.py — the writer for ``db.quantum_elo_ratings``.

The Quantum predictor reads this collection but no one was writing to it,
so every team defaulted to 1500 Elo, home-field-advantage dominated, and
the engine called every match a home win.  This module fixes that by:

  • ``seed_ratings_from_history`` — one-shot rebuild from settled matches
    in ``db.matches`` (walks oldest → newest, applies
    ``quantum_engine.elo.update_ratings`` with league-tier K-factor).
  • ``update_ratings_after_match`` — incremental update after a match
    settles (called from the settle pipeline).
  • ``get_ratings_bulk`` — fetch many ratings in one round trip so the
    predictor doesn't miss one side's rating.

Document shape:
    { _id: ObjectId,
      team_id: int,
      team_name: str,
      rating: float,
      league_id: Optional[int],       # most recent league the team played in
      last_match_date: str,           # ISO
      matches_played: int,
      updated_at: str }
Unique index on ``team_id``.
"""
from __future__ import annotations

import logging
from datetime import datetime, timezone, timedelta
from typing import Any, Dict, Iterable, List, Optional

from quantum_engine.elo import (
    DEFAULT_RATING, update_ratings as _elo_update,
)

logger = logging.getLogger(__name__)

COLLECTION = "quantum_elo_ratings"
_INDEX_CREATED = False

# Rough league-tier classification — hit by _tier_for_league.
# Top-tier leagues get full K-factor; everything else gets throttled so
# a surprise 4-0 in a Serie D group doesn't swing a Premier League team
# that just happens to share a rating cluster.
_TOP_LEAGUE_IDS = {39, 140, 61, 78, 135, 2, 3, 848, 73}    # EPL, La Liga, Ligue 1, Bundesliga, Serie A, UCL, UEL, UECL, Copa
_SECOND_LEAGUE_IDS = {40, 141, 62, 79, 136, 71, 94, 88, 203}  # Championship, Segunda, Ligue 2, 2.Bundesliga, Serie B, Brasileirão, Portuguese Primera, Eredivisie, Süper Lig


def _tier_for_league(league_id: Optional[int]) -> str:
    if league_id is None:
        return "mid"
    try:
        lid = int(league_id)
    except Exception:
        return "mid"
    if lid in _TOP_LEAGUE_IDS:
        return "top"
    if lid in _SECOND_LEAGUE_IDS:
        return "second"
    # Rough slug: any numeric id under 500 is usually a confederation
    # competition; above tends to be lower-tier domestic.
    if lid < 500:
        return "mid"
    return "lower"


async def ensure_indexes(db) -> None:
    global _INDEX_CREATED
    if _INDEX_CREATED:
        return
    try:
        await db[COLLECTION].create_index("team_id", unique=True, name="team_id_unique")
        _INDEX_CREATED = True
    except Exception as e:
        logger.debug(f"[elo-persist] ensure_indexes skipped: {e}")


# ---------------------------------------------------------------------
# Readers
# ---------------------------------------------------------------------
async def get_ratings_bulk(db, team_ids: Iterable[int]) -> Dict[int, float]:
    """Return ``{team_id: rating}`` for every id we have persisted.
    Missing ids are simply absent from the output — caller decides the
    fallback (defaulting to 1500 is the pre-fix behaviour).
    """
    ids = [int(t) for t in team_ids if t is not None]
    if not ids:
        return {}
    out: Dict[int, float] = {}
    try:
        cursor = db[COLLECTION].find(
            {"team_id": {"$in": ids}},
            {"_id": 0, "team_id": 1, "rating": 1},
        )
        async for row in cursor:
            tid = row.get("team_id")
            rt = row.get("rating")
            if tid is not None and rt is not None:
                out[int(tid)] = float(rt)
    except Exception as e:
        logger.warning(f"[elo-persist] get_ratings_bulk failed: {e}")
    return out


async def get_rating_rows(db, team_ids: Iterable[int]) -> Dict[int, Dict[str, Any]]:
    """Richer bulk fetch that also returns ``matches_played`` so the
    predictor can scale home-field advantage by rating confidence.
    """
    ids = [int(t) for t in team_ids if t is not None]
    if not ids:
        return {}
    out: Dict[int, Dict[str, Any]] = {}
    try:
        cursor = db[COLLECTION].find(
            {"team_id": {"$in": ids}},
            {"_id": 0, "team_id": 1, "rating": 1, "matches_played": 1},
        )
        async for row in cursor:
            tid = row.get("team_id")
            if tid is None:
                continue
            out[int(tid)] = {
                "rating": float(row.get("rating") or DEFAULT_RATING),
                "matches_played": int(row.get("matches_played") or 0),
            }
    except Exception as e:
        logger.warning(f"[elo-persist] get_rating_rows failed: {e}")
    return out


async def get_rating_count(db) -> int:
    try:
        return await db[COLLECTION].estimated_document_count()
    except Exception:
        return 0


# ---------------------------------------------------------------------
# Writers
# ---------------------------------------------------------------------
def _sync_aggregate_elo(
    matches: List[Dict],
    initial_rating: float = DEFAULT_RATING,
) -> Dict[int, Dict[str, Any]]:
    """Pure-sync Elo walker — safe for ``asyncio.to_thread``.  Takes a
    chronologically-ordered list of finished matches and returns a map
    of ``{team_id: {rating, team_name, league_id, last_match_date,
    matches_played}}``.  Used by both the seeder and incremental path.
    """
    state: Dict[int, Dict[str, Any]] = {}
    for m in matches:
        try:
            ht = m.get("home_team") or {}
            at = m.get("away_team") or {}
            hid = int(ht.get("id"))
            aid = int(at.get("id"))
            hg = int(m.get("goals_home"))
            ag = int(m.get("goals_away"))
        except Exception:
            continue
        hname = ht.get("name") or ""
        aname = at.get("name") or ""
        lg = m.get("league") or {}
        try:
            lgid = int(lg.get("id")) if isinstance(lg, dict) else None
        except Exception:
            lgid = None
        tier = _tier_for_league(lgid)
        date = m.get("date") or m.get("timestamp") or ""

        home_state = state.setdefault(hid, {
            "rating": initial_rating, "team_name": hname,
            "league_id": lgid, "last_match_date": date,
            "matches_played": 0,
        })
        away_state = state.setdefault(aid, {
            "rating": initial_rating, "team_name": aname,
            "league_id": lgid, "last_match_date": date,
            "matches_played": 0,
        })
        new_h, new_a = _elo_update(
            home_state["rating"], away_state["rating"],
            hg, ag, tier=tier,
        )
        home_state["rating"] = new_h
        away_state["rating"] = new_a
        home_state["matches_played"] += 1
        away_state["matches_played"] += 1
        if hname and not home_state.get("team_name"):
            home_state["team_name"] = hname
        if aname and not away_state.get("team_name"):
            away_state["team_name"] = aname
        if lgid is not None:
            home_state["league_id"] = lgid
            away_state["league_id"] = lgid
        if date:
            home_state["last_match_date"] = date
            away_state["last_match_date"] = date
    return state


async def seed_ratings_from_history(
    db, *, lookback_days: int = 365, limit: int = 50000,
) -> Dict[str, Any]:
    """One-shot: wipe ``quantum_elo_ratings`` and rebuild from the last
    ``lookback_days`` of finished matches.  Elo walker runs in a worker
    thread so the main event loop stays responsive.
    """
    import asyncio
    import time as _t
    t0 = _t.time()

    await ensure_indexes(db)
    cutoff = (datetime.now(timezone.utc) - timedelta(days=lookback_days)).isoformat()
    cursor = db.matches.find(
        {
            "status": "FT",
            "date": {"$gte": cutoff},
            "goals_home": {"$ne": None},
            "goals_away": {"$ne": None},
        },
        {
            "_id": 0, "date": 1, "home_team": 1, "away_team": 1,
            "goals_home": 1, "goals_away": 1, "league": 1,
        },
    ).sort("date", 1).limit(limit)
    matches: List[Dict] = [m async for m in cursor]
    fetch_ms = int((_t.time() - t0) * 1000)
    if not matches:
        logger.warning(f"[elo-persist] seed: no finished matches in last {lookback_days}d")
        return {"teams": 0, "matches": 0, "fetch_ms": fetch_ms}

    logger.info(
        f"[elo-persist] seed: walking {len(matches)} matches in worker thread"
    )
    agg_t0 = _t.time()
    state = await asyncio.to_thread(_sync_aggregate_elo, matches, DEFAULT_RATING)
    agg_ms = int((_t.time() - agg_t0) * 1000)

    # Bulk upsert — delete-then-insert is OK here, it's a one-shot seed.
    now_iso = datetime.now(timezone.utc).isoformat()
    docs = []
    for tid, s in state.items():
        docs.append({
            "team_id": int(tid),
            "team_name": s.get("team_name") or "",
            "rating": round(float(s["rating"]), 2),
            "league_id": s.get("league_id"),
            "last_match_date": s.get("last_match_date") or "",
            "matches_played": int(s.get("matches_played") or 0),
            "updated_at": now_iso,
        })
    await db[COLLECTION].delete_many({})
    if docs:
        await db[COLLECTION].insert_many(docs)
    total_ms = int((_t.time() - t0) * 1000)
    logger.info(
        f"[elo-persist] seed DONE: {len(docs)} teams, {len(matches)} matches "
        f"(fetch {fetch_ms}ms, aggregate-off-loop {agg_ms}ms, total {total_ms}ms)"
    )
    return {
        "teams": len(docs),
        "matches": len(matches),
        "fetch_ms": fetch_ms,
        "aggregate_off_loop_ms": agg_ms,
        "total_ms": total_ms,
    }


async def update_ratings_after_match(
    db, home_team_id: int, away_team_id: int,
    home_goals: int, away_goals: int,
    league_id: Optional[int] = None,
    home_team_name: str = "", away_team_name: str = "",
    match_date_iso: Optional[str] = None,
) -> Dict[str, float]:
    """Incremental — read, update, upsert.  Called from the settle
    pipeline after a result is graded.  Returns the new ratings.
    """
    await ensure_indexes(db)
    pair = await get_ratings_bulk(db, [home_team_id, away_team_id])
    r_h = pair.get(int(home_team_id), DEFAULT_RATING)
    r_a = pair.get(int(away_team_id), DEFAULT_RATING)
    tier = _tier_for_league(league_id)
    new_h, new_a = _elo_update(r_h, r_a, int(home_goals), int(away_goals), tier=tier)
    now_iso = datetime.now(timezone.utc).isoformat()
    date = match_date_iso or now_iso
    await db[COLLECTION].update_one(
        {"team_id": int(home_team_id)},
        {"$set": {
            "team_id": int(home_team_id),
            "team_name": home_team_name,
            "rating": round(new_h, 2),
            "league_id": league_id,
            "last_match_date": date,
            "updated_at": now_iso,
        },
         "$inc": {"matches_played": 1}},
        upsert=True,
    )
    await db[COLLECTION].update_one(
        {"team_id": int(away_team_id)},
        {"$set": {
            "team_id": int(away_team_id),
            "team_name": away_team_name,
            "rating": round(new_a, 2),
            "league_id": league_id,
            "last_match_date": date,
            "updated_at": now_iso,
        },
         "$inc": {"matches_played": 1}},
        upsert=True,
    )
    return {"home": round(new_h, 2), "away": round(new_a, 2)}


__all__ = [
    "COLLECTION",
    "ensure_indexes",
    "get_ratings_bulk",
    "get_rating_count",
    "seed_ratings_from_history",
    "update_ratings_after_match",
]
