"""End-to-end review tests for iterations 111, 112, 113, 113b.

Hits real preview backend + real Mongo. NO mocks.
"""
import os
import time
import jwt
import pytest
import requests
from pathlib import Path

# Load backend env (JWT_SECRET needed for token decode)
from dotenv import load_dotenv
load_dotenv(Path("/app/backend/.env"))

BASE_URL = os.environ.get("REACT_APP_BACKEND_URL", "https://match-analyzer-pro-30.preview.emergentagent.com").rstrip("/")
LOCAL_URL = "http://localhost:8001"
JWT_SECRET = os.environ.get("JWT_SECRET")

EMAIL = "testuser1@ndakubet.com"
PASSWORD = "strongpass123"


# ---------- Auth -----------------------------------------------------------
@pytest.fixture(scope="module")
def login_response():
    t0 = time.time()
    r = requests.post(
        f"{BASE_URL}/api/auth/login",
        json={"email": EMAIL, "password": PASSWORD},
        timeout=10,
    )
    dt = time.time() - t0
    return r, dt


def test_login_returns_200_under_2s(login_response):
    r, dt = login_response
    assert r.status_code == 200, f"login failed {r.status_code}: {r.text[:200]}"
    assert dt < 2.0, f"login took {dt:.2f}s (>2s)"
    data = r.json()
    assert "access_token" in data and isinstance(data["access_token"], str)


def test_jwt_expiry_30_days(login_response):
    """Iter 113 — JWT_EXPIRE_MINUTES=43200 (30 days)."""
    r, _ = login_response
    token = r.json()["access_token"]
    payload = jwt.decode(token, JWT_SECRET, algorithms=["HS256"])
    iat, exp = payload["iat"], payload["exp"]
    delta_days = (exp - iat) / 86400.0
    assert 29.5 < delta_days < 30.5, f"JWT exp delta is {delta_days:.2f} days, expected ~30"


def test_auth_me_returns_user(login_response):
    r, _ = login_response
    token = r.json()["access_token"]
    me = requests.get(
        f"{BASE_URL}/api/auth/me",
        headers={"Authorization": f"Bearer {token}"},
        timeout=10,
    )
    assert me.status_code == 200, me.text[:200]
    user = me.json()
    assert "id" in user and "email" in user
    assert user["email"] == EMAIL


# ---------- Daily slip (Iter 111) ------------------------------------------
@pytest.fixture(scope="module")
def auth_token(login_response):
    r, _ = login_response
    if r.status_code != 200:
        pytest.skip("login failed; cannot run authed tests")
    return r.json()["access_token"]


def test_daily_slip_today_under_5s_with_morning_legs(auth_token):
    t0 = time.time()
    r = requests.get(
        f"{BASE_URL}/api/account/daily-slip/today",
        headers={"Authorization": f"Bearer {auth_token}"},
        timeout=10,
    )
    dt = time.time() - t0
    assert r.status_code == 200, f"{r.status_code}: {r.text[:300]}"
    assert dt < 5.0, f"daily-slip/today took {dt:.2f}s (>5s)"
    body = r.json()
    morning = body.get("morning") or {}
    legs = morning.get("legs") or []
    assert len(legs) >= 1, f"morning slip has {len(legs)} legs"
    # Iter 111 telemetry
    assert morning.get("league_market_priority") is True, \
        f"league_market_priority flag missing: {morning.get('league_market_priority')}"
    # Each leg must carry market-priority fields
    required = {"league_edge", "league_samples", "score_shift", "selection_score"}
    sample = legs[0]
    missing = required - set(sample.keys())
    assert not missing, f"leg missing market-priority fields: {missing}; keys={list(sample.keys())}"


def test_some_legs_have_nonzero_score_shift(auth_token):
    """Iter 111 — calibration table actively reorders legs."""
    r = requests.get(
        f"{BASE_URL}/api/account/daily-slip/today",
        headers={"Authorization": f"Bearer {auth_token}"},
        timeout=10,
    )
    assert r.status_code == 200
    legs = (r.json().get("morning") or {}).get("legs") or []
    shifts = [abs(leg.get("score_shift") or 0) for leg in legs]
    assert any(s > 0 for s in shifts), \
        f"no leg had nonzero score_shift (all={shifts}) — calibration table not consulted"


def test_daily_slip_history_under_15s(auth_token):
    t0 = time.time()
    r = requests.get(
        f"{BASE_URL}/api/account/daily-slip/history?days=7",
        headers={"Authorization": f"Bearer {auth_token}"},
        timeout=20,
    )
    dt = time.time() - t0
    assert r.status_code == 200, r.text[:200]
    assert dt < 15.0, f"history took {dt:.2f}s (>15s)"
    body = r.json()
    assert "slips" in body and isinstance(body["slips"], list)


# ---------- Root health (Iter 113b smoke) ----------------------------------
def test_api_root_returns_200():
    r = requests.get(f"{BASE_URL}/api/", timeout=10)
    assert r.status_code == 200


# ---------- slip_market_priority module (Iter 111) -------------------------
def test_slip_market_priority_imports_and_builds_table():
    import asyncio
    from motor.motor_asyncio import AsyncIOMotorClient
    from slip_market_priority import build_priority_table

    async def _run():
        client = AsyncIOMotorClient(os.environ["MONGO_URL"])
        db = client[os.environ["DB_NAME"]]
        table = await build_priority_table(db)
        client.close()
        return table

    table = asyncio.get_event_loop().run_until_complete(_run()) \
        if False else asyncio.run(_run())
    assert isinstance(table, dict)
    assert len(table) > 0, "priority table is empty — db.market_calibration likely empty"
