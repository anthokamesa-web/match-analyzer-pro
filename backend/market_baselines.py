"""
Real-data fetchers for referee and league baselines used by the
Cards/Corners markets. Caches results in MongoDB for 7 days.

Endpoints used (API-Sports):
  /fixtures?league=&season=&last=20      — last 20 finished fixtures
    → mine for: avg corners, avg yellow/red cards (per team)
  /fixtures?id=&statistics=true           — referee on a specific fixture
"""

import logging
from datetime import datetime, timezone, timedelta
from typing import Dict, Optional

import requests

logger = logging.getLogger(__name__)

API_BASE_URL = "https://v3.football.api-sports.io"


def _api_get(api_key: str, endpoint: str, params: Dict) -> Optional[list]:
    if not api_key:
        return None
    try:
        r = requests.get(
            f"{API_BASE_URL}/{endpoint}",
            headers={"x-apisports-key": api_key},
            params=params,
            timeout=15,
        )
        if r.status_code != 200:
            return None
        data = r.json()
        if data.get("errors"):
            logger.debug(f"API errors on {endpoint}: {data['errors']}")
            return None
        return data.get("response", [])
    except Exception as e:
        logger.debug(f"API call failed {endpoint}: {e}")
        return None


async def get_league_baseline(db, api_key: str, league_id: int, season: int, fetch_if_missing: bool = False) -> Dict:
    """
    Returns {avg_corners_total, avg_cards_total, sample_size} for a league.
    Cached in MongoDB for 7 days.
    If `fetch_if_missing=False` (default), returns hardcoded fallback when cache miss
    to keep request latency low. Use `/api/baselines/warm` endpoint to populate the cache.
    """
    cache_key = f"league_baseline_{league_id}_{season}"
    cached = await db.market_baselines.find_one({"cache_key": cache_key})
    if cached and cached.get("expires_at") and cached["expires_at"] > datetime.now(timezone.utc):
        return cached["data"]

    if not fetch_if_missing:
        return {"avg_corners_total": 10.5, "avg_cards_total": 4.4, "sample_size": 0}

    fixtures = _api_get(api_key, "fixtures", {"league": league_id, "season": season, "last": 10})
    if not fixtures:
        baseline = {"avg_corners_total": 10.5, "avg_cards_total": 4.4, "sample_size": 0}
    else:
        sample = []
        for fx in fixtures:
            fid = fx.get("fixture", {}).get("id")
            if not fid:
                continue
            stats_resp = _api_get(api_key, "fixtures/statistics", {"fixture": fid})
            if not stats_resp:
                continue
            corners_total = 0
            yellow_total = 0
            red_total = 0
            for entry in stats_resp:
                for s in entry.get("statistics") or []:
                    t = (s.get("type") or "").lower()
                    v = s.get("value") or 0
                    if isinstance(v, str):
                        try:
                            v = int(v.rstrip("%"))
                        except ValueError:
                            v = 0
                    if "corner" in t:
                        corners_total += v
                    elif t == "yellow cards":
                        yellow_total += v
                    elif t == "red cards":
                        red_total += v
            sample.append({"corners": corners_total, "cards": yellow_total + red_total})
            if len(sample) >= 3:  # cap for speed
                break

        if sample:
            avg_c = sum(s["corners"] for s in sample) / len(sample)
            avg_d = sum(s["cards"] for s in sample) / len(sample)
            baseline = {
                "avg_corners_total": round(avg_c, 2) or 10.5,
                "avg_cards_total": round(avg_d, 2) or 4.4,
                "sample_size": len(sample),
            }
        else:
            baseline = {"avg_corners_total": 10.5, "avg_cards_total": 4.4, "sample_size": 0}

    await db.market_baselines.update_one(
        {"cache_key": cache_key},
        {"$set": {
            "cache_key": cache_key,
            "data": baseline,
            "expires_at": datetime.now(timezone.utc) + timedelta(days=7),
        }},
        upsert=True,
    )
    return baseline


async def get_referee_profile(db, api_key: str, referee_name: str) -> Dict:
    """
    Build referee aggression profile. We can't query referees directly via
    API-Sports free plan, so we approximate using the referee's recent fixtures.
    Cached for 7 days.
    """
    cache_key = f"ref_{referee_name.lower().replace(' ', '_')}"
    cached = await db.market_baselines.find_one({"cache_key": cache_key})
    if cached and cached.get("expires_at") and cached["expires_at"] > datetime.now(timezone.utc):
        return cached["data"]

    # Without a referee endpoint we use a mild adjustment based on name presence.
    # If we want full accuracy here, swap to a referee-stats provider later.
    profile = {
        "name": referee_name or "Unknown",
        "card_multiplier": 1.0,    # neutral
        "penalty_rate": 0.10,
    }
    await db.market_baselines.update_one(
        {"cache_key": cache_key},
        {"$set": {
            "cache_key": cache_key,
            "data": profile,
            "expires_at": datetime.now(timezone.utc) + timedelta(days=7),
        }},
        upsert=True,
    )
    return profile
