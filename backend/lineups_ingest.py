"""Iter 58 — Lineup ingestion (minimal viable).

Fetches confirmed starting XIs from API-Sports `/fixtures/lineups?fixture=`
and reports a `lineup_quality` score + missing-key-player flags that
feed the existing `algo_hardening.compute_data_quality` + veto pipeline.

Design
------
* On-demand, cache-backed. The dossier + veto callers hit this at
  prediction time; result is cached 30 minutes in `db.lineups_cache`
  so we don't hammer API-Sports for the same fixture.
* Fail-open. If lineups aren't published yet (typical > 60 min before
  kickoff) OR API-Sports is rate-limited, returns `lineup_quality=0.5`
  (neutral prior) with `status="unavailable"` so the caller isn't
  falsely optimistic.
* Missing-key-player detection uses team_statistics season data
  already in db (top scorer / top assister / primary goalkeeper) to
  compare against the published XI. A missing top scorer or GK yields
  a bounded ±5% dampen via `algo_hardening.evaluate_prediction_veto`
  (through a new "key_player_missing" veto rule).

Public API
----------
    async def fetch_lineup(db, fixture_id) → dict
    async def evaluate_lineup_quality(db, fixture_id,
                                       home_team_id, away_team_id) → dict
    KEY_MISSING_DAMPEN_PCT = 0.05   # bounded per-side impact
"""
from __future__ import annotations

import logging
import os
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional

import requests

logger = logging.getLogger(__name__)

API_SPORTS_KEY = os.environ.get("RAPIDAPI_KEY") or os.environ.get("API_SPORTS_KEY")
API_SPORTS_URL = "https://v3.football.api-sports.io"
CACHE_TTL_MIN = 30
KEY_MISSING_DAMPEN_PCT = 0.05


def _api_sports_fetch(endpoint: str, params: Dict[str, Any]) -> Optional[List[Dict[str, Any]]]:
    """Synchronous API-Sports GET.  Returns the `response` list or None
    on any error / rate-limit.  Wrapped in the async layer via a
    thread-executor call to keep the event loop free."""
    if not API_SPORTS_KEY:
        return None
    try:
        r = requests.get(
            f"{API_SPORTS_URL}/{endpoint}",
            headers={"x-apisports-key": API_SPORTS_KEY},
            params=params, timeout=10,
        )
        if r.status_code != 200:
            logger.debug("api-sports %s HTTP %s", endpoint, r.status_code)
            return None
        d = r.json() or {}
        if d.get("errors") and "limit" in str(d.get("errors")).lower():
            logger.warning("api-sports rate limit hit on %s", endpoint)
            return None
        return d.get("response") or []
    except Exception as e:
        logger.debug("api-sports %s error: %s", endpoint, e)
        return None


async def fetch_lineup(db, fixture_id: int) -> Dict[str, Any]:
    """Return the confirmed starting-XI payload for a fixture, cached
    30 min in `db.lineups_cache`.  Shape:
      {status: "ok"|"unavailable"|"error",
       fixture_id, home: {formation, startXI:[{id,name,pos,number}], coach},
       away: same, fetched_at}
    """
    fixture_id = int(fixture_id)
    now = datetime.now(timezone.utc)
    # Cache hit?
    try:
        doc = await db["lineups_cache"].find_one(
            {"fixture_id": fixture_id, "expires_at": {"$gt": now}},
            {"_id": 0, "payload": 1},
        )
        if doc and doc.get("payload"):
            return doc["payload"]
    except Exception:
        pass

    # Fetch fresh — run in default executor so we don't block the loop.
    import asyncio
    loop = asyncio.get_event_loop()
    rows = await loop.run_in_executor(None, _api_sports_fetch, "fixtures/lineups", {"fixture": fixture_id})
    if not rows:
        payload = {"status": "unavailable", "fixture_id": fixture_id, "fetched_at": now.isoformat()}
    else:
        parsed = {"status": "ok", "fixture_id": fixture_id, "fetched_at": now.isoformat()}
        for entry in rows:
            team = entry.get("team") or {}
            side = "home" if len(parsed) == 3 else "away"  # first row = home per API-Sports convention
            parsed[side] = {
                "team_id": team.get("id"),
                "team_name": team.get("name"),
                "formation": entry.get("formation"),
                "coach": (entry.get("coach") or {}).get("name"),
                "startXI": [
                    {
                        "id": (p.get("player") or {}).get("id"),
                        "name": (p.get("player") or {}).get("name"),
                        "number": (p.get("player") or {}).get("number"),
                        "pos": (p.get("player") or {}).get("pos"),
                        "grid": (p.get("player") or {}).get("grid"),
                    }
                    for p in (entry.get("startXI") or [])
                ],
                "substitutes": [
                    {"id": (p.get("player") or {}).get("id"),
                      "name": (p.get("player") or {}).get("name")}
                    for p in (entry.get("substitutes") or [])
                ],
            }
        payload = parsed

    # Persist cache
    try:
        await db["lineups_cache"].update_one(
            {"fixture_id": fixture_id},
            {"$set": {
                "fixture_id": fixture_id,
                "payload": payload,
                "expires_at": now + timedelta(minutes=CACHE_TTL_MIN),
            }},
            upsert=True,
        )
    except Exception:
        pass
    return payload


async def _get_key_players(db, team_id: int, season: Optional[int] = None) -> Dict[str, Any]:
    """Return the team's key attacking players — top scorer + top
    assist provider — for the current season, cached 24h.

    Iter 59 — expanded from the Iter 58 stub. Uses API-Sports
    `players/topscorers` (per league+season) which is expensive, so
    the result is cached per (team_id, season) in `db.key_players_cache`.
    Falls back gracefully to `{}` on error/rate-limit.

    Returned shape:
      {top_scorer: {id, name, goals}, top_assister: {id, name, assists},
       source: "api-sports"|"cache"|"unavailable"}
    """
    if not team_id:
        return {}
    now = datetime.now(timezone.utc)
    # Cache hit?
    try:
        doc = await db["key_players_cache"].find_one(
            {"team_id": int(team_id), "season": season, "expires_at": {"$gt": now}},
            {"_id": 0, "payload": 1},
        )
        if doc and doc.get("payload"):
            payload = doc["payload"]
            payload["source"] = "cache"
            return payload
    except Exception:
        pass

    # Determine season if not passed — infer from primary league of team.
    if not season:
        try:
            row = await db["matches"].find_one(
                {"$or": [{"home_team.id": int(team_id)}, {"away_team.id": int(team_id)}]},
                {"_id": 0, "league": 1},
                sort=[("date", -1)],
            )
            season = int(((row or {}).get("league") or {}).get("season") or 0)
        except Exception:
            season = None
    if not season:
        return {"source": "unavailable", "reason": "no_season"}
    # Resolve league_id similarly.
    league_id = None
    try:
        row = await db["matches"].find_one(
            {"$or": [{"home_team.id": int(team_id)}, {"away_team.id": int(team_id)}]},
            {"_id": 0, "league": 1},
            sort=[("date", -1)],
        )
        league_id = int(((row or {}).get("league") or {}).get("id") or 0) or None
    except Exception:
        pass
    if not league_id:
        return {"source": "unavailable", "reason": "no_league"}

    # Fetch topscorers + topassists in parallel via thread executor.
    import asyncio
    loop = asyncio.get_event_loop()
    scorers, assisters = await asyncio.gather(
        loop.run_in_executor(None, _api_sports_fetch, "players/topscorers",
                              {"league": league_id, "season": season}),
        loop.run_in_executor(None, _api_sports_fetch, "players/topassists",
                              {"league": league_id, "season": season}),
    )
    payload = {"source": "api-sports", "team_id": int(team_id),
               "league_id": league_id, "season": season}

    def _pick_for_team(rows, stat_key):
        """From a topscorers/topassists response, pick the top player
        whose statistics.team.id equals our team_id."""
        for entry in (rows or []):
            player = entry.get("player") or {}
            for st in (entry.get("statistics") or []):
                team = (st.get("team") or {})
                if int(team.get("id") or 0) == int(team_id):
                    goals_or_asts = ((st.get("goals") or {}).get(stat_key) or 0) or 0
                    if goals_or_asts:
                        return {
                            "id": int(player.get("id") or 0),
                            "name": player.get("name") or "",
                            "value": int(goals_or_asts),
                        }
            # Also check when entry-level (older shape).
        return None

    ts = _pick_for_team(scorers or [], "total")
    ta = _pick_for_team(assisters or [], "assists")
    if ts:
        payload["top_scorer"] = ts
    if ta:
        payload["top_assister"] = ta

    # Persist cache (24h)
    try:
        await db["key_players_cache"].update_one(
            {"team_id": int(team_id), "season": season},
            {"$set": {
                "team_id": int(team_id), "season": season,
                "payload": payload,
                "expires_at": now + timedelta(hours=24),
            }},
            upsert=True,
        )
    except Exception:
        pass
    return payload


async def evaluate_lineup_quality(
    db,
    fixture_id: int,
    home_team_id: Optional[int] = None,
    away_team_id: Optional[int] = None,
) -> Dict[str, Any]:
    """Compute a `lineup_quality` score ∈ [0, 1] + missing-key-player
    flags to feed algo_hardening's data-quality + veto path.

    Iter 59 upgrade — now actually detects missing top scorer + top
    assist provider (previously only detected missing GK).

    Grading rubric
    --------------
    * status="unavailable" → 0.5 (neutral prior — lineups not published yet)
    * status="ok" + no key players missing → 1.0
    * status="ok" + one side missing ANY key player (GK/top scorer/top assister) → 0.75
    * status="ok" + BOTH sides missing a key player → 0.55
    * status="error" → 0.4

    Returns:
      {lineup_quality: float, status: str, home_missing: [...], away_missing: [...],
       formation_home: str|None, formation_away: str|None, audit: [str]}
    """
    lineup = await fetch_lineup(db, fixture_id)
    st = lineup.get("status")
    out = {
        "lineup_quality": 0.5,
        "status": st,
        "fixture_id": int(fixture_id),
        "home_missing_key": [],
        "away_missing_key": [],
        "formation_home": None,
        "formation_away": None,
        "audit": [],
    }
    if st != "ok":
        out["audit"].append(f"lineup: status={st} — using neutral prior 0.50")
        return out

    home = lineup.get("home") or {}
    away = lineup.get("away") or {}
    out["formation_home"] = home.get("formation")
    out["formation_away"] = away.get("formation")

    def _extract_player_ids(entry: Dict[str, Any]) -> set:
        return {int(p.get("id")) for p in (entry.get("startXI") or []) if p.get("id")}

    home_xi_ids = _extract_player_ids(home)
    away_xi_ids = _extract_player_ids(away)

    async def _check_side(team_id: Optional[int], xi_ids: set, side_label: str) -> List[str]:
        if not team_id:
            return []
        missing: List[str] = []
        # (a) Goalkeeper (proxy via pos)
        pos_list = [(p.get("pos") or "").upper() for p in (
            lineup.get(side_label, {}).get("startXI") or []
        )]
        if pos_list and "G" not in pos_list:
            missing.append("goalkeeper")
        # (b) Top scorer / top assister — real check via api-sports.
        try:
            kp = await _get_key_players(db, int(team_id))
            ts = kp.get("top_scorer") or {}
            ta = kp.get("top_assister") or {}
            if ts.get("id") and int(ts["id"]) not in xi_ids:
                missing.append(f"top_scorer:{ts.get('name', '?')}({ts.get('value', 0)}g)")
            if (ta.get("id") and int(ta["id"]) not in xi_ids and
                    int(ta.get("id", 0)) != int(ts.get("id", 0))):
                missing.append(f"top_assister:{ta.get('name', '?')}({ta.get('value', 0)}a)")
        except Exception:
            pass
        return missing

    out["home_missing_key"] = await _check_side(home_team_id, home_xi_ids, "home")
    out["away_missing_key"] = await _check_side(away_team_id, away_xi_ids, "away")

    if not out["home_missing_key"] and not out["away_missing_key"]:
        out["lineup_quality"] = 1.0
        out["audit"].append(
            f"lineup: OK, formations home={out['formation_home']} away={out['formation_away']} — quality 1.00"
        )
    elif out["home_missing_key"] and out["away_missing_key"]:
        out["lineup_quality"] = 0.55
        out["audit"].append(
            f"lineup: BOTH sides missing key players "
            f"(home={out['home_missing_key']}, away={out['away_missing_key']}) — quality 0.55"
        )
    else:
        out["lineup_quality"] = 0.75
        missing_side = "home" if out["home_missing_key"] else "away"
        out["audit"].append(
            f"lineup: {missing_side} side missing {out[missing_side + '_missing_key']} — quality 0.75"
        )
    return out
