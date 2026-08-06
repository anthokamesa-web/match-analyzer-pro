"""Iter 275 — Betway league eligibility filter (schedule x5 pipeline).

Strict yes/no gate used by the Schedule x5 / Top20 / EasyWin builders,
the Daily Slip compiler (Morning / Evening / Smart 5-Leg), and the
Featured Picks Digest to keep every user-facing pick restricted to
leagues Betway actually lists.

Single source of truth: `betway_league_catalog.BETWAY_KNOWN_LEAGUES`.
We deliberately DO NOT delegate to `betway_availability.is_league_available`
because that function does aggressive substring matching against the
Playwright URL map (e.g. "Reserve League" matches "league", "ASEAN
Championship" matches "championship") which lets non-Betway leagues
sneak through.  The Betway KNOWN LEAGUES catalog is a curated
whitelist the user asked us to enforce ("Remember you already have a
list for betway leagues I provided") — treat it as the source of truth.

Extend `betway_league_catalog.BETWAY_KNOWN_LEAGUES` (NOT this file) to
change what counts as Betway-eligible.
"""
from __future__ import annotations

import re
from typing import Optional


def _norm(name: str) -> str:
    return re.sub(r"[^a-z0-9]+", "", (name or "").lower()).strip()


def is_league_betway_eligible(league_name: Optional[str], country: Optional[str] = None) -> bool:
    """Hard yes/no gate against the curated Betway catalog.

    Country is required for a match when the catalog entry declares a
    country (avoids Brazil Serie A vs Italy Serie A cross-matches).
    Match rules, in order:

      1. Country excluded via `is_country_excluded` (Russia) → False.
      2. Country + normalised name EXACT match against a catalog entry
         → True.
      3. Country match + one normalised name is a *contiguous prefix or
         suffix* of the other AND length delta ≤ 6 characters → True.
         This handles "Premier League" ↔ "English Premier League"
         without matching "Reserve League" or "League Cup" to
         "Premier League".
      4. World-scoped catalog entries (country == "world") match any
         input country using rule 2 or 3.
      5. Everything else → False.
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
    # Profesional Argentina", "Primera B Colombia").  Try both the raw
    # query and the country-stripped query so the catalog entry
    # "Liga Profesional" still matches.
    q_alts = {q}
    if country_n and country_n != "world":
        if q.endswith(country_n) and len(q) > len(country_n):
            q_alts.add(q[: -len(country_n)])
        if q.startswith(country_n) and len(q) > len(country_n):
            q_alts.add(q[len(country_n):])

    for entry in BETWAY_KNOWN_LEAGUES:
        entry_country = (entry.get("country") or "").strip().lower()
        entry_name_n = _norm(entry.get("name") or "")
        if not entry_name_n:
            continue

        # Country gate:
        # - When catalog entry has a country: input country must match
        #   (or be empty).  This prevents "Premier League / Russia"
        #   matching the English entry.
        # - When catalog entry is world-scoped: any input country OK.
        if entry_country and entry_country != "world":
            if country_lc and entry_country != country_lc:
                continue

        for cand in q_alts:
            # Rule 2: exact normalised match.
            if entry_name_n == cand:
                return True
            # Rule 3: prefix/suffix within 6 chars.
            if _prefix_suffix_close(entry_name_n, cand, max_delta=6):
                return True

    return False


def _prefix_suffix_close(a: str, b: str, *, max_delta: int) -> bool:
    """True when `a` is a contiguous prefix or suffix of `b` (or vice
    versa) and the length difference is at most `max_delta`.

    Rules out arbitrary substring hits (e.g. "league" ⊂ "premierleague")
    while still allowing minor decorations like "primeraadivision" ↔
    "primeraadivisionperu" (delta = 4).
    """
    if not a or not b:
        return False
    if len(a) > len(b):
        a, b = b, a  # ensure |a| ≤ |b|
    if len(b) - len(a) > max_delta:
        return False
    return b.startswith(a) or b.endswith(a)
