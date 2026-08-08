"""Iter 275 — regression tests for Betway league filter + snapshot settler.

Covers:
  1. `betway_league_filter.is_league_betway_eligible` returns True for
     leagues on the Betway catalog and False for random / excluded
     leagues.
  2. `picks_snapshot_settler.settle_snapshots_for_date_range`
     propagates outcomes from `prediction_results.results[]` back
     into `daily_picks_snapshots.picks[].outcome` (fixing the
     "pending forever" bug).
  3. `picks_snapshot_settler.purge_future_x5_snapshots` deletes x5
     snapshots for `date > today` exactly once (idempotent).

Uses `asyncio.run` directly to avoid the pytest_asyncio dependency
which isn't part of the backend requirements pin.
"""
from __future__ import annotations

import asyncio
from datetime import datetime, timezone, timedelta

import pytest

try:
    from mongomock_motor import AsyncMongoMockClient
    _HAS_MOCK = True
except ImportError:
    _HAS_MOCK = False
    AsyncMongoMockClient = None  # noqa: N816

_skip_no_mock = pytest.mark.skipif(not _HAS_MOCK, reason="mongomock_motor not installed")


def _run(coro):
    return asyncio.new_event_loop().run_until_complete(coro)


# ── 1) Betway league filter (pure functions — no DB needed) ─────────

def test_betway_filter_catalog_positives_and_negatives():
    from betway_league_filter import is_league_betway_eligible

    # Positives from BETWAY_KNOWN_LEAGUES.
    assert is_league_betway_eligible("Premier League", "England") is True
    assert is_league_betway_eligible("Serie A", "Italy") is True
    assert is_league_betway_eligible("Bundesliga", "Germany") is True
    assert is_league_betway_eligible("UEFA Europa League", "World") is True
    assert is_league_betway_eligible("Liga Profesional", "Argentina") is True
    # Country embedded in the league name — must still match its catalog entry.
    assert is_league_betway_eligible("Liga Profesional Argentina", "Argentina") is True

    # Negatives.
    assert is_league_betway_eligible("Made Up League 2026", "Nowhere") is False
    assert is_league_betway_eligible("", "England") is False
    assert is_league_betway_eligible(None, None) is False

    # Excluded country — never eligible.
    assert is_league_betway_eligible("Premier League", "Russia") is False

    # Regression: obscure / lower-division fixtures that must NOT sneak
    # through via URL-map substring hits (Iter 275d).
    assert is_league_betway_eligible("Reserve League", "Argentina") is False
    assert is_league_betway_eligible("K League 2", "South-Korea") is False
    assert is_league_betway_eligible("ASEAN Championship", "World") is False
    assert is_league_betway_eligible("New South Wales NPL 2", "Australia") is False
    assert is_league_betway_eligible("WK-League", "South-Korea") is False
    assert is_league_betway_eligible("3. Division - Girone 5", "Norway") is False
    assert is_league_betway_eligible("Regionalliga Nordost", "Germany") is False


# ── 2) Snapshot settler propagates outcomes ─────────────────────────

async def _settler_scenario():
    from picks_snapshot_settler import settle_snapshots_for_date_range

    client = AsyncMongoMockClient()
    db = client["test_ndakubet_iter275"]

    await db.matches.insert_one({"id": "match-a", "fixture_id": 999001})
    await db.prediction_results.insert_one({
        "fixture_id": 999001,
        "results": [
            {"market_type": "Double Chance", "prediction": "Home Win or Draw", "outcome": True},
            {"market_type": "HT BTTS", "prediction": "No", "outcome": False},
        ],
    })
    await db.daily_picks_snapshots.insert_one({
        "date": datetime.now(timezone.utc).strftime("%Y-%m-%d"),
        "type": "x5",
        "list_key": "default",
        "created_at": datetime.now(timezone.utc),
        "picks": [
            {"match_id": "match-a", "market_type": "Double Chance",
             "prediction": "Home Win or Draw", "outcome": None, "confidence": 80.0},
            {"match_id": "match-a", "market_type": "HT BTTS",
             "prediction": "No", "outcome": None, "confidence": 75.0},
            {"match_id": "match-a", "market_type": "Draw No Bet (DNB)",
             "prediction": "Home Win (Draw Refunded)", "outcome": None, "confidence": 60.0},
        ],
    })

    result = await settle_snapshots_for_date_range(db, lookback_days=14)
    assert result["snapshots_updated"] == 1
    assert result["picks_flipped"] == 2

    snap = await db.daily_picks_snapshots.find_one({"type": "x5"})
    picks = snap["picks"]
    assert picks[0]["outcome"] is True
    assert picks[1]["outcome"] is False
    assert picks[2]["outcome"] is None


def test_settle_snapshots_flips_pending_outcomes():
    if not _HAS_MOCK:
        pytest.skip("mongomock_motor not installed")
    _run(_settler_scenario())


# ── 3) Purge is idempotent + type-scoped ────────────────────────────

async def _purge_scenario():
    from picks_snapshot_settler import purge_future_x5_snapshots

    client = AsyncMongoMockClient()
    db = client["test_ndakubet_iter275_purge"]

    tomorrow = (datetime.now(timezone.utc) + timedelta(days=1)).strftime("%Y-%m-%d")
    day_after = (datetime.now(timezone.utc) + timedelta(days=2)).strftime("%Y-%m-%d")
    yesterday = (datetime.now(timezone.utc) - timedelta(days=1)).strftime("%Y-%m-%d")

    await db.daily_picks_snapshots.insert_many([
        {"date": yesterday, "type": "x5", "list_key": "default", "picks": []},
        {"date": tomorrow, "type": "x5", "list_key": "default", "picks": []},
        {"date": day_after, "type": "x5", "list_key": "default", "picks": []},
        # top20 and easywin for tomorrow — now also purged (Iter 275c).
        {"date": tomorrow, "type": "top20", "list_key": "default", "picks": []},
        {"date": tomorrow, "type": "easywin", "list_key": "default", "picks": []},
        # gold — must never be purged.
        {"date": tomorrow, "type": "gold", "list_key": "default", "picks": []},
    ])

    first = await purge_future_x5_snapshots(db)
    assert first["purged_count"] == 4  # 2 x5 + 1 top20 + 1 easywin

    remaining = set()
    async for s in db.daily_picks_snapshots.find({}):
        remaining.add((s["type"], s["date"]))
    assert ("x5", yesterday) in remaining
    assert ("gold", tomorrow) in remaining
    assert not any(t in {"x5", "top20", "easywin"} and d >= tomorrow for t, d in remaining)

    # Second call is a no-op.
    second = await purge_future_x5_snapshots(db)
    assert second.get("skipped") == "already_purged"


def test_purge_future_x5_snapshots_idempotent():
    if not _HAS_MOCK:
        pytest.skip("mongomock_motor not installed")
    _run(_purge_scenario())



# ── 4) Digest filter helper (Featured Picks Digest) ─────────────────

def test_featured_digest_filter_drops_non_betway_legs():
    from email_service import _filter_betway_eligible_legs

    legs = [
        {"league": "Premier League", "country": "England", "market_type": "1X2 Match Result"},
        {"league": "Serie A", "country": "Italy"},
        {"league": "Some Rubbish Sunday League", "country": "Nowhere"},
        {"league_name": "Bundesliga", "league_country": "Germany"},  # alt shape
        {"league": "Premier League", "country": "Russia"},  # excluded country
    ]
    kept = _filter_betway_eligible_legs(legs)
    kept_names = [l.get("league") or l.get("league_name") for l in kept]
    assert "Premier League" in kept_names
    assert "Serie A" in kept_names
    assert "Bundesliga" in kept_names
    assert "Some Rubbish Sunday League" not in kept_names
    # Russia Premier League must be dropped even though catalog has "Premier League".
    assert not any(
        (l.get("country") == "Russia" or l.get("league_country") == "Russia")
        for l in kept
    )


# ── 5) daily_slip_compiler admits only Betway leagues ───────────────

async def _slip_scenario():
    from daily_slip_compiler import _collect_candidate_picks

    client = AsyncMongoMockClient()
    db = client["test_ndakubet_iter275d"]

    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    await db.prediction_cache.insert_one({
        "cache_key": f"predictions_today_{today}",
        "predictions": [
            {
                "match": {
                    "fixture_id": 111, "date": f"{today}T18:00:00+00:00",
                    "home_team": {"name": "A"}, "away_team": {"name": "B"},
                    "league": {"name": "Premier League", "country": "England"},
                },
                "top_predictions": [
                    {"market_type": "Double Chance", "prediction": "1X",
                     "confidence": 80.0, "risk_level": "Low"},
                ],
            },
            {
                "match": {
                    "fixture_id": 222, "date": f"{today}T18:00:00+00:00",
                    "home_team": {"name": "C"}, "away_team": {"name": "D"},
                    "league": {"name": "Some Rubbish League", "country": "Nowhere"},
                },
                "top_predictions": [
                    {"market_type": "Double Chance", "prediction": "1X",
                     "confidence": 80.0, "risk_level": "Low"},
                ],
            },
            {
                "match": {
                    "fixture_id": 222, "date": f"{today}T18:00:00+00:00",
                    "home_team": {"name": "C"}, "away_team": {"name": "D"},
                    "league": {"name": "Some Rubbish League", "country": "Nowhere"},
                },
                "top_predictions": [
                    {"market_type": "Double Chance", "prediction": "1X",
                     "confidence": 85.0, "risk_level": "Low"},
                ],
            },
        ],
    })

    candidates = await _collect_candidate_picks(db, today, slot="morning")
    fixture_ids = [c["fixture_id"] for c in candidates]
    # Only the Betway-eligible fixture survives.
    assert 111 in fixture_ids
    assert 222 not in fixture_ids


def test_daily_slip_compiler_applies_betway_filter():
    if not _HAS_MOCK:
        pytest.skip("mongomock_motor not installed")
    _run(_slip_scenario())


# ── 6) Catalog sync + extensions-honouring filter (Iter 275e) ───────

async def _catalog_sync_scenario():
    """Simulate the discovery step directly by pre-seeding
    `betway_league_extensions` and verifying the filter picks up the
    new (country, league) via the extensions cache.
    """
    import betway_league_filter as blf

    client = AsyncMongoMockClient()
    db = client["test_ndakubet_iter275e"]

    # Seed a made-up league Betway added last night — not in the
    # curated catalog and not otherwise matchable.
    await db.betway_league_extensions.insert_one({
        "country": "Iceland",
        "country_slug": "iceland",
        "name": "Icelandic Fjord Cup",
        "slug": "icelandic-fjord-cup",
        "normalized": "icelandicfjordcup",
        "country_normalized": "iceland",
        "first_seen_at": datetime.now(timezone.utc),
        "last_seen_at": datetime.now(timezone.utc),
        "source": "auto-scrape",
    })

    # Reset the in-memory extension cache (previous test may have populated it).
    blf._EXT_CACHE = set()
    blf._EXT_UPDATED_AT = 0.0
    blf._DB = None

    # Before wiring the DB the filter has no way to see extensions.
    assert blf.is_league_betway_eligible("Icelandic Fjord Cup", "Iceland") is False

    blf.attach_db(db)
    loaded = await blf.refresh_extensions(force=True)
    assert loaded >= 1

    # Now the filter honours the new extension.
    assert blf.is_league_betway_eligible("Icelandic Fjord Cup", "Iceland") is True

    # Country still gates: same league name with a wrong country stays False.
    assert blf.is_league_betway_eligible("Icelandic Fjord Cup", "Faroe Islands") is False


def test_filter_honours_betway_extensions():
    if not _HAS_MOCK:
        pytest.skip("mongomock_motor not installed")
    _run(_catalog_sync_scenario())


async def _sync_add_only_scenario():
    """`sync_betway_catalog` must never delete/overwrite existing
    extensions.  Simulate a run where the scraper returns 0 leagues
    (proxy blocked / Betway empty) and confirm nothing is dropped.
    """
    from betway_catalog_sync import sync_betway_catalog

    client = AsyncMongoMockClient()
    db = client["test_ndakubet_iter275e_add_only"]

    await db.betway_league_extensions.insert_one({
        "country": "France",
        "country_slug": "france",
        "name": "Coupe de la Ligue",
        "slug": "coupe-de-la-ligue",
        "normalized": "coupedelaligue",
        "country_normalized": "france",
        "first_seen_at": datetime.now(timezone.utc),
        "last_seen_at": datetime.now(timezone.utc),
        "source": "auto-scrape",
    })

    # Discovery will fail (no Playwright available in test env) — that
    # branch returns an error summary but MUST NOT touch existing docs.
    summary = await sync_betway_catalog(db)
    assert summary.get("error")  # scrape failed
    assert summary.get("added") == 0

    remaining = await db.betway_league_extensions.count_documents({})
    assert remaining == 1


# ── 7) Halftime + DC compilers apply the Betway filter (Iter 275j) ──

async def _ht_compiler_scenario():
    from halftime_betslip_compiler import compile_halftime_betslip

    client = AsyncMongoMockClient()
    db = client["test_ndakubet_iter275j_ht"]

    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    kickoff = f"{today}T22:00:00+00:00"
    await db.prediction_cache.insert_one({
        "cache_key": f"predictions_today_{today}",
        "predictions": [
            {  # Betway-eligible: Premier League / England
                "match": {
                    "fixture_id": 501, "id": "m-501", "date": kickoff,
                    "home_team": {"name": "Home1"}, "away_team": {"name": "Away1"},
                    "league": {"name": "Premier League", "country": "England"},
                },
                "top_predictions": [
                    {"market_type": "Halftime BTTS", "prediction": "No",
                     "confidence": 78.0, "risk_level": "Low"},
                ],
            },
            {  # NOT Betway: obscure league
                "match": {
                    "fixture_id": 502, "id": "m-502", "date": kickoff,
                    "home_team": {"name": "Home2"}, "away_team": {"name": "Away2"},
                    "league": {"name": "Nowhereland Sunday League",
                               "country": "Nowhereland"},
                },
                "top_predictions": [
                    {"market_type": "Halftime BTTS", "prediction": "No",
                     "confidence": 82.0, "risk_level": "Low"},
                ],
            },
        ],
    })

    result = await compile_halftime_betslip(db, date_str=today)
    fids = {p["fixture_id"] for p in (result.get("picks") or [])}
    assert 501 in fids
    assert 502 not in fids


def test_halftime_compiler_applies_betway_filter():
    if not _HAS_MOCK:
        pytest.skip("mongomock_motor not installed")
    _run(_ht_compiler_scenario())


async def _dc_compiler_scenario():
    from double_chance_compiler import compile_double_chance_betslip

    client = AsyncMongoMockClient()
    db = client["test_ndakubet_iter275j_dc"]

    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    kickoff = f"{today}T22:00:00+00:00"
    await db.prediction_cache.insert_one({
        "cache_key": f"predictions_today_{today}",
        "predictions": [
            {  # Betway-eligible
                "match": {
                    "fixture_id": 601, "id": "m-601", "date": kickoff,
                    "home_team": {"name": "H1"}, "away_team": {"name": "A1"},
                    "league": {"name": "Serie A", "country": "Italy"},
                },
                "top_predictions": [
                    {"market_type": "Double Chance", "prediction": "Home Win or Draw",
                     "confidence": 80.0, "risk_level": "Low"},
                ],
            },
            {  # NOT Betway
                "match": {
                    "fixture_id": 602, "id": "m-602", "date": kickoff,
                    "home_team": {"name": "H2"}, "away_team": {"name": "A2"},
                    "league": {"name": "Made Up Reserve League",
                               "country": "Nowhereland"},
                },
                "top_predictions": [
                    {"market_type": "Double Chance", "prediction": "Home Win or Draw",
                     "confidence": 85.0, "risk_level": "Low"},
                ],
            },
        ],
    })

    result = await compile_double_chance_betslip(db, date_str=today)
    fids = {p["fixture_id"] for p in (result.get("picks") or [])}
    assert 601 in fids
    assert 602 not in fids


def test_double_chance_compiler_applies_betway_filter():
    if not _HAS_MOCK:
        pytest.skip("mongomock_motor not installed")
    _run(_dc_compiler_scenario())



# ── 8) betway_prediction_filter helper (Iter 275m) ──────────────────

def test_filter_betway_predictions_drops_non_betway():
    from betway_prediction_filter import (
        filter_betway_predictions,
        betway_eligible_prediction,
    )

    preds = [
        {"match": {"league": {"name": "Premier League", "country": "England"}}},
        {"match": {"league": {"name": "Serie A", "country": "Italy"}}},
        {"match": {"league": {"name": "Made Up Sunday League", "country": "Nowhereland"}}},
        {"match": {"league": {"name": "Premier League", "country": "Russia"}}},
        {"match": {}},
    ]

    kept = filter_betway_predictions(preds)
    names = [p["match"]["league"].get("name") for p in kept]
    assert "Premier League" in names
    assert "Serie A" in names
    assert "Made Up Sunday League" not in names
    assert not any(
        p["match"]["league"].get("country") == "Russia" for p in kept
    )

    assert betway_eligible_prediction(
        {"match": {"league": {"name": "Bundesliga", "country": "Germany"}}}
    ) is True
    assert betway_eligible_prediction(
        {"match": {"league": {"name": "Fake", "country": "Nowhere"}}}
    ) is False
