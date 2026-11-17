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

    See :func:`league_betway_eligibility_reason` for a version that
    also returns the first-reject reason (used by the fixture
    diagnostic to surface the actual live filter verdict).
    """
    verdict, _reason = league_betway_eligibility_reason(league_name, country)
    return verdict


def league_betway_eligibility_reason(
    league_name: Optional[str], country: Optional[str] = None,
) -> Tuple[bool, str]:
    """Iter 301 — ``(verdict, reason)`` form.  Reasons:

    * ``"ok"`` — matched the catalog or an extension.
    * ``"missing_league_name"`` — caller passed an empty league name.
    * ``"country_excluded"`` — country is blacklisted.
    * ``"league_not_in_catalog"`` — neither the raw name, any of its
      verified aliases, nor the auto-discovered extensions matched.
    * ``"catalog_load_failed"`` — defensive; catalog import blew up.

    The reason propagates verbatim to the fixture diagnostic so
    operators can see WHY a pick dropped out of the autopilot
    pipeline instead of just "False".
    """
    if not league_name:
        return False, "missing_league_name"
    try:
        from betway_league_catalog import BETWAY_KNOWN_LEAGUES, is_country_excluded
        from betway_leagues_seed import INTL
    except Exception:
        return False, "catalog_load_failed"

    if country and is_country_excluded(country):
        return False, "country_excluded"

    q = _norm(league_name)
    if not q:
        return False, "missing_league_name"
    country_lc = (country or "").strip().lower()
    country_n = _norm(country_lc)

    q_alts = [q]
    if country_n and country_n != "world":
        if q.endswith(country_n) and len(q) > len(country_n):
            q_alts.append(q[: -len(country_n)])
        if q.startswith(country_n) and len(q) > len(country_n):
            q_alts.append(q[len(country_n):])

    # Iter 300 / 301 — expand the candidate queries using the
    # verified aliases shipped in ``betway_leagues_seed.INTL``.
    # Catalog rows themselves don't carry aliases (kept minimal),
    # so a provider like API-Sports sending
    # ``"Africa Cup of Nations - Qualification"`` wouldn't match
    # catalog's ``"Africa Cup of Nations Qualifying"`` by prefix/
    # suffix (delta 2 but the diverging tail blocks the rule).
    # Resolving provider-side aliases to the canonical name FIRST
    # lets the same catalog entry serve every known spelling.
    try:
        for row in list(INTL):
            aliases = row.get("app_aliases") or []
            canonical_n = _norm(row.get("betway_name") or "")
            if not canonical_n:
                continue
            for alias in aliases:
                if _norm(alias) == q:
                    q_alts.append(canonical_n)
                    break
    except Exception:
        pass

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
                return True, "ok"
            if _prefix_suffix_close(entry_name_n, cand, max_delta=6):
                return True, "ok"

    # Rule 5 — auto-discovered extensions (Iter 275e).
    if _extension_match(country_lc, q_alts):
        return True, "ok"

    return False, "league_not_in_catalog"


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
