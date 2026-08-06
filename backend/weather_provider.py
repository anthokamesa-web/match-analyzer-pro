"""Open-Meteo weather provider for match-day pace adjustment.

Free, no-key, IP-rate-limited only. Geocoding via Open-Meteo's own
geocoder (also free).  Output is a small dict that downstream pace
models can fold into Corners / Goals projections:

    {
        "city": "London",
        "lat": 51.51, "lon": -0.13,
        "temp_c": 12.4,
        "precipitation_mm": 0.0,    # forecast for kickoff hour
        "wind_kph": 18.5,           # at kickoff
        "is_rain_heavy": False,     # >= 4mm/h
        "is_wind_heavy": False,     # >= 30kph
        "pace_multiplier": 1.0,     # 0.85..1.05 — applied to total goals/corners
        "impact_score": 0.5,        # 0..1 for engine feature scoring
        "source": "open-meteo" | "unavailable",
    }

Cached for 30 minutes per (city, kickoff_iso).
"""
from __future__ import annotations

import logging
import time
from datetime import datetime, timezone
from typing import Dict, Optional

import requests

logger = logging.getLogger(__name__)

_GEO_URL = "https://geocoding-api.open-meteo.com/v1/search"
_FCAST_URL = "https://api.open-meteo.com/v1/forecast"

_CACHE: Dict[str, Dict] = {}
_CACHE_TTL_SEC = 1800  # 30 minutes


def _unavailable(reason: str = "no city/coords") -> Dict:
    return {
        "city": None,
        "lat": None,
        "lon": None,
        "temp_c": None,
        "precipitation_mm": None,
        "wind_kph": None,
        "is_rain_heavy": False,
        "is_wind_heavy": False,
        "pace_multiplier": 1.0,
        "impact_score": 0.5,
        "source": "unavailable",
        "reason": reason,
    }


def _geocode(city: str) -> Optional[Dict]:
    """Resolve city name → lat/lon via Open-Meteo's geocoder."""
    cache_key = f"geo::{city.lower().strip()}"
    cached = _CACHE.get(cache_key)
    if cached and cached["expires_at"] > time.time():
        return cached["data"]
    try:
        r = requests.get(
            _GEO_URL,
            params={"name": city, "count": 1, "language": "en", "format": "json"},
            timeout=8,
        )
        if r.status_code != 200:
            return None
        data = r.json()
        results = data.get("results") or []
        if not results:
            return None
        row = results[0]
        out = {
            "city": row.get("name") or city,
            "lat": float(row.get("latitude")),
            "lon": float(row.get("longitude")),
        }
        _CACHE[cache_key] = {"data": out, "expires_at": time.time() + 86400}
        return out
    except Exception as e:
        logger.debug(f"Geocoding failed for '{city}': {e}")
        return None


def _pace_multiplier(precipitation_mm: float, wind_kph: float) -> float:
    """Empirical pace adjustment.  Heavy rain reduces sharp passing →
    fewer corners, fewer goals.  Heavy wind disrupts long passing →
    similar effect.  Bounded [0.85, 1.05]."""
    mult = 1.0
    if precipitation_mm and precipitation_mm > 1.0:
        # Linear: 0% impact at 0mm, ~10% reduction at 5mm
        mult -= min(0.10, precipitation_mm * 0.02)
    if wind_kph and wind_kph > 20.0:
        mult -= min(0.05, (wind_kph - 20.0) * 0.005)
    if precipitation_mm is not None and precipitation_mm < 0.2 and (wind_kph or 0) < 12.0:
        mult += 0.02  # ideal conditions slight boost
    return round(max(0.85, min(1.05, mult)), 3)


def get_match_weather(
    city: Optional[str],
    kickoff_iso: Optional[str],
    venue_lat: Optional[float] = None,
    venue_lon: Optional[float] = None,
) -> Dict:
    """Fetch weather forecast at venue/city for the kickoff hour.

    Either `city` (we'll geocode) or explicit `venue_lat`/`venue_lon`
    must be provided.  Returns the unavailable structure if anything
    fails — never raises.
    """
    if not city and (venue_lat is None or venue_lon is None):
        return _unavailable("no city or coordinates provided")

    # Resolve coordinates
    if venue_lat is not None and venue_lon is not None:
        coords = {"city": city or "venue", "lat": venue_lat, "lon": venue_lon}
    else:
        coords = _geocode(city)
        if not coords:
            return _unavailable(f"could not geocode '{city}'")

    # Cache key per fixture
    cache_key = f"wx::{coords['lat']:.2f},{coords['lon']:.2f}::{(kickoff_iso or '')[:13]}"
    cached = _CACHE.get(cache_key)
    if cached and cached["expires_at"] > time.time():
        return cached["data"]

    try:
        r = requests.get(
            _FCAST_URL,
            params={
                "latitude": coords["lat"],
                "longitude": coords["lon"],
                "hourly": "temperature_2m,precipitation,wind_speed_10m",
                "forecast_days": 8,
                "timezone": "UTC",
            },
            timeout=8,
        )
        if r.status_code != 200:
            return _unavailable(f"forecast HTTP {r.status_code}")
        data = r.json()
        hourly = data.get("hourly") or {}
        times = hourly.get("time") or []
        temps = hourly.get("temperature_2m") or []
        precips = hourly.get("precipitation") or []
        winds = hourly.get("wind_speed_10m") or []

        # Pick the closest hour to kickoff
        idx = 0
        if kickoff_iso:
            try:
                ko = datetime.fromisoformat(kickoff_iso.replace("Z", "+00:00"))
                ko = ko.astimezone(timezone.utc).replace(minute=0, second=0, microsecond=0)
                target = ko.strftime("%Y-%m-%dT%H:00")
                for i, t in enumerate(times):
                    if t.startswith(target):
                        idx = i
                        break
            except Exception:
                pass

        temp_c = float(temps[idx]) if idx < len(temps) else None
        precip_mm = float(precips[idx]) if idx < len(precips) else 0.0
        wind_kph = float(winds[idx]) * 3.6 if idx < len(winds) else 0.0  # m/s → kph
        wind_kph = round(wind_kph, 1)

        is_rain_heavy = precip_mm >= 4.0
        is_wind_heavy = wind_kph >= 30.0
        mult = _pace_multiplier(precip_mm, wind_kph)
        # Impact score for the engine: 0.0=ideal, 1.0=ruined
        impact = 0.5
        if precip_mm > 0:
            impact = min(1.0, 0.5 + precip_mm * 0.05)
        if wind_kph > 20:
            impact = min(1.0, impact + (wind_kph - 20) * 0.01)

        out = {
            "city": coords.get("city"),
            "lat": coords["lat"],
            "lon": coords["lon"],
            "temp_c": round(temp_c, 1) if temp_c is not None else None,
            "precipitation_mm": round(precip_mm, 2),
            "wind_kph": wind_kph,
            "is_rain_heavy": is_rain_heavy,
            "is_wind_heavy": is_wind_heavy,
            "pace_multiplier": mult,
            "impact_score": round(impact, 2),
            "source": "open-meteo",
        }
        _CACHE[cache_key] = {"data": out, "expires_at": time.time() + _CACHE_TTL_SEC}
        return out
    except Exception as e:
        logger.debug(f"Open-Meteo fetch failed: {e}")
        return _unavailable(f"fetch error: {e}")
