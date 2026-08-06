"""
Iter 142 backend regression — Schedule endpoints
"""
import os
import pytest
import requests
from datetime import datetime, timezone, timedelta

BASE_URL = os.environ.get("REACT_APP_BACKEND_URL", "https://match-analyzer-pro-30.preview.emergentagent.com").rstrip("/")
API = f"{BASE_URL}/api"

TEST_EMAIL = "testuser1@ndakubet.com"
TEST_PW = "strongpass123"

# ---- Schedule day ----------------------------------------------------------

def test_schedule_day_today_shape():
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    r = requests.get(f"{API}/schedule/day", params={"date": today}, timeout=60)
    assert r.status_code == 200, r.text
    data = r.json()
    assert set(["date", "total_fixtures", "total_leagues", "leagues"]).issubset(data.keys())
    assert data["date"] == today
    assert isinstance(data["leagues"], list)
    assert data["total_leagues"] == len(data["leagues"])
    # Spot-check shape if non-empty
    if data["leagues"]:
        lg = data["leagues"][0]
        for k in ["league_name", "fixtures"]:
            assert k in lg
        if lg["fixtures"]:
            fx = lg["fixtures"][0]
            for k in ["match_id", "home_team", "away_team", "markets"]:
                assert k in fx
            # markets must be non-empty (else fixture would have been filtered)
            assert isinstance(fx["markets"], list) and len(fx["markets"]) > 0
            mk = fx["markets"][0]
            for k in ["market_type", "prediction", "confidence"]:
                assert k in mk

def test_schedule_day_invalid_date():
    r = requests.get(f"{API}/schedule/day", params={"date": "2026/05/18"}, timeout=30)
    assert r.status_code == 400
    body = r.json()
    detail = body.get("detail", "")
    assert "YYYY-MM-DD" in detail

def test_schedule_day_missing_date():
    r = requests.get(f"{API}/schedule/day", timeout=30)
    # FastAPI validates required query param -> 422
    assert r.status_code in (400, 422)

def test_schedule_day_real_form_filter():
    """Every fixture returned MUST have a non-empty markets list (no-fabrication)."""
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    r = requests.get(f"{API}/schedule/day", params={"date": today}, timeout=60)
    assert r.status_code == 200
    data = r.json()
    for lg in data["leagues"]:
        for fx in lg["fixtures"]:
            assert len(fx["markets"]) > 0, f"fixture {fx['match_id']} has empty markets — filter broken"

# ---- League accuracy -------------------------------------------------------

def test_league_accuracy_premier_league():
    r = requests.get(f"{API}/schedule/league-accuracy",
                     params={"league_id": 39, "days": 90}, timeout=60)
    assert r.status_code == 200, r.text
    data = r.json()
    assert data["league_id"] == 39
    assert data["days"] == 90
    assert isinstance(data["by_market"], list)
    # The min-samples filter should enforce settled>=5 on every entry
    for e in data["by_market"]:
        assert e["settled"] >= 5
        assert 0.0 <= e["hit_rate"] <= 100.0
    # best_market should exist if there's any entry
    if data["by_market"]:
        assert data["best_market"] is not None
        assert data["best_market"]["market_type"] == data["by_market"][0]["market_type"]

def test_league_accuracy_days_invalid_zero():
    r = requests.get(f"{API}/schedule/league-accuracy",
                     params={"league_id": 39, "days": 0}, timeout=30)
    # FastAPI's Query(ge=1) returns 422; service-level fallback was 400 — accept both
    assert r.status_code in (400, 422)

def test_league_accuracy_days_invalid_400():
    r = requests.get(f"{API}/schedule/league-accuracy",
                     params={"league_id": 39, "days": 400}, timeout=30)
    assert r.status_code in (400, 422)

# ---- Click tracking --------------------------------------------------------

def test_schedule_click_anonymous():
    body = {"match_id": "TEST_pytest_iter142_anon", "league_id": 39}
    r = requests.post(f"{API}/schedule/click", json=body, timeout=30)
    assert r.status_code == 200, r.text
    assert r.json().get("ok") is True

def test_schedule_click_missing_match_id():
    r = requests.post(f"{API}/schedule/click", json={"league_id": 39}, timeout=30)
    assert r.status_code in (400, 422)

def test_schedule_click_authenticated():
    # Login
    login = requests.post(f"{API}/auth/login",
                         json={"email": TEST_EMAIL, "password": TEST_PW}, timeout=30)
    if login.status_code != 200:
        pytest.skip(f"login failed status={login.status_code}")
    token = login.json().get("access_token") or login.json().get("token")
    if not token:
        pytest.skip("no token in login response")
    h = {"Authorization": f"Bearer {token}"}
    body = {"match_id": "TEST_pytest_iter142_authed", "league_id": 39}
    r = requests.post(f"{API}/schedule/click", json=body, headers=h, timeout=30)
    assert r.status_code == 200
    assert r.json().get("ok") is True

# ---- Indexes on schedule_clicks (validated via PyMongo) --------------------

def test_schedule_clicks_indexes():
    try:
        from pymongo import MongoClient
    except Exception:
        pytest.skip("pymongo not available")
    mongo_url = os.environ.get("MONGO_URL")
    db_name = os.environ.get("DB_NAME")
    if not mongo_url or not db_name:
        pytest.skip("MONGO_URL/DB_NAME not set in this environment")
    client = MongoClient(mongo_url)
    db = client[db_name]
    idx = db.schedule_clicks.index_information()
    assert "schedule_clicks_ttl_90d" in idx, f"missing TTL index. Got: {list(idx.keys())}"
    ttl = idx["schedule_clicks_ttl_90d"]
    assert ttl.get("expireAfterSeconds") == 60 * 60 * 24 * 90
    assert "schedule_clicks_match" in idx
    assert "schedule_clicks_league" in idx
