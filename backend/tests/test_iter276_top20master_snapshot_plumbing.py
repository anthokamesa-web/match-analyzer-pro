"""Iter 276 — Master Week (top20master) snapshot plumbing.

Covers the three API routes (POST /picks/snapshot, GET
/picks/snapshot/{type}/{date}, GET /picks/performance) plus the
auto-settler + /picks/refresh-outcomes/{date} path, verifying:

  • `top20master` is accepted everywhere (no 422).
  • Existing snapshot `_id` + `picks` membership are preserved
    across repeat POSTs (idempotent).
  • A weekly snapshot whose picks kick off on DIFFERENT days is
    settled per-pick — the Monday key is never used as every
    pick's kickoff.  One finished-fixture pick flips; an unfinished
    pick stays `pending`.
  • Daily types still use the single-day schedule (regression).

Uses `asyncio.run` directly to avoid the pytest_asyncio dependency
(same pattern as the other tests in this folder).
"""
from __future__ import annotations

import asyncio
from datetime import datetime, timezone, timedelta
from typing import Any, Dict, List

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

try:
    from mongomock_motor import AsyncMongoMockClient
    _HAS_MOCK = True
except ImportError:
    _HAS_MOCK = False
    AsyncMongoMockClient = None  # noqa: N816

_skip_no_mock = pytest.mark.skipif(not _HAS_MOCK, reason="mongomock_motor not installed")


def _run(coro):
    return asyncio.new_event_loop().run_until_complete(coro)


def _build_app(db):
    from routes.picks_snapshot_routes import build_picks_router

    app = FastAPI()
    app.include_router(build_picks_router(db), prefix="/api")
    return app


def _monday(d: datetime) -> str:
    # Pick next week's Monday so the test date is always >= today
    # (the snapshot route refuses to newly archive historical dates
    # by design — Iter 276 canonical-membership guard).
    base = d + timedelta(days=7)
    return (base - timedelta(days=base.weekday())).strftime("%Y-%m-%d")


# ── 1) POST / GET / performance — the three routes accept top20master ──

async def _three_routes_scenario():
    client_db = AsyncMongoMockClient()["test_iter276_three_routes"]
    app = _build_app(client_db)

    monday = _monday(datetime.now(timezone.utc))

    picks: List[Dict[str, Any]] = [
        {
            "match_id": "m-mon", "fixture_id": 500001,
            "league_name": "Premier League", "league_country": "England",
            "home": "Arsenal", "away": "Chelsea",
            "kickoff_iso": f"{monday}T15:00:00+00:00",
            "market_type": "Double Chance", "prediction": "Home Win or Draw",
            "confidence": 82.0, "risk_level": "Low",
        },
        {
            "match_id": "m-wed", "fixture_id": 500002,
            "league_name": "Serie A", "league_country": "Italy",
            "home": "Inter", "away": "Milan",
            "kickoff_iso": f"{(datetime.strptime(monday, '%Y-%m-%d') + timedelta(days=2)).strftime('%Y-%m-%d')}T20:00:00+00:00",
            "market_type": "Over/Under", "prediction": "Over 2.5",
            "confidence": 70.0, "risk_level": "Medium",
        },
        {
            "match_id": "m-sun", "fixture_id": 500003,
            "league_name": "La Liga", "league_country": "Spain",
            "home": "Real", "away": "Barca",
            "kickoff_iso": f"{(datetime.strptime(monday, '%Y-%m-%d') + timedelta(days=6)).strftime('%Y-%m-%d')}T20:45:00+00:00",
            "market_type": "BTTS", "prediction": "Yes",
            "confidence": 65.0, "risk_level": "Medium",
        },
    ]

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
        # POST — create.
        r1 = await c.post("/api/picks/snapshot", json={
            "date": monday, "type": "top20master", "list_key": "default",
            "picks": picks,
        })
        assert r1.status_code == 200, r1.text
        body1 = r1.json()
        assert body1["created"] is True
        snap_id = body1["snapshot"]["_id"]
        assert body1["snapshot"]["type"] == "top20master"
        assert body1["snapshot"]["date"] == monday
        assert len(body1["snapshot"]["picks"]) == 3

        # POST again — idempotent: same _id, same picks.
        r2 = await c.post("/api/picks/snapshot", json={
            "date": monday, "type": "top20master", "list_key": "default",
            "picks": [picks[0]],  # fewer picks — must NOT overwrite.
        })
        assert r2.status_code == 200, r2.text
        body2 = r2.json()
        assert body2["created"] is False
        assert body2["snapshot"]["_id"] == snap_id
        assert len(body2["snapshot"]["picks"]) == 3  # membership preserved

        # GET — round-trip.
        r3 = await c.get(f"/api/picks/snapshot/top20master/{monday}")
        assert r3.status_code == 200, r3.text
        snap = r3.json()["snapshot"]
        assert snap["_id"] == snap_id
        assert snap["type"] == "top20master"
        assert {p["match_id"] for p in snap["picks"]} == {"m-mon", "m-wed", "m-sun"}

        # GET performance — top20master accepted; counts zero while pending.
        r4 = await c.get("/api/picks/performance",
                         params={"type": "top20master", "days": 30})
        assert r4.status_code == 200, r4.text
        perf = r4.json()
        assert perf["type"] == "top20master"
        assert len(perf["rows"]) == 1
        row = perf["rows"][0]
        assert row["date"] == monday
        assert row["total_picks"] == 3
        assert row["pending"] == 3
        assert row["hits"] == 0 and row["misses"] == 0
        assert perf["aggregate"]["hit_rate_pct"] is None


def test_top20master_three_routes_round_trip():
    if not _HAS_MOCK:
        pytest.skip("mongomock_motor not installed")
    _run(_three_routes_scenario())


# ── 2) Auto-settler settles per-pick using fixture_id, across days ──

async def _settler_cross_day_scenario():
    from picks_snapshot_settler import settle_snapshots_for_date_range

    db = AsyncMongoMockClient()["test_iter276_settler"]

    monday = _monday(datetime.now(timezone.utc))
    wednesday = (datetime.strptime(monday, "%Y-%m-%d") + timedelta(days=2)).strftime("%Y-%m-%d")
    sunday = (datetime.strptime(monday, "%Y-%m-%d") + timedelta(days=6)).strftime("%Y-%m-%d")

    # Three matches on different days — the Wednesday one is finished.
    await db.matches.insert_many([
        {"id": "m-mon", "fixture_id": 500001},
        {"id": "m-wed", "fixture_id": 500002},
        {"id": "m-sun", "fixture_id": 500003},
    ])
    # Only the Wednesday fixture has settled results.
    await db.prediction_results.insert_one({
        "fixture_id": 500002,
        "results": [
            {"market_type": "Over/Under", "prediction": "Over 2.5", "outcome": True},
        ],
    })

    monday_iso_mid = f"{monday}T15:00:00+00:00"
    wednesday_iso_mid = f"{wednesday}T20:00:00+00:00"
    sunday_iso_mid = f"{sunday}T20:45:00+00:00"

    snap_doc = {
        "date": monday,
        "type": "top20master",
        "list_key": "default",
        "created_at": datetime.now(timezone.utc),
        "picks": [
            {"match_id": "m-mon", "market_type": "Double Chance",
             "prediction": "Home Win or Draw",
             "kickoff_iso": monday_iso_mid, "outcome": None, "confidence": 82.0},
            {"match_id": "m-wed", "market_type": "Over/Under",
             "prediction": "Over 2.5",
             "kickoff_iso": wednesday_iso_mid, "outcome": None, "confidence": 70.0},
            {"match_id": "m-sun", "market_type": "BTTS",
             "prediction": "Yes",
             "kickoff_iso": sunday_iso_mid, "outcome": None, "confidence": 65.0},
        ],
    }
    ins = await db.daily_picks_snapshots.insert_one(snap_doc)
    original_id = ins.inserted_id
    original_match_ids = {p["match_id"] for p in snap_doc["picks"]}

    # 1st pass — the Wednesday finished pick flips; others stay pending.
    res = await settle_snapshots_for_date_range(db, lookback_days=14)
    assert res["snapshots_updated"] == 1, res
    assert res["picks_flipped"] == 1, res
    assert "top20master" in res["types"]

    snap = await db.daily_picks_snapshots.find_one({"type": "top20master"})
    # Snapshot _id + membership preserved.
    assert snap["_id"] == original_id
    assert {p["match_id"] for p in snap["picks"]} == original_match_ids
    # kickoff_iso preserved per-pick.
    by_mid = {p["match_id"]: p for p in snap["picks"]}
    assert by_mid["m-mon"]["kickoff_iso"] == monday_iso_mid
    assert by_mid["m-wed"]["kickoff_iso"] == wednesday_iso_mid
    assert by_mid["m-sun"]["kickoff_iso"] == sunday_iso_mid
    # Only the Wednesday finished one flipped.
    assert by_mid["m-wed"]["outcome"] is True
    assert by_mid["m-mon"]["outcome"] is None
    assert by_mid["m-sun"]["outcome"] is None

    # 2nd pass — no new fixtures finished, so no further flips.
    res2 = await settle_snapshots_for_date_range(db, lookback_days=14)
    assert res2["picks_flipped"] == 0

    # Finish the Monday fixture after the fact → 3rd pass flips it.
    await db.prediction_results.insert_one({
        "fixture_id": 500001,
        "results": [
            {"market_type": "Double Chance",
             "prediction": "Home Win or Draw", "outcome": False},
        ],
    })
    res3 = await settle_snapshots_for_date_range(db, lookback_days=14)
    assert res3["picks_flipped"] == 1
    snap = await db.daily_picks_snapshots.find_one({"type": "top20master"})
    by_mid = {p["match_id"]: p for p in snap["picks"]}
    assert by_mid["m-mon"]["outcome"] is False
    assert by_mid["m-wed"]["outcome"] is True
    assert by_mid["m-sun"]["outcome"] is None  # still pending


def test_top20master_settler_settles_per_pick_across_days():
    if not _HAS_MOCK:
        pytest.skip("mongomock_motor not installed")
    _run(_settler_cross_day_scenario())


# ── 3) /picks/refresh-outcomes/{date} fetches each pick's own day ──

async def _refresh_cross_day_scenario():
    """Weekly snapshot keyed by Monday must not treat the Monday
    key as every pick's kickoff — the handler must fetch schedule
    for each distinct pick-kickoff day.  We prove that by making
    `get_day_schedule` record every date it's asked for and return
    an outcome ONLY for the Wednesday payload.
    """
    import routes.picks_snapshot_routes as mod

    db = AsyncMongoMockClient()["test_iter276_refresh"]
    app = _build_app(db)

    monday = _monday(datetime.now(timezone.utc))
    wednesday = (datetime.strptime(monday, "%Y-%m-%d") + timedelta(days=2)).strftime("%Y-%m-%d")
    sunday = (datetime.strptime(monday, "%Y-%m-%d") + timedelta(days=6)).strftime("%Y-%m-%d")

    await db.daily_picks_snapshots.insert_one({
        "date": monday,
        "type": "top20master",
        "list_key": "default",
        "created_at": datetime.now(timezone.utc),
        "picks": [
            {"match_id": "m-mon", "market_type": "DC",
             "prediction": "1X",
             "kickoff_iso": f"{monday}T15:00:00+00:00", "outcome": None},
            {"match_id": "m-wed", "market_type": "OU",
             "prediction": "Over 2.5",
             "kickoff_iso": f"{wednesday}T20:00:00+00:00", "outcome": None},
            {"match_id": "m-sun", "market_type": "BTTS",
             "prediction": "Yes",
             "kickoff_iso": f"{sunday}T20:45:00+00:00", "outcome": None},
        ],
    })

    called_with: List[str] = []

    async def fake_get_day_schedule(_db, date_iso, **_kwargs):
        called_with.append(date_iso)
        if date_iso == wednesday:
            return {
                "leagues": [{
                    "fixtures": [{
                        "match_id": "m-wed",
                        "markets": [
                            {"market_type": "OU", "prediction": "Over 2.5",
                             "outcome": True},
                        ],
                    }],
                }],
            }
        # Monday / Sunday — no settled fixtures yet.
        return {"leagues": []}

    # Patch the symbol the route imports lazily.
    import sys
    fake_module = type(sys)("schedule_routes")
    fake_module.get_day_schedule = fake_get_day_schedule
    saved = sys.modules.get("schedule_routes")
    sys.modules["schedule_routes"] = fake_module
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
            r = await c.post(f"/api/picks/refresh-outcomes/{monday}")
            assert r.status_code == 200, r.text
            body = r.json()
            assert body["date"] == monday
            assert body["snapshots_scanned"] == 1
            assert body["picks_updated"] == 1
            # Every distinct pick-kickoff day must have been queried.
            assert set(body["days_scanned"]) == {monday, wednesday, sunday}
            assert set(called_with) >= {monday, wednesday, sunday}
    finally:
        if saved is not None:
            sys.modules["schedule_routes"] = saved
        else:
            sys.modules.pop("schedule_routes", None)

    # Verify the Wednesday pick flipped and the others stayed pending.
    snap = await db.daily_picks_snapshots.find_one({"type": "top20master"})
    by_mid = {p["match_id"]: p for p in snap["picks"]}
    assert by_mid["m-wed"]["outcome"] is True
    assert by_mid["m-mon"]["outcome"] is None
    assert by_mid["m-sun"]["outcome"] is None


def test_refresh_outcomes_scans_each_pick_day_for_top20master():
    if not _HAS_MOCK:
        pytest.skip("mongomock_motor not installed")
    _run(_refresh_cross_day_scenario())


# ── 4) Daily types unchanged — single-day schedule fetch still works ──

async def _refresh_daily_single_day_scenario():
    db = AsyncMongoMockClient()["test_iter276_refresh_daily"]
    app = _build_app(db)

    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")

    await db.daily_picks_snapshots.insert_one({
        "date": today,
        "type": "x5",
        "list_key": "default",
        "created_at": datetime.now(timezone.utc),
        "picks": [
            {"match_id": "m-a", "market_type": "DC", "prediction": "1X",
             "kickoff_iso": f"{today}T18:00:00+00:00", "outcome": None},
            # No kickoff_iso — must fall back to snapshot date.
            {"match_id": "m-b", "market_type": "OU", "prediction": "Over 2.5",
             "outcome": None},
        ],
    })

    called_with: List[str] = []

    async def fake_get_day_schedule(_db, date_iso, **_kwargs):
        called_with.append(date_iso)
        return {
            "leagues": [{
                "fixtures": [
                    {"match_id": "m-a", "markets": [
                        {"market_type": "DC", "prediction": "1X", "outcome": True},
                    ]},
                    {"match_id": "m-b", "markets": [
                        {"market_type": "OU", "prediction": "Over 2.5", "outcome": False},
                    ]},
                ],
            }],
        }

    import sys
    fake_module = type(sys)("schedule_routes")
    fake_module.get_day_schedule = fake_get_day_schedule
    saved = sys.modules.get("schedule_routes")
    sys.modules["schedule_routes"] = fake_module
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
            r = await c.post(f"/api/picks/refresh-outcomes/{today}")
            assert r.status_code == 200, r.text
            body = r.json()
            assert body["picks_updated"] == 2
            # Daily snapshot → exactly one schedule fetch (the snapshot date).
            assert set(body["days_scanned"]) == {today}
            assert called_with == [today]
    finally:
        if saved is not None:
            sys.modules["schedule_routes"] = saved
        else:
            sys.modules.pop("schedule_routes", None)


def test_refresh_outcomes_daily_single_day_unchanged():
    if not _HAS_MOCK:
        pytest.skip("mongomock_motor not installed")
    _run(_refresh_daily_single_day_scenario())
