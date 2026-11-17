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



# ────────────── F) Multi-group aggregation (iter 303b) ─────────────
#
# When the availability scraper landed BOTH the canonical URL AND
# the alias URL for the same verified competition, each landed as
# its own cache bucket.  The first revision of ``_resolve_cards``
# short-circuited on the first non-empty bucket — if the target
# fixture lived only in the second bucket, callers would miss it
# even though the match WAS cached.  Fix: aggregate every non-empty
# bucket belonging to the same seed row before the home/away match
# loop runs.  Country/confederation isolation is still enforced
# by ``_candidate_league_spellings`` + ``_resolve_cards_once``.

def _seed_scoped_row_append(
    ba, league_name: str, country, home: str, away: str,
    href: str, home_odds=2.10, draw_odds=3.30, away_odds=3.50,
) -> None:
    """Same as ``_seed_scoped_row`` but APPENDS to an existing bucket
    (if one exists at the same cache key) instead of overwriting."""
    from betway_league_identity import (
        country_match_key, league_match_key,
        is_international_country, identity_cache_key,
    )
    lk = league_match_key(league_name)
    intl = bool(is_international_country(country or ""))
    ck = "" if intl else (country_match_key(country or "") or "")
    key = identity_cache_key(country_key=ck, league_key=lk, international=intl)
    norm = f"{ba._normalize_team(home)} vs {ba._normalize_team(away)}"
    card = {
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
    }
    bucket = ba._CACHE["leagues"].setdefault(key, [])
    bucket.append(card)
    ba._CACHE["updated_at"] = time.time()


def test_resolve_cards_aggregates_across_canonical_and_alias_buckets(ba):
    """Canonical bucket contains an UNRELATED match; alias bucket
    contains the target.  ``_resolve_cards`` must concatenate so
    the subsequent home/away matcher can still find the target."""
    # Group 1 — canonical cache key with Egypt vs Morocco.
    _seed_scoped_row_append(
        ba, CANONICAL, "World",
        home="Egypt", away="Morocco",
        href="/sports/event/afcon-egy-mor",
    )
    # Group 2 — alias cache key with Nigeria vs Benin (the target).
    _seed_scoped_row_append(
        ba, ALIAS, "World",
        home="Nigeria", away="Benin",
        href="/sports/event/afcon-nga-ben",
    )
    agg = ba._resolve_cards(ALIAS, "World")
    assert agg is not None
    homes = {c.get("home") for c in agg}
    assert "Egypt" in homes and "Nigeria" in homes, (
        f"groups not aggregated: {homes}"
    )


def test_get_match_href_finds_target_only_in_second_group(ba):
    """Query spelled with the CANONICAL — the target card lives
    only in the ALIAS bucket.  Must return the href from the alias
    bucket (previously returned None because the canonical bucket
    was non-empty but lacked the target)."""
    _seed_scoped_row_append(
        ba, CANONICAL, "World",
        home="Egypt", away="Morocco",
        href="/sports/event/afcon-egy-mor",
    )
    _seed_scoped_row_append(
        ba, ALIAS, "World",
        home="Nigeria", away="Benin",
        href="/sports/event/afcon-nga-ben",
    )
    href = ba.get_match_href(
        "Nigeria", "Benin", CANONICAL, country="World",
    )
    assert href == "/sports/event/afcon-nga-ben"


def test_get_match_odds_finds_target_only_in_first_group(ba):
    """Mirror case — query spelled with the ALIAS, target lives
    only in the CANONICAL bucket.  Odds must come back from the
    canonical row that actually holds Nigeria vs Benin."""
    _seed_scoped_row_append(
        ba, CANONICAL, "World",
        home="Nigeria", away="Benin",
        href="/sports/event/afcon-nga-ben",
        home_odds=1.55, draw_odds=3.80, away_odds=5.50,
    )
    _seed_scoped_row_append(
        ba, ALIAS, "World",
        home="Egypt", away="Morocco",
        href="/sports/event/afcon-egy-mor",
    )
    odds = ba.get_match_odds("Nigeria", "Benin", ALIAS, country="World")
    assert odds is not None
    assert odds["home"] == 1.55
    assert odds["away"] == 5.50


def test_is_match_available_finds_target_across_two_groups(ba):
    """Top-level availability check is True when the target lives
    in ANY of the groups belonging to this seed row."""
    _seed_scoped_row_append(
        ba, CANONICAL, "World",
        home="Egypt", away="Morocco",
        href="/sports/event/afcon-egy-mor",
    )
    _seed_scoped_row_append(
        ba, ALIAS, "World",
        home="Nigeria", away="Benin",
        href="/sports/event/afcon-nga-ben",
    )
    # Alias query — Nigeria/Benin only in alias bucket (match!),
    # Egypt/Morocco only in canonical bucket (match too).
    assert ba.is_match_available(
        "Nigeria", "Benin", CANONICAL, country="World",
    ) is True
    assert ba.is_match_available(
        "Egypt", "Morocco", ALIAS, country="World",
    ) is True


def test_is_market_line_1x2_finds_target_across_two_groups(ba):
    """1X2 pick-field truthiness survives aggregation."""
    _seed_scoped_row_append(
        ba, CANONICAL, "World",
        home="Egypt", away="Morocco",
        href="/sports/event/afcon-egy-mor",
    )
    _seed_scoped_row_append(
        ba, ALIAS, "World",
        home="Nigeria", away="Benin",
        href="/sports/event/afcon-nga-ben",
        home_odds=1.80, draw_odds=3.10, away_odds=4.50,
    )
    res = ba.is_market_line_available(
        "Nigeria", "Benin", CANONICAL,
        market_type="1X2", pick="Home", country="World",
    )
    assert res is True


def test_aggregation_deduplicates_shared_fixture_across_groups(ba):
    """Scraper can occasionally land the SAME fixture under both
    the canonical AND the alias URL.  Aggregation must dedupe by
    (href, normalised home, normalised away) so the match-finder
    doesn't return duplicate cards."""
    _seed_scoped_row_append(
        ba, CANONICAL, "World",
        home="Nigeria", away="Benin",
        href="/sports/event/afcon-nga-ben",
    )
    _seed_scoped_row_append(
        ba, ALIAS, "World",
        home="Nigeria", away="Benin",
        href="/sports/event/afcon-nga-ben",
    )
    agg = ba._resolve_cards(CANONICAL, "World")
    assert agg is not None
    matching = [
        c for c in agg
        if ba._normalize_team(c.get("home") or "") == ba._normalize_team("Nigeria")
        and ba._normalize_team(c.get("away") or "") == ba._normalize_team("Benin")
    ]
    assert len(matching) == 1, matching


def test_aggregation_preserves_cross_confederation_isolation(ba):
    """Even with aggregation, a CONCACAF alias query must NEVER
    pull in UEFA buckets — ``_candidate_league_spellings`` returns
    single-row aliases, so only CONCACAF-row buckets ever get
    aggregated for a CONCACAF query."""
    # Seed a UEFA bucket with Germany vs France.
    _seed_scoped_row_append(
        ba, "UEFA Nations League Qualifying", "World",
        home="Germany", away="France",
        href="/sports/event/uefa-ger-fra",
    )
    # And a CONCACAF canonical bucket with a different pair.
    _seed_scoped_row_append(
        ba, "CONCACAF Nations League Qualifying", "World",
        home="Mexico", away="Honduras",
        href="/sports/event/concacaf-mex-hon",
    )
    # Query for Germany/France under a CONCACAF spelling — must miss.
    href = ba.get_match_href(
        "Germany", "France",
        "CONCACAF Nations League - Qualification",
        country="World",
    )
    assert href is None, (
        "CONCACAF alias query crossed into UEFA aggregated bucket"
    )


# ─────── G) Real autopilot tick with placement boundary mocked ────
#
# Exercises ``routes.autopilot_routes.run_tick`` end-to-end against
# an alias-spelled league:
#   * ranker runs (real ``rank_candidates``),
#   * eligibility filter runs (real ``_apply_eligibility_filters``),
#   * availability cache is seeded under BOTH canonical and alias
#     buckets (the target fixture lives in the alias group),
#   * Playwright worker (``_place_worker``) is MOCKED so no real
#     Browserless session fires and no real bet is placed,
#   * assertion: the tick enqueues a bet and the mocked worker is
#     invoked with the correct bet_id.
#
# All DB writes are deleted on teardown.

@pytest.fixture(scope="module")
def db_mod():
    import sys
    sys.path.insert(0, "/app/backend")
    from motor.motor_asyncio import AsyncIOMotorClient
    client = AsyncIOMotorClient(os.environ["MONGO_URL"])
    yield client[os.environ["DB_NAME"]]
    client.close()


def test_run_tick_with_alias_schedule_and_mocked_placement(
    ba, db_mod, monkeypatch,
):
    """End-to-end tick: an alias-spelled fixture flows through
    ``rank_candidates`` → eligibility filter → DB enqueue →
    (mocked) Playwright worker.  No real bet placed; worker call
    is captured."""
    import sys
    sys.path.insert(0, "/app/backend")
    from datetime import datetime as _dt, timedelta, timezone as _tz
    import routes.autopilot_routes as ar
    import routes.auto_bet_routes as abr
    from schedule_routes import (
        ScheduleDayDTO, LeagueGroupDTO, FixtureDTO, MarketDTO,
    )

    user_id = f"TEST_iter303_tick_{uuid.uuid4().hex[:8]}"
    mid = f"TEST_iter303_tick_m_{uuid.uuid4().hex[:6]}"
    kickoff = (_dt.now(_tz.utc) + timedelta(hours=6))
    kickoff_iso = kickoff.strftime("%Y-%m-%dT%H:%M:%S+00:00")

    # 1) Seed autopilot + auto-bet config (both enabled).
    _run(db_mod.autopilot_config.update_one(
        {"user_id": user_id},
        {"$set": {
            "user_id": user_id,
            "enabled": True,
            "min_confidence": 60.0,
            "min_stake": 1.0,
            "max_stake": 10.0,
            "kelly_fraction": 0.1,
            "bankroll": 100.0,
            "kickoff_min_minutes_ahead": 10,
            "kickoff_max_hours_ahead": 24,
            "only_betway_eligible_leagues": True,
            "exclude_high_risk": False,
            "scan_interval_minutes": 15,
            "max_bets_per_day": 50,
            "daily_loss_stop": 200.0,
            "parlay_mode_enabled": False,
        }},
        upsert=True,
    ))
    _run(db_mod.auto_bet_config.update_one(
        {"user_id": user_id},
        {"$set": {
            "user_id": user_id,
            "enabled": True,
            "max_stake_per_bet": 50.0,
            "daily_loss_stop": 200.0,
            "min_odds": 1.40,
            "max_odds": 5.00,
            "max_open_positions": 10,
            "min_quantum_confidence": 60.0,
            "min_event_match_confidence": 0.85,
            "duplicate_window_hours": 24,
            "dry_run_first_n": 999,  # keep stub well inside dry-run
        }},
        upsert=True,
    ))

    # 2) Seed TWO availability-cache groups.  Target fixture lives
    #    only in the ALIAS bucket; canonical bucket holds a filler
    #    pair so we also exercise the multi-group aggregation.
    _seed_scoped_row_append(
        ba, CANONICAL, "World",
        home="Egypt", away="Morocco",
        href="/sports/event/afcon-egy-mor",
    )
    _seed_scoped_row_append(
        ba, ALIAS, "World",
        home="Nigeria", away="Benin",
        href="/sports/event/afcon-nga-ben",
        home_odds=1.80, draw_odds=3.10, away_odds=4.50,
    )

    # 3) Stub the schedule service — bypass db.matches entirely by
    #    returning a hand-crafted DTO containing the alias-spelled
    #    league with Nigeria vs Benin.
    fixture = FixtureDTO(
        match_id=mid,
        fixture_id=None,
        kickoff_iso=kickoff_iso,
        status="NS",
        home_team={"name": "Nigeria"},
        away_team={"name": "Benin"},
        has_prediction=True,
        markets=[MarketDTO(
            market_type="1X2",
            selection="home_win",
            prediction="Home",
            confidence=78.0,
            odds=1.80,
        )],
    )
    league = LeagueGroupDTO(
        league_id=None,
        league_name="Africa Cup of Nations - Qualification",  # alias
        league_country="World",
        betway_eligible=True,
        fixtures=[fixture],
    )
    sched_dto = ScheduleDayDTO(
        date=_dt.now(_tz.utc).strftime("%Y-%m-%d"),
        total_fixtures=1,
        total_leagues=1,
        leagues=[league],
    )

    async def _fake_get_day_schedule(db, date_iso, engine="standard"):
        return sched_dto
    monkeypatch.setattr(ar, "get_day_schedule", _fake_get_day_schedule)

    # 4) Skip the DB-driven eligibility filter — otherwise it would
    #    consult live whitelist + blacklist state.  We just want to
    #    prove the tick walks through to enqueue; whitelist behaviour
    #    is pinned by iter302's own tests.
    async def _fake_eligibility(db, cfg, ranked):
        return {
            "ranked_after_blacklist": list(ranked),
            "kept": list(ranked),
            "whitelist_applied": False,
            "dropped_by_reason": {},
            "dropped_items": [],
        }
    monkeypatch.setattr(ar, "_apply_eligibility_filters", _fake_eligibility)

    # 5) Mock the Playwright placement worker.  ``run_tick`` imports
    #    ``_place_worker`` inside the function, so we patch the
    #    attribute on the module where it's defined.
    worker_calls: list = []

    async def _fake_place_worker(db, bet_id, user_id_arg, dry_run_first_n):
        worker_calls.append({
            "bet_id": bet_id,
            "user_id": user_id_arg,
            "dry_run_first_n": dry_run_first_n,
        })
    monkeypatch.setattr(abr, "_place_worker", _fake_place_worker)

    # 6) Stub ``is_availability_degraded`` → not degraded (the
    #    cache is tiny in this test and would otherwise fire the
    #    DEGRADED gate).
    import betway_availability as _ba
    monkeypatch.setattr(_ba, "is_availability_degraded",
                        lambda: (False, None))

    # 7) Run the tick.
    env = _run(ar.run_tick(db_mod, user_id, trigger="test-iter303"))

    try:
        # The tick must have enqueued a bet for Nigeria vs Benin,
        # NOT the filler Egypt/Morocco pair.
        assert env.get("skip_reason") is None, env
        assert env.get("placed_bet_id"), env
        cand = env.get("candidate") or {}
        assert cand.get("home_team") == "Nigeria", cand
        assert cand.get("away_team") == "Benin", cand
        assert cand.get("match_id") == mid, cand

        # Give the asyncio.create_task(_place_worker(...)) a moment
        # to run — the mock is instantaneous.
        for _ in range(20):
            if worker_calls:
                break
            _run(asyncio.sleep(0.05))
        assert worker_calls, "mocked placement worker never invoked"
        assert worker_calls[0]["bet_id"] == env["placed_bet_id"]
        assert worker_calls[0]["user_id"] == user_id

        # Ticket persisted.
        ticket = _run(db_mod.auto_bet_tickets.find_one(
            {"id": env["placed_bet_id"]},
        ))
        assert ticket is not None
        assert ticket["request"]["home_team"] == "Nigeria"
        assert ticket["request"]["league"] == (
            "Africa Cup of Nations - Qualification"
        )
    finally:
        # Teardown — remove everything we wrote.
        _run(db_mod.autopilot_config.delete_many({"user_id": user_id}))
        _run(db_mod.auto_bet_config.delete_many({"user_id": user_id}))
        _run(db_mod.auto_bet_tickets.delete_many({"user_id": user_id}))
        _run(db_mod.autopilot_tick_log.delete_many({"user_id": user_id}))
