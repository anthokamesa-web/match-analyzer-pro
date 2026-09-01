"""Iter 60 — Team form backfill via API-Sports.

When `db.matches` has a thin sample (< 5 settled) for a team, this
module fetches the team's recent 15 fixtures directly from API-Sports
`/fixtures?team={id}&last=15` and persists them into `db.matches` so
every downstream engine (classic, Quantum, /gold, team_scope_form,
h2h_engine) gets a proper form window on the next call.

Also runs in parallel with the existing `deep_analyzer.analyze_team_form`
so we hit both API-Sports endpoints simultaneously (fixtures + stats)
rather than sequentially — the user asked for parallel API use to
"avoid poor data and no data cases".
"""
from __future__ import annotations

import asyncio
import logging
import os
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

import requests

logger = logging.getLogger(__name__)

API_SPORTS_KEY = os.environ.get("RAPIDAPI_KEY") or os.environ.get("API_SPORTS_KEY")
API_SPORTS_URL = "https://v3.football.api-sports.io"


def _fetch_fixtures_last(team_id: int, last: int = 15) -> List[Dict[str, Any]]:
    if not API_SPORTS_KEY:
        return []
    try:
        r = requests.get(
            f"{API_SPORTS_URL}/fixtures",
            headers={"x-apisports-key": API_SPORTS_KEY},
            params={"team": int(team_id), "last": int(last)}, timeout=12,
        )
        if r.status_code != 200:
            return []
        return (r.json() or {}).get("response") or []
    except Exception as e:
        logger.debug("api-sports fixtures last err team=%s: %s", team_id, e)
        return []


def _normalise_fixture(fx: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """Convert an API-Sports fixture dict into the shape used by
    `db.matches` (subset of fields needed for form + h2h)."""
    try:
        fixture = fx.get("fixture") or {}
        teams = fx.get("teams") or {}
        goals = fx.get("goals") or {}
        score = fx.get("score") or {}
        league = fx.get("league") or {}
        status = ((fixture.get("status") or {}).get("short") or "").upper()
        if not fixture.get("id") or not teams.get("home") or not teams.get("away"):
            return None
        return {
            "fixture_id": int(fixture["id"]),
            "date": fixture.get("date"),
            "status": status,
            "venue": (fixture.get("venue") or {}).get("name"),
            "league": {
                "id": league.get("id"),
                "name": league.get("name"),
                "country": league.get("country"),
                "season": league.get("season"),
                "type": league.get("type"),
            },
            "home_team": {"id": (teams.get("home") or {}).get("id"),
                          "name": (teams.get("home") or {}).get("name")},
            "away_team": {"id": (teams.get("away") or {}).get("id"),
                          "name": (teams.get("away") or {}).get("name")},
            "goals_home": goals.get("home"),
            "goals_away": goals.get("away"),
            "score": score,
            "ht_home": (score.get("halftime") or {}).get("home"),
            "ht_away": (score.get("halftime") or {}).get("away"),
            "_backfilled_at": datetime.now(timezone.utc).isoformat(),
        }
    except Exception:
        return None


async def backfill_team_history(db, team_id: int, *, min_needed: int = 5,
                                  last: int = 15) -> Dict[str, Any]:
    """If the team has < `min_needed` settled matches in `db.matches`,
    fetch their last `last` fixtures from API-Sports and upsert them.
    Returns {backfilled: int, already_had: int, source: str}.
    """
    if not team_id:
        return {"backfilled": 0, "already_had": 0, "source": "invalid_team"}
    try:
        already = await db["matches"].count_documents({
            "$or": [{"home_team.id": int(team_id)}, {"away_team.id": int(team_id)}],
            "status": {"$in": ["FT", "AET", "PEN"]},
        })
    except Exception:
        already = 0
    if already >= min_needed:
        return {"backfilled": 0, "already_had": already, "source": "cache_ok"}

    loop = asyncio.get_event_loop()
    rows = await loop.run_in_executor(None, _fetch_fixtures_last, int(team_id), int(last))
    if not rows:
        return {"backfilled": 0, "already_had": already, "source": "api_unavailable"}

    inserted = 0
    for fx in rows:
        norm = _normalise_fixture(fx)
        if not norm:
            continue
        if norm["status"] not in ("FT", "AET", "PEN"):
            continue  # only settled matches carry form signal
        try:
            r = await db["matches"].update_one(
                {"fixture_id": norm["fixture_id"]},
                {"$setOnInsert": norm},
                upsert=True,
            )
            if r.upserted_id:
                inserted += 1
        except Exception:
            continue
    return {"backfilled": inserted, "already_had": already, "source": "api-sports"}


async def backfill_both_teams(db, home_id: Optional[int], away_id: Optional[int],
                                *, min_needed: int = 5) -> Dict[str, Any]:
    """Run backfill for both teams in parallel (user requested "use both
    APIs in parallel to avoid poor data cases")."""
    home_task = backfill_team_history(db, int(home_id), min_needed=min_needed) if home_id else None
    away_task = backfill_team_history(db, int(away_id), min_needed=min_needed) if away_id else None
    tasks = [t for t in (home_task, away_task) if t]
    if not tasks:
        return {"home": None, "away": None}
    results = await asyncio.gather(*tasks, return_exceptions=True)
    def _safe(r): return r if isinstance(r, dict) else {"error": str(r)}
    return {
        "home": _safe(results[0]) if home_task else None,
        "away": _safe(results[1] if len(results) > 1 else results[0]) if away_task else None,
    }
