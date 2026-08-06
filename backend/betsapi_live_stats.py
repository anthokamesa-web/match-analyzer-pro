"""
Iter 201 — BetsAPI (B365) live-stats fallback for the Live Next-Goal engine.

API-Sports doesn't cover lower-tier leagues (USL League Two, NCAA, friendlies,
women's lower divisions). BetsAPI does. This module exposes a single helper
``fetch_live_stats_for(home_name, away_name)`` that:

* Pulls the BetsAPI in-play list (cached 30 s to protect quota).
* Fuzzy-matches by team name.
* Normalises the BetsAPI ``stats`` block — which stores values as
  ``[home_value, away_value]`` string-arrays — into the engine's
  ``{team_id: {key: value}}`` format.

We return ``team_id == 0`` for home and ``team_id == 1`` for away because
the engine looks the stats up by the team-id field on a per-team basis;
the actual numeric id is irrelevant.

Endpoints used (all on the free plan):
* ``GET /v3/events/inplay?sport_id=1`` — list of in-play events.
* ``GET /v1/event/view?event_id={id}`` — full stats payload for one event.
"""
from __future__ import annotations

import logging
import os
import time
from typing import Any, Dict, List, Optional, Tuple

import requests

logger = logging.getLogger(__name__)

B365_TOKEN = os.environ.get("B365_TOKEN", "")
BASE_URL = "https://api.b365api.com"

_INPLAY_CACHE: Dict[str, Any] = {"at": 0.0, "events": []}
_INPLAY_TTL_SEC = 30


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------

def fetch_live_stats_for(home_name: str, away_name: str) -> Optional[Dict[int, Dict[str, Any]]]:
    """
    Return ``{0: home_stats, 1: away_stats}`` in the same shape as the
    API-Sports normaliser expects, or ``None`` if BetsAPI doesn't have the
    fixture in its live list.
    """
    if not B365_TOKEN:
        return None
    if not home_name or not away_name:
        return None

    found = _find_event(home_name, away_name)
    if not found:
        return None
    ev, reversed_sides = found

    stats = _fetch_event_stats(ev["id"])
    if not stats:
        return None

    block = _normalise_stats_block(stats)
    # If the BetsAPI listing has home/away reversed relative to our slip,
    # swap the per-team stats so 0=user's home and 1=user's away.
    if reversed_sides:
        block = {0: block[1], 1: block[0]}
    return block


def fetch_live_stats_with_meta(home_name: str, away_name: str) -> Optional[Dict[str, Any]]:
    """
    Variant that also returns the live minute + score directly from BetsAPI.
    Useful when API-Sports has the fixture metadata but no live state at all
    (rare — happens with leagues that have full BetsAPI coverage and only
    API-Sports schedule coverage).

    Returns ``None`` when no match.  Otherwise:
        {
          "stats": {0: home_stats, 1: away_stats},
          "minute": int,
          "score": {"home": int, "away": int},
          "status": str,             # "1H" | "HT" | "2H" | "FT" | ...
          "event_id": str,
        }
    """
    if not B365_TOKEN:
        return None
    found = _find_event(home_name, away_name)
    if not found:
        return None
    ev, reversed_sides = found
    stats = _fetch_event_stats(ev["id"])
    if not stats:
        return None
    block = _normalise_stats_block(stats)
    score = _extract_score(ev)
    ht_score = _extract_ht_score(ev)
    if reversed_sides:
        block = {0: block[1], 1: block[0]}
        score = {"home": score["away"], "away": score["home"]}
        if ht_score is not None:
            ht_score = {"home": ht_score["away"], "away": ht_score["home"]}
    return {
        "stats": block,
        "minute": _extract_minute(ev),
        "score": score,
        "ht_score": ht_score,
        "status": _extract_status(ev),
        "event_id": ev.get("id"),
        "reversed_sides": reversed_sides,
    }


# ---------------------------------------------------------------------------
# Internals
# ---------------------------------------------------------------------------

def _fetch_inplay() -> List[Dict[str, Any]]:
    """Pull the in-play list, cached 30s."""
    now = time.time()
    if now - _INPLAY_CACHE["at"] < _INPLAY_TTL_SEC and _INPLAY_CACHE["events"]:
        return _INPLAY_CACHE["events"]
    try:
        r = requests.get(
            f"{BASE_URL}/v3/events/inplay",
            params={"sport_id": 1, "token": B365_TOKEN},
            timeout=15,
        )
        if r.status_code != 200:
            logger.warning(f"BetsAPI inplay HTTP {r.status_code}")
            return _INPLAY_CACHE["events"]
        data = r.json() or {}
        if not data.get("success"):
            logger.warning(f"BetsAPI inplay error: {data.get('error')}")
            return _INPLAY_CACHE["events"]
        events = data.get("results") or []
        _INPLAY_CACHE["events"] = events
        _INPLAY_CACHE["at"] = now
        return events
    except Exception as e:
        logger.warning(f"BetsAPI inplay fetch failed: {e}")
        return _INPLAY_CACHE["events"]


def _fetch_event_stats(event_id: str) -> Optional[Dict[str, List[str]]]:
    """Pull full stats for one event."""
    try:
        r = requests.get(
            f"{BASE_URL}/v1/event/view",
            params={"event_id": event_id, "token": B365_TOKEN},
            timeout=15,
        )
        if r.status_code != 200:
            return None
        data = r.json() or {}
        if not data.get("success") or not data.get("results"):
            return None
        return (data["results"][0] or {}).get("stats") or None
    except Exception as e:
        logger.warning(f"BetsAPI event/view {event_id} failed: {e}")
        return None


def _name_norm(s: str) -> str:
    # Kept as a thin wrapper for any external callers that import this
    # symbol; canonical implementation lives in ``team_name_matching``.
    from team_name_matching import name_norm
    return name_norm(s)


def _strong_tokens(name: str) -> set:
    from team_name_matching import strong_tokens
    return strong_tokens(name)


def _edit_distance(a: str, b: str, cap: int = 3) -> int:
    from team_name_matching import edit_distance
    return edit_distance(a, b, cap)


def _fuzzy_token_match(ta: set, tb: set) -> bool:
    from team_name_matching import fuzzy_token_match
    return fuzzy_token_match(ta, tb)


def _name_match(a: str, b: str) -> bool:
    from team_name_matching import name_match
    return name_match(a, b)


def _find_event(home_name: str, away_name: str) -> Optional[Tuple[Dict[str, Any], bool]]:
    """Locate a BetsAPI inplay event by team names.

    Returns ``(event, reversed_sides)`` where ``reversed_sides`` is True
    when BetsAPI lists the match with home/away swapped relative to the
    requested order (e.g. our slip says "Niger vs Mauritania" but BetsAPI
    has "Mauritania vs Niger").  Callers must swap per-team stats and the
    score in that case so the engine still sees team 0 = our home.
    """
    events = _fetch_inplay()
    # Pass 1 — exact-order match (preferred).
    for ev in events:
        h = (ev.get("home") or {}).get("name", "")
        a = (ev.get("away") or {}).get("name", "")
        if _name_match(h, home_name) and _name_match(a, away_name):
            return ev, False
    # Pass 2 — reversed-order match.  Some BetsAPI feeds list the
    # historically-stronger or alphabetically-first team as "home" even
    # when the bookmaker (Betway) lists the opposite.
    for ev in events:
        h = (ev.get("home") or {}).get("name", "")
        a = (ev.get("away") or {}).get("name", "")
        if _name_match(h, away_name) and _name_match(a, home_name):
            return ev, True
    return None


def _i(arr: List[str], idx: int) -> int:
    """Safe int coerce from BetsAPI's string-array values."""
    try:
        v = arr[idx] if arr and idx < len(arr) else 0
        if isinstance(v, str) and v.endswith("%"):
            v = v.rstrip("%")
        return int(float(v))
    except Exception:
        return 0


def _normalise_stats_block(stats: Dict[str, List[str]]) -> Dict[int, Dict[str, Any]]:
    """
    BetsAPI's ``stats`` is keyed by metric, each value is a
    ``[home_value, away_value]`` string-array.  We invert that into
    per-team dicts using engine-conventional keys.

    Returns ``{0: home_stats, 1: away_stats}``.
    """
    def per_side(idx: int) -> Dict[str, Any]:
        return {
            "dangerous_attacks": _i(stats.get("dangerous_attacks", []), idx),
            "attacks":           _i(stats.get("attacks", []), idx),
            "shots_on_target":   _i(stats.get("on_target", []), idx),
            "shots_off_target":  _i(stats.get("off_target", []), idx),
            "total_shots":       _i(stats.get("on_target", []), idx) + _i(stats.get("off_target", []), idx),
            "corners":           _i(stats.get("corners", []), idx),
            "ball_possession":   _i(stats.get("possession_rt", []), idx),
            "red_cards":         _i(stats.get("redcards", []), idx),
            "yellow_cards":      _i(stats.get("yellowcards", []), idx),
            # BetsAPI doesn't expose xG, blocked, big_chances directly — leave 0.
            "blocked_shots":     0,
            "big_chances":       0,
            "expected_goals":    0,
        }
    return {0: per_side(0), 1: per_side(1)}


def _extract_minute(ev: Dict[str, Any]) -> int:
    tmr = ev.get("timer") or {}
    try:
        return int(tmr.get("tm") or 0)
    except Exception:
        return 0


def _extract_score(ev: Dict[str, Any]) -> Dict[str, int]:
    ss = ev.get("ss") or ""
    try:
        if "-" in ss:
            h, a = ss.split("-", 1)
            return {"home": int(h.strip()), "away": int(a.strip())}
    except Exception:
        pass
    return {"home": 0, "away": 0}


def _extract_ht_score(ev: Dict[str, Any]) -> Optional[Dict[str, int]]:
    """Pull the 1st-half (period 1) score from BetsAPI's ``scores`` block.

    Returns ``None`` when the match hasn't reached half-time yet — the
    period 1 entry is only populated once the period ends.
    """
    scores = ev.get("scores") or {}
    p1 = scores.get("1") or scores.get(1)
    if not isinstance(p1, dict):
        return None
    try:
        h = int(p1.get("home"))
        a = int(p1.get("away"))
        return {"home": h, "away": a}
    except (TypeError, ValueError):
        return None


def _extract_status(ev: Dict[str, Any]) -> str:
    """Map BetsAPI timer.tt → engine status code."""
    tmr = ev.get("timer") or {}
    tt = str(tmr.get("tt") or "")
    if tt == "1":
        return "1H"
    if tt == "2":
        return "2H"
    ts = ev.get("time_status")
    if str(ts) == "2":
        return "1H"   # in-play, period unknown
    return "LIVE"
