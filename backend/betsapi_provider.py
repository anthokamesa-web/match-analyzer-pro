"""
BetsAPI (B365) fallback provider.

Used as a secondary source when API-Sports is unavailable or has no result
for a given fixture. Maps B365 fixture data into the same shape we already
use internally so the settle / now-playing / fixture-ingestion pipelines
can consume it transparently.
"""

from __future__ import annotations
import os
import re
import logging
import requests
from typing import Dict, List, Optional
from datetime import datetime, timezone, timedelta

logger = logging.getLogger(__name__)

B365_TOKEN = os.environ.get("B365_TOKEN", "")
BASE = "https://api.b365api.com/v3"

FOOTBALL_SPORT_ID = 1


_TOKEN_PARAM_RE = re.compile(r"(token=)[^&\s'\")]*", re.IGNORECASE)


def redact_token(text: object) -> str:
    """Mask ``token=...`` so the API key never reaches the logs (requests
    puts the full URL, query string included, in its exception messages)."""
    out = _TOKEN_PARAM_RE.sub(r"\1***", str(text))
    if B365_TOKEN:
        out = out.replace(B365_TOKEN, "***")
    return out


def _token_ok() -> bool:
    return bool(B365_TOKEN)


def _get(path: str, params: Optional[Dict] = None, timeout: int = 15) -> Optional[Dict]:
    if not _token_ok():
        return None
    p = dict(params or {})
    p["token"] = B365_TOKEN
    try:
        r = requests.get(f"{BASE}{path}", params=p, timeout=timeout)
        if r.status_code != 200:
            logger.warning(f"B365 {path} -> HTTP {r.status_code}")
            return None
        data = r.json()
        if not data.get("success"):
            return None
        return data
    except Exception as e:
        logger.warning(f"B365 {path} failed: {redact_token(e)}")
        return None


def fetch_ended_on_date(date_str: str, page: int = 1) -> List[Dict]:
    """`date_str` format YYYYMMDD."""
    d = _get("/events/ended", {"sport_id": FOOTBALL_SPORT_ID, "day": date_str, "page": page})
    return (d or {}).get("results", []) or []


def fetch_inplay() -> List[Dict]:
    d = _get("/events/inplay", {"sport_id": FOOTBALL_SPORT_ID})
    return (d or {}).get("results", []) or []


def fetch_upcoming(date_str: str, page: int = 1) -> List[Dict]:
    d = _get("/events/upcoming", {"sport_id": FOOTBALL_SPORT_ID, "day": date_str, "page": page})
    return (d or {}).get("results", []) or []


def _normalise_score(ss: Optional[str]) -> Optional[Dict]:
    """Input like '2-1' → {home:2, away:1}."""
    if not ss or "-" not in ss:
        return None
    try:
        h, a = ss.split("-", 1)
        return {"home": int(h.strip()), "away": int(a.strip())}
    except Exception:
        return None


def find_ended_match(home_name: str, away_name: str, when: datetime, tol_hours: int = 36) -> Optional[Dict]:
    """
    Best-effort result lookup: scan ended events on the date (and ±1 day) for a
    home/away name match. Returns a dict {home, away, score, time, league} or None.
    """
    if not _token_ok() or not home_name or not away_name:
        return None
    home_l, away_l = home_name.lower().strip(), away_name.lower().strip()
    for delta in (0, -1, 1):
        d = (when + timedelta(days=delta)).strftime("%Y%m%d")
        for page in (1, 2):
            evs = fetch_ended_on_date(d, page=page)
            if not evs:
                break
            for ev in evs:
                h = (ev.get("home") or {}).get("name", "").lower().strip()
                a = (ev.get("away") or {}).get("name", "").lower().strip()
                if not h or not a:
                    continue
                if (home_l in h or h in home_l) and (away_l in a or a in away_l):
                    return {
                        "home": ev.get("home", {}).get("name"),
                        "away": ev.get("away", {}).get("name"),
                        "score": _normalise_score(ev.get("ss")),
                        "time": ev.get("time"),
                        "league": (ev.get("league") or {}).get("name"),
                        "source": "betsapi",
                    }
    return None
