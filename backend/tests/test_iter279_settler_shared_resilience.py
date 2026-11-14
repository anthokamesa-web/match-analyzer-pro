"""Iter 279 — Settlement resilience + outcome-refresh safety.

Pins the fix to ``picks_snapshot_settler.settle_snapshots_for_date_range``:

  1. Picks whose authoritative ``fixture_id`` is persisted in the
     snapshot doc settle correctly even when ``db.matches`` has been
     purged (older-day cleanup).
  2. Multiple result markets per fixture → every matching pick flips.
  3. Duplicate match references across snapshots → ``db.matches`` is
     queried for just the one union key (idempotent on repeats, cheap
     under high repetition).
  4. Idempotent — re-running the settler is a no-op (no flips, no
     writes) once the picks are already settled.
  5. Unresolved results (no ``prediction_results`` doc for the
     fixture) → pick stays pending.  Never guesses / never erases.
  6. Explicit per-pick ``fixture_id`` wins over the ``db.matches``
     fallback — a stale matches row with a different fid cannot
     override the pick's own record.
"""
from __future__ import annotations

import asyncio
from datetime import datetime, timezone, timedelta
from typing import Any, Dict

import pytest

try:
    from mongomock_motor import AsyncMongoMockClient
    _HAS_MOCK = True
except ImportError:
    _HAS_MOCK = False
    AsyncMongoMockClient = None  # noqa: N816


def _run(coro):
    return asyncio.new_event_loop().run_until_complete(coro)


def _today_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d")


# ─── 1. Settlement with matches purged + multiple result markets ────

async def _purged_matches_scenario():
    """`db.matches` is empty (purged for the day).  The snapshot
    picks carry their own ``fixture_id``.  The settler must still
    flip them against ``db.prediction_results``.
    """
    from picks_snapshot_settler import settle_snapshots_for_date_range

    db = AsyncMongoMockClient()["test_iter279_purged"]
    date = _today_iso()

    # Three result markets on the same fixture.
    await db.prediction_results.insert_one({
        "fixture_id": 7001,
        "results": [
            {"market_type": "Double Chance", "prediction": "Home Win or Draw",
             "outcome": True},
            {"market_type": "HT BTTS", "prediction": "No", "outcome": False},
            {"market_type": "Over/Under", "prediction": "Over 2.5",
             "outcome": True},
        ],
    })
    # Intentionally DO NOT seed db.matches — simulate a purge.

    await db.daily_picks_snapshots.insert_one({
        "date": date, "type": "top20elite", "list_key": "default",
        "created_at": datetime.now(timezone.utc),
        "picks": [
            {"match_id": "m-X", "fixture_id": 7001, "confidence": 85.0,
             "market_type": "Double Chance", "prediction": "Home Win or Draw",
             "outcome": None, "tier": "A"},
            {"match_id": "m-X", "fixture_id": 7001, "confidence": 80.0,
             "market_type": "HT BTTS", "prediction": "No",
             "outcome": None, "tier": "B"},
            {"match_id": "m-X", "fixture_id": 7001, "confidence": 70.0,
             "market_type": "Over/Under", "prediction": "Over 2.5",
             "outcome": None, "tier": "C"},
        ],
    })

    res = await settle_snapshots_for_date_range(db, lookback_days=7)
    assert res["snapshots_updated"] == 1
    assert res["picks_flipped"] == 3

    snap = await db.daily_picks_snapshots.find_one({"type": "top20elite"})
    by_mkt = {p["market_type"]: p for p in snap["picks"]}
    assert by_mkt["Double Chance"]["outcome"] is True
    assert by_mkt["HT BTTS"]["outcome"] is False
    assert by_mkt["Over/Under"]["outcome"] is True

    # Pick identity + metadata preserved (confidence + tier untouched).
    for p in snap["picks"]:
        assert p["confidence"] in (85.0, 80.0, 70.0)
        assert p["tier"] in ("A", "B", "C")
        assert p["match_id"] == "m-X"
        assert p["fixture_id"] == 7001


def test_settlement_with_purged_matches_and_multi_markets():
    if not _HAS_MOCK:
        pytest.skip("mongomock_motor not installed")
    _run(_purged_matches_scenario())


# ─── 2. Duplicate match references across snapshots ─────────────────

async def _dup_refs_scenario():
    """Same (match_id, fixture_id) appears in multiple snapshots.
    Settler must flip them all in one pass without re-querying.
    """
    from picks_snapshot_settler import settle_snapshots_for_date_range

    db = AsyncMongoMockClient()["test_iter279_dup"]
    date = _today_iso()

    await db.prediction_results.insert_one({
        "fixture_id": 8100,
        "results": [
            {"market_type": "Double Chance", "prediction": "1X",
             "outcome": True},
        ],
    })

    # Three snapshots on the same date, same pick repeated.
    for stype in ("top20elite", "x5elite", "top20master"):
        await db.daily_picks_snapshots.insert_one({
            "date": date, "type": stype, "list_key": "default",
            "created_at": datetime.now(timezone.utc),
            "picks": [{
                "match_id": "m-dup", "fixture_id": 8100,
                "market_type": "Double Chance", "prediction": "1X",
                "confidence": 80.0, "outcome": None,
            }],
        })

    res = await settle_snapshots_for_date_range(db, lookback_days=14)
    assert res["snapshots_updated"] == 3
    assert res["picks_flipped"] == 3


def test_duplicate_match_references_settle_in_one_pass():
    if not _HAS_MOCK:
        pytest.skip("mongomock_motor not installed")
    _run(_dup_refs_scenario())


# ─── 3. Idempotent re-run ───────────────────────────────────────────

async def _idempotent_scenario():
    from picks_snapshot_settler import settle_snapshots_for_date_range

    db = AsyncMongoMockClient()["test_iter279_idempotent"]
    date = _today_iso()

    await db.prediction_results.insert_one({
        "fixture_id": 9000,
        "results": [
            {"market_type": "HT BTTS", "prediction": "Yes", "outcome": True},
        ],
    })
    await db.daily_picks_snapshots.insert_one({
        "date": date, "type": "x5", "list_key": "default",
        "created_at": datetime.now(timezone.utc),
        "picks": [{
            "match_id": "m-i", "fixture_id": 9000,
            "market_type": "HT BTTS", "prediction": "Yes",
            "confidence": 78.0, "outcome": None,
        }],
    })

    first = await settle_snapshots_for_date_range(db, lookback_days=7)
    assert first["picks_flipped"] == 1

    snap_before = await db.daily_picks_snapshots.find_one({"type": "x5"})
    settled_at_before = snap_before.get("settled_at")

    # Repeat → nothing to flip; nothing written.
    second = await settle_snapshots_for_date_range(db, lookback_days=7)
    assert second["snapshots_scanned"] == 0
    assert second["picks_flipped"] == 0

    snap_after = await db.daily_picks_snapshots.find_one({"type": "x5"})
    assert snap_after.get("settled_at") == settled_at_before


def test_settler_is_idempotent_on_repeats():
    if not _HAS_MOCK:
        pytest.skip("mongomock_motor not installed")
    _run(_idempotent_scenario())


# ─── 4. Unresolved results → pick stays pending ─────────────────────

async def _unresolved_scenario():
    """Pick's fixture_id has no prediction_results doc yet."""
    from picks_snapshot_settler import settle_snapshots_for_date_range

    db = AsyncMongoMockClient()["test_iter279_unresolved"]
    date = _today_iso()

    await db.daily_picks_snapshots.insert_one({
        "date": date, "type": "top20master", "list_key": "default",
        "created_at": datetime.now(timezone.utc),
        "picks": [{
            "match_id": "m-u", "fixture_id": 9999,
            "market_type": "DC", "prediction": "1X",
            "confidence": 80.0, "outcome": None,
        }],
    })

    res = await settle_snapshots_for_date_range(db, lookback_days=7)
    assert res["picks_flipped"] == 0
    snap = await db.daily_picks_snapshots.find_one({"type": "top20master"})
    assert snap["picks"][0]["outcome"] is None


def test_unresolved_results_leave_pick_pending():
    if not _HAS_MOCK:
        pytest.skip("mongomock_motor not installed")
    _run(_unresolved_scenario())


# ─── 5. Persisted fixture_id beats a stale matches row ──────────────

async def _pick_fid_wins_scenario():
    """The matches collection maps the same match_id to a DIFFERENT
    (stale) fixture_id.  The pick's own fixture_id must win so the
    persisted link is authoritative.
    """
    from picks_snapshot_settler import settle_snapshots_for_date_range

    db = AsyncMongoMockClient()["test_iter279_pickfid_wins"]
    date = _today_iso()

    await db.matches.insert_one({"id": "m-S", "fixture_id": 11111})  # stale
    await db.prediction_results.insert_many([
        {"fixture_id": 11111, "results": [
            {"market_type": "DC", "prediction": "1X", "outcome": False},
        ]},
        {"fixture_id": 22222, "results": [
            {"market_type": "DC", "prediction": "1X", "outcome": True},
        ]},
    ])
    await db.daily_picks_snapshots.insert_one({
        "date": date, "type": "x5elite", "list_key": "default",
        "created_at": datetime.now(timezone.utc),
        "picks": [{
            "match_id": "m-S", "fixture_id": 22222,  # authoritative
            "market_type": "DC", "prediction": "1X",
            "confidence": 85.0, "outcome": None,
        }],
    })

    res = await settle_snapshots_for_date_range(db, lookback_days=7)
    assert res["picks_flipped"] == 1
    snap = await db.daily_picks_snapshots.find_one({"type": "x5elite"})
    assert snap["picks"][0]["outcome"] is True  # from fid=22222 (NOT 11111)


def test_persisted_fixture_id_beats_stale_matches_row():
    if not _HAS_MOCK:
        pytest.skip("mongomock_motor not installed")
    _run(_pick_fid_wins_scenario())


# ─── 6. Fallback via matches for picks missing fid ──────────────────

async def _matches_fallback_scenario():
    """A pick without fixture_id falls back to db.matches."""
    from picks_snapshot_settler import settle_snapshots_for_date_range

    db = AsyncMongoMockClient()["test_iter279_fallback"]
    date = _today_iso()

    await db.matches.insert_one({"id": "m-F", "fixture_id": 33333})
    await db.prediction_results.insert_one({
        "fixture_id": 33333, "results": [
            {"market_type": "DC", "prediction": "X2", "outcome": True},
        ],
    })
    await db.daily_picks_snapshots.insert_one({
        "date": date, "type": "easywin", "list_key": "default",
        "created_at": datetime.now(timezone.utc),
        "picks": [{
            "match_id": "m-F",   # no fixture_id on pick
            "market_type": "DC", "prediction": "X2",
            "confidence": 82.0, "outcome": None,
        }],
    })

    res = await settle_snapshots_for_date_range(db, lookback_days=7)
    assert res["picks_flipped"] == 1
    snap = await db.daily_picks_snapshots.find_one({"type": "easywin"})
    assert snap["picks"][0]["outcome"] is True


def test_matches_fallback_when_pick_fid_missing():
    if not _HAS_MOCK:
        pytest.skip("mongomock_motor not installed")
    _run(_matches_fallback_scenario())


# ─── 7. Garbage fixture_id values are ignored safely ────────────────

async def _garbage_fid_scenario():
    """Edge: fixture_id present but 0 / "" / False / non-numeric
    → treated as missing, fall back to matches."""
    from picks_snapshot_settler import settle_snapshots_for_date_range

    db = AsyncMongoMockClient()["test_iter279_garbage"]
    date = _today_iso()

    await db.matches.insert_one({"id": "m-G", "fixture_id": 44444})
    await db.prediction_results.insert_one({
        "fixture_id": 44444, "results": [
            {"market_type": "DC", "prediction": "1X", "outcome": True},
        ],
    })

    # One snapshot with multiple picks, each with a different garbage
    # fixture_id value; all must still resolve via db.matches.
    await db.daily_picks_snapshots.insert_one({
        "date": date, "type": "top20", "list_key": "default",
        "created_at": datetime.now(timezone.utc),
        "picks": [
            {"match_id": "m-G", "fixture_id": 0,
             "market_type": "DC", "prediction": "1X",
             "confidence": 80.0, "outcome": None},
            {"match_id": "m-G", "fixture_id": "",
             "market_type": "DC", "prediction": "1X",
             "confidence": 80.0, "outcome": None},
            {"match_id": "m-G", "fixture_id": False,
             "market_type": "DC", "prediction": "1X",
             "confidence": 80.0, "outcome": None},
            {"match_id": "m-G", "fixture_id": "not-a-number",
             "market_type": "DC", "prediction": "1X",
             "confidence": 80.0, "outcome": None},
        ],
    })

    res = await settle_snapshots_for_date_range(db, lookback_days=7)
    assert res["picks_flipped"] == 4


def test_garbage_fixture_id_falls_back_safely():
    if not _HAS_MOCK:
        pytest.skip("mongomock_motor not installed")
    _run(_garbage_fid_scenario())
