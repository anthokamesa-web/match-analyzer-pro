"""Module 2 — Progressive Daily Auto-Betting Strategy backend tests.

Verifies cron registration, /api/strategy/settle endpoint shape & auth.
"""
import os
import pytest
import requests

BASE_URL = os.environ.get("REACT_APP_BACKEND_URL", "https://match-analyzer-pro-30.preview.emergentagent.com").rstrip("/")
EMAIL = "testuser1@ndakubet.com"
PASSWORD = "strongpass123"


@pytest.fixture(scope="module")
def auth_token():
    r = requests.post(f"{BASE_URL}/api/auth/login", json={"email": EMAIL, "password": PASSWORD}, timeout=30)
    if r.status_code != 200:
        pytest.skip(f"login failed {r.status_code}: {r.text}")
    tok = r.json().get("access_token") or r.json().get("token")
    assert tok, f"no token returned: {r.json()}"
    return tok


@pytest.fixture(scope="module")
def headers(auth_token):
    return {"Authorization": f"Bearer {auth_token}", "Content-Type": "application/json"}


# --- Cron jobs registration ---
class TestCronJobs:
    def test_strategy_executor_and_settler_registered(self):
        r = requests.get(f"{BASE_URL}/api/cron/status", timeout=30)
        assert r.status_code == 200, r.text
        data = r.json()
        jobs = data.get("jobs") or data.get("schedules") or data
        # Normalize to list of dicts
        if isinstance(jobs, dict):
            jobs = jobs.get("jobs", [])
        names = []
        for j in jobs if isinstance(jobs, list) else []:
            n = j.get("name") or j.get("id") or ""
            names.append(n)
        joined = "|".join(names).lower()
        assert "strategy-executor" in joined, f"strategy-executor missing in {names}"
        assert "strategy-settler" in joined, f"strategy-settler missing in {names}"

    def test_cron_jobs_have_next_run_at(self):
        r = requests.get(f"{BASE_URL}/api/cron/status", timeout=30)
        data = r.json()
        jobs = data.get("jobs") or data.get("schedules") or []
        if isinstance(jobs, dict):
            jobs = jobs.get("jobs", [])
        for j in jobs:
            name = (j.get("name") or j.get("id") or "").lower()
            if "strategy-executor" in name or "strategy-settler" in name:
                nr = j.get("next_run_at") or j.get("next_run") or j.get("nextRun")
                assert nr, f"job {name} has no next_run_at: {j}"


# --- /api/strategy/settle ---
class TestStrategySettle:
    def test_settle_requires_auth(self):
        r = requests.post(f"{BASE_URL}/api/strategy/settle", timeout=30)
        assert r.status_code in (401, 403), f"expected 401/403, got {r.status_code}: {r.text}"

    def test_settle_returns_shape(self, headers):
        r = requests.post(f"{BASE_URL}/api/strategy/settle", headers=headers, timeout=60)
        assert r.status_code == 200, r.text
        data = r.json()
        for k in ("scanned", "settled", "still_pending", "by_verdict"):
            assert k in data, f"missing key {k} in {data}"
        assert isinstance(data["scanned"], int)
        assert isinstance(data["settled"], int)
        assert isinstance(data["still_pending"], int)
        assert isinstance(data["by_verdict"], dict)


# --- /api/strategy/{config, preview, runs, review} sanity ---
class TestStrategyEndpoints:
    def test_get_config(self, headers):
        r = requests.get(f"{BASE_URL}/api/strategy/config", headers=headers, timeout=30)
        assert r.status_code == 200, r.text
        cfg = r.json()
        # auto_place must remain false for this test run
        assert cfg.get("auto_place") in (False, None), f"auto_place must be false: {cfg}"

    def test_preview_dry_run(self, headers):
        r = requests.post(f"{BASE_URL}/api/strategy/preview", headers=headers, timeout=60)
        assert r.status_code == 200, r.text
        data = r.json()
        assert "planned_selections" in data or "selections" in data or "status" in data

    def test_runs_list(self, headers):
        r = requests.get(f"{BASE_URL}/api/strategy/runs", headers=headers, timeout=30)
        assert r.status_code == 200, r.text
        data = r.json()
        # Should be a list or contain a list
        if isinstance(data, dict):
            assert any(isinstance(v, list) for v in data.values()) or "runs" in data
        else:
            assert isinstance(data, list)

    def test_review_weekly(self, headers):
        r = requests.get(f"{BASE_URL}/api/strategy/review", headers=headers, timeout=30)
        assert r.status_code == 200, r.text
        data = r.json()
        # Expected tiles (frontend reads these exact names)
        for k in ("total_runs", "placed", "won", "lost", "pending", "total_staked", "total_returned", "roi_pct"):
            assert k in data, f"missing tile {k} in {data}"
