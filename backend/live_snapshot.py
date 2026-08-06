"""
Lightweight live snapshot — fetches in-play fixtures and returns a compact
map { fixture_id: {minute, score, status, lmi, momentum_leader, venue_temp_c} }
that frontend surfaces (homepage, search, big-leagues, halftime, match details)
poll once every 30s to overlay LIVE badges + scoreline + minute.

This is intentionally a thinner shape than /api/live/now-playing — it's the
shape every prediction card needs for the LIVE overlay, nothing more.

Cache: in-memory, 25s TTL (so 30s polling at the frontend always gets fresh
data without burning API-Sports quota).
"""

import logging
import time as _time
from datetime import datetime, timezone
from typing import Dict, Any, Optional

import requests

logger = logging.getLogger(__name__)

API_BASE_URL = "https://v3.football.api-sports.io"
_TTL_SECONDS = 25
_CACHE: Dict[str, Any] = {"at": 0.0, "data": None}


def _fetch_live(api_key: str) -> Optional[list]:
    """Single API-Sports `/fixtures?live=all` call; returns response array."""
    if not api_key:
        return None
    try:
        r = requests.get(
            f"{API_BASE_URL}/fixtures",
            headers={"x-apisports-key": api_key},
            params={"live": "all"},
            timeout=10,
        )
        if r.status_code != 200:
            logger.debug(f"live snapshot HTTP {r.status_code}")
            return None
        body = r.json()
        if body.get("errors"):
            logger.debug(f"live snapshot errors: {body['errors']}")
            return None
        return body.get("response") or []
    except Exception as e:
        logger.warning(f"live snapshot fetch failed: {e}")
        return None


def get_live_snapshot(api_key: str, force: bool = False) -> Dict[str, Any]:
    """
    Returns:
        {
            "fetched_at": ISO,
            "live_count": int,
            "fixtures": {
                "<fixture_id>": {
                    "fixture_id": int,
                    "status": "1H" | "HT" | "2H" | "ET" | "P" | "BT",
                    "minute": int | None,
                    "home_score": int,
                    "away_score": int,
                    "score_str": "1-0",
                    "venue": str | None,
                }
            }
        }

    The keys in `fixtures` are stringified fixture ids so the JSON
    payload survives JSON.stringify on the client without int/string
    type drift.
    """
    now = _time.monotonic()
    if not force and _CACHE.get("data") and (now - _CACHE.get("at", 0)) < _TTL_SECONDS:
        return _CACHE["data"]

    raw = _fetch_live(api_key)
    fixtures: Dict[str, Any] = {}
    if raw:
        for fx in raw:
            try:
                fid = fx["fixture"]["id"]
                status = (fx["fixture"]["status"] or {}).get("short")
                minute = (fx["fixture"]["status"] or {}).get("elapsed")
                # Iter 244 — surface stoppage-time minutes added by the
                # referee (e.g. "45+2'" / "90+5'").  API-Sports exposes
                # this as fixture.status.extra; defaults to None when
                # the match is in normal time.
                minute_extra = (fx["fixture"]["status"] or {}).get("extra")
                hs = (fx.get("goals") or {}).get("home") or 0
                as_ = (fx.get("goals") or {}).get("away") or 0
                home_id = ((fx.get("teams") or {}).get("home") or {}).get("id")
                away_id = ((fx.get("teams") or {}).get("away") or {}).get("id")
                # === Red-card tracking ===
                # API-Sports `events[]` contains goals + cards + subs.
                # We only persist finalised red cards (direct red, or
                # the 2nd-yellow derivative flagged as "Red Card").
                home_reds = 0
                away_reds = 0
                red_events = []
                for ev in fx.get("events") or []:
                    if (ev.get("type") or "").lower() != "card":
                        continue
                    detail = (ev.get("detail") or "").lower()
                    if "red" not in detail and "second yellow" not in detail:
                        continue
                    team_id = (ev.get("team") or {}).get("id")
                    t_minute = (ev.get("time") or {}).get("elapsed") or 0
                    extra = (ev.get("time") or {}).get("extra") or 0
                    stamp = f"{t_minute}{'+' + str(extra) if extra else ''}'"
                    side = "home" if team_id == home_id else ("away" if team_id == away_id else None)
                    if side == "home":
                        home_reds += 1
                    elif side == "away":
                        away_reds += 1
                    red_events.append({
                        "minute": stamp,
                        "team_id": team_id,
                        "team_side": side,
                        "team_name": (ev.get("team") or {}).get("name"),
                        "player_name": (ev.get("player") or {}).get("name"),
                        "detail": ev.get("detail"),
                    })
                fixtures[str(fid)] = {
                    "fixture_id": int(fid),
                    "status": status,
                    "minute": minute,
                    "minute_extra": minute_extra,
                    "home_score": int(hs),
                    "away_score": int(as_),
                    "score_str": f"{hs}-{as_}",
                    "venue": (fx.get("fixture", {}).get("venue") or {}).get("name"),
                    "home_red_cards": home_reds,
                    "away_red_cards": away_reds,
                    "red_card_events": red_events,
                }
            except Exception as e:
                logger.debug(f"live snapshot row skipped: {e}")
                continue

    payload = {
        "fetched_at": datetime.now(timezone.utc).isoformat(),
        "live_count": len(fixtures),
        "fixtures": fixtures,
        "cache_age_s": 0,
    }
    _CACHE["at"] = now
    _CACHE["data"] = payload
    return payload
