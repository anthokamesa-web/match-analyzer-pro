"""
Iter 254 — Stats density hydrator for GOLD Layers 4/6/7/8.

Batch-fetches `/fixtures/statistics` and `/fixtures/lineups` for recently
settled fixtures and populates:

  - `fixture_statistics` (per-team totals)  → L4 Shot Intel + L6 Defensive
  - `matches.referee` + `matches.venue.city` backfill via `/fixtures?id=X`
  - Formation info stored on match doc                → L8 Tactical

Cron-friendly:
  - `hydrate_recent_settled(db, api_key, hours_back=48, limit=25)`
  - respects API-Sports rate limits (300 req/day free / 150k/day mega)
  - idempotent: skips fixtures already hydrated
  - all hydrations are best-effort; per-fixture errors don't block batch

Runs at 30-minute intervals via the cron loop.
"""
from __future__ import annotations

import logging
import os
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional

import httpx

logger = logging.getLogger("stats_density_hydrator")

APISPORTS_BASE = "https://v3.football.api-sports.io"


def _api_key() -> Optional[str]:
    return os.environ.get("RAPIDAPI_KEY")


def _headers(key: str) -> Dict[str, str]:
    return {
        "x-rapidapi-key": key,
        "x-rapidapi-host": "v3.football.api-sports.io",
    }


def _num(v: Any) -> Optional[float]:
    """Coerce API-Sports stat values (may be str '52%' or int)."""
    if v is None:
        return None
    if isinstance(v, (int, float)):
        return float(v)
    s = str(v).strip().rstrip("%")
    try:
        return float(s)
    except ValueError:
        return None


async def _fetch_statistics(client: httpx.AsyncClient, fixture_id: int, key: str) -> List[Dict]:
    """Fetch team-level statistics for a settled fixture."""
    try:
        resp = await client.get(
            f"{APISPORTS_BASE}/fixtures/statistics",
            params={"fixture": fixture_id},
            headers=_headers(key),
            timeout=15.0,
        )
        return resp.json().get("response") or []
    except Exception as e:
        logger.debug("stats fetch fail fx=%s: %s", fixture_id, e)
        return []


async def _fetch_lineups(client: httpx.AsyncClient, fixture_id: int, key: str) -> List[Dict]:
    try:
        resp = await client.get(
            f"{APISPORTS_BASE}/fixtures/lineups",
            params={"fixture": fixture_id},
            headers=_headers(key),
            timeout=15.0,
        )
        return resp.json().get("response") or []
    except Exception as e:
        logger.debug("lineups fetch fail fx=%s: %s", fixture_id, e)
        return []


async def _fetch_fixture_meta(client: httpx.AsyncClient, fixture_id: int, key: str) -> Optional[Dict]:
    """Get referee + venue detail from the fixture endpoint."""
    try:
        resp = await client.get(
            f"{APISPORTS_BASE}/fixtures",
            params={"id": fixture_id},
            headers=_headers(key),
            timeout=15.0,
        )
        rows = resp.json().get("response") or []
        return rows[0] if rows else None
    except Exception as e:
        logger.debug("meta fetch fail fx=%s: %s", fixture_id, e)
        return None


def _extract_team_stats(team_stats: Dict) -> Dict[str, Any]:
    """Extract a normalized stats dict from an API-Sports team_stats row."""
    stats_list = team_stats.get("statistics") or []
    out: Dict[str, Any] = {}
    key_map = {
        "shots on goal": "shots_on_target",
        "shots off goal": "shots_off_target",
        "total shots": "shots",
        "blocked shots": "shots_blocked",
        "shots insidebox": "shots_inside_box",
        "shots outsidebox": "shots_outside_box",
        "fouls": "fouls",
        "corner kicks": "corners",
        "offsides": "offsides",
        "ball possession": "possession",
        "yellow cards": "yellow_cards",
        "red cards": "red_cards",
        "goalkeeper saves": "gk_saves",
        "total passes": "passes_total",
        "passes accurate": "passes_accurate",
        "passes %": "passing_accuracy",
        "expected_goals": "xg",
    }
    for s in stats_list:
        raw_type = str(s.get("type") or "").lower().strip()
        norm = key_map.get(raw_type)
        if not norm:
            continue
        v = _num(s.get("value"))
        if v is not None:
            out[norm] = v
    return out


async def hydrate_one_fixture(db, fixture_id: int, api_key: str,
                                client: Optional[httpx.AsyncClient] = None) -> Dict:
    """Hydrate a single settled fixture. Idempotent."""
    close_client = False
    if client is None:
        client = httpx.AsyncClient()
        close_client = True
    try:
        # 1) Idempotency check
        existing = await db["fixture_statistics"].count_documents({"fixture_id": int(fixture_id)})
        if existing >= 2:
            return {"fixture_id": fixture_id, "status": "already_hydrated"}

        match = await db["matches"].find_one({"fixture_id": int(fixture_id)})
        if not match:
            return {"fixture_id": fixture_id, "status": "no_match_doc"}

        home_team_id = int((match.get("home_team") or {}).get("id") or 0)
        away_team_id = int((match.get("away_team") or {}).get("id") or 0)
        league_id = int((match.get("league") or {}).get("id") or 0)
        match_date = match.get("date")

        # 2) Fetch stats
        stats_rows = await _fetch_statistics(client, fixture_id, api_key)
        written_stats = 0
        for row in stats_rows:
            team = row.get("team") or {}
            tid = int(team.get("id") or 0)
            if not tid:
                continue
            extracted = _extract_team_stats(row)
            if not extracted:
                continue
            doc = {
                "fixture_id": int(fixture_id),
                "team_id": tid,
                "team_name": team.get("name"),
                "league_id": league_id,
                "date": match_date,
                "hydrated_at": datetime.now(timezone.utc),
                **extracted,
            }
            await db["fixture_statistics"].update_one(
                {"fixture_id": int(fixture_id), "team_id": tid},
                {"$set": doc},
                upsert=True,
            )
            written_stats += 1

        # 3) Fetch lineups → formation on match doc
        lineups = await _fetch_lineups(client, fixture_id, api_key)
        formations: Dict[int, str] = {}
        for row in lineups:
            team = row.get("team") or {}
            tid = int(team.get("id") or 0)
            formation = row.get("formation")
            if tid and formation:
                formations[tid] = formation
        if formations:
            update: Dict[str, Any] = {}
            if home_team_id in formations:
                update["home_formation"] = formations[home_team_id]
            if away_team_id in formations:
                update["away_formation"] = formations[away_team_id]
            if update:
                await db["matches"].update_one(
                    {"fixture_id": int(fixture_id)}, {"$set": update}
                )

        # 4) Backfill referee + venue city (only if missing)
        if not match.get("referee") or not (match.get("venue_city")):
            meta = await _fetch_fixture_meta(client, fixture_id, api_key)
            if meta:
                fx = meta.get("fixture") or {}
                referee = fx.get("referee")
                venue = fx.get("venue") or {}
                city = venue.get("city")
                update: Dict[str, Any] = {}
                if referee and not match.get("referee"):
                    update["referee"] = referee
                if city and not match.get("venue_city"):
                    update["venue_city"] = city
                if update:
                    await db["matches"].update_one(
                        {"fixture_id": int(fixture_id)}, {"$set": update}
                    )

        # 5) BetsAPI parallel fallback — Iter 254.
        # When B365_TOKEN has an active plan, this fills gaps that
        # API-Sports missed (referee for lower-tier leagues, historical
        # weather). Currently returns silently on PERMISSION_DENIED.
        try:
            still_missing_ref = not (await db["matches"].find_one(
                {"fixture_id": int(fixture_id)}, {"referee": 1}
            ) or {}).get("referee")
            if still_missing_ref:
                await _betsapi_fallback_referee(db, fixture_id, match)
        except Exception as e:
            logger.debug("betsapi-fallback fx=%s: %s", fixture_id, e)

        return {
            "fixture_id": fixture_id,
            "stats_teams_written": written_stats,
            "formations_written": len(formations),
            "status": "ok" if written_stats > 0 else "no_stats_available",
        }
    finally:
        if close_client:
            await client.aclose()


async def _betsapi_fallback_referee(db, fixture_id: int, match_doc: Dict) -> None:
    """Best-effort referee backfill via BetsAPI event details.

    BetsAPI's `/v1/bet365/event?event_id=X` endpoint returns a referee
    field for many major-league events. Only activates when B365_TOKEN
    has permissions (currently PERMISSION_DENIED — degrades to no-op).
    """
    token = os.environ.get("B365_TOKEN")
    if not token:
        return
    home = (match_doc.get("home_team") or {}).get("name")
    away = (match_doc.get("away_team") or {}).get("name")
    if not (home and away):
        return
    async with httpx.AsyncClient(timeout=8.0) as c:
        try:
            # Search upcoming/history events by team name pair
            resp = await c.get(
                "https://api.b365api.com/v3/events/search",
                params={"sport_id": 1, "token": token, "home": home, "away": away},
            )
            j = resp.json()
            if j.get("success") != 1:
                return  # PERMISSION_DENIED or similar
            events = j.get("results") or []
            for ev in events[:5]:
                ref = (ev.get("extra") or {}).get("referee")
                if ref:
                    await db["matches"].update_one(
                        {"fixture_id": int(fixture_id)},
                        {"$set": {"referee": ref, "referee_source": "betsapi"}},
                    )
                    return
        except Exception:
            return


async def hydrate_recent_settled(
    db,
    api_key: Optional[str] = None,
    hours_back: int = 48,
    limit: int = 25,
) -> Dict:
    """Iterate over fixtures settled in the last `hours_back` hours that
    don't yet have fixture_statistics entries, and hydrate them.
    Rate-limited to `limit` fixtures per invocation.
    """
    key = api_key or _api_key()
    if not key:
        return {"status": "no_api_key"}

    cutoff = datetime.now(timezone.utc) - timedelta(hours=hours_back)
    cutoff_iso = cutoff.isoformat()

    # Find candidates: settled matches without stats yet
    candidate_pipeline = [
        {"$match": {
            "status": {"$in": ["FT", "AET", "PEN"]},
            "date": {"$gte": cutoff_iso},
        }},
        {"$lookup": {
            "from": "fixture_statistics",
            "localField": "fixture_id",
            "foreignField": "fixture_id",
            "as": "stats",
        }},
        {"$match": {"stats": {"$size": 0}}},
        {"$sort": {"date": -1}},
        {"$limit": int(limit)},
        {"$project": {"fixture_id": 1}},
    ]
    fx_ids: List[int] = []
    async for doc in db["matches"].aggregate(candidate_pipeline):
        fx = doc.get("fixture_id")
        if fx:
            fx_ids.append(int(fx))

    if not fx_ids:
        return {"status": "nothing_to_hydrate", "checked_since": cutoff_iso}

    results: List[Dict] = []
    async with httpx.AsyncClient() as client:
        for fx in fx_ids:
            r = await hydrate_one_fixture(db, fx, key, client=client)
            results.append(r)

    ok = sum(1 for r in results if r.get("status") == "ok")
    return {
        "status": "done",
        "checked_since": cutoff_iso,
        "attempted": len(fx_ids),
        "succeeded": ok,
        "sample_results": results[:5],
    }
