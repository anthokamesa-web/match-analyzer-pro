"""Iter 275 — Betway league eligibility filter (schedule x5 pipeline).

Strict yes/no gate used by the Schedule x5 / Top20 / EasyWin builders,
the Daily Slip compiler (Morning / Evening / Smart 5-Leg), and the
Featured Picks Digest to keep every user-facing pick restricted to
leagues Betway actually lists.

Sources of truth (checked in order):

  1. `betway_league_catalog.BETWAY_KNOWN_LEAGUES` — curated whitelist.
  2. `db.betway_league_extensions` — leagues auto-discovered daily by
     `betway_catalog_sync.sync_betway_catalog` (Iter 275e).  Read once
     per process and refreshed on a 10-min in-memory TTL so the filter
     stays cheap under high call volumes but still picks up new
     additions between restarts.

We deliberately DO NOT delegate to
`betway_availability.is_league_available` because that function does
aggressive substring matching against the Playwright URL map (e.g.
"Reserve League" was matching "league") which let non-Betway leagues
sneak through.

Extend `BETWAY_KNOWN_LEAGUES` manually to add a canonical entry, or
let the daily catalog-sync cron add it to `betway_league_extensions`
automatically — either source is honoured here.
"""
from __future__ import annotations

import re
import threading
import time
from typing import List, Optional, Set, Tuple

_EXT_TTL_S = 10 * 60
_EXT_CACHE: Set[Tuple[str, str]] = set()
_EXT_UPDATED_AT: float = 0.0
_EXT_LOCK = threading.Lock()
_DB = None


def attach_db(db) -> None:
    """Wire the Mongo handle so the filter can honour catalog extensions.

    Called once on server startup — a no-op when called with the same
    handle twice.  Filter still works without this wiring; it just
    doesn't see the auto-discovered extensions.
    """
    global _DB
    _DB = db


async def refresh_extensions(force: bool = False) -> int:
    """Populate the in-memory extensions cache from Mongo.

    Returns the number of extensions loaded.  Fails-open — never
    raises, so the filter stays functional if the DB is briefly
    unavailable.
    """
    global _EXT_CACHE, _EXT_UPDATED_AT
    if _DB is None:
        return 0
    if not force and (time.time() - _EXT_UPDATED_AT) < _EXT_TTL_S:
        return len(_EXT_CACHE)
    try:
        keys: Set[Tuple[str, str]] = set()
        async for doc in _DB["betway_league_extensions"].find({}, {
            "_id": 0, "country_normalized": 1, "normalized": 1,
        }):
            k = (doc.get("country_normalized") or "", doc.get("normalized") or "")
            if k[1]:
                keys.add(k)
        with _EXT_LOCK:
            _EXT_CACHE = keys
            _EXT_UPDATED_AT = time.time()
        return len(keys)
    except Exception:
        return 0


def _norm(name: str) -> str:
    return re.sub(r"[^a-z0-9]+", "", (name or "").lower()).strip()


def _extension_match(country_lc: str, q_alts: List[str]) -> bool:
    """Check the in-memory extensions cache.  Same country + prefix/
    suffix rules as the catalog match.
    """
    if not _EXT_CACHE:
        return False
    country_n = _norm(country_lc)
    for ext_country_n, ext_name_n in _EXT_CACHE:
        if not ext_name_n:
            continue
        if ext_country_n and country_n and ext_country_n != country_n:
            continue
        for cand in q_alts:
            if ext_name_n == cand:
                return True
            if _prefix_suffix_close(ext_name_n, cand, max_delta=6):
                return True
    return False


def is_league_betway_eligible(league_name: Optional[str], country: Optional[str] = None) -> bool:
    """Hard yes/no gate against the curated Betway catalog + auto-
    discovered extensions.

    Country is required for a match when the catalog entry declares a
    country (avoids Brazil Serie A vs Italy Serie A cross-matches).
    Match rules, in order:

      1. Country excluded via `is_country_excluded` (Russia) → False.
      2. Country + normalised name EXACT match against a catalog entry
         → True.
      3. Country match + one normalised name is a *contiguous prefix or
         suffix* of the other AND length delta ≤ 6 characters → True.
      4. World-scoped catalog entries (country == "world") match any
         input country using rule 2 or 3.
      5. Extensions cache checked with the same rules.
      6. Everything else → False.
    """
    if not league_name:
        return False
    try:
        from betway_league_catalog import BETWAY_KNOWN_LEAGUES, is_country_excluded
    except Exception:
        return False

    if country and is_country_excluded(country):
        return False

    q = _norm(league_name)
    if not q:
        return False
    country_lc = (country or "").strip().lower()
    country_n = _norm(country_lc)

    # Some feeds embed the country in the league string ("Liga
    # Profesional Argentina").  Try both the raw query and the country-
    # stripped query so the catalog entry "Liga Profesional" still
    # matches.
    q_alts = [q]
    if country_n and country_n != "world":
        if q.endswith(country_n) and len(q) > len(country_n):
            q_alts.append(q[: -len(country_n)])
        if q.startswith(country_n) and len(q) > len(country_n):
            q_alts.append(q[len(country_n):])

    for entry in BETWAY_KNOWN_LEAGUES:
        entry_country = (entry.get("country") or "").strip().lower()
        entry_name_n = _norm(entry.get("name") or "")
        if not entry_name_n:
            continue

        if entry_country and entry_country != "world":
            if country_lc and entry_country != country_lc:
                continue

        for cand in q_alts:
            if entry_name_n == cand:
                return True
            if _prefix_suffix_close(entry_name_n, cand, max_delta=6):
                return True

    # Rule 5 — auto-discovered extensions (Iter 275e).
    if _extension_match(country_lc, q_alts):
        return True

    return False


def _prefix_suffix_close(a: str, b: str, *, max_delta: int) -> bool:
    """True when `a` is a contiguous prefix or suffix of `b` (or vice
    versa) and the length difference is at most `max_delta`.
    """
    if not a or not b:
        return False
    if len(a) > len(b):
        a, b = b, a
    if len(b) - len(a) > max_delta:
        return False
    return b.startswith(a) or b.endswith(a)
