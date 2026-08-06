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

    # Negatives.
    assert is_league_betway_eligible("Made Up League 2026", "Nowhere") is False
    assert is_league_betway_eligible("", "England") is False
    assert is_league_betway_eligible(None, None) is False

    # Excluded country — never eligible.
    assert is_league_betway_eligible("Premier League", "Russia") is False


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
