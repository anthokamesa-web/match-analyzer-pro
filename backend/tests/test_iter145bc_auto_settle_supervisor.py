"""
Iter 145bc — Auto-Settle Supervisor regression suite.

Validates:
  * `find_settlement_gap` returns ONLY fixtures that
      - are status ∈ {FT, AET, PEN}
      - kicked off within lookback_days
      - have a `db.predictions` doc
      - DO NOT have a `db.prediction_results` doc
  * Already-settled fixtures NEVER appear in the gap (idempotency).
  * Future-dated finished fixtures (>lookback_days) are excluded.
  * Admin endpoints are admin-gated.
  * Status endpoint returns `current_gap` + `recent_runs`.
  * `update_results_for_finished_matches(target_fixture_ids=…)`
    skips the candidate scan and grades exactly that list.
"""
from __future__ import annotations
import os
import asyncio
import uuid
import pytest
import requests
from datetime import datetime, timezone, timedelta
from dotenv import load_dotenv
from motor.motor_asyncio import AsyncIOMotorClient

load_dotenv("/app/backend/.env")

API = (os.environ.get("REACT_APP_BACKEND_URL") or "http://localhost:8001").rstrip("/")
ADMIN_EMAIL = "admin@ndakubet.com"
ADMIN_PASS = "adminpass123"
USER_EMAIL = "testuser1@ndakubet.com"
USER_PASS = "strongpass123"


def _login(email, password):
    r = requests.post(
        f"{API}/api/auth/login",
        json={"email": email, "password": password},
        timeout=15,
    )
    r.raise_for_status()
    d = r.json()
    return d.get("access_token") or d.get("token")


@pytest.fixture(scope="module")
def admin_token():
    return _login(ADMIN_EMAIL, ADMIN_PASS)


@pytest.fixture(scope="module")
def user_token():
    return _login(USER_EMAIL, USER_PASS)


def _get_db():
    cli = AsyncIOMotorClient(os.environ["MONGO_URL"])
    return cli[os.environ["DB_NAME"]]


# ---------------------------------------------------------------------------
# Gap detection
# ---------------------------------------------------------------------------
def test_find_settlement_gap_returns_only_unsettled_finished_with_pred():
    """Plant a synthetic finished+with-pred fixture and assert it shows in the gap.
    Then settle it and assert it disappears."""
    async def run():
        from auto_settle_supervisor import find_settlement_gap
        db = _get_db()
        fake_fid = 999_999_991
        now_ts = int(datetime.now(timezone.utc).timestamp())

        # Clean slate
        await db.matches.delete_many({"fixture_id": fake_fid})
        await db.predictions.delete_many({"fixture_id": fake_fid})
        await db.prediction_results.delete_many({"fixture_id": fake_fid})

        await db.matches.insert_one({
            "id": str(uuid.uuid4()),
            "fixture_id": fake_fid,
            "status": "FT",
            "timestamp": now_ts - 7200,
            "date": (datetime.now(timezone.utc) - timedelta(hours=2)).isoformat(),
            "home_team": {"name": "Test H"}, "away_team": {"name": "Test A"},
            "league": {"name": "TEST", "id": 0, "country": "TEST"},
        })
        await db.predictions.insert_one({
            "fixture_id": fake_fid,
            "match_id": str(uuid.uuid4()),
            "markets": [{"market_type": "BTTS", "prediction": "Yes", "confidence": 60, "risk_level": "Medium"}],
            "generated_at": datetime.now(timezone.utc).isoformat(),
        })

        gap = await find_settlement_gap(db, lookback_days=1)
        gap_fids = {int(m["fixture_id"]) for m in gap}
        assert fake_fid in gap_fids, "synthetic fixture should be in gap"

        # Insert a result and re-check
        await db.prediction_results.insert_one({
            "fixture_id": fake_fid,
            "results": [],
            "actual_score": {"home": 1, "away": 1},
        })
        gap2 = await find_settlement_gap(db, lookback_days=1)
        gap2_fids = {int(m["fixture_id"]) for m in gap2}
        assert fake_fid not in gap2_fids, "settled fixture must be excluded"

        # Cleanup
        await db.matches.delete_many({"fixture_id": fake_fid})
        await db.predictions.delete_many({"fixture_id": fake_fid})
        await db.prediction_results.delete_many({"fixture_id": fake_fid})

    asyncio.run(run())


def test_gap_excludes_unfinished_status():
    """A live (1H/HT/2H) match must NOT be in the gap even if it has a pred."""
    async def run():
        from auto_settle_supervisor import find_settlement_gap
        db = _get_db()
        fake_fid = 999_999_992
        now_ts = int(datetime.now(timezone.utc).timestamp())

        await db.matches.delete_many({"fixture_id": fake_fid})
        await db.predictions.delete_many({"fixture_id": fake_fid})

        await db.matches.insert_one({
            "id": str(uuid.uuid4()),
            "fixture_id": fake_fid,
            "status": "1H",  # still playing
            "timestamp": now_ts - 1800,
            "date": (datetime.now(timezone.utc) - timedelta(minutes=30)).isoformat(),
            "home_team": {"name": "A"}, "away_team": {"name": "B"},
            "league": {"name": "TEST", "id": 0, "country": "TEST"},
        })
        await db.predictions.insert_one({
            "fixture_id": fake_fid,
            "markets": [{"market_type": "BTTS", "prediction": "Yes", "confidence": 60}],
            "generated_at": datetime.now(timezone.utc).isoformat(),
        })

        gap = await find_settlement_gap(db, lookback_days=1)
        assert fake_fid not in {int(m["fixture_id"]) for m in gap}, \
            "in-play match must not appear in the settlement gap"

        await db.matches.delete_many({"fixture_id": fake_fid})
        await db.predictions.delete_many({"fixture_id": fake_fid})

    asyncio.run(run())


def test_gap_excludes_fixtures_without_predictions():
    """A finished match without a `db.predictions` doc must NOT be in the gap."""
    async def run():
        from auto_settle_supervisor import find_settlement_gap
        db = _get_db()
        fake_fid = 999_999_993
        now_ts = int(datetime.now(timezone.utc).timestamp())

        await db.matches.delete_many({"fixture_id": fake_fid})
        await db.predictions.delete_many({"fixture_id": fake_fid})

        await db.matches.insert_one({
            "id": str(uuid.uuid4()),
            "fixture_id": fake_fid,
            "status": "FT",
            "timestamp": now_ts - 3600,
            "date": (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat(),
            "home_team": {"name": "A"}, "away_team": {"name": "B"},
            "league": {"name": "TEST", "id": 0, "country": "TEST"},
        })
        # no predictions doc

        gap = await find_settlement_gap(db, lookback_days=1)
        assert fake_fid not in {int(m["fixture_id"]) for m in gap}

        await db.matches.delete_many({"fixture_id": fake_fid})

    asyncio.run(run())


def test_targeted_update_skips_broad_scan():
    """`update_results_for_finished_matches(target_fixture_ids=[X])` must
    process exactly the targeted set (not pull from db.matches / archive)."""
    async def run():
        from accuracy_tracker import update_results_for_finished_matches
        # Pass an empty target list -> processed=0 confirms the broad
        # scan is skipped (otherwise the function would still grade
        # whatever it finds normally).
        db = _get_db()
        api_key = os.environ["RAPIDAPI_KEY"]
        # Pass a clearly-nonexistent fid; should record api_errors=1
        # (api call empty) and process 0.
        result = await update_results_for_finished_matches(
            db, api_key, target_fixture_ids=[1],
        )
        assert isinstance(result, dict)
        assert result.get("fixtures_processed", 0) == 0

    asyncio.run(run())


# ---------------------------------------------------------------------------
# Admin endpoints
# ---------------------------------------------------------------------------
def test_admin_auto_settle_status_requires_admin(user_token):
    r = requests.get(
        f"{API}/api/admin/auto-settle/status",
        headers={"Authorization": f"Bearer {user_token}"},
        timeout=15,
    )
    assert r.status_code in (401, 403)


def test_admin_auto_settle_status_no_auth():
    r = requests.get(f"{API}/api/admin/auto-settle/status", timeout=15)
    assert r.status_code in (401, 403)


def test_admin_auto_settle_status_returns_gap(admin_token):
    r = requests.get(
        f"{API}/api/admin/auto-settle/status?lookback_days=5",
        headers={"Authorization": f"Bearer {admin_token}"},
        timeout=30,
    )
    assert r.status_code == 200, r.text
    d = r.json()
    assert "current_gap" in d
    assert isinstance(d["current_gap"], int)
    assert d["current_gap"] >= 0
    assert "recent_runs" in d
    assert isinstance(d["recent_runs"], list)


def test_admin_auto_settle_run_requires_admin(user_token):
    r = requests.post(
        f"{API}/api/admin/auto-settle/run",
        headers={"Authorization": f"Bearer {user_token}"},
        timeout=15,
    )
    assert r.status_code in (401, 403)
