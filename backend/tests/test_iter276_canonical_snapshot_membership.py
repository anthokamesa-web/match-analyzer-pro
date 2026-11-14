"""Iter 276 — canonical snapshot membership + versioned schema.

Covers the backend half of "Make saved membership canonical for
Elite / Master / x5 Elite":

  1. POST /picks/snapshot preserves scoring metadata (tier,
     quality_score, historical_accuracy, …) through extra="allow"
     so the saved pick identities drive the UI with the same
     badges as the live computation.
  2. Repeat POSTs do NOT overwrite the stored picks even when the
     caller sends a materially different `picks` list (live pool
     drift must never clobber the canonical archive).
  3. New snapshots are stamped with `schema_version=2` + source
     "prospective"; pre-existing docs without those fields are
     still readable and surfaced as v1 (backward compat).
  4. Past-date POST with NO existing snapshot never writes —
     response flags `historical_no_prospective_snapshot`.  Past-date
     POST WITH an existing snapshot returns that snapshot verbatim.
  5. GET for a past date that was never archived surfaces
     `reason == "no_prospective_snapshot"` so the UI can render
     the reconstruction label.
"""
from __future__ import annotations

import asyncio
from datetime import datetime, timezone, timedelta
from typing import Any, Dict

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


def _today_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d")


def _future_iso(days: int = 2) -> str:
    return (datetime.now(timezone.utc) + timedelta(days=days)).strftime("%Y-%m-%d")


def _past_iso(days: int = 30) -> str:
    return (datetime.now(timezone.utc) - timedelta(days=days)).strftime("%Y-%m-%d")


# ── 1) Metadata round-trip + schema version stamping ────────────────

async def _metadata_round_trip():
    db = AsyncMongoMockClient()["test_iter276_canonical_meta"]
    app = _build_app(db)

    date = _today_iso()
    picks = [{
        "match_id": "elite-1", "fixture_id": 601001,
        "league_name": "Premier League", "league_country": "England",
        "home": "Arsenal", "away": "Chelsea",
        "kickoff_iso": f"{date}T15:00:00+00:00",
        "market_type": "Double Chance", "prediction": "Home Win or Draw",
        "confidence": 83.2, "risk_level": "Low",
        # Scoring metadata that MUST round-trip — these are not fields
        # on PickIn, extra="allow" preserves them.
        "tier": "A", "quality_score": 91.4,
        "historical_accuracy": 78.6, "sample_size": 412,
        "recent_20_accuracy": 85.0, "recent_10_accuracy": 90.0,
        "red_flags": ["low_sample"],
        "composite_score": 87.9,
    }]

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
        r1 = await c.post("/api/picks/snapshot", json={
            "date": date, "type": "top20elite", "list_key": "default",
            "picks": picks,
        })
        assert r1.status_code == 200, r1.text
        b1 = r1.json()
        assert b1["created"] is True
        assert b1["schema_version"] == 2
        assert b1["snapshot"]["schema_version"] == 2
        assert b1["snapshot"]["source"] == "prospective"
        saved_pick = b1["snapshot"]["picks"][0]
        for key in (
            "tier", "quality_score", "historical_accuracy", "sample_size",
            "recent_20_accuracy", "recent_10_accuracy", "red_flags",
            "composite_score", "fixture_id",
        ):
            assert saved_pick[key] == picks[0][key], f"metadata lost: {key}"

        # GET must return the same metadata — the canonical display.
        r2 = await c.get(f"/api/picks/snapshot/top20elite/{date}")
        assert r2.status_code == 200
        snap = r2.json()["snapshot"]
        assert snap is not None
        got = snap["picks"][0]
        assert got["tier"] == "A"
        assert got["quality_score"] == 91.4
        assert got["red_flags"] == ["low_sample"]
        assert snap["schema_version"] == 2


def test_metadata_round_trip_and_schema_version():
    if not _HAS_MOCK:
        pytest.skip("mongomock_motor not installed")
    _run(_metadata_round_trip())


# ── 2) Repeat POST with different live pool does NOT overwrite ──────

async def _no_overwrite_on_pool_drift():
    db = AsyncMongoMockClient()["test_iter276_no_overwrite"]
    app = _build_app(db)

    date = _future_iso(1)

    original = [{
        "match_id": "A", "league_name": "EPL",
        "market_type": "DC", "prediction": "1X",
        "confidence": 85.0, "tier": "A", "quality_score": 90.0,
    }]
    # Simulated live pool drift: different matches, different scoring.
    drifted = [{
        "match_id": "B", "league_name": "Serie A",
        "market_type": "OU", "prediction": "Over 2.5",
        "confidence": 70.0, "tier": "C", "quality_score": 55.0,
    }, {
        "match_id": "C", "league_name": "La Liga",
        "market_type": "BTTS", "prediction": "Yes",
        "confidence": 68.0, "tier": "C", "quality_score": 50.0,
    }]

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
        r1 = await c.post("/api/picks/snapshot", json={
            "date": date, "type": "top20elite", "list_key": "default",
            "picks": original,
        })
        assert r1.json()["created"] is True
        orig_id = r1.json()["snapshot"]["_id"]

        # Second load — pool changed; canonical must not change.
        r2 = await c.post("/api/picks/snapshot", json={
            "date": date, "type": "top20elite", "list_key": "default",
            "picks": drifted,
        })
        b2 = r2.json()
        assert b2["created"] is False
        assert b2["snapshot"]["_id"] == orig_id
        saved = b2["snapshot"]["picks"]
        assert len(saved) == 1
        assert saved[0]["match_id"] == "A"  # original identity wins
        assert saved[0]["tier"] == "A"
        assert saved[0]["quality_score"] == 90.0

        # Third repeat — identical to drift — still unchanged.
        r3 = await c.post("/api/picks/snapshot", json={
            "date": date, "type": "top20elite", "list_key": "default",
            "picks": drifted,
        })
        assert r3.json()["snapshot"]["_id"] == orig_id
        assert r3.json()["snapshot"]["picks"][0]["match_id"] == "A"


def test_repeat_post_preserves_canonical_membership():
    if not _HAS_MOCK:
        pytest.skip("mongomock_motor not installed")
    _run(_no_overwrite_on_pool_drift())


# ── 3) Backward compat: legacy v1 doc (no schema_version) readable ──

async def _backward_compat_v1():
    db = AsyncMongoMockClient()["test_iter276_backcompat"]
    app = _build_app(db)

    date = _today_iso()
    # Insert a legacy doc — no schema_version field at all.
    await db.daily_picks_snapshots.insert_one({
        "date": date, "type": "x5elite", "list_key": "default",
        "created_at": datetime.now(timezone.utc),
        "picks": [{
            "match_id": "legacy-1", "market_type": "DC", "prediction": "1X",
            "confidence": 80.0, "outcome": None,
        }],
    })

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
        r = await c.get(f"/api/picks/snapshot/x5elite/{date}")
        assert r.status_code == 200
        snap = r.json()["snapshot"]
        assert snap is not None
        assert snap["schema_version"] == 1  # legacy → implicit v1
        assert snap["picks"][0]["match_id"] == "legacy-1"

        # POST again on the same (date, type, key) — must not touch
        # the legacy doc (no v2 stamp, no new picks).
        r2 = await c.post("/api/picks/snapshot", json={
            "date": date, "type": "x5elite", "list_key": "default",
            "picks": [{
                "match_id": "new-pick", "market_type": "OU",
                "prediction": "Over 2.5", "confidence": 70.0,
            }],
        })
        assert r2.json()["created"] is False
        saved = r2.json()["snapshot"]
        assert saved["picks"][0]["match_id"] == "legacy-1"
        # schema_version field doesn't exist on the stored doc, but the
        # response surfaces 1 for compatibility.
        assert r2.json()["schema_version"] == 1


def test_backward_compat_legacy_v1_document():
    if not _HAS_MOCK:
        pytest.skip("mongomock_motor not installed")
    _run(_backward_compat_v1())


# ── 4) Past-date POST never archives a new "forecast" ───────────────

async def _past_date_no_archive():
    db = AsyncMongoMockClient()["test_iter276_past_no_archive"]
    app = _build_app(db)

    past = _past_iso(30)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
        r = await c.post("/api/picks/snapshot", json={
            "date": past, "type": "top20master", "list_key": "default",
            "picks": [{
                "match_id": "retro-1", "market_type": "DC",
                "prediction": "1X", "confidence": 80.0,
            }],
        })
        assert r.status_code == 200, r.text
        b = r.json()
        assert b["snapshot"] is None
        assert b["created"] is False
        assert b["reason"] == "historical_no_prospective_snapshot"
        assert b["schema_version"] == 2

        # Confirm nothing was persisted.
        count = await db.daily_picks_snapshots.count_documents({"date": past})
        assert count == 0

        # GET for that past date surfaces the same reason.
        r2 = await c.get(f"/api/picks/snapshot/top20master/{past}")
        assert r2.status_code == 200
        body = r2.json()
        assert body["snapshot"] is None
        assert body["reason"] == "no_prospective_snapshot"


def test_past_date_never_newly_archived():
    if not _HAS_MOCK:
        pytest.skip("mongomock_motor not installed")
    _run(_past_date_no_archive())


# ── 5) Past-date POST WITH existing snapshot returns it verbatim ────

async def _past_date_with_existing():
    db = AsyncMongoMockClient()["test_iter276_past_existing"]
    app = _build_app(db)

    past = _past_iso(14)
    # Seed a legitimately-archived historical snapshot (prospective at
    # the time, captured before this iter's guard).
    await db.daily_picks_snapshots.insert_one({
        "date": past, "type": "top20elite", "list_key": "default",
        "schema_version": 2, "source": "prospective",
        "created_at": datetime.now(timezone.utc) - timedelta(days=14),
        "picks": [{"match_id": "hist-1", "market_type": "DC",
                   "prediction": "1X", "confidence": 82.0, "tier": "A"}],
    })

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
        r = await c.post("/api/picks/snapshot", json={
            "date": past, "type": "top20elite", "list_key": "default",
            "picks": [{
                "match_id": "retro-noise", "market_type": "OU",
                "prediction": "Over 2.5", "confidence": 60.0,
            }],
        })
        assert r.status_code == 200
        b = r.json()
        assert b["created"] is False
        assert b["snapshot"] is not None
        assert b["snapshot"]["picks"][0]["match_id"] == "hist-1"
        assert b.get("reason") is None  # NOT a historical-unavailable


def test_past_date_with_existing_snapshot_returned_verbatim():
    if not _HAS_MOCK:
        pytest.skip("mongomock_motor not installed")
    _run(_past_date_with_existing())


# ── 6) GET present-day no-snapshot stays { snapshot: null } ─────────

async def _today_no_snapshot():
    db = AsyncMongoMockClient()["test_iter276_today_null"]
    app = _build_app(db)

    date = _today_iso()
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
        r = await c.get(f"/api/picks/snapshot/top20elite/{date}")
        assert r.status_code == 200
        body = r.json()
        assert body["snapshot"] is None
        # Must NOT flag historical on today — only strictly past dates.
        assert "reason" not in body


def test_today_no_snapshot_not_flagged_historical():
    if not _HAS_MOCK:
        pytest.skip("mongomock_motor not installed")
    _run(_today_no_snapshot())
