"""
Live "Now Playing" — fetches in-play matches with LMI from API-Sports.
Combines /fixtures?live=all + /fixtures/statistics for each.
Cached in MongoDB for 60 seconds to avoid burning API quota.
"""

import logging
from datetime import datetime, timezone, timedelta
from typing import Dict, List, Optional

import requests

from halftime_lmi import _calc_lmi, _fetch_fixture_statistics

logger = logging.getLogger(__name__)

API_BASE_URL = "https://v3.football.api-sports.io"

CACHE_KEY = "live_now_playing"
CACHE_TTL_SEC = 60


def _betway_available(home: str, away: str, league: Optional[str], country: Optional[str]) -> Optional[bool]:
    """Best-effort lookup against the in-memory Betway cache.  Returns
    True / False / None (unknown — cache stale or league not mapped).
    Lazy import keeps this module import-light."""
    try:
        from betway_availability import is_match_available
        return is_match_available(home, away, league, country=country)
    except Exception:
        return None


def _fetch_live_fixtures(api_key: str) -> List[Dict]:
    if not api_key:
        return []
    try:
        r = requests.get(
            f"{API_BASE_URL}/fixtures",
            headers={"x-apisports-key": api_key},
            params={"live": "all"},
            timeout=15,
        )
        if r.status_code != 200:
            return []
        data = r.json()
        if data.get("errors"):
            logger.debug(f"Live fixtures errors: {data['errors']}")
            return []
        return data.get("response", []) or []
    except Exception as e:
        logger.warning(f"Live fixtures fetch failed: {e}")
        return []


async def get_now_playing(db, api_key: str, max_matches: int = 30, force_refresh: bool = False) -> Dict:
    """
    Returns {
        'live_count': int,
        'matches': [
            {
                'fixture_id', 'home_team', 'away_team', 'league', 'status',
                'minute', 'score', 'lmi': {home, away}, 'momentum_leader': 'home'|'away'|'tied',
                'in_play_signals': [...],
            }
        ],
        'fetched_at': iso8601,
        'cached': bool,
    }
    """
    now = datetime.now(timezone.utc)

    if not force_refresh:
        cached = await db.live_cache.find_one({"cache_key": CACHE_KEY}, {"_id": 0})
        if cached and cached.get("expires_at"):
            exp = cached["expires_at"]
            # MongoDB returns naive UTC datetimes — normalise before compare
            if exp.tzinfo is None:
                exp = exp.replace(tzinfo=timezone.utc)
            if exp > now:
                cached_data = cached["data"]
                cached_data["cached"] = True
                return cached_data

    fixtures = _fetch_live_fixtures(api_key)
    matches: List[Dict] = []

    for fx in fixtures[:max_matches]:
        try:
            fx_id = fx["fixture"]["id"]
            status = fx["fixture"]["status"]["short"]
            minute = fx["fixture"]["status"].get("elapsed")
            # Iter 244 — referee-added stoppage time (e.g. "45+2'").
            # API-Sports surfaces this on fixture.status.extra; absent
            # or None when the match is in normal time.
            minute_extra = fx["fixture"]["status"].get("extra")
            home_team = fx["teams"]["home"]
            away_team = fx["teams"]["away"]
            home_g = (fx.get("goals") or {}).get("home", 0) or 0
            away_g = (fx.get("goals") or {}).get("away", 0) or 0

            stats = _fetch_fixture_statistics(api_key, fx_id)
            home_lmi = _calc_lmi(stats.get(home_team["id"], {}))
            away_lmi = _calc_lmi(stats.get(away_team["id"], {}))

            # Red-card count per team — reshapes in-play signals.  A team
            # down to 10 men has a markedly lower win probability; we flag
            # the opponent's Over/BTTS picks and warn on the affected
            # side's Win pick.
            home_reds = 0
            away_reds = 0
            red_events: List[Dict] = []
            for ev in fx.get("events") or []:
                if (ev.get("type") or "").lower() != "card":
                    continue
                detail = (ev.get("detail") or "").lower()
                if "red" not in detail and "second yellow" not in detail:
                    continue
                tid = (ev.get("team") or {}).get("id")
                side = "home" if tid == home_team["id"] else ("away" if tid == away_team["id"] else None)
                if side == "home":
                    home_reds += 1
                elif side == "away":
                    away_reds += 1
                t_el = (ev.get("time") or {}).get("elapsed") or 0
                red_events.append({
                    "minute": int(t_el),
                    "team_side": side,
                    "team_name": (ev.get("team") or {}).get("name"),
                    "player_name": (ev.get("player") or {}).get("name"),
                    "detail": ev.get("detail"),
                })

            momentum = "tied"
            if home_lmi - away_lmi >= 0.10:
                momentum = "home"
            elif away_lmi - home_lmi >= 0.10:
                momentum = "away"

            signals = []
            if status == "HT" and home_g == 0 and away_g == 0:
                if home_lmi >= 0.55:
                    signals.append(f"⚡ {home_team['name']} dominating — Over 1.5 FT possible")
                if away_lmi >= 0.55:
                    signals.append(f"⚡ {away_team['name']} dominating — Over 1.5 FT possible")
            if (home_lmi + away_lmi) >= 0.95 and minute and minute >= 45:
                signals.append("🔥 High pace — Over goals trending")

            # Red-card-driven in-play signals.
            if home_reds and not away_reds:
                signals.append(
                    f"🟥 {home_team['name']} down to {11 - home_reds} — fade home Win, lean {away_team['name']}/Over"
                )
            elif away_reds and not home_reds:
                signals.append(
                    f"🟥 {away_team['name']} down to {11 - away_reds} — fade away Win, lean {home_team['name']}/Over"
                )
            elif home_reds and away_reds:
                signals.append("🟥🟥 Both teams reduced — game opens up, lean Over FT goals")

            matches.append({
                "fixture_id": fx_id,
                "home_team": {"id": home_team["id"], "name": home_team["name"], "logo": home_team.get("logo")},
                "away_team": {"id": away_team["id"], "name": away_team["name"], "logo": away_team.get("logo")},
                "league": {
                    "id": fx["league"]["id"],
                    "name": fx["league"]["name"],
                    "country": fx["league"].get("country"),
                    "logo": fx["league"].get("logo"),
                },
                "status": status,
                "minute": minute,
                "minute_extra": minute_extra,
                "score": {"home": home_g, "away": away_g},
                "lmi": {"home": home_lmi, "away": away_lmi, "combined": round(home_lmi + away_lmi, 3)},
                "momentum_leader": momentum,
                "in_play_signals": signals,
                "red_cards": {
                    "home": home_reds,
                    "away": away_reds,
                    "events": red_events,
                },
                # Iter 105 — surface Betway availability so the live card
                # can render a "Live on Betway" badge.  None = unknown
                # (cache stale / league not mapped) — frontend hides badge.
                "betway_available": _betway_available(
                    home_team["name"], away_team["name"],
                    fx["league"].get("name"), fx["league"].get("country"),
                ),
            })
        except Exception as e:
            logger.debug(f"Live fixture parse failed: {e}")
            continue

    # Sort by combined LMI desc (most active first), then by minute
    matches.sort(key=lambda m: (m["lmi"]["combined"], m.get("minute") or 0), reverse=True)

    payload = {
        "live_count": len(matches),
        "matches": matches,
        "fetched_at": now.isoformat(),
        "cached": False,
    }

    await db.live_cache.update_one(
        {"cache_key": CACHE_KEY},
        {"$set": {
            "cache_key": CACHE_KEY,
            "data": payload,
            "expires_at": now + timedelta(seconds=CACHE_TTL_SEC),
        }},
        upsert=True,
    )
    return payload
