"""Iter 303 — parity tests for alias-aware card resolution.

Scope
-----
Iter 301/302 made ``is_match_available`` alias-aware via
``_candidate_league_spellings``, but ``get_match_href``, ``_find_card``
and ``is_market_line_available`` still probed the single spelling the
caller passed.  That gap meant:

* badge said green (``is_match_available=True``) because iteration 301
  resolved the alias row, but
* the placer called ``get_match_href`` with the SAME alias string,
  missed the canonical-spelled cache bucket, and fell back to a slower
  JS re-scrape.

Iter 303 unifies all four public availability APIs behind
``_resolve_cards``.  These tests pin the parity:

  A) ``get_match_href`` — bidirectional alias/canonical lookup.
  B) ``get_match_odds`` — bidirectional alias/canonical lookup.
  C) ``is_market_line_available`` (1X2) — bidirectional lookup
     AND explicit pick-field truthiness.
  D) ``_find_card`` — bidirectional lookup.
  E) Cross-confederation isolation — a CONCACAF alias query must
     NOT resolve a UEFA cache bucket (single-row scope invariant).

Also includes an ISOLATED rewrite of the older iter300 AFCON
idempotent-backfill DB test — scoped to a per-run synthetic
``betway_name`` that's monkey-patched into INTL, so the real
``Africa Cup of Nations`` whitelist row is never mutated.
"""
from __future__ import annotations

import asyncio
import os
import time
import uuid
from datetime import datetime, timezone

import pytest


# ─────────────────────────── helpers ─────────────────────────────

def _run(coro):
    return asyncio.get_event_loop().run_until_complete(coro)


@pytest.fixture
def ba():
    """Snapshot + restore ``betway_availability._CACHE`` around each
    test so the in-memory map never leaks across tests or the
    running backend."""
    import sys
    sys.path.insert(0, "/app/backend")
    import betway_availability as _ba
    snap_leagues = dict(_ba._CACHE.get("leagues") or {})
    snap_at = _ba._CACHE.get("updated_at") or 0.0
    yield _ba
    _ba._CACHE["leagues"] = snap_leagues
    _ba._CACHE["updated_at"] = snap_at


def _seed_scoped_row(ba, league_name: str, country: str | None, home: str,
                     away: str, href: str = "/sports/event/42",
                     home_odds: float = 2.10, draw_odds: float = 3.30,
                     away_odds: float = 3.50) -> None:
    """Seed a single cache row under the composite identity key, with
    the full shape ``get_match_href`` / ``get_match_odds`` /
    ``is_market_line_available`` read from."""
    from betway_league_identity import (
        country_match_key, league_match_key,
        is_international_country, identity_cache_key,
    )
    lk = league_match_key(league_name)
    intl = bool(is_international_country(country or ""))
    ck = "" if intl else (country_match_key(country or "") or "")
    key = identity_cache_key(country_key=ck, league_key=lk, international=intl)
    norm = f"{ba._normalize_team(home)} vs {ba._normalize_team(away)}"
    ba._CACHE["leagues"][key] = [{
        "href": href,
        "raw": f"{home} vs {away}",
        "norm": norm,
        "home": home,
        "away": away,
        "home_odds_decimal": home_odds,
        "draw_odds_decimal": draw_odds,
        "away_odds_decimal": away_odds,
        "home_odds_american": "+110",
        "draw_odds_american": "+230",
        "away_odds_american": "+250",
        "league": league_name,
        "country": country,
        "last_seen": int(time.time()),
    }]
    ba._CACHE["updated_at"] = time.time()


# Canonical/alias pair we're testing — scoped to INTL AFCON row.
CANONICAL = "Africa Cup of Nations Qualifying"
ALIAS = "Africa Cup of Nations - Qualification"


# ─────────── A) get_match_href — bidirectional parity ────────────

def test_get_match_href_canonical_cache_alias_query(ba):
    _seed_scoped_row(ba, league_name=CANONICAL, country="World",
                     home="Nigeria", away="Benin",
                     href="/sports/event/afcon-nga-ben")
    href = ba.get_match_href("Nigeria", "Benin", ALIAS, country="World")
    assert href == "/sports/event/afcon-nga-ben"


def test_get_match_href_alias_cache_canonical_query(ba):
    _seed_scoped_row(ba, league_name=ALIAS, country="World",
                     home="Nigeria", away="Benin",
                     href="/sports/event/afcon-alias-bucket")
    href = ba.get_match_href("Nigeria", "Benin", CANONICAL, country="World")
    assert href == "/sports/event/afcon-alias-bucket"


# ─────────── B) get_match_odds — bidirectional parity ────────────

def test_get_match_odds_canonical_cache_alias_query(ba):
    _seed_scoped_row(ba, league_name=CANONICAL, country="World",
                     home="Nigeria", away="Benin",
                     home_odds=1.80, draw_odds=3.10, away_odds=4.50)
    odds = ba.get_match_odds("Nigeria", "Benin", ALIAS, country="World")
    assert odds is not None, "alias query missed canonical cache bucket"
    assert odds["home"] == 1.80
    assert odds["away"] == 4.50


def test_get_match_odds_alias_cache_canonical_query(ba):
    _seed_scoped_row(ba, league_name=ALIAS, country="World",
                     home="Nigeria", away="Benin",
                     home_odds=1.72, draw_odds=3.40, away_odds=4.80)
    odds = ba.get_match_odds("Nigeria", "Benin", CANONICAL, country="World")
    assert odds is not None, "canonical query missed alias cache bucket"
    assert odds["home"] == 1.72


# ─────── C) is_market_line_available — 1X2 bidirectional ─────────

def test_market_line_1x2_canonical_cache_alias_query(ba):
    _seed_scoped_row(ba, league_name=CANONICAL, country="World",
                     home="Nigeria", away="Benin",
                     home_odds=1.80, draw_odds=3.10, away_odds=4.50)
    # Home pick must be True when the field is populated.
    res = ba.is_market_line_available(
        "Nigeria", "Benin", ALIAS,
        market_type="1X2", pick="Home", country="World",
    )
    assert res is True


def test_market_line_1x2_alias_cache_canonical_query(ba):
    _seed_scoped_row(ba, league_name=ALIAS, country="World",
                     home="Nigeria", away="Benin",
                     home_odds=1.72, draw_odds=3.40, away_odds=4.80)
    res = ba.is_market_line_available(
        "Nigeria", "Benin", CANONICAL,
        market_type="Match Winner", pick="Draw", country="World",
    )
    assert res is True


def test_market_line_1x2_missing_odds_returns_false(ba):
    """Even with alias resolution, a card whose draw slot is blank
    must still return False (preserves iter 231 reliability check)."""
    _seed_scoped_row(ba, league_name=CANONICAL, country="World",
                     home="Nigeria", away="Benin",
                     home_odds=1.80, draw_odds=None, away_odds=4.50)
    res = ba.is_market_line_available(
        "Nigeria", "Benin", ALIAS,
        market_type="1X2", pick="Draw", country="World",
    )
    assert res is False


# ─────────── D) _find_card — bidirectional parity ────────────────

def test_find_card_canonical_cache_alias_query(ba):
    _seed_scoped_row(ba, league_name=CANONICAL, country="World",
                     home="Nigeria", away="Benin",
                     href="/sports/event/afcon-find")
    card = ba._find_card("Nigeria", "Benin", ALIAS, country="World")
    assert card is not None
    assert card["href"] == "/sports/event/afcon-find"


def test_find_card_alias_cache_canonical_query(ba):
    _seed_scoped_row(ba, league_name=ALIAS, country="World",
                     home="Nigeria", away="Benin",
                     href="/sports/event/afcon-find-alias")
    card = ba._find_card("Nigeria", "Benin", CANONICAL, country="World")
    assert card is not None
    assert card["href"] == "/sports/event/afcon-find-alias"


# ─────── E) Cross-confederation isolation ───────

def test_concacaf_alias_does_not_resolve_uefa_bucket(ba):
    """CONCACAF Nations League Qualifying row must NOT be answered
    out of a UEFA Nations League Qualifying cache bucket, even
    though the words "Nations League Qualifying" overlap.  Single-
    row scope invariant from iter 301."""
    _seed_scoped_row(
        ba, league_name="UEFA Nations League Qualifying", country="World",
        home="Germany", away="France",
    )
    # Query under a CONCACAF spelling — must miss (no CONCACAF bucket).
    href = ba.get_match_href(
        "Germany", "France",
        "CONCACAF Nations League - Qualification",
        country="World",
    )
    assert href is None, (
        "CONCACAF alias query resolved a UEFA cache bucket — "
        "single-row alias scope is broken"
    )


def test_uefa_alias_does_not_resolve_concacaf_bucket(ba):
    """And vice-versa."""
    _seed_scoped_row(
        ba, league_name="CONCACAF Nations League Qualifying", country="World",
        home="Mexico", away="Honduras",
    )
    href = ba.get_match_href(
        "Mexico", "Honduras",
        "Nations League - UEFA",
        country="World",
    )
    assert href is None


# ─────────── Isolated rewrite of iter300 AFCON DB test ───────────

@pytest.fixture(scope="module")
def db():
    import sys
    sys.path.insert(0, "/app/backend")
    from motor.motor_asyncio import AsyncIOMotorClient
    client = AsyncIOMotorClient(os.environ["MONGO_URL"])
    yield client[os.environ["DB_NAME"]]
    client.close()


def test_add_missing_intl_rows_preserves_user_disabled_synthetic_row(
    db, monkeypatch,
):
    """Iter 303 — the iter300 invariant ("``add_missing_intl_rows``
    never resurrects a user-disabled row") tested against a
    synthetic per-run betway_name that is MONKEY-PATCHED into
    ``betway_leagues_seed.INTL`` and deleted on teardown.

    No shared row (e.g. the real "Africa Cup of Nations") is ever
    touched — the previous iter300 test upserted the real AFCON
    row with ``manually_disabled=True`` and relied on the suite not
    leaking it.  This rewrite is strictly isolated.
    """
    import sys
    sys.path.insert(0, "/app/backend")
    from betway_supported_leagues import add_missing_intl_rows, COLLECTION
    import betway_leagues_seed

    marker = f"iter303-{uuid.uuid4().hex[:10]}"
    synth_name = f"TEST Synthetic Intl Comp [{marker}]"
    synth_row = {
        "betway_name": synth_name,
        "country": None,
        "api_sports_name": synth_name,
        "app_aliases": [],
    }

    # Patch the INTL seed so backfill considers our synthetic row.
    monkeypatch.setattr(
        betway_leagues_seed, "INTL",
        list(betway_leagues_seed.INTL) + [synth_row],
    )

    # Pre-seed a user-disabled version of the synthetic row.
    async def _prep():
        await db[COLLECTION].update_one(
            {"betway_name": synth_name, "country": None},
            {"$set": {
                "betway_name": synth_name,
                "country": None,
                "manually_disabled": True,
                "updated_at": datetime.now(timezone.utc).isoformat(),
                "user_marker": marker,
            }},
            upsert=True,
        )
    _run(_prep())

    try:
        # First + second backfill — both must leave the row alone.
        r1 = _run(add_missing_intl_rows(db))
        r2 = _run(add_missing_intl_rows(db))
        # The synthetic row was already present, so backfill must
        # NOT have inserted it either time.
        assert r1["inserted"] == 0 or synth_name not in str(r1), r1
        # Second run is a pure no-op for the synthetic row.
        # Skipped list must flag the row as user-disabled at least once.
        all_skipped = (r1.get("skipped") or []) + (r2.get("skipped") or [])
        assert any(synth_name in s and "user-disabled" in s for s in all_skipped), (
            f"synthetic row not flagged as user-disabled: {all_skipped}"
        )

        # Row still present, still disabled, marker intact.
        row = _run(db[COLLECTION].find_one(
            {"betway_name": synth_name, "country": None},
        ))
        assert row is not None
        assert row.get("manually_disabled") is True
        assert row.get("user_marker") == marker
    finally:
        # Teardown — remove the synthetic row so no shared state leaks.
        _run(db[COLLECTION].delete_many({"betway_name": synth_name}))
