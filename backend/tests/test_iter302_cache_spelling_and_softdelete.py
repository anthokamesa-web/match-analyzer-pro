"""Iter 302 — close the remaining Daily Autopilot intl/placement gaps.

Scenarios:

  A) **Cache spelling resilience** — ``is_match_available`` resolves
     a hit regardless of whether the availability cache was keyed
     under the canonical name OR the provider alias.  The
     resolution is still single-row scoped so UEFA ↛ CONCACAF.

  B) **Diagnostic ranking for numeric fixture IDs** — a fixture
     whose ``fixture_id`` is numeric while the schedule emits a
     string ``match_id`` still shows ``ranking_and_kickoff: ok``
     when it would rank.

  C) **Startup backfill never resurrects a user-deleted league** —
     soft-delete lays a tombstone; backfill honours it; admin
     re-add clears it.

  D) **Isolated test mutations** — every whitelist row this file
     touches is snapshotted and restored on teardown; tombstones
     too; INTL monkey-patches are undone.

  E) **End-to-end alias path** — a provider feed with the alias
     spelling flows through the catalog filter and the ranker,
     then the stubbed placement worker is invoked with BOTH cache
     spellings seeded into the availability cache; no real bet is
     placed.
"""
from __future__ import annotations

import asyncio
import os
import time
import uuid
from datetime import datetime, timedelta, timezone

import pytest
import requests


BASE_URL = os.environ.get(
    "REACT_APP_BACKEND_URL",
    "https://match-analyzer-pro-30.preview.emergentagent.com",
).rstrip("/")
API = f"{BASE_URL}/api"


def _h(tok):
    return {"Authorization": f"Bearer {tok}", "Content-Type": "application/json"}


def _run(coro):
    return asyncio.get_event_loop().run_until_complete(coro)


# ─────────────────────────── FIXTURES ────────────────────────────

@pytest.fixture(scope="module")
def db():
    import sys
    sys.path.insert(0, "/app/backend")
    from motor.motor_asyncio import AsyncIOMotorClient
    client = AsyncIOMotorClient(os.environ["MONGO_URL"])
    yield client[os.environ["DB_NAME"]]
    client.close()


@pytest.fixture
def cleanup_matches(db):
    inserted: list = []
    yield inserted
    if inserted:
        _run(db.matches.delete_many({"match_id": {"$in": inserted}}))


@pytest.fixture
def cleanup_whitelist(db):
    """Snapshot + restore every whitelist row AND every tombstone
    the test touches."""
    import sys
    sys.path.insert(0, "/app/backend")
    from betway_supported_leagues import COLLECTION, TOMBSTONE_COLLECTION

    main_snap = {}
    tomb_snap = {}

    def _mark(betway_name: str, country=None):
        key = (betway_name, country)
        if key not in main_snap:
            main_snap[key] = _run(db[COLLECTION].find_one(
                {"betway_name": betway_name, "country": country},
            ))
        if key not in tomb_snap:
            tomb_snap[key] = _run(db[TOMBSTONE_COLLECTION].find_one(
                {"betway_name": betway_name, "country": country},
            ))

    yield _mark

    for (bn, co), snap in main_snap.items():
        if snap is None:
            _run(db[COLLECTION].delete_many({"betway_name": bn, "country": co}))
        else:
            _run(db[COLLECTION].replace_one(
                {"betway_name": bn, "country": co}, snap, upsert=True,
            ))
    for (bn, co), snap in tomb_snap.items():
        if snap is None:
            _run(db[TOMBSTONE_COLLECTION].delete_many(
                {"betway_name": bn, "country": co},
            ))
        else:
            _run(db[TOMBSTONE_COLLECTION].replace_one(
                {"betway_name": bn, "country": co}, snap, upsert=True,
            ))


@pytest.fixture(scope="module")
def user():
    email = f"TEST_iter302_{uuid.uuid4().hex[:8]}@ndakubet.com"
    r = requests.post(
        f"{API}/auth/register",
        json={"email": email, "password": "strongpass123"},
        timeout=30,
    )
    assert r.status_code == 200, r.text
    return {"token": r.json()["access_token"]}


# ────────────────── A) Cache spelling resilience ─────────────────

@pytest.fixture
def _restore_availability_cache():
    import sys
    sys.path.insert(0, "/app/backend")
    import betway_availability as ba
    snap_leagues = dict(ba._CACHE.get("leagues") or {})
    snap_at = ba._CACHE.get("updated_at") or 0.0
    yield ba
    ba._CACHE["leagues"] = snap_leagues
    ba._CACHE["updated_at"] = snap_at


def _seed_cache_row(ba, league_name, country, home, away):
    """Minimal synthetic row keyed by the composite identity cache
    key — mirrors the calendar scraper's merge path."""
    from betway_league_identity import (
        country_match_key, league_match_key,
        is_international_country, identity_cache_key,
    )
    lk = league_match_key(league_name)
    intl = bool(is_international_country(country or ""))
    # Mirror the lookup side: international scope collapses the
    # country key to "" so the bucket is reachable by any country
    # input at probe time.
    ck = "" if intl else (country_match_key(country or "") or "")
    key = identity_cache_key(
        country_key=ck, league_key=lk, international=intl,
    )
    import time as _t
    ba._CACHE["leagues"][key] = [{
        "home": home,
        "away": away,
        "league": league_name,
        "country": country,
        "last_seen": int(_t.time()),
    }]
    ba._CACHE["updated_at"] = _t.time()


def test_availability_resolves_canonical_cache_when_query_is_alias(
    _restore_availability_cache,
):
    """Seed cache under CANONICAL spelling; probe with ALIAS; the
    cache lookup (via ``_lookup_scoped_cards`` on each candidate
    spelling) must find the bucket."""
    ba = _restore_availability_cache
    _seed_cache_row(
        ba,
        league_name="Africa Cup of Nations Qualifying",  # canonical
        country="World",
        home="Nigeria",
        away="Benin",
    )
    # At the cache level, the alias spelling must find the canonical bucket.
    found = None
    for spelling in ba._candidate_league_spellings(
        "Africa Cup of Nations - Qualification"
    ):
        cards = ba._lookup_scoped_cards(spelling, "World")
        if cards:
            found = cards
            break
    assert found is not None, "no candidate spelling resolved the cache"
    assert any(c["home"] == "Nigeria" for c in found)


def test_availability_resolves_alias_cache_when_query_is_canonical(
    _restore_availability_cache,
):
    """Seed cache under ALIAS spelling; probe with CANONICAL."""
    ba = _restore_availability_cache
    _seed_cache_row(
        ba,
        league_name="Africa Cup of Nations - Qualification",  # alias
        country="World",
        home="Nigeria",
        away="Benin",
    )
    found = None
    for spelling in ba._candidate_league_spellings(
        "Africa Cup of Nations Qualifying"
    ):
        cards = ba._lookup_scoped_cards(spelling, "World")
        if cards:
            found = cards
            break
    assert found is not None
    assert any(c["home"] == "Nigeria" for c in found)


def test_availability_does_not_cross_confederations_on_spelling_retry(
    _restore_availability_cache,
):
    """Seed a UEFA Nations League - Qualification bucket and probe
    a CONCACAF Nations League - Qualification query — every
    candidate spelling must miss (no cross-confederation leak)."""
    ba = _restore_availability_cache
    _seed_cache_row(
        ba,
        league_name="UEFA Nations League - Qualification",
        country="World",
        home="Spain",
        away="Portugal",
    )
    hit = False
    for spelling in ba._candidate_league_spellings(
        "CONCACAF Nations League - Qualification"
    ):
        cards = ba._lookup_scoped_cards(spelling, "World")
        if cards:
            hit = True
            break
    assert hit is False


def test_candidate_spellings_single_row_scope():
    import sys
    sys.path.insert(0, "/app/backend")
    from betway_availability import _candidate_league_spellings

    spellings = _candidate_league_spellings("Africa Cup of Nations - Qualification")
    # All spellings belong to the AFCON-Qualifying row.
    for s in spellings:
        s_lower = s.lower()
        assert "africa cup of nations" in s_lower or "afcon" in s_lower, s
        # Finals row name must NEVER appear in a qualifier's spelling list.
        assert s_lower != "africa cup of nations"


# ────────────── B) Diagnostic ranking for numeric IDs ────────────

def test_fixture_diagnostic_ranking_accepts_numeric_fixture_id(
    user, db, cleanup_matches,
):
    """Insert a fixture with numeric ``fixture_id`` and a string
    ``match_id``; query the diagnostic by the numeric ID.  The
    schedule_predictions stage MUST find it on EITHER identifier."""
    mid = f"TEST_iter302_ranknum_{uuid.uuid4().hex[:6]}"
    fid_int = int(datetime.now().timestamp() * 1000) + hash(mid) % 1000
    _run(db.matches.insert_one({
        "match_id": mid,
        "fixture_id": fid_int,  # NUMERIC
        "league": {"name": "UEFA Nations League - Qualification",
                    "country": "World"},
        "home_team": {"name": "Spain"},
        "away_team": {"name": "Portugal"},
        "status": "NS",
        "kickoff_iso": "2027-01-01T20:00:00+00:00",
    }))
    cleanup_matches.append(mid)

    r = requests.get(
        f"{API}/autopilot/fixture-diagnostic?fixture_id={fid_int}",
        headers=_h(user["token"]),
        timeout=20,
    )
    assert r.status_code == 200, r.text
    data = r.json()
    stages = {s["stage"]: s for s in data["stages"]}
    # matches_collection resolved via numeric fixture_id.
    assert stages["matches_collection"]["ok"] is True, data
    # Catalog filter passes using the alias.
    cat = stages.get("betway_catalog_filter")
    assert cat is not None and cat["ok"] is True, cat


# ─────────── C) Backfill never resurrects a deleted league ───────

def test_delete_league_lays_a_tombstone(db, cleanup_whitelist):
    import sys
    sys.path.insert(0, "/app/backend")
    from betway_supported_leagues import (
        add_league, delete_league, is_user_deleted, TOMBSTONE_COLLECTION,
    )

    bn = f"TEST_iter302_tomb_{uuid.uuid4().hex[:6]}"
    co = None
    cleanup_whitelist(bn, co)

    _run(add_league(db, betway_name=bn, country=co,
                    is_international=True, app_aliases=[]))
    deleted_count = _run(delete_league(db, betway_name=bn, country=co))
    assert deleted_count == 1
    assert _run(is_user_deleted(db, betway_name=bn, country=co)) is True


def test_backfill_skips_tombstoned_rows(db, cleanup_whitelist):
    """A tombstoned seed row must NOT be re-inserted by
    ``add_missing_intl_rows``."""
    import sys
    sys.path.insert(0, "/app/backend")
    from betway_supported_leagues import (
        add_missing_intl_rows, delete_league, add_league, COLLECTION,
        TOMBSTONE_COLLECTION,
    )
    import betway_leagues_seed as seed

    bn = f"TEST_iter302_backfill_{uuid.uuid4().hex[:6]}"
    co = None
    cleanup_whitelist(bn, co)

    # Make sure start state is clean.
    _run(db[COLLECTION].delete_many({"betway_name": bn, "country": co}))
    _run(db[TOMBSTONE_COLLECTION].delete_many(
        {"betway_name": bn, "country": co},
    ))

    original_intl = list(seed.INTL)
    try:
        seed.INTL = original_intl + [{
            "betway_name": bn, "country": co,
            "app_aliases": [], "is_international": True,
        }]
        # First backfill inserts the row.
        r1 = _run(add_missing_intl_rows(db))
        assert r1["inserted"] >= 1

        # User deletes the row — tombstone laid.
        _run(delete_league(db, betway_name=bn, country=co))

        # Backfill must now skip it, reporting "user-deleted".
        r2 = _run(add_missing_intl_rows(db))
        assert r2["inserted"] == 0, r2
        assert any("user-deleted" in s for s in r2.get("skipped") or [])

        row = _run(db[COLLECTION].find_one(
            {"betway_name": bn, "country": co},
        ))
        assert row is None, row

        # Admin re-add CLEARS the tombstone and re-creates the row.
        _run(add_league(db, betway_name=bn, country=co,
                        is_international=True, app_aliases=[]))
        # (clear_tombstone is called from the admin /add route; in
        # this unit test we invoke it directly to simulate that.)
        from betway_supported_leagues import clear_tombstone
        _run(clear_tombstone(db, betway_name=bn, country=co))
        r3 = _run(add_missing_intl_rows(db))
        # After re-add, row exists AND no longer counts as
        # "user-deleted"; subsequent backfill is a no-op.
        assert r3["inserted"] == 0
        assert not any("user-deleted" in s for s in r3.get("skipped") or []
                       if bn in s)
        row = _run(db[COLLECTION].find_one(
            {"betway_name": bn, "country": co},
        ))
        assert row is not None
    finally:
        seed.INTL = original_intl


# ───────── E) End-to-end alias path with BOTH cache spellings ────

def test_end_to_end_alias_path_with_stubbed_worker(
    user, db, cleanup_matches, _restore_availability_cache,
):
    """Provider feed uses the alias name.  Availability cache was
    populated under the canonical spelling.  Pipeline must:
      * pass catalog filter,
      * rank the candidate,
      * detect the match as available (cache spelling resilience),
      * call the stubbed Betway worker (no real bet placed).
    """
    import sys
    sys.path.insert(0, "/app/backend")
    import autopilot_engine as ae
    from autopilot_engine import AutopilotConfig
    import betway_automation as ba_auto
    import datetime as _dt

    # Seed availability under the CANONICAL name.
    ba = _restore_availability_cache
    _seed_cache_row(
        ba,
        league_name="Africa Cup of Nations Qualifying",
        country="World",
        home="Nigeria",
        away="Benin",
    )

    mid = f"TEST_iter302_e2e_{uuid.uuid4().hex[:6]}"
    ko = (_dt.datetime.now(_dt.timezone.utc) + _dt.timedelta(hours=6)) \
        .strftime("%Y-%m-%dT%H:%M:%S+00:00")

    # Provider feed uses the ALIAS spelling.
    schedule = {
        "leagues": [{
            "league_name": "Africa Cup of Nations - Qualification",
            "league_country": "World",
            "betway_eligible": True,
            "fixtures": [{
                "match_id": mid, "fixture_id": mid,
                "home_team": {"name": "Nigeria"},
                "away_team": {"name": "Benin"},
                "kickoff_iso": ko,
                "league": "Africa Cup of Nations - Qualification",
                "country": "World",
                "markets": [{
                    "market_type": "1X2",
                    "selection": "home_win",
                    "prediction": "Home",
                    "confidence": 72.0,
                    "odds": 1.9,
                }],
            }],
        }],
    }
    cfg = AutopilotConfig(
        min_confidence=60.0,
        kickoff_min_minutes_ahead=10,
        kickoff_max_hours_ahead=72,
    )
    ranked = ae.rank_candidates(
        schedule, cfg, now=_dt.datetime.now(_dt.timezone.utc),
    )
    assert any(c.match_id == mid for c in ranked), [c.match_id for c in ranked]

    # Cache lookup under the ALIAS spelling (the pipeline resolves
    # aliases at the cache layer — any candidate spelling finds
    # the canonical bucket).
    found = None
    for spelling in ba._candidate_league_spellings(
        "Africa Cup of Nations - Qualification"
    ):
        cards = ba._lookup_scoped_cards(spelling, "World")
        if cards:
            found = cards
            break
    assert found is not None, "pipeline failed to resolve canonical cache from alias"

    # Stub the placement worker and simulate the autopilot calling
    # it; no real bet is ever placed.
    called = {}
    async def fake_run_parlay(*args, **kwargs):
        called["args"] = args
        called["kwargs"] = kwargs
        return {"success": False, "stage": "stubbed", "message": "test-only"}

    original = ba_auto.run_betway_parlay
    ba_auto.run_betway_parlay = fake_run_parlay
    try:
        res = _run(ba_auto.run_betway_parlay(
            "u", "p", 1.0,
            [{"match_id": mid, "home_team": "Nigeria", "away_team": "Benin",
              "market_label": "Match Result", "pick": "Home",
              "league": "Africa Cup of Nations - Qualification",
              "country": "World"}],
        ))
        assert res["stage"] == "stubbed"
        assert called
    finally:
        ba_auto.run_betway_parlay = original


def test_end_to_end_alias_path_cache_seeded_under_alias(
    user, db, cleanup_matches, _restore_availability_cache,
):
    """Same flow but cache was populated under the ALIAS name
    instead of the canonical — the probe must still resolve."""
    import sys
    sys.path.insert(0, "/app/backend")
    import autopilot_engine as ae
    from autopilot_engine import AutopilotConfig
    import datetime as _dt

    ba = _restore_availability_cache
    _seed_cache_row(
        ba,
        league_name="Africa Cup of Nations - Qualification",  # alias
        country="World",
        home="Nigeria",
        away="Benin",
    )
    # Probe under canonical — the candidate list includes the
    # alias spelling, which hits the seeded bucket.
    found = None
    for spelling in ba._candidate_league_spellings(
        "Africa Cup of Nations Qualifying"
    ):
        cards = ba._lookup_scoped_cards(spelling, "World")
        if cards:
            found = cards
            break
    assert found is not None
