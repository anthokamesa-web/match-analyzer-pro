"""Ticket 288530 — "Betway-supported leagues" filter for the autopilot.

The schedule marks far more leagues `betway_eligible` than Betway Canada
actually lists, so Single bets kept picking games the bot can never find
(Bosnian / Azerbaijani cups, Uganda Premier League, National League North…).

A league is treated as supported when the bot's own history or a known
Betway page proves it:

- ALLOW  the (league, country) reached Betway's bet slip before (placed,
         no_confirmation, place_bet, no_booking_code, market not found…)
- ALLOW  the (league, country) has an exact, country-correct Betway page
         in the hard-coded maps
- BLOCK  Betway reported the country or league as missing
         (country_not_found / league_not_found; a failed menu load,
         "menu_load_failed", is never recorded)
- ALLOW  confederation competitions ("World" country: AFC/UEFA/CONCACAF/
         CONMEBOL/CAF/OFC) unless that competition itself failed
- BLOCK  2+ "match not found" results with no success
- ALLOW  any other league in a country where a bet already reached Betway
- BLOCK  everything else (country never seen on Betway)

Keys are (league, country) so "Premier League" in Uganda never affects
"Premier League" in England. History is re-read at most every 10 min.
"""
from __future__ import annotations

import logging
import time
from collections import Counter
from typing import Any, Dict, List, Optional, Set, Tuple

logger = logging.getLogger(__name__)

_CACHE_TTL_S = 600
_MATCH_NOT_FOUND_LIMIT = 2
_REACHED_STAGES = {
    "placed", "no_confirmation", "place_bet", "no_booking_code",
    "verified_pre_place",
}
_REACHED_STATES = {"placed", "settled", "needs_review"}
_MNF_PREFIXES = ("match_not_found", "couldn't locate", "betway doesn't currently list")

_cache: Dict[str, object] = {"at": 0.0}


def _key(value: Optional[str]) -> str:
    from betway_automation import _alnum_key
    return _alnum_key(value)


def _intl_keys() -> Set[str]:
    import betway_automation as ba
    return set(ba._INTL_COUNTRY_KEYS)


def _static_page(league: str, country: str) -> Optional[str]:
    """Exact (no substring) hit in the hard-coded maps, country-checked."""
    import betway_automation as ba
    norm = ba._normalize_team(league or "")
    cmap = ba._COUNTRY_LEAGUE_URL_MAP.get(ba._normalize_team(country or ""))
    if cmap and norm in cmap:
        return cmap[norm]
    for mp in (ba._LEAGUE_URL_MAP, ba.DYNAMIC_LEAGUE_URL_MAP):
        path = mp.get(norm)
        if path and ba._league_path_fits_country(path, country, league):
            return path
    return None


def _stage_of(doc: dict) -> str:
    timeline = doc.get("timeline") or []
    note = (timeline[-1].get("note") if timeline else "") or ""
    return note.split("stage=", 1)[1].strip() if "stage=" in note else ""


async def _load_history(db) -> dict:
    reached: Set[Tuple[str, str]] = set()
    league_absent: Set[Tuple[str, str]] = set()
    country_absent: Set[str] = set()
    mnf: Counter = Counter()
    cursor = db.auto_bet_tickets.find(
        {"request.country": {"$nin": [None, ""]}},
        {"_id": 0, "state": 1, "timeline": 1, "skipped_selections": 1,
         "request.league": 1, "request.country": 1},
    )
    async for doc in cursor:
        req = doc.get("request") or {}
        pair = (_key(req.get("league")), _key(req.get("country")))
        if not all(pair):
            continue
        reasons = [
            (s.get("reason") or "").strip().lower()
            for s in (doc.get("skipped_selections") or [])
        ]
        if (doc.get("state") in _REACHED_STATES
                or _stage_of(doc) in _REACHED_STAGES
                or any(r.startswith("couldn't find market") for r in reasons)):
            reached.add(pair)
        elif any(r.startswith("country_not_found") for r in reasons):
            # "World"/"Europe"/... were never real Betway country rows -
            # those records are artefacts of the old menu navigation.
            if pair[1] not in _intl_keys():
                country_absent.add(pair[1])
        elif any(r.startswith("league_not_found") for r in reasons):
            league_absent.add(pair)
        elif any(r.startswith(_MNF_PREFIXES) for r in reasons):
            mnf[pair] += 1
    # Only countries where a bet actually reached Betway count as covered;
    # a hard-coded top-league page doesn't prove the country's cups/lower
    # tiers are listed (Serbia/Ukraine "Cup" failed that way).
    proven_countries = {c for _, c in reached}
    return {
        "reached": reached,
        "league_absent": league_absent,
        "country_absent": country_absent - {c for _, c in reached},
        "mnf": mnf,
        "proven_countries": proven_countries,
    }


async def get_history(db) -> dict:
    now = time.time()
    if now - float(_cache.get("at") or 0) > _CACHE_TTL_S or "data" not in _cache:
        _cache["data"] = await _load_history(db)
        _cache["at"] = now
    return _cache["data"]  # type: ignore[return-value]


def verdict(history: dict, league: Optional[str], country: Optional[str]) -> Tuple[bool, str]:
    lk, ck = _key(league), _key(country)
    if not lk or not ck:
        return True, "no_country_info"
    if (lk, ck) in history["reached"]:
        return True, "reached_betway_before"
    if _static_page(league or "", country or ""):
        return True, "known_betway_page"
    if ck in _intl_keys():
        # Confederation competitions (AFC/UEFA/CONCACAF/CONMEBOL/CAF/OFC...)
        # have no country row; judge them per competition.
        import betway_automation as ba
        if ba._intl_confederation(league):
            if (lk, ck) in history["league_absent"]:
                return False, "league_not_on_betway"
            if history["mnf"].get((lk, ck), 0) >= _MATCH_NOT_FOUND_LIMIT:
                return False, "match_not_found_repeatedly"
            return True, "international_competition"
        return False, "international_not_verified"
    if ck in history["country_absent"]:
        return False, "country_not_on_betway"
    if (lk, ck) in history["league_absent"]:
        return False, "league_not_on_betway"
    if history["mnf"].get((lk, ck), 0) >= _MATCH_NOT_FOUND_LIMIT:
        return False, "match_not_found_repeatedly"
    if ck in history["proven_countries"]:
        return True, "country_on_betway"
    return False, "country_not_verified_on_betway"


async def filter_supported(
    db,
    items: List[Dict[str, Any]],
    *,
    league_key: str = "league_name",
    country_key: str = "league_country",
) -> Tuple[List[Dict[str, Any]], Dict[str, int]]:
    """Drop items whose league `verdict()` rejects.

    Returns ``(kept, removed_by_reason)``.  Uses the same ``get_history``
    as the Single autopilot.  If history can't be loaded the list is
    returned untouched (same fail-open as Single).
    """
    try:
        history = await get_history(db)
    except Exception as e:
        logger.warning(f"[betway-supported] history load failed: {e}; not filtering")
        return list(items), {}
    kept: List[Dict[str, Any]] = []
    removed: Dict[str, int] = {}
    for it in items:
        ok, why = verdict(history, it.get(league_key), it.get(country_key))
        if ok:
            kept.append(it)
        else:
            removed[why] = removed.get(why, 0) + 1
    return kept, removed
