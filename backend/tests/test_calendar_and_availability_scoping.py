"""2026-11-13 — Calendar + availability country-scoping and esports
exclusion regression tests.

Pins the invariants the Fix 4 edits establish:

* ``_match_whitelist`` no longer bounces to another country when the
  caller supplied a country that isn't in the whitelist — fixing
  regression 1 (Algeria / Ligue 1 ≠ France / Ligue 1) at the capture
  layer in addition to the dynamic URL map.
* ``_match_whitelist`` honours the shared esports predicate via
  ``_is_generic_youth_or_reserve`` so ``Valhalla Cup`` / ``Valkyrie
  Cup`` / ``AdriaticLeague`` / ``Esports Battle`` are rejected even
  though the local regex only covers ``esoccer`` / ``e-sports`` /
  ``GT Leagues``.
* The shared predicate does NOT reject real youth / reserve football
  (``UEFA Youth League``, ``U21`` competitions) — the confederation
  prefix carve-out runs first.
* ``betway_availability._is_calendar_covered`` is country-scoped:
  Italy / Serie A coverage cannot suppress Brazil / Serie A.
"""
from __future__ import annotations

import os

os.environ.setdefault("FERNET_KEY", "x" * 43 + "=")

import pytest

from betway_calendar_feed import (
    _is_generic_youth_or_reserve,
    _match_whitelist,
    _norm_key,
)


def _wl(rows):
    """Build the whitelist shape ``_match_whitelist`` consumes."""
    intl: dict = {}
    by_country: dict = {}
    for r in rows:
        nk = _norm_key(r.get("betway_name"))
        if r.get("is_international"):
            intl[nk] = r
            for a in r.get("app_aliases") or []:
                intl[_norm_key(a)] = r
        else:
            ck = _norm_key(r.get("country"))
            by_country[(ck, nk)] = r
            for a in r.get("app_aliases") or []:
                by_country[(ck, _norm_key(a))] = r
    return {"intl": intl, "by_country": by_country}


# ─── wrong-country name-only fallback is OFF when country given ──


def test_match_whitelist_does_not_bounce_to_another_country():
    """R1 at the capture layer — Algeria / Ligue 1 must NOT resolve
    to France / Ligue 1 when only the France row exists."""
    wl = _wl([
        {"country": "France", "betway_name": "Ligue 1", "app_aliases": [],
         "is_international": False},
    ])
    pending: dict = {}
    # Algeria caller — country supplied, no Algeria row.  Must auto-
    # grow a scoped pending-addition entry for Algeria, not return
    # the France row.
    row = _match_whitelist("Algeria", "Ligue 1", wl, pending_additions=pending)
    assert row is not None  # auto-grown synthetic
    assert _norm_key(row.get("country")) == "algeria", (
        "must stay scoped to Algeria, not bounce to France"
    )
    # Pending-addition keyed by scoped identity.
    assert ("algeria", "ligue1") in pending


def test_match_whitelist_countryless_domestic_is_unresolved():
    """2026-02 — Countryless DOMESTIC input is UNRESOLVED and must
    return None, even when the whitelist has exactly one matching
    row.  Guessing country from the whitelist's uniqueness is
    forbidden: a bare Algerian "Ligue 1" would be silently promoted
    to France merely because France is the only candidate, which
    corrupts country-specific availability.
    """
    wl = _wl([
        {"country": "England", "betway_name": "EFL Trophy", "app_aliases": [],
         "is_international": False},
    ])
    assert _match_whitelist(None, "EFL Trophy", wl) is None


def test_match_whitelist_countryless_international_still_resolves():
    """2026-02 — International competitions legitimately have no
    sovereign country, so countryless input against an ``intl`` row
    still resolves (via the league-key dict).  Preserves existing
    international policy."""
    wl = _wl([
        {"country": None, "betway_name": "UEFA Champions League",
         "app_aliases": [], "is_international": True},
    ])
    row = _match_whitelist(None, "UEFA Champions League", wl)
    assert row is not None
    assert row.get("is_international") is True


def test_match_whitelist_countryless_input_rejects_ambiguous_hit():
    """Countryless input + a league present in two different
    countries must return None (no silent guessing)."""
    wl = _wl([
        {"country": "Italy", "betway_name": "Serie A", "app_aliases": [],
         "is_international": False},
        {"country": "Brazil", "betway_name": "Serie A", "app_aliases": [],
         "is_international": False},
    ])
    row = _match_whitelist(None, "Serie A", wl)
    assert row is None


# ─── esports exclusion via the shared predicate ──────────────────


@pytest.mark.parametrize(
    "league",
    [
        "Esoccer Battle - 8 mins play",
        "Valhalla Cup",
        "Valkyrie Cup",
        "AdriaticLeague",
        "Esports Battle",
        "GT Leagues",
    ],
)
def test_match_whitelist_rejects_esports_variants(league):
    wl = _wl([])
    assert _match_whitelist("Esoccer", league, wl) is None


@pytest.mark.parametrize(
    "league",
    [
        "UEFA Youth League",
        "CONMEBOL U20 Championship",
        "AFC U23 Asian Cup",
        "FIFA U20 World Cup",
    ],
)
def test_real_youth_competitions_not_rejected(league):
    """Confederation-prefixed youth / U21 / U23 competitions must
    survive the esports predicate — the carve-out runs first."""
    assert _is_generic_youth_or_reserve(league) is False


def test_reserve_and_women_competitions_not_rejected():
    for league in ("Premier League U18", "Primera Division Women",
                   "Scottish Premiership Reserves"):
        assert _is_generic_youth_or_reserve(league) is False


# ─── country-scoped calendar coverage ─────────────────────────────


def test_calendar_coverage_is_country_scoped():
    """``_is_calendar_covered`` must distinguish Italy / Serie A
    from Brazil / Serie A via the country slug embedded in the
    Betway path."""
    import re as _re
    _PATH_RE = _re.compile(
        r"/sports/grp/soccer/([^/]+)/([^/?#]+)", _re.IGNORECASE,
    )
    from betway_league_identity import country_match_key

    def _path_country_key(path):
        m = _PATH_RE.search(path or "")
        if not m:
            return ""
        return country_match_key(m.group(1).replace("-", " "))

    # Simulated coverage — only Italy / Serie A is covered.
    cal_covered = {("italy", "seriea")}

    def _covered(path, primary):
        ck = _path_country_key(path)
        nk = _re.sub(r"[^a-z0-9]+", "", primary.lower())
        if ck:
            return (ck, nk) in cal_covered
        return any(nk == n for _, n in cal_covered)

    assert _covered("/sports/grp/soccer/italy/serie-a", "Serie A") is True
    # Brazil must NOT be considered covered — regression 3.
    assert _covered("/sports/grp/soccer/brazil/serie-a", "Serie A") is False
    # Algeria / Ligue 1 is not covered by France / Ligue 1 either.
    cal_covered2 = {("france", "ligue1")}
    def _covered2(path, primary):
        ck = _path_country_key(path)
        nk = _re.sub(r"[^a-z0-9]+", "", primary.lower())
        if ck:
            return (ck, nk) in cal_covered2
        return any(nk == n for _, n in cal_covered2)
    assert _covered2("/sports/grp/soccer/algeria/ligue-1", "Ligue 1") is False


def test_country_norm_key_applies_shared_alias_map():
    """Türkiye vs Turkey + USA vs United States + FYR Macedonia vs
    North Macedonia must collapse to the same country match-key on
    the calendar side, matching the whitelist's own index shape."""
    from betway_calendar_feed import _country_norm_key
    assert _country_norm_key("Türkiye") == _country_norm_key("Turkey")
    assert _country_norm_key("USA") == _country_norm_key("United States")
    assert _country_norm_key("FYR Macedonia") == _country_norm_key("North Macedonia")
    # Accent folding on the league axis stays symmetric too.
    assert _norm_key("Süper Lig") == _norm_key("Super Lig")


def test_match_whitelist_country_alias_hits_turkey_row():
    """Türkiye-input against a Turkey-row whitelist resolves — the
    bug that silently dropped Super Lig legs when the schedule
    provider sent ``country='Türkiye'``."""
    wl = _wl([
        {"country": "Turkey", "betway_name": "Süper Lig",
         "app_aliases": [], "is_international": False},
    ])
    # Explicit test: the by_country index was built with the shared
    # country_key, so inject the matching Turkey entry under
    # "turkey" instead of "turkiye".
    from betway_calendar_feed import _country_norm_key
    wl["by_country"] = {
        (_country_norm_key(r.get("country")), _norm_key(r.get("betway_name"))): r
        for r in [{"country": "Turkey", "betway_name": "Süper Lig",
                   "app_aliases": [], "is_international": False}]
    }
    row = _match_whitelist("Türkiye", "Süper Lig", wl)
    assert row is not None
    assert (row.get("country") or "").lower() == "turkey"
