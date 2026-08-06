"""
Iter 274 — GOLD Fixture Market Grades.

Every game on the GOLD schedule (all leagues, no Betway filter) is compiled
into a `gold_fixture_grades` doc holding ALL gradable market picks from the
20-layer ensemble (~19 markets per fixture).  A per-minute settle pass grades
each market against final scores / post-match stats, powering the complete
GOLD Accuracy Tracker.
"""
from __future__ import annotations

import asyncio
import logging
import os
import re
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional

import requests

from full_market_predictor import predict_all_markets, flatten_gold_to_schedule_markets
from accuracy_tracker import _evaluate_prediction, _fetch_fixture_stats, API_BASE_URL

logger = logging.getLogger(__name__)

COLLECTION = "gold_fixture_grades"
_PREDICT_CONCURRENCY = 10
_MAX_FIXTURES_PER_DAY = 600
_MAX_FETCH_ATTEMPTS = 5

NON_GRADABLE = {
    "Comeback", "Confidence Score", "Value Bet Score",
    "First-half Goals", "Second-half Goals",
}
STATS_MARKETS = {"Corners", "Cards"}
EVENTS_MARKETS = {"First Team to Score", "Next Goal", "Goal Timing"}


def market_category(mt: str) -> str:
    m = (mt or "").strip()
    if m in ("1X2", "DNB"):
        return "main"
    if m == "Double Chance":
        return "double_chance"
    if m == "BTTS":
        return "btts"
    if m == "HT/FT":
        return "specials"
    if m.startswith("HT ") or "halftime" in m.lower() or "half time" in m.lower():
        return "halftime"
    if m.startswith("Over/Under") or m in ("Team Goals", "Clean Sheet"):
        return "goals"
    return "specials"


async def _ensure_indexes(db):
    try:
        await db[COLLECTION].create_index("fixture_id", unique=True)
        await db[COLLECTION].create_index("date")
        await db[COLLECTION].create_index([("all_settled", 1), ("kickoff", 1)])
    except Exception as e:
        logger.debug("[gold-grades] index ensure failed: %s", e)


# ── Compile ────────────────────────────────────────────────────────────

async def _compile_one(db, m: Dict[str, Any], sem: asyncio.Semaphore) -> Optional[Dict[str, Any]]:
    async with sem:
        try:
            fid = int(m.get("fixture_id"))
            home = m.get("home_team") or {}
            away = m.get("away_team") or {}
            league = m.get("league") or {}
            hid = int(home.get("id") or 0)
            aid = int(away.get("id") or 0)
            lid = int(league.get("id") or 0)
            if not (fid and hid and aid):
                return None
            pred = await predict_all_markets(
                db, fid, lid, hid, aid,
                referee=(m.get("referee") or m.get("ctx_referee_id")),
                kickoff_iso=(m.get("date") or m.get("kickoff")),
            )
            rows = []
            for r in flatten_gold_to_schedule_markets(pred):
                mt = r.get("market_type") or ""
                if r.get("informational") or mt in NON_GRADABLE:
                    continue
                rows.append({
                    "market_type": mt,
                    "prediction": r.get("prediction"),
                    "confidence": r.get("confidence"),
                    "category": market_category(mt),
                    "outcome": "pending",
                })
            if not rows:
                return None
            return {
                "fixture_id": fid,
                "date": (m.get("date") or "")[:10],
                "kickoff": m.get("date"),
                "home": home.get("name"),
                "away": away.get("name"),
                "home_id": hid,
                "away_id": aid,
                "league_id": lid,
                "league_name": league.get("name"),
                "country": league.get("country"),
                "status": m.get("status"),
                "engine": "full_market_ensemble_v1",
                "compiled_at": datetime.now(timezone.utc).isoformat(),
                "markets": rows,
                "all_settled": False,
            }
        except Exception as e:
            logger.debug("[gold-grades] compile failed fid=%s err=%s", m.get("fixture_id"), e)
            return None


async def compile_fixture_grades(db, date_str: Optional[str] = None, force: bool = False) -> Dict[str, Any]:
    """Compile ALL-market grade docs for every schedule fixture of a day.
    Idempotent — fixtures already compiled are skipped unless `force`."""
    if not date_str:
        date_str = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    await _ensure_indexes(db)
    day_start = datetime.strptime(date_str, "%Y-%m-%d").replace(tzinfo=timezone.utc)
    day_end = day_start + timedelta(days=1)
    cursor = db["matches"].find(
        {"date": {"$gte": day_start.isoformat(), "$lt": day_end.isoformat()},
         "league.id": {"$exists": True}},
        {"fixture_id": 1, "home_team": 1, "away_team": 1, "league": 1,
         "date": 1, "status": 1, "referee": 1, "ctx_referee_id": 1},
    ).limit(_MAX_FIXTURES_PER_DAY)
    fixtures = [m async for m in cursor if m.get("fixture_id")]

    existing: set = set()
    if not force and fixtures:
        ids = [int(m["fixture_id"]) for m in fixtures]
        async for d in db[COLLECTION].find({"fixture_id": {"$in": ids}}, {"fixture_id": 1}):
            existing.add(int(d["fixture_id"]))
    todo = [m for m in fixtures if force or int(m["fixture_id"]) not in existing]
    logger.info("[gold-grades] %s: %d fixtures, %d to compile", date_str, len(fixtures), len(todo))

    sem = asyncio.Semaphore(_PREDICT_CONCURRENCY)
    docs = await asyncio.gather(*[_compile_one(db, m, sem) for m in todo])
    compiled = 0
    for doc in docs:
        if not doc:
            continue
        await db[COLLECTION].update_one(
            {"fixture_id": doc["fixture_id"]}, {"$set": doc}, upsert=True)
        compiled += 1
    return {"date": date_str, "fixtures": len(fixtures),
            "already_compiled": len(existing), "compiled": compiled}


# ── Settle ─────────────────────────────────────────────────────────────

def _fetch_goal_events_sides(api_key: str, fixture_id: int) -> Optional[List[Dict[str, Any]]]:
    """Goal events with the scoring team id, sorted by minute."""
    if not api_key:
        return None
    try:
        r = requests.get(
            f"{API_BASE_URL}/fixtures/events",
            headers={"x-apisports-key": api_key},
            params={"fixture": fixture_id},
            timeout=15,
        )
        if r.status_code != 200:
            return None
        goals = []
        for ev in r.json().get("response") or []:
            if (ev.get("type") or "").lower() != "goal":
                continue
            tb = ev.get("time") or {}
            try:
                minute = int(tb.get("elapsed") or 0) + int(tb.get("extra") or 0)
            except Exception:
                continue
            goals.append({"minute": minute, "team_id": (ev.get("team") or {}).get("id")})
        goals.sort(key=lambda g: g["minute"])
        return goals
    except Exception as e:
        logger.debug("[gold-grades] events fetch failed fid=%s: %s", fixture_id, e)
        return None


def _status_gate(m: Dict[str, Any], kickoff: Optional[str]) -> Optional[str]:
    """Return a terminal/pending outcome from match status, or None if gradable."""
    status = (m.get("status") or "").upper()
    if status in {"CANC", "ABD", "WO"}:
        return "cancelled"
    if status in {"PST", "SUSP"}:
        return "postponed"
    if status not in {"FT", "AET", "PEN", "AWD"}:
        if status in {"NS", "TBD", ""} and kickoff:
            try:
                ko = datetime.fromisoformat(str(kickoff).replace("Z", "+00:00"))
                if ko.tzinfo is None:
                    ko = ko.replace(tzinfo=timezone.utc)
                if (datetime.now(timezone.utc) - ko).total_seconds() > 6 * 3600:
                    return "postponed"
            except Exception:
                pass
        return "pending"
    return None


def _grade_row(row: Dict[str, Any], doc: Dict[str, Any], m: Dict[str, Any],
               stats: Optional[Dict], events: Optional[List[Dict]]) -> str:
    gate = _status_gate(m, doc.get("kickoff") or m.get("date"))
    if gate:
        return gate
    gh, ga = m.get("goals_home"), m.get("goals_away")
    if gh is None or ga is None:
        return "pending"
    gh, ga = int(gh), int(ga)
    mt = row.get("market_type") or ""
    pred = (row.get("prediction") or "").lower()

    if mt in ("First Team to Score", "Next Goal"):
        if "no goal" in pred:
            return "hit" if gh + ga == 0 else "miss"
        if gh + ga == 0:
            return "miss"
        if events is None:
            return "pending"  # awaiting events fetch
        if not events:
            return "void"
        first = events[0]
        side = "home" if first.get("team_id") == doc.get("home_id") else \
               "away" if first.get("team_id") == doc.get("away_id") else None
        if side is None:
            return "void"
        if "home" in pred:
            return "hit" if side == "home" else "miss"
        if "away" in pred:
            return "hit" if side == "away" else "miss"
        return "void"

    if mt == "Goal Timing":
        if gh + ga == 0:
            return "miss"
        minute = m.get("first_goal_minute")
        if minute is None and events:
            minute = events[0].get("minute")
        if minute is None:
            return "pending" if events is None else "void"
        mm = re.search(r"(\d+)\s*-\s*(\d+)", pred)
        if not mm:
            return "void"
        lo, hi = int(mm.group(1)), int(mm.group(2))
        minute = int(minute)
        if hi >= 90 and minute > 90:
            return "hit"
        return "hit" if lo <= minute <= hi else "miss"

    if mt in STATS_MARKETS and stats is None:
        return "pending"  # awaiting stats fetch

    ht_h, ht_a = m.get("ht_home"), m.get("ht_away")
    try:
        result = _evaluate_prediction(
            {"market_type": mt, "prediction": row.get("prediction")},
            gh, ga,
            ht_home=int(ht_h) if ht_h is not None else None,
            ht_away=int(ht_a) if ht_a is not None else None,
            stats=stats or None,
        )
    except Exception as e:
        logger.debug("[gold-grades] grade failed mt=%s: %s", mt, e)
        return "pending"
    if result is None:
        return "void"
    return "hit" if result else "miss"


async def settle_fixture_grades(db, max_docs: int = 400,
                                max_stat_fetches: int = 20) -> Dict[str, Any]:
    """Grade all pending markets on kicked-off fixtures."""
    now_iso = datetime.now(timezone.utc).isoformat()
    docs = [d async for d in db[COLLECTION].find(
        {"all_settled": {"$ne": True}, "kickoff": {"$lte": now_iso}},
    ).limit(max_docs)]
    if not docs:
        return {"settled_docs": 0, "graded_rows": 0}

    fids = [int(d["fixture_id"]) for d in docs]
    matches: Dict[int, Dict[str, Any]] = {}
    cursor = db["matches"].find(
        {"fixture_id": {"$in": fids}},
        {"fixture_id": 1, "status": 1, "goals_home": 1, "goals_away": 1,
         "ht_home": 1, "ht_away": 1, "date": 1, "fixture_stats": 1,
         "first_goal_minute": 1},
    )
    async for m in cursor:
        matches[int(m["fixture_id"])] = m

    api_key = os.environ.get("RAPIDAPI_KEY") or os.environ.get("API_FOOTBALL_KEY")
    fetch_budget = max_stat_fetches
    settled_docs = 0
    graded_rows = 0

    for doc in docs:
        m = matches.get(int(doc["fixture_id"]))
        if not m:
            continue
        finished = (m.get("status") or "").upper() in {"FT", "AET", "PEN", "AWD"}
        pending_rows = [r for r in doc.get("markets") or [] if r.get("outcome") == "pending"]
        if not pending_rows:
            continue
        pending_mts = {r.get("market_type") for r in pending_rows}

        # Post-match stats (Corners / Cards)
        stats = doc.get("post_stats")
        if stats is None:
            fs = m.get("fixture_stats") or {}
            if fs.get("corners") is not None or fs.get("total_cards") is not None:
                stats = {"corners": fs.get("corners"), "total_cards": fs.get("total_cards")}
        if (stats is None and finished and pending_mts & STATS_MARKETS
                and api_key and fetch_budget > 0):
            fetch_budget -= 1
            stats = await asyncio.to_thread(_fetch_fixture_stats, api_key, int(doc["fixture_id"]))
            if stats is None:
                attempts = int(doc.get("stats_attempts") or 0) + 1
                doc["stats_attempts"] = attempts
                if attempts >= _MAX_FETCH_ATTEMPTS:
                    stats = {}  # permanently unavailable → rows grade void
                    doc["post_stats"] = stats
            else:
                doc["post_stats"] = stats

        # Goal events with sides (First Team to Score / Next Goal / Goal Timing)
        events = doc.get("goal_events")
        if (events is None and finished and pending_mts & EVENTS_MARKETS
                and api_key and fetch_budget > 0):
            # Skip fetch when the score alone already settles the rows
            gh, ga = m.get("goals_home"), m.get("goals_away")
            needs_events = not (gh is not None and ga is not None and int(gh) + int(ga) == 0)
            if needs_events:
                fetch_budget -= 1
                events = await asyncio.to_thread(
                    _fetch_goal_events_sides, api_key, int(doc["fixture_id"]))
                if events is None:
                    attempts = int(doc.get("events_attempts") or 0) + 1
                    doc["events_attempts"] = attempts
                    if attempts >= _MAX_FETCH_ATTEMPTS:
                        events = []
                        doc["goal_events"] = events
                else:
                    doc["goal_events"] = events

        changes = 0
        for r in doc.get("markets") or []:
            if r.get("outcome") != "pending":
                continue
            new = _grade_row(r, doc, m, stats, events)
            if new != "pending":
                r["outcome"] = new
                r["settled_at"] = datetime.now(timezone.utc).isoformat()
                changes += 1
        if changes == 0 and doc.get("status") == m.get("status") \
                and "stats_attempts" not in doc and "events_attempts" not in doc:
            continue
        doc["status"] = m.get("status")
        doc["goals_home"] = m.get("goals_home")
        doc["goals_away"] = m.get("goals_away")
        doc["all_settled"] = not any(
            r.get("outcome") == "pending" for r in doc.get("markets") or [])
        update = {k: v for k, v in doc.items() if k != "_id"}
        await db[COLLECTION].update_one({"fixture_id": doc["fixture_id"]}, {"$set": update})
        settled_docs += 1
        graded_rows += changes

    return {"settled_docs": settled_docs, "graded_rows": graded_rows,
            "scanned": len(docs)}
