"""
Iter 133 — Shock Games of the Day compiler.

Picks the top 3 highest-confidence fixtures from prestigious leagues each day,
enriches them with team crests + star-player photos (via API-Sports), and
caches the banner-ready payload so the frontend can render the homepage
carousel without per-request API hits.

Compile runs at 06:10 UTC (just after the daily slip compile) so the
cache is warm before users hit the homepage.
"""
import os
import asyncio
import logging
from datetime import datetime, timezone, timedelta
from typing import Dict, Any, List, Optional

import requests

logger = logging.getLogger(__name__)

API_BASE_URL = "https://v3.football.api-sports.io"

# Prestige weights — higher = more visually compelling on the carousel.
# IDs match the leagues NDAKUBET already collects for the Big Leagues Premium.
LEAGUE_PRESTIGE: Dict[int, int] = {
    2:   10,  # UEFA Champions League
    3:   9,   # UEFA Europa League
    848: 8,   # UEFA Europa Conference League
    39:  10,  # Premier League
    140: 9,   # La Liga
    135: 9,   # Serie A
    78:  9,   # Bundesliga
    61:  8,   # Ligue 1
    253: 7,   # MLS
    71:  6,   # Serie A Brasileirao
    128: 6,   # Argentina Liga Profesional
    88:  6,   # Eredivisie
    94:  6,   # Primeira Liga
    203: 6,   # Süper Lig
    119: 6,   # Danish Superliga
    113: 5,   # Allsvenskan
    219: 5,   # Belgian Pro League
}

DEFAULT_PRESTIGE = 3        # any other league
MAX_BANNERS = 3             # carousel slots
# Soft floor — we'd rather show the top-3 best matches of the day than
# starve the carousel.  Anything above ~coin-flip is fine on the banner;
# the prediction itself carries the confidence number.
MIN_CONFIDENCE_FOR_BANNER = 50.0

# Aggressive cache — re-fetching player photos every day for ~6 teams is fine.
PLAYER_PHOTO_CACHE_TTL_HOURS = 48


def _current_season() -> int:
    """API-Sports uses the year the league started in.  In Feb-July we're
    still in the season that started the previous year."""
    now = datetime.now(timezone.utc)
    return now.year if now.month >= 8 else now.year - 1


def _api_get(endpoint: str, params: dict, api_key: str, timeout: float = 12.0) -> Optional[dict]:
    """Synchronous API-Sports GET — caller should wrap in asyncio.to_thread."""
    if not api_key:
        return None
    try:
        r = requests.get(
            f"{API_BASE_URL}/{endpoint}",
            headers={"x-apisports-key": api_key},
            params=params,
            timeout=timeout,
        )
        if r.status_code != 200:
            logger.warning(f"[shock] {endpoint} → HTTP {r.status_code}")
            return None
        data = r.json()
        if data.get("errors"):
            logger.warning(f"[shock] {endpoint} errors: {data['errors']}")
            return None
        return data
    except Exception as e:
        logger.warning(f"[shock] {endpoint} request failed: {e}")
        return None


async def _fetch_league_topscorers_map(
    db, league_id: int, season: int, api_key: str,
) -> Dict[int, Dict[str, Any]]:
    """Iter 134 — Returns {team_id: {id, name, photo, goals}} for the
    actual top scorers of the league this season.  This gives us
    *marketable* names (Mbappé, Vinicius, Lewandowski) for the banner,
    rather than the team-internal top scorer which can be a youth-team
    forward when the real stars score across competitions.

    Cached for 24h in `db.shock_league_topscorers_cache`."""
    if not league_id:
        return {}

    cache_key = {"league_id": int(league_id), "season": int(season)}
    try:
        cached = await db.shock_league_topscorers_cache.find_one(cache_key, {"_id": 0})
        if cached and cached.get("cached_at"):
            try:
                age_h = (datetime.now(timezone.utc) - datetime.fromisoformat(cached["cached_at"])).total_seconds() / 3600
                if age_h < 24:
                    return cached.get("by_team") or {}
            except Exception:
                pass
    except Exception:
        pass

    data = await asyncio.to_thread(
        _api_get,
        "players/topscorers",
        {"league": league_id, "season": season},
        api_key,
    )
    by_team: Dict[int, Dict[str, Any]] = {}
    for entry in (data or {}).get("response") or []:
        pl = entry.get("player") or {}
        stats = (entry.get("statistics") or [{}])[0]
        team = stats.get("team") or {}
        team_id = team.get("id")
        goals = int((stats.get("goals") or {}).get("total") or 0)
        if not team_id or not pl.get("photo"):
            continue
        # API returns scorers sorted by goals desc — first hit per team wins.
        if team_id in by_team:
            continue
        by_team[int(team_id)] = {
            "id":     pl.get("id"),
            "name":   pl.get("name") or pl.get("firstname") or "",
            "photo":  pl.get("photo"),
            "goals":  goals,
            "rating": float((stats.get("games") or {}).get("rating") or 0),
        }

    try:
        await db.shock_league_topscorers_cache.update_one(
            cache_key,
            {"$set": {**cache_key, "by_team": by_team,
                      "cached_at": datetime.now(timezone.utc).isoformat()}},
            upsert=True,
        )
    except Exception:
        pass
    return by_team


async def _fetch_star_player(db, team_id: int, team_name: str, api_key: str) -> Optional[Dict[str, Any]]:
    """
    Return {id, name, photo} for the team's top scorer this season.
    Cached in db.shock_player_cache for 48h so we don't hammer the API.
    """
    if not team_id:
        return None

    cache_key = {"team_id": int(team_id), "season": _current_season()}
    try:
        cached = await db.shock_player_cache.find_one(cache_key, {"_id": 0})
        if cached and cached.get("cached_at"):
            try:
                cached_at = datetime.fromisoformat(cached["cached_at"])
                age_h = (datetime.now(timezone.utc) - cached_at).total_seconds() / 3600
                if age_h < PLAYER_PHOTO_CACHE_TTL_HOURS:
                    return cached.get("player")
            except Exception:
                pass
    except Exception:
        pass

    # Fresh fetch — pick the player on the squad with the most goals.
    data = await asyncio.to_thread(
        _api_get,
        "players",
        {"team": team_id, "season": _current_season(), "page": 1},
        api_key,
    )
    players = (data or {}).get("response") or []

    def _goals(p):
        try:
            stats = (p.get("statistics") or [{}])[0]
            return int((stats.get("goals") or {}).get("total") or 0)
        except Exception:
            return 0

    def _rating(p):
        try:
            stats = (p.get("statistics") or [{}])[0]
            return float((stats.get("games") or {}).get("rating") or 0)
        except Exception:
            return 0.0

    players_with_photo = [p for p in players if (p.get("player") or {}).get("photo")]
    if not players_with_photo:
        chosen = None
    else:
        # Goals first, rating tie-break.
        players_with_photo.sort(key=lambda p: (_goals(p), _rating(p)), reverse=True)
        chosen = players_with_photo[0]

    if chosen:
        pl = chosen["player"]
        out = {
            "id": pl.get("id"),
            "name": pl.get("name") or pl.get("firstname") or "",
            "photo": pl.get("photo"),
            "goals": _goals(chosen),
        }
    else:
        out = None
        logger.info(f"[shock] no star photo for team {team_name} ({team_id})")

    # Cache regardless (null entry means "no photo available, don't retry for 48h").
    try:
        await db.shock_player_cache.update_one(
            cache_key,
            {"$set": {
                **cache_key,
                "team_name": team_name,
                "player": out,
                "cached_at": datetime.now(timezone.utc).isoformat(),
            }},
            upsert=True,
        )
    except Exception:
        pass

    return out


async def compile_shock_games_for_date(
    db,
    date_str: Optional[str] = None,
) -> Dict[str, Any]:
    """Build the top-3 shock-games payload for the given date and persist
    it to `db.shock_games`."""
    if not date_str:
        date_str = datetime.now(timezone.utc).strftime("%Y-%m-%d")

    api_key = os.environ.get("RAPIDAPI_KEY", "").strip()
    if not api_key:
        logger.warning("[shock] RAPIDAPI_KEY missing — using crest-only banners")

    # Pull the prediction cache. Iter 145r — predictions are cached
    # under TWO possible keys depending on when they were compiled:
    #   • `predictions_today_{date}`     — compiled on `date` itself
    #   • `predictions_tomorrow_{date-1}` — compiled the day before
    # We read both and merge by fixture_id so today's banners always
    # have material to work with, regardless of when the upstream
    # `/predictions/top15` compile happened to land.
    today_iso = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    try:
        yesterday_iso = (
            datetime.fromisoformat(date_str) - timedelta(days=1)
        ).strftime("%Y-%m-%d")
    except Exception:
        yesterday_iso = today_iso

    candidate_keys = [
        f"predictions_today_{date_str}",
        f"predictions_tomorrow_{yesterday_iso}",
    ]
    raw: List[Dict[str, Any]] = []
    seen_fids = set()
    for k in candidate_keys:
        cache = await db.prediction_cache.find_one(
            {"cache_key": k}, {"_id": 0, "predictions": 1},
        )
        for p in (cache or {}).get("predictions") or []:
            m = p.get("match") or {}
            fid = m.get("fixture_id") or m.get("id")
            if fid is None or fid in seen_fids:
                continue
            seen_fids.add(fid)
            raw.append(p)
    logger.info(
        "[shock] %s: loaded %d unique predictions from %d cache keys",
        date_str, len(raw), len(candidate_keys),
    )

    # Score each prediction by confidence × league prestige.
    scored: List[Dict[str, Any]] = []
    for entry in raw:
        match = (entry or {}).get("match") or {}
        tops = (entry or {}).get("top_predictions") or []
        if not tops or not match:
            continue
        best = tops[0]
        conf = float(best.get("confidence") or 0)
        if conf < MIN_CONFIDENCE_FOR_BANNER:
            continue
        league = (match.get("league") or {})
        prestige = LEAGUE_PRESTIGE.get(int(league.get("id") or 0), DEFAULT_PRESTIGE)
        scored.append({
            "score": conf * prestige,
            "match": match,
            "best_pick": best,
            "league_prestige": prestige,
        })

    # Top 3 unique fixtures.
    scored.sort(key=lambda x: x["score"], reverse=True)
    seen = set()
    picks: List[Dict[str, Any]] = []
    for s in scored:
        fid = (s["match"] or {}).get("fixture_id") or (s["match"] or {}).get("id")
        if fid in seen:
            continue
        seen.add(fid)
        picks.append(s)
        if len(picks) >= MAX_BANNERS:
            break

    # Enrich each pick with star-player photos.
    # Iter 134 — Bulk-fetch the league topscorers ONCE per (league, season)
    # before walking the picks.  Most banner days have all 3 picks in the
    # same prestige league (e.g. La Liga sweep), so this collapses to a
    # single API call serving all banners.
    season = _current_season()
    league_topscorers: Dict[int, Dict[int, Dict[str, Any]]] = {}
    if api_key:
        unique_league_ids = {
            int((p["match"].get("league") or {}).get("id") or 0)
            for p in picks if (p["match"].get("league") or {}).get("id")
        }
        for lid in unique_league_ids:
            if lid in LEAGUE_PRESTIGE:           # only spend API on prestige leagues
                league_topscorers[lid] = await _fetch_league_topscorers_map(
                    db, lid, season, api_key,
                )

    games: List[Dict[str, Any]] = []
    for p in picks:
        m = p["match"]
        home = m.get("home_team") or {}
        away = m.get("away_team") or {}
        league_id = int((m.get("league") or {}).get("id") or 0)
        scorers = league_topscorers.get(league_id) or {}

        # Try the league-topscorers map first — gives us the marketable
        # name (Mbappé, Vinicius) — and fall back to the team-squad query
        # only when the league lookup misses (small leagues / new teams).
        home_star = scorers.get(int(home.get("id") or 0)) \
            or await _fetch_star_player(db, home.get("id"), home.get("name") or "", api_key)
        away_star = scorers.get(int(away.get("id") or 0)) \
            or await _fetch_star_player(db, away.get("id"), away.get("name") or "", api_key)

        best = p["best_pick"]
        games.append({
            "fixture_id": m.get("fixture_id") or m.get("id"),
            "league": {
                "id":   (m.get("league") or {}).get("id"),
                "name": (m.get("league") or {}).get("name") or "",
                "logo": (m.get("league") or {}).get("logo"),
                "country": (m.get("league") or {}).get("country") or "",
            },
            "kickoff": m.get("kickoff") or m.get("date") or m.get("match_date"),
            "venue": (m.get("venue") or {}).get("name") if isinstance(m.get("venue"), dict) else None,
            "home_team": {
                "id":   home.get("id"),
                "name": home.get("name") or "",
                "logo": home.get("logo"),
            },
            "away_team": {
                "id":   away.get("id"),
                "name": away.get("name") or "",
                "logo": away.get("logo"),
            },
            "home_player": home_star,    # may be null if API has no photo
            "away_player": away_star,
            "prediction": {
                "market":     best.get("market_type"),
                "pick":       best.get("prediction") or best.get("pick"),
                "confidence": best.get("confidence"),
                "trust":      best.get("trust_score"),
                "edge":       best.get("edge"),
                "rationale":  best.get("rationale"),
            },
            "score": round(p["score"], 1),
            "league_prestige": p["league_prestige"],
        })

    # Iter 145p+r — Attach already-cached AI cutouts (no blocking).
    # Generating cutouts can take 10s+ each via Gemini Nano Banana; doing
    # that synchronously inside the request handler blew past the 30s
    # gateway timeout and the banner never rendered.  Strategy:
    #   1) Look up each star player's cutout in the on-disk cache.
    #   2) Attach `cutout_url` for the hits — instant.
    #   3) Schedule the misses as a background asyncio task so subsequent
    #      requests get the upgraded banner (refresh ~30s later).
    try:
        from player_cutout_generator import (
            cutout_file_path,
            _public_url,
            get_or_generate_cutout,
        )

        missing: List[Dict[str, Any]] = []
        for g in games:
            for side, team_key in (("home_player", "home_team"), ("away_player", "away_team")):
                star = g.get(side)
                if not star or not star.get("id"):
                    continue
                pid = int(star["id"])
                if cutout_file_path(pid):
                    g[side] = {**star, "cutout_url": _public_url(pid)}
                else:
                    missing.append({
                        "side_key": side,
                        "game_fid": g["fixture_id"],
                        "player_id": pid,
                        "player_name": star.get("name"),
                        "team_name": g[team_key]["name"],
                        "photo": star.get("photo"),
                    })

        if missing:
            async def _bg_gen():
                # Sequential, gentle on the LLM quota.
                for m in missing:
                    try:
                        await get_or_generate_cutout(
                            db,
                            player_id=m["player_id"],
                            player_name=m["player_name"],
                            team_name=m["team_name"],
                            reference_photo_url=m["photo"],
                        )
                    except Exception as e:
                        logger.debug("[shock] bg cutout gen failed: %s", e)
                # After all done, retrofit the shock_games doc so the next
                # request returns banners with cutout_url attached.
                try:
                    doc = await db.shock_games.find_one(
                        {"compile_id": f"shock-{date_str}"}, {"_id": 0},
                    )
                    if not doc:
                        return
                    updated = False
                    for g in doc.get("games") or []:
                        for side in ("home_player", "away_player"):
                            s = g.get(side)
                            if not s or not s.get("id") or s.get("cutout_url"):
                                continue
                            if cutout_file_path(int(s["id"])):
                                g[side] = {**s, "cutout_url": _public_url(int(s["id"]))}
                                updated = True
                    if updated:
                        await db.shock_games.update_one(
                            {"compile_id": f"shock-{date_str}"},
                            {"$set": {"games": doc["games"]}},
                        )
                        logger.info(
                            "[shock] retrofitted %s with %d background cutouts",
                            date_str, len(missing),
                        )
                except Exception as e:
                    logger.debug("[shock] retrofit failed: %s", e)

            asyncio.create_task(_bg_gen())
            logger.info(
                "[shock] %s: scheduled %d background cutout generations",
                date_str, len(missing),
            )
    except Exception as e:
        logger.debug("[shock] cutout attach failed: %s", e)

    payload = {
        "compile_id": f"shock-{date_str}",
        "date": date_str,
        "compiled_at": datetime.now(timezone.utc).isoformat(),
        "games": games,
        "count": len(games),
    }
    await db.shock_games.update_one(
        {"compile_id": payload["compile_id"]},
        {"$set": payload},
        upsert=True,
    )
    logger.info(f"[shock] {date_str}: compiled {len(games)} banners")
    return payload


async def get_shock_games_for_date(
    db,
    date_str: Optional[str] = None,
) -> Dict[str, Any]:
    """Read-through helper.  Returns cached or freshly-compiled banners."""
    if not date_str:
        date_str = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    doc = await db.shock_games.find_one({"compile_id": f"shock-{date_str}"}, {"_id": 0})
    if doc and doc.get("count"):
        return doc
    return await compile_shock_games_for_date(db, date_str)
