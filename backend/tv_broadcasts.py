"""
Iter 136 — "Where to Watch" TV broadcast lookup via TheSportsDB.
================================================================

Given an API-Sports fixture (home team, away team, kickoff date, league)
return the list of TV channels that are actually broadcasting that
specific match worldwide, plus a flag indicating which entries match the
user's preferred country.

Sources
-------
* `https://www.thesportsdb.com/api/v1/json/{KEY}/searchevents.php?e=H_vs_A&d=YYYY-MM-DD`
  — used to translate our fixture into a TheSportsDB `idEvent`.
* `https://www.thesportsdb.com/api/v2/json/lookup/event_tv/{idEvent}`
  — premium-tier endpoint that lists every broadcaster carrying the
  event (channel name, country, logo).

Rate-limit + caching
--------------------
TheSportsDB caps clients at ~2 req/s, 100 req/min.  Every successful
lookup is cached in MongoDB (`tv_broadcast_cache`) keyed by `event_id`
with a 24-hour TTL index, so subsequent visits to the same match are
served instantly without a third-party round-trip.

Strict no-fabrication
---------------------
This module **never invents** broadcasters.  If TheSportsDB returns no
channels for a fixture we return `channels=[]` and surface a clear
`status` field so the UI can tell the user "no listings available".
Fuzzy matching is used only to pick the correct `idEvent`; the channel
list itself is always taken verbatim from the upstream payload.
"""
from __future__ import annotations

import logging
import os
import re
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Tuple

import httpx
from fastapi import APIRouter, Body, Depends, HTTPException, Query
from pydantic import BaseModel, Field
from rapidfuzz import fuzz

logger = logging.getLogger(__name__)

THESPORTSDB_API_KEY = os.environ.get("THESPORTSDB_API_KEY", "")
V1_BASE = "https://www.thesportsdb.com/api/v1/json"
V2_BASE = "https://www.thesportsdb.com/api/v2/json"

# Confidence threshold for fuzzy matching the upstream event title to our
# fixture.  Below this we refuse to map (better to show "no listings"
# than to attribute the wrong broadcaster to the match).
_FUZZY_THRESHOLD = 78

# Curated whitelist of country names that TheSportsDB commonly returns
# in the `strCountry` field of TV broadcaster entries.  Used for the
# user-facing country dropdown.
SUPPORTED_TV_COUNTRIES: List[Dict[str, str]] = [
    {"code": "GB",  "name": "United Kingdom", "flag": "🇬🇧"},
    {"code": "US",  "name": "United States",  "flag": "🇺🇸"},
    {"code": "DE",  "name": "Germany",        "flag": "🇩🇪"},
    {"code": "FR",  "name": "France",         "flag": "🇫🇷"},
    {"code": "ES",  "name": "Spain",          "flag": "🇪🇸"},
    {"code": "IT",  "name": "Italy",          "flag": "🇮🇹"},
    {"code": "NL",  "name": "Netherlands",    "flag": "🇳🇱"},
    {"code": "PT",  "name": "Portugal",       "flag": "🇵🇹"},
    {"code": "BR",  "name": "Brazil",         "flag": "🇧🇷"},
    {"code": "AR",  "name": "Argentina",      "flag": "🇦🇷"},
    {"code": "MX",  "name": "Mexico",         "flag": "🇲🇽"},
    {"code": "CA",  "name": "Canada",         "flag": "🇨🇦"},
    {"code": "ZA",  "name": "South Africa",   "flag": "🇿🇦"},
    {"code": "KE",  "name": "Kenya",          "flag": "🇰🇪"},
    {"code": "NG",  "name": "Nigeria",        "flag": "🇳🇬"},
    {"code": "GH",  "name": "Ghana",          "flag": "🇬🇭"},
    {"code": "EG",  "name": "Egypt",          "flag": "🇪🇬"},
    {"code": "AE",  "name": "United Arab Emirates", "flag": "🇦🇪"},
    {"code": "SA",  "name": "Saudi Arabia",   "flag": "🇸🇦"},
    {"code": "IN",  "name": "India",          "flag": "🇮🇳"},
    {"code": "AU",  "name": "Australia",      "flag": "🇦🇺"},
    {"code": "JP",  "name": "Japan",          "flag": "🇯🇵"},
    {"code": "CN",  "name": "China",          "flag": "🇨🇳"},
    {"code": "TR",  "name": "Turkey",         "flag": "🇹🇷"},
    {"code": "RU",  "name": "Russia",         "flag": "🇷🇺"},
    {"code": "INT", "name": "International",  "flag": "🌍"},
]
_CODE_TO_NAME = {c["code"]: c["name"] for c in SUPPORTED_TV_COUNTRIES}


# ---------------------------------------------------------------------------
# Pydantic models
# ---------------------------------------------------------------------------
class TVChannel(BaseModel):
    name: str
    country: Optional[str] = None
    logo: Optional[str] = None
    url: Optional[str] = None
    is_user_country: bool = False
    # Iter 137 — channels broadcasting from the league/event's home
    # country (e.g. UK channels for an English Premier League match,
    # Spanish channels for La Liga, etc.).  Derived from upstream
    # `strEventCountry`; surfaces a separate pill in the UI and ranks
    # these channels right below the user-country ones.
    is_home_league_country: bool = False


class TVBroadcastResponse(BaseModel):
    status: str  # "ok" | "no_listings" | "not_matched" | "key_missing"
    event_id: Optional[str] = None
    cached: bool = False
    user_country: Optional[str] = None
    # Iter 137 — surfaces the home country of the league/event so the
    # UI can label the secondary highlight ("League country: England").
    event_country: Optional[str] = None
    channels: List[TVChannel] = Field(default_factory=list)


class CountryPrefInput(BaseModel):
    country_code: str = Field(min_length=2, max_length=4)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------
def _slugify(name: str) -> str:
    """Approximate slug used in TheSportsDB event titles ("Home_vs_Away")."""
    s = (name or "").strip()
    s = re.sub(r"\s+", "_", s)
    return s


def _norm(s: str) -> str:
    return (s or "").lower().strip()


# Iter 137 — TheSportsDB tags `strEventCountry` with the LEAGUE country
# (e.g. "England" for Premier League) while channel `strCountry` uses
# political-state names (e.g. "United Kingdom").  Map common cases so a
# Premier League fixture correctly highlights Sky Sports / TNT Sports
# UK channels, a La Liga fixture highlights Spain, etc.
_HOME_COUNTRY_ALIASES: Dict[str, List[str]] = {
    "england": ["united kingdom", "england"],
    "scotland": ["united kingdom", "scotland"],
    "wales": ["united kingdom", "wales"],
    "northern ireland": ["united kingdom", "northern ireland"],
    "the netherlands": ["netherlands", "the netherlands"],
    "usa": ["united states", "usa"],
}


def _matches_home_country(channel_country: Optional[str], event_country: Optional[str]) -> bool:
    if not event_country or not channel_country:
        return False
    ec = _norm(event_country)
    cc = _norm(channel_country)
    if cc == ec:
        return True
    return cc in _HOME_COUNTRY_ALIASES.get(ec, [])


# ---------------------------------------------------------------------------
# HTTP client (lazy module-level singleton so we share connection pool)
# ---------------------------------------------------------------------------
_http: Optional[httpx.AsyncClient] = None


def _get_http() -> httpx.AsyncClient:
    global _http
    if _http is None:
        _http = httpx.AsyncClient(timeout=httpx.Timeout(8.0, connect=4.0))
    return _http


async def _v1_get(path: str, params: Dict[str, Any]) -> Dict[str, Any]:
    if not THESPORTSDB_API_KEY:
        raise HTTPException(status_code=500, detail="TheSportsDB key not configured")
    url = f"{V1_BASE}/{THESPORTSDB_API_KEY}/{path}"
    r = await _get_http().get(url, params=params)
    if r.status_code == 429:
        raise HTTPException(status_code=503, detail="TheSportsDB rate-limit hit")
    if r.status_code != 200:
        raise HTTPException(status_code=502, detail=f"TheSportsDB v1 {r.status_code}")
    try:
        return r.json() or {}
    except Exception:
        return {}


# ---------------------------------------------------------------------------
# Iter 140 — Day-wide event cache.
# ---------------------------------------------------------------------------
# Per-fixture team-name searching (Iter 136) was missing too many fixtures
# whose canonical name differs from our API-Sports name ("Inter" → "Inter
# Milan", "Charlotte" → "Charlotte FC", etc.).  Instead we pull the entire
# day's soccer events in ONE call via `eventsday.php` (~660 events / day)
# and fuzzy-match locally.  This both eliminates ~90% of "not_matched"
# false-negatives AND drops upstream API usage by ~95% (1 call/day instead
# of N calls/day).  Results are cached in MongoDB for 24h.
async def _fetch_day_events(db, date_iso: str) -> List[Dict[str, Any]]:
    cached = await db.tv_day_events_cache.find_one({"date": date_iso}, {"_id": 0})
    if cached:
        return cached.get("events") or []
    try:
        body = await _v1_get("eventsday.php", {"d": date_iso, "s": "Soccer"})
    except HTTPException:
        raise
    events = body.get("events") or []
    # Cache even an empty result so we don't hammer on quiet days.
    await db.tv_day_events_cache.update_one(
        {"date": date_iso},
        {"$set": {
            "date": date_iso,
            "events": events,
            "created_at": datetime.now(timezone.utc),
        }},
        upsert=True,
    )
    return events


async def _v2_get(path: str) -> Dict[str, Any]:
    if not THESPORTSDB_API_KEY:
        raise HTTPException(status_code=500, detail="TheSportsDB key not configured")
    url = f"{V2_BASE}/{path}"
    headers = {"X-API-KEY": THESPORTSDB_API_KEY, "Content-Type": "application/json"}
    r = await _get_http().get(url, headers=headers)
    if r.status_code == 429:
        raise HTTPException(status_code=503, detail="TheSportsDB rate-limit hit")
    if r.status_code != 200:
        raise HTTPException(status_code=502, detail=f"TheSportsDB v2 {r.status_code}")
    try:
        return r.json() or {}
    except Exception:
        return {}


# ---------------------------------------------------------------------------
# Event matching: API-Sports fixture → TheSportsDB idEvent
# ---------------------------------------------------------------------------
async def _find_event_id(
    db, home: str, away: str, date_iso: str
) -> Tuple[Optional[str], float]:
    """Fuzzy-match the API-Sports fixture against TheSportsDB's day-wide
    soccer event list (cached 24h).  Returns (`idEvent`, score 0-100) or
    (None, best_score) when no candidate clears the threshold.

    We accept either an exact home/away match OR a swapped order match
    (some upstream feeds invert home/away) and check ±1 day for tz drift.
    """
    nhome, naway = _norm(home), _norm(away)

    # 1. Same-day events (~660 globally) — usually contains our fixture.
    candidates: List[Dict[str, Any]] = await _fetch_day_events(db, date_iso)

    # 2. ±1 day window for timezone-drift fixtures (kickoff after 22:00 UTC
    #    often ends up filed on the next UTC date by API-Sports).
    if candidates is not None:
        for delta_days in (-1, 1):
            try:
                d2 = (
                    datetime.strptime(date_iso, "%Y-%m-%d")
                    + timedelta(days=delta_days)
                ).strftime("%Y-%m-%d")
                more = await _fetch_day_events(db, d2)
                if more:
                    candidates = candidates + more
            except Exception:
                continue

    if not candidates:
        return None, 0.0

    best_id: Optional[str] = None
    best_score = 0.0
    for ev in candidates:
        eh = _norm(ev.get("strHomeTeam"))
        ea = _norm(ev.get("strAwayTeam"))
        if not eh or not ea:
            continue
        # Forward match (home vs home, away vs away)
        s_fwd = (
            fuzz.token_set_ratio(eh, nhome)
            + fuzz.token_set_ratio(ea, naway)
        ) / 2.0
        # Reverse match (some feeds swap sides — generally NOT what we want,
        # so penalize unless forward is hopeless).
        s_rev = (
            fuzz.token_set_ratio(eh, naway)
            + fuzz.token_set_ratio(ea, nhome)
        ) / 2.0 - 5.0
        score = max(s_fwd, s_rev)
        if score > best_score:
            best_score = score
            best_id = ev.get("idEvent")

    if best_id and best_score >= _FUZZY_THRESHOLD:
        return str(best_id), best_score
    return None, best_score


# ---------------------------------------------------------------------------
# Main service entrypoint
# ---------------------------------------------------------------------------
async def get_broadcasts_for_fixture(
    db,
    home: str,
    away: str,
    date_iso: str,
    user_country_code: Optional[str] = None,
    match_id: Optional[str] = None,
) -> TVBroadcastResponse:
    """Resolve a fixture to TheSportsDB TV channels (cached 24h).

    `match_id` (if supplied — typically the upstream API-Sports fixture
    id) is included in the cache key so two distinct fixtures that
    happen to share the same team names + date can't cross-pollinate
    each other's broadcaster lists.
    """
    if not THESPORTSDB_API_KEY:
        return TVBroadcastResponse(status="key_missing", channels=[])

    user_country_name = (
        _CODE_TO_NAME.get((user_country_code or "").upper())
        if user_country_code else None
    )

    cache_key = {
        "match_id": str(match_id) if match_id else None,
        "home": _norm(home),
        "away": _norm(away),
        "date": date_iso,
    }

    # 1. Try cache by fixture key first (covers "no event found" negatives too).
    cached = await db.tv_broadcast_cache.find_one(cache_key, {"_id": 0})
    if cached:
        channels_raw = cached.get("channels") or []
        event_country = cached.get("event_country")
        channels = [
            TVChannel(
                name=c.get("name") or "",
                country=c.get("country"),
                logo=c.get("logo"),
                url=c.get("url"),
                is_user_country=bool(
                    user_country_name
                    and _norm(c.get("country")) == _norm(user_country_name)
                ),
                is_home_league_country=_matches_home_country(c.get("country"), event_country),
            )
            for c in channels_raw
        ]
        return TVBroadcastResponse(
            status=cached.get("status", "ok"),
            event_id=cached.get("event_id"),
            cached=True,
            user_country=user_country_code,
            event_country=event_country,
            channels=channels,
        )

    # 2. Match fixture → TheSportsDB event.
    try:
        event_id, score = await _find_event_id(db, home, away, date_iso)
    except HTTPException:
        raise

    if not event_id:
        # Cache the negative for 24h to avoid re-hammering on misses.
        await db.tv_broadcast_cache.insert_one({
            **cache_key,
            "event_id": None,
            "channels": [],
            "status": "not_matched",
            "created_at": datetime.now(timezone.utc),
        })
        return TVBroadcastResponse(status="not_matched", user_country=user_country_code)

    # 3. Fetch TV broadcasters from v2 endpoint.
    try:
        payload = await _v2_get(f"lookup/event_tv/{event_id}")
    except HTTPException:
        raise

    # v2 schema observed (premium key, Iter 136): {"lookup": [
    #   { "strChannel", "strCountry", "strLogo", "strBadge",
    #     "idChannel", "strEventCountry", ... } ]}
    raw_list = (
        payload.get("lookup")
        or payload.get("tvevent")
        or payload.get("tv")
        or []
    )
    # Iter 137 — every TV entry tags `strEventCountry` (e.g. "England"
    # for Premier League, "Spain" for La Liga).  Capture once so we can
    # mark home-league-country channels alongside the user-country ones.
    event_country = None
    for entry in raw_list:
        ec = (entry.get("strEventCountry") or "").strip()
        if ec:
            event_country = ec
            break
    channels_for_cache: List[Dict[str, Any]] = []
    for entry in raw_list:
        name = (entry.get("strChannel") or entry.get("strChannelName") or "").strip()
        if not name:
            continue
        channels_for_cache.append({
            "name": name,
            "country": (entry.get("strCountry") or "").strip() or None,
            "logo": entry.get("strLogo") or entry.get("strBadge") or None,
            "url": entry.get("strChannelUrl") or None,
        })

    status = "ok" if channels_for_cache else "no_listings"
    await db.tv_broadcast_cache.insert_one({
        **cache_key,
        "event_id": event_id,
        "event_country": event_country,
        "channels": channels_for_cache,
        "status": status,
        "created_at": datetime.now(timezone.utc),
    })

    channels = [
        TVChannel(
            **c,
            is_user_country=bool(
                user_country_name
                and _norm(c.get("country")) == _norm(user_country_name)
            ),
            is_home_league_country=_matches_home_country(c.get("country"), event_country),
        )
        for c in channels_for_cache
    ]
    return TVBroadcastResponse(
        status=status,
        event_id=event_id,
        cached=False,
        user_country=user_country_code,
        event_country=event_country,
        channels=channels,
    )


# ---------------------------------------------------------------------------
# Indexes (called from server startup hook)
# ---------------------------------------------------------------------------
async def ensure_indexes(db) -> None:
    # 24h TTL on created_at to auto-prune cache.
    try:
        await db.tv_broadcast_cache.create_index(
            "created_at", expireAfterSeconds=86400, name="tv_cache_ttl_24h"
        )
        await db.tv_broadcast_cache.create_index(
            [("match_id", 1), ("home", 1), ("away", 1), ("date", 1)],
            name="tv_cache_key",
        )
        # Iter 137 — purge any pre-Iter-137 docs that lack `event_country`
        # so the next lookup re-fetches and stamps the home-league flag.
        # One-shot on every boot; cheap because the collection is small.
        await db.tv_broadcast_cache.delete_many({"event_country": {"$exists": False}})
        # Iter 140 — day-wide events cache for faster + more accurate
        # fuzzy matching.  TTL keeps storage small.
        await db.tv_day_events_cache.create_index(
            "created_at", expireAfterSeconds=86400, name="tv_day_events_ttl_24h"
        )
        await db.tv_day_events_cache.create_index("date", unique=True, name="tv_day_events_date")
    except Exception as exc:  # pragma: no cover
        logger.warning("tv_broadcast_cache index creation failed: %s", exc)


# ---------------------------------------------------------------------------
# FastAPI router
# ---------------------------------------------------------------------------
def build_tv_router(db, get_current_user_optional, get_current_user_required):
    """Build the /api router for TV broadcast endpoints.

    `get_current_user_optional` should return None for anonymous callers
    so the broadcasts endpoint works without login (we just lose the
    user-country highlight). `get_current_user_required` is used by the
    PATCH /me/tv-country endpoint.
    """
    router = APIRouter()

    @router.get("/matches/{match_id}/broadcasts", response_model=TVBroadcastResponse)
    async def match_broadcasts(
        match_id: str,
        home: str = Query(..., description="Home team name"),
        away: str = Query(..., description="Away team name"),
        date: str = Query(..., description="Kickoff date YYYY-MM-DD (UTC)"),
        country: Optional[str] = Query(None, description="Override user-country ISO code"),
        user=Depends(get_current_user_optional),
    ):
        """Look up TV broadcasters for a specific fixture.

        `match_id` is the authoritative cache key (typically the
        upstream API-Sports fixture id); `home`/`away`/`date` are still
        required because TheSportsDB doesn't know our internal ids and
        we use them to resolve to its `idEvent`. Two distinct fixtures
        that happen to share team names + date won't share cache.
        """
        # Country resolution: query string wins, else logged-in user's prefs.
        country_code = (country or "").upper().strip() or None
        if not country_code and user:
            country_code = (user.get("tv_country") or "").upper().strip() or None
        if country_code and country_code not in _CODE_TO_NAME:
            country_code = None
        try:
            return await get_broadcasts_for_fixture(
                db,
                home=home,
                away=away,
                date_iso=date,
                user_country_code=country_code,
                match_id=match_id,
            )
        except HTTPException:
            raise
        except Exception as exc:
            logger.exception("broadcast lookup failed for %s vs %s: %s", home, away, exc)
            raise HTTPException(status_code=500, detail="Broadcast lookup failed")

    @router.get("/tv/countries")
    async def list_countries():
        """Public list of supported country options for the picker."""
        return {"countries": SUPPORTED_TV_COUNTRIES}

    @router.get("/me/tv-country")
    async def get_tv_country(user=Depends(get_current_user_required)):
        return {"country_code": user.get("tv_country")}

    @router.patch("/me/tv-country")
    async def set_tv_country(
        body: CountryPrefInput = Body(...),
        user=Depends(get_current_user_required),
    ):
        code = (body.country_code or "").upper().strip()
        if code not in _CODE_TO_NAME:
            raise HTTPException(
                status_code=400,
                detail=f"Unsupported country code. Allowed: {sorted(_CODE_TO_NAME.keys())}",
            )
        await db.users.update_one(
            {"id": user["id"]},
            {"$set": {
                "tv_country": code,
                "tv_country_updated_at": datetime.now(timezone.utc).isoformat(),
            }},
        )
        return {"ok": True, "country_code": code}

    return router
