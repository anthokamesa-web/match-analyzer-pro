"""
Iter 270 — Phase A-D Data-Ingestion Backfill.

The Phases A/B/C/D consumers were shipped fully wired, but the audit
showed the underlying Mongo collections were empty:

    * `db.matches.referee`             — 0.3% of fixtures
    * `db.matches.fixture_stats.*`     — 0.0%
    * `db.matches.first_goal_minute`   — 0.0%
    * `db.injuries`                    — empty collection

This module runs the ingestion writes that turn the pipes into a real
feed.  Every backfill call:

    1. Selects settled matches in the requested window (default: last 90d).
    2. Fetches `/fixtures/statistics` and `/fixtures/events` per fixture,
       respecting API-Sports rate limits (10 req/s soft cap).
    3. Writes back:
         - `fixture_stats.corners`         (int)
         - `fixture_stats.home_corners`    (int)
         - `fixture_stats.away_corners`    (int)
         - `fixture_stats.home_cards`      (int, yellow+red home side)
         - `fixture_stats.away_cards`      (int)
         - `fixture_stats.total_cards`     (int)
         - `first_goal_minute`             (int)
         - `referee`                       (str, populated by /fixtures if missing)
    4. Records completion in `db.data_ingest_marker` so the next run
       skips already-processed fixtures.

Exposed as an async background job so the admin can trigger a manual
sweep from the UI, and scheduled nightly via cron.
"""
from __future__ import annotations

import asyncio
import logging
import os
from datetime import datetime, timezone, timedelta
from typing import Any, Dict, List, Optional

import httpx

logger = logging.getLogger(__name__)

API_BASE_URL = "https://v3.football.api-sports.io"
COLLECTION_MARKER = "data_ingest_marker"


async def _fetch(
    url: str, params: Dict[str, Any], api_key: str,
    client: Optional["httpx.AsyncClient"] = None, timeout: float = 15.0,
) -> Optional[Dict[str, Any]]:
    """Ticket 340196 -- a backfill run makes ~3 calls per fixture across
    up to `limit` fixtures (hundreds of requests). This used to open a
    brand new httpx.AsyncClient (fresh connection pool, fresh TCP/TLS
    handshake, fresh DNS lookup) for every single call -- under
    concurrency that is a connection storm that can starve anyio's
    resolver/connector, which showed up as multi-second main-event-loop
    stalls (observed: a 29.84s stall with `anyio...connect_tcp` as a
    live task) right as this job ran, dropping /health and the
    companion websocket RPC the customer's Autopilot depends on.
    Callers now pass one shared client for the whole run so the
    connection pool is reused; a one-off caller with no client still
    works via the owned-client fallback below.
    """
    owns_client = client is None
    try:
        if owns_client:
            client = httpx.AsyncClient(timeout=timeout)
        r = await client.get(url, params=params, headers={"x-apisports-key": api_key})
        if r.status_code != 200:
            logger.debug("[ingest] %s %s → %s", url, params, r.status_code)
            return None
        return r.json()
    except Exception as e:
        logger.debug("[ingest] %s failed: %s", url, e)
        return None
    finally:
        if owns_client and client is not None:
            await client.aclose()


def _stats_from_response(resp: Optional[Dict[str, Any]], home_id: int, away_id: int) -> Optional[Dict[str, int]]:
    if not resp:
        return None
    blocks = resp.get("response") or []
    if not blocks:
        return None
    home_c = away_c = home_y = away_y = home_r = away_r = 0
    for team_block in blocks:
        tid = int((team_block.get("team") or {}).get("id") or 0)
        for s in team_block.get("statistics") or []:
            t = (s.get("type") or "").lower()
            v = s.get("value")
            try:
                n = int(v) if isinstance(v, (int, float)) else int(str(v).strip().rstrip("%") or 0)
            except Exception:
                n = 0
            if t == "corner kicks":
                if tid == home_id: home_c += n
                elif tid == away_id: away_c += n
            elif t == "yellow cards":
                if tid == home_id: home_y += n
                elif tid == away_id: away_y += n
            elif t == "red cards":
                if tid == home_id: home_r += n
                elif tid == away_id: away_r += n
    return {
        "home_corners": home_c, "away_corners": away_c,
        "corners": home_c + away_c,
        "home_cards": home_y + home_r,
        "away_cards": away_y + away_r,
        "total_cards": home_y + home_r + away_y + away_r,
    }


def _first_goal_minute_from_events(resp: Optional[Dict[str, Any]]) -> Optional[int]:
    if not resp:
        return None
    events = resp.get("response") or []
    minutes = []
    for ev in events:
        if (ev.get("type") or "").lower() != "goal":
            continue
        # Skip missed penalties / cancelled goals which API-Sports flags.
        detail = (ev.get("detail") or "").lower()
        if "missed" in detail or "cancelled" in detail:
            continue
        t = ev.get("time") or {}
        try:
            m = int(t.get("elapsed") or 0) + int(t.get("extra") or 0)
        except Exception:
            continue
        if m > 0:
            minutes.append(m)
    return min(minutes) if minutes else None


def _referee_from_fixture_meta(resp: Optional[Dict[str, Any]]) -> Optional[str]:
    if not resp:
        return None
    arr = resp.get("response") or []
    if not arr:
        return None
    fx = arr[0].get("fixture") or {}
    ref = fx.get("referee")
    if ref and isinstance(ref, str) and len(ref.strip()) >= 3:
        return ref.strip()
    return None


async def _process_one(client, api_key: str, m: Dict[str, Any]) -> Dict[str, Any]:
    fid = int(m.get("fixture_id"))
    hid = int((m.get("home_team") or {}).get("id") or 0)
    aid = int((m.get("away_team") or {}).get("id") or 0)
    updates: Dict[str, Any] = {}
    # /fixtures/statistics
    if not m.get("fixture_stats"):
        r = await _fetch(f"{API_BASE_URL}/fixtures/statistics", {"fixture": fid}, api_key, client=client)
        stats = _stats_from_response(r, hid, aid)
        if stats:
            updates["fixture_stats"] = stats
    # /fixtures/events (first goal minute)
    if m.get("first_goal_minute") is None:
        r = await _fetch(f"{API_BASE_URL}/fixtures/events", {"fixture": fid}, api_key, client=client)
        fgm = _first_goal_minute_from_events(r)
        if fgm is not None:
            updates["first_goal_minute"] = fgm
    # /fixtures (referee) — only when missing
    if not m.get("referee"):
        r = await _fetch(f"{API_BASE_URL}/fixtures", {"id": fid}, api_key, client=client)
        ref = _referee_from_fixture_meta(r)
        if ref:
            updates["referee"] = ref
    return {"fid": fid, "updates": updates}


async def run_stats_backfill(
    db, *, api_key: Optional[str] = None,
    days: int = 90, limit: int = 400, concurrency: int = 4,
) -> Dict[str, Any]:
    """Backfill fixture_stats + first_goal_minute + referee for recent
    settled matches lacking those signals.

    Bounded by `limit` to protect API-Sports rate limits.  Returns the
    run summary.
    """
    api_key = api_key or os.environ.get("RAPIDAPI_KEY") or os.environ.get("API_FOOTBALL_KEY")
    if not api_key:
        return {"error": "no_api_key"}
    now = datetime.now(timezone.utc)
    cutoff = (now - timedelta(days=days)).isoformat()
    query = {
        "status": {"$in": ["FT", "AET", "PEN"]},
        "date": {"$gte": cutoff},
        "$or": [
            {"fixture_stats": {"$exists": False}},
            {"first_goal_minute": {"$exists": False}},
            {"referee": {"$exists": False}},
            {"referee": {"$in": [None, "", False]}},
        ],
    }
    cursor = db["matches"].find(
        query,
        {"_id": 0, "fixture_id": 1, "home_team.id": 1, "away_team.id": 1,
         "fixture_stats": 1, "first_goal_minute": 1, "referee": 1},
    ).sort("date", -1).limit(int(limit))
    targets: List[Dict[str, Any]] = []
    async for m in cursor:
        if not int(m.get("fixture_id") or 0):
            continue
        targets.append(m)
    if not targets:
        return {"scanned": 0, "written": 0, "note": "nothing to backfill"}

    sem = asyncio.Semaphore(concurrency)
    written = 0
    stats_written = 0
    fgm_written = 0
    ref_written = 0

    async def _one(m, client):
        nonlocal written, stats_written, fgm_written, ref_written
        async with sem:
            try:
                out = await _process_one(client, api_key, m)
                upd = out.get("updates") or {}
                if not upd:
                    return
                await db["matches"].update_one(
                    {"fixture_id": int(m["fixture_id"])},
                    {"$set": upd},
                )
                written += 1
                if "fixture_stats" in upd: stats_written += 1
                if "first_goal_minute" in upd: fgm_written += 1
                if "referee" in upd: ref_written += 1
            except Exception as e:
                logger.debug("[ingest] fid=%s failed: %s", m.get("fixture_id"), e)

    # One shared client for the whole run -- see _fetch's docstring
    # (ticket 340196): a fresh client per request was a connection
    # storm that stalled the main event loop.
    async with httpx.AsyncClient(timeout=15.0, limits=httpx.Limits(
        max_connections=concurrency, max_keepalive_connections=concurrency,
    )) as shared_client:
        await asyncio.gather(
            *[_one(m, shared_client) for m in targets], return_exceptions=True,
        )

    marker = {
        "job": "stats_backfill",
        "ran_at": now.isoformat(),
        "days": days, "limit": limit,
        "scanned": len(targets),
        "written": written,
        "stats_written": stats_written,
        "fgm_written": fgm_written,
        "ref_written": ref_written,
    }
    await db[COLLECTION_MARKER].insert_one(dict(marker))
    return marker


# ─────────────────────────────────────────────────────────────────────
# Injuries backfill — populates `db.injuries` per team over the last
# 30 days so Layer 13 has something to consume.
# ─────────────────────────────────────────────────────────────────────
async def run_injuries_backfill(
    db, *, api_key: Optional[str] = None,
    days_ahead: int = 7, limit: int = 200,
) -> Dict[str, Any]:
    api_key = api_key or os.environ.get("RAPIDAPI_KEY") or os.environ.get("API_FOOTBALL_KEY")
    if not api_key:
        return {"error": "no_api_key"}
    now = datetime.now(timezone.utc)
    horizon = (now + timedelta(days=days_ahead)).isoformat()
    cursor = db["matches"].find(
        {"status": {"$in": ["NS", "TBD"]},
         "date": {"$lt": horizon}},
        {"_id": 0, "fixture_id": 1, "home_team.id": 1, "away_team.id": 1, "league.id": 1, "league.season": 1},
    ).limit(int(limit))
    written = 0
    async for m in cursor:
        fid = int(m.get("fixture_id") or 0)
        if not fid:
            continue
        r = await _fetch(f"{API_BASE_URL}/injuries", {"fixture": fid}, api_key)
        if not r:
            continue
        rows = r.get("response") or []
        if not rows:
            continue
        for row in rows:
            row["fetched_at"] = now.isoformat()
            row["fixture"] = {"id": fid}
            try:
                await db["injuries"].update_one(
                    {"fixture.id": fid,
                     "team.id": int((row.get("team") or {}).get("id") or 0),
                     "player.id": int((row.get("player") or {}).get("id") or 0)},
                    {"$set": row},
                    upsert=True,
                )
                written += 1
            except Exception:
                pass
    marker = {
        "job": "injuries_backfill",
        "ran_at": now.isoformat(),
        "written": written,
    }
    await db[COLLECTION_MARKER].insert_one(dict(marker))
    return marker
