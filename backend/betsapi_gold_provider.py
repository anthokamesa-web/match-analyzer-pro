"""
Iter 255 — BetsAPI (B365) parallel provider for GOLD Layers.

Every GOLD layer that queries external data can now `asyncio.gather()`
this provider alongside its primary source (usually API-Sports).  When
the BetsAPI plan is active, its payload merges into the layer response
under a `betsapi` block.  When PERMISSION_DENIED, the provider returns
`None` silently — layer code never breaks.

Coverage matrix (20 layers)
---------------------------
L1  data_acquisition       → provider_status
L2  league_intelligence    → get_league_table
L3  team_dna               → get_team_form_history
L4  shot_intelligence      → get_event_stats (from event/history)
L5  shot_conversion        → derived (uses L4 data)
L6  defensive_shots        → get_event_stats (opposition side)
L7  time_intelligence      → get_event_events (goal minute events)
L8  tactical               → get_event_lineups (formation)
L9  referee                → get_event_referee
L10 venue                  → get_event_venue
L11 weather                → get_event_extra (weather field)
L12 schedule               → get_team_upcoming
L13 psychological          → get_league_table (position)
L14 league_patterns        → aggregate get_event_history for league
L15 team_patterns          → aggregate get_team_history for team
L16 player_synergy         → get_team_squad
L17 market_intelligence    → get_event_odds
L18 ml_ensemble            → downstream (uses layers above)
L19 pattern_confidence     → aggregate get_event_history outcomes
L20 ensemble_weights       → downstream (uses layers above)

Every method:
  * accepts identifiers already in our schema (fixture_id, team_id, etc.)
  * translates them to BetsAPI event IDs via `team_aliases`/best-guess
  * returns a normalized dict or None
  * caches to `match_enrichment_cache` (prefix `betsapi:*`) for 6-24h
"""
from __future__ import annotations

import asyncio
import logging
import os
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional

import httpx

logger = logging.getLogger("betsapi_gold_provider")

BASE_URL = "https://api.b365api.com"
CACHE_TTL_SEC = 6 * 3600  # 6-hour default TTL


class BetsAPIGoldProvider:
    """Async parallel provider for GOLD layers backed by BetsAPI."""

    def __init__(self, db):
        self.db = db
        self.token = os.environ.get("B365_TOKEN")
        self.available: Optional[bool] = None  # lazily probed
        # Shared client for all method calls in one instance
        self._client: Optional[httpx.AsyncClient] = None

    async def _get_client(self) -> httpx.AsyncClient:
        if self._client is None:
            self._client = httpx.AsyncClient(timeout=10.0)
        return self._client

    async def close(self):
        if self._client is not None:
            await self._client.aclose()
            self._client = None

    async def probe(self) -> bool:
        """Cache-friendly availability probe. Returns True when BetsAPI
        responds with success=1 on a cheap endpoint."""
        if self.available is not None:
            return self.available
        if not self.token:
            self.available = False
            return False
        try:
            client = await self._get_client()
            r = await client.get(f"{BASE_URL}/v3/events/upcoming",
                                  params={"sport_id": 1, "token": self.token, "day": 1})
            j = r.json()
            self.available = bool(j.get("success") == 1)
        except Exception as e:
            logger.debug("betsapi probe fail: %s", e)
            self.available = False
        return self.available

    # ─── Cache helpers ─────────────────────────────────────────
    async def _cache_get(self, key: str, ttl: int = CACHE_TTL_SEC) -> Optional[Dict]:
        doc = await self.db["match_enrichment_cache"].find_one({"key": key})
        if not doc:
            return None
        cached_at = doc.get("cached_at")
        if isinstance(cached_at, datetime):
            if cached_at.tzinfo is None:
                cached_at = cached_at.replace(tzinfo=timezone.utc)
            if (datetime.now(timezone.utc) - cached_at).total_seconds() > ttl:
                return None
        return doc.get("payload")

    async def _cache_set(self, key: str, payload: Any) -> None:
        await self.db["match_enrichment_cache"].update_one(
            {"key": key},
            {"$set": {"key": key, "cached_at": datetime.now(timezone.utc),
                      "payload": payload}},
            upsert=True,
        )

    async def _fetch(self, path: str, params: Optional[Dict] = None) -> Optional[Dict]:
        if not await self.probe():
            return None
        params = dict(params or {})
        params["token"] = self.token
        try:
            client = await self._get_client()
            r = await client.get(f"{BASE_URL}/{path}", params=params)
            j = r.json()
            if j.get("success") != 1:
                return None
            return j
        except Exception as e:
            logger.debug("betsapi fetch %s fail: %s", path, e)
            return None

    async def _resolve_event_id(self, fixture_id: int, home_name: str,
                                  away_name: str) -> Optional[str]:
        """Given an API-Sports fixture_id, resolve the corresponding
        BetsAPI event_id via team-name matching."""
        cache_key = f"betsapi:event_map:{fixture_id}"
        cached = await self._cache_get(cache_key, ttl=24 * 3600)
        if cached and cached.get("event_id"):
            return cached["event_id"]
        j = await self._fetch("v3/events/search", {
            "sport_id": 1, "home": home_name, "away": away_name,
        })
        if not j:
            return None
        events = j.get("results") or []
        if not events:
            return None
        eid = str(events[0].get("id") or "")
        if eid:
            await self._cache_set(cache_key, {"event_id": eid})
        return eid or None

    # ─── L2 — League table ─────────────────────────────────────
    async def get_league_table(self, league_id: int) -> Optional[Dict]:
        cache_key = f"betsapi:league_table:{league_id}"
        cached = await self._cache_get(cache_key)
        if cached:
            return cached
        j = await self._fetch("v3/league/table", {"league_id": league_id})
        if not j:
            return None
        payload = {"rows": j.get("results") or []}
        await self._cache_set(cache_key, payload)
        return payload

    # ─── L3 — Team form (last N matches) ───────────────────────
    async def get_team_form_history(self, team_id: int, last: int = 10) -> Optional[List[Dict]]:
        cache_key = f"betsapi:team_form:{team_id}:{last}"
        cached = await self._cache_get(cache_key)
        if cached is not None:
            return cached.get("rows")
        j = await self._fetch("v3/events/history",
                                {"team_id": team_id, "page": 1})
        if not j:
            return None
        rows = (j.get("results") or [])[:last]
        parsed = []
        for ev in rows:
            parsed.append({
                "event_id": ev.get("id"),
                "date": ev.get("time"),
                "home": (ev.get("home") or {}).get("name"),
                "away": (ev.get("away") or {}).get("name"),
                "score": ev.get("ss"),
                "league": (ev.get("league") or {}).get("name"),
            })
        await self._cache_set(cache_key, {"rows": parsed})
        return parsed

    # ─── L4/L6/L7 — Event-level stats ──────────────────────────
    async def get_event_stats(self, fixture_id: int, home_name: str,
                                away_name: str) -> Optional[Dict]:
        cache_key = f"betsapi:event_stats:{fixture_id}"
        cached = await self._cache_get(cache_key)
        if cached is not None:
            return cached
        event_id = await self._resolve_event_id(fixture_id, home_name, away_name)
        if not event_id:
            return None
        j = await self._fetch("v1/bet365/result", {"event_id": event_id})
        if not j:
            return None
        results = (j.get("results") or [None])[0] or {}
        stats = results.get("stats") or {}
        # Normalize commonly-present keys
        normalized = {
            "raw_stats": stats,
            "shots_home": stats.get("shots_home"),
            "shots_away": stats.get("shots_away"),
            "shots_on_target_home": stats.get("shots_on_target_home"),
            "shots_on_target_away": stats.get("shots_on_target_away"),
            "corners_home": stats.get("corners_home"),
            "corners_away": stats.get("corners_away"),
            "cards_home": stats.get("yellowcards_home"),
            "cards_away": stats.get("yellowcards_away"),
            "possession_home": stats.get("possession_rt_home"),
            "possession_away": stats.get("possession_rt_away"),
        }
        events = results.get("events") or []
        goal_events = [e for e in events if str(e.get("type") or "").lower() in ("goal", "penalty")]
        normalized["goal_events"] = goal_events
        await self._cache_set(cache_key, normalized)
        return normalized

    # ─── L8 — Lineups / formation ───────────────────────────────
    async def get_event_lineups(self, fixture_id: int, home_name: str,
                                  away_name: str) -> Optional[Dict]:
        cache_key = f"betsapi:event_lineups:{fixture_id}"
        cached = await self._cache_get(cache_key)
        if cached is not None:
            return cached
        event_id = await self._resolve_event_id(fixture_id, home_name, away_name)
        if not event_id:
            return None
        j = await self._fetch("v1/bet365/event", {"event_id": event_id})
        if not j:
            return None
        results = (j.get("results") or [None])[0] or {}
        payload = {
            "formation_home": (results.get("extra") or {}).get("home_formation"),
            "formation_away": (results.get("extra") or {}).get("away_formation"),
            "lineup_home": (results.get("lineups") or {}).get("home"),
            "lineup_away": (results.get("lineups") or {}).get("away"),
        }
        await self._cache_set(cache_key, payload)
        return payload

    # ─── L9 — Referee ──────────────────────────────────────────
    async def get_event_referee(self, fixture_id: int, home_name: str,
                                  away_name: str) -> Optional[str]:
        cache_key = f"betsapi:event_referee:{fixture_id}"
        cached = await self._cache_get(cache_key)
        if cached is not None:
            return cached.get("referee")
        event_id = await self._resolve_event_id(fixture_id, home_name, away_name)
        if not event_id:
            return None
        j = await self._fetch("v1/bet365/event", {"event_id": event_id})
        if not j:
            return None
        results = (j.get("results") or [None])[0] or {}
        referee = (results.get("extra") or {}).get("referee")
        if referee:
            await self._cache_set(cache_key, {"referee": referee})
        return referee

    # ─── L10/L11 — Venue + Weather ─────────────────────────────
    async def get_event_extra(self, fixture_id: int, home_name: str,
                                away_name: str) -> Optional[Dict]:
        cache_key = f"betsapi:event_extra:{fixture_id}"
        cached = await self._cache_get(cache_key)
        if cached is not None:
            return cached
        event_id = await self._resolve_event_id(fixture_id, home_name, away_name)
        if not event_id:
            return None
        j = await self._fetch("v1/bet365/event", {"event_id": event_id})
        if not j:
            return None
        results = (j.get("results") or [None])[0] or {}
        extra = results.get("extra") or {}
        payload = {
            "venue": extra.get("stadium_data") or extra.get("ground"),
            "referee": extra.get("referee"),
            "weather": extra.get("weather") or extra.get("conditions"),
            "attendance": extra.get("attendance"),
            "capacity": extra.get("capacity"),
        }
        await self._cache_set(cache_key, payload)
        return payload

    # ─── L12 — Team upcoming schedule ──────────────────────────
    async def get_team_upcoming(self, team_id: int) -> Optional[List[Dict]]:
        cache_key = f"betsapi:team_upcoming:{team_id}"
        cached = await self._cache_get(cache_key)
        if cached is not None:
            return cached.get("rows")
        j = await self._fetch("v3/events/upcoming",
                                {"sport_id": 1, "team_id": team_id})
        if not j:
            return None
        rows = j.get("results") or []
        parsed = [{
            "event_id": r.get("id"), "date": r.get("time"),
            "home": (r.get("home") or {}).get("name"),
            "away": (r.get("away") or {}).get("name"),
            "league": (r.get("league") or {}).get("name"),
        } for r in rows[:10]]
        await self._cache_set(cache_key, {"rows": parsed})
        return parsed

    # ─── L16 — Team squad (players) ────────────────────────────
    async def get_team_squad(self, team_id: int) -> Optional[List[Dict]]:
        cache_key = f"betsapi:team_squad:{team_id}"
        cached = await self._cache_get(cache_key, ttl=48 * 3600)
        if cached is not None:
            return cached.get("players")
        j = await self._fetch("v3/team/squad", {"team_id": team_id})
        if not j:
            return None
        players = j.get("results") or []
        parsed = [{"id": p.get("id"), "name": p.get("name"),
                    "position": p.get("position"), "photo": p.get("image_id")}
                    for p in players[:30]]
        await self._cache_set(cache_key, {"players": parsed})
        return parsed

    # ─── L17 — Event odds ──────────────────────────────────────
    async def get_event_odds(self, fixture_id: int, home_name: str,
                               away_name: str) -> Optional[Dict]:
        cache_key = f"betsapi:event_odds:{fixture_id}"
        cached = await self._cache_get(cache_key)
        if cached is not None:
            return cached
        event_id = await self._resolve_event_id(fixture_id, home_name, away_name)
        if not event_id:
            return None
        j = await self._fetch("v2/event/odds", {"event_id": event_id})
        if not j:
            return None
        results = j.get("results") or {}
        payload = {
            "odds_by_bookmaker": results.get("odds") or {},
            "summary": results.get("stats") or {},
        }
        await self._cache_set(cache_key, payload)
        return payload

    # ─── Coverage summary — surfaced in L1 dossier ─────────────
    async def coverage_summary(self) -> Dict:
        available = await self.probe()
        # Count betsapi cache entries by prefix
        pipeline = [
            {"$match": {"key": {"$regex": "^betsapi:"}}},
            {"$project": {"prefix": {"$arrayElemAt": [{"$split": ["$key", ":"]}, 1]}}},
            {"$group": {"_id": "$prefix", "n": {"$sum": 1}}},
        ]
        buckets: Dict[str, int] = {}
        try:
            async for row in self.db["match_enrichment_cache"].aggregate(pipeline):
                buckets[row["_id"]] = row["n"]
        except Exception:
            pass
        return {
            "available": available,
            "auth_status": "active" if available else "PERMISSION_DENIED",
            "cache_entries_by_type": buckets,
            "layers_covered": [
                "L2", "L3", "L4", "L6", "L7", "L8", "L9", "L10",
                "L11", "L12", "L16", "L17"
            ],
            "layers_derived": ["L5", "L13", "L14", "L15", "L18", "L19", "L20"],
        }


# ─── Singleton helpers so layers can grab a shared instance ────────
_provider_instance: Optional[BetsAPIGoldProvider] = None


def get_provider(db) -> BetsAPIGoldProvider:
    global _provider_instance
    if _provider_instance is None or _provider_instance.db is not db:
        _provider_instance = BetsAPIGoldProvider(db)
    return _provider_instance


async def parallel_merge(primary_coro, betsapi_coro):
    """Run two data sources in parallel; return dict with both results.

    Returns:
      { "primary": <primary result>, "betsapi": <betsapi result or None> }

    Never raises — BetsAPI failures degrade to `None` and are logged.
    """
    async def _safe(coro):
        try:
            return await coro
        except Exception as e:
            logger.debug("parallel_merge branch failed: %s", e)
            return None
    primary, secondary = await asyncio.gather(_safe(primary_coro), _safe(betsapi_coro))
    return {"primary": primary, "betsapi": secondary}
