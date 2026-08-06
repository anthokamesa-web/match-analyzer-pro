"""Iter 275 — Betway league eligibility filter (schedule x5 pipeline).

Single source of truth used by the Schedule x5 Odds (DC + HT) pipeline
to keep the accumulator restricted to leagues that Betway actually
lists.  Delegates entirely to the existing catalog so we don't
duplicate league definitions:

  1. `betway_availability.is_league_available` — checks the live
     Playwright cache first, then falls back to
     `betway_league_catalog.BETWAY_KNOWN_LEAGUES`.
  2. Returns True for Betway-eligible, False otherwise.  Never None
     — the caller wants a hard yes/no gate so it can drop non-eligible
     fixtures deterministically.

Extend `betway_league_catalog.BETWAY_KNOWN_LEAGUES` (NOT this file) to
change what counts as Betway-eligible.
"""
from __future__ import annotations

import re
from typing import Optional


def _local_normalize(name: str) -> str:
    """Cheap, side-effect-free normaliser.

    Kept inline so this module works even when `betway_availability`
    can't be imported (e.g. tests without FERNET_KEY in env).  Mirrors
    the semantics of `betway_automation._normalize_team` for league
    strings: lowercase + strip non-alphanumeric.
    """
    return re.sub(r"[^a-z0-9]+", "", (name or "").lower()).strip()


def is_league_betway_eligible(league_name: Optional[str], country: Optional[str] = None) -> bool:
    """Hard yes/no gate for the x5 Odds (DC + HT) pipeline.

    Tries the live Betway availability cache first (via
    `is_league_available`) then falls back to the hard-coded
    `BETWAY_KNOWN_LEAGUES` catalog.  Returns False for the None
    verdict so the pipeline stays strict — better to drop a
    marginal fixture than compile an accumulator with a league
    Betway doesn't actually list.
    """
    try:
        from betway_availability import is_league_available
        verdict = is_league_available(league_name, country)
    except Exception:
        verdict = None

    if verdict is True:
        return True
    if verdict is False:
        return False
    return _catalog_only_match(league_name, country)


def _catalog_only_match(league_name: Optional[str], country: Optional[str]) -> bool:
    """Deterministic catalog lookup used as fallback.

    Compares locally-normalised names + (when provided) country to
    `BETWAY_KNOWN_LEAGUES`.  Substring matches allowed so
    "Premier League" (catalog) matches API-Sports's
    "Premier League" regardless of trailing suffixes.
    """
    if not league_name:
        return False
    try:
        from betway_league_catalog import BETWAY_KNOWN_LEAGUES, is_country_excluded
    except Exception:
        return False

    if country and is_country_excluded(country):
        return False

    norm_query = _local_normalize(league_name)
    if not norm_query:
        return False
    country_lc = (country or "").strip().lower()
    for entry in BETWAY_KNOWN_LEAGUES:
        entry_country = (entry.get("country") or "").strip().lower()
        entry_name = _local_normalize(entry.get("name") or "")
        if not entry_name:
            continue
        if country_lc and entry_country and entry_country != country_lc:
            continue
        if entry_name == norm_query:
            return True
        if entry_name in norm_query or norm_query in entry_name:
            return True
    return False
