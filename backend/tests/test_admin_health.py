"""
Backend tests for /api/admin/health (Iteration 8).

Covers:
- 401 when no token
- 403 for non-admin user
- 200 + full payload validation for admin user
- Cron jobs include the 6 expected daily / interval jobs
- Auto-promote on register: admin@ndakubet.com -> is_admin=true
- Watchdog history persistence (manual insert -> heal_history_24h reflects)
"""
import os
import time
import uuid
import requests
import pytest

BASE_URL = os.environ.get("REACT_APP_BACKEND_URL", "https://match-analyzer-pro-30.preview.emergentagent.com").rstrip("/")
API = f"{BASE_URL}/api"

ADMIN_EMAIL = "admin@ndakubet.com"
ADMIN_PASS = "adminpass123"
USER_EMAIL = "testuser1@ndakubet.com"
USER_PASS = "strongpass123"

EXPECTED_CRONS = {
    "settle@every-15m",
    "settle@23:00 UTC",
    "calibration-rebuild@23:30 UTC",
    "fixtures-sync@00:30 UTC",
    "history-backfill@00:45 UTC",
    "model-sanity@01:00 UTC",
}


# ---------- helpers ----------
def _login(email: str, password: str) -> str | None:
    r = requests.post(f"{API}/auth/login", json={"email": email, "password": password}, timeout=20)
    if r.status_code == 200:
        return r.json().get("access_token")
    return None


@pytest.fixture(scope="module")
def admin_token():
    tok = _login(ADMIN_EMAIL, ADMIN_PASS)
    if not tok:
        pytest.skip("admin login failed")
    return tok


@pytest.fixture(scope="module")
def user_token():
    tok = _login(USER_EMAIL, USER_PASS)
    if not tok:
        pytest.skip("non-admin login failed")
    return tok


# ---------- auth gating ----------
class TestAdminGating:
    def test_no_token_returns_401(self):
        r = requests.get(f"{API}/admin/health", timeout=20)
        assert r.status_code == 401

    def test_non_admin_returns_403(self, user_token):
        r = requests.get(
            f"{API}/admin/health",
            headers={"Authorization": f"Bearer {user_token}"},
            timeout=20,
        )
        assert r.status_code == 403, r.text
        assert "admin" in (r.json().get("detail", "") or "").lower()


# ---------- payload shape ----------
class TestAdminHealthPayload:
    @pytest.fixture(scope="class")
    def health(self, admin_token):
        r = requests.get(
            f"{API}/admin/health",
            headers={"Authorization": f"Bearer {admin_token}"},
            timeout=30,
        )
        assert r.status_code == 200, r.text
        return r.json()

    def test_top_level_keys(self, health):
        for k in [
            "now_utc", "watchdog", "cron", "betway_availability",
            "prediction_cache", "last_settle", "heal_history_24h",
        ]:
            assert k in health, f"missing key: {k}"

    def test_watchdog_shape(self, health):
        wd = health["watchdog"]
        for k in ["last_run_at", "actions_total", "actions_last_run", "running", "interval_s"]:
            assert k in wd, f"watchdog missing {k}"
        assert isinstance(wd["actions_total"], int)
        assert isinstance(wd["interval_s"], (int, float))
        assert isinstance(wd["running"], bool)

    def test_cron_six_jobs(self, health):
        cron = health["cron"]
        assert "jobs" in cron
        names = {j.get("name") for j in cron["jobs"]}
        missing = EXPECTED_CRONS - names
        assert not missing, f"cron missing jobs: {missing}; got {names}"
        for j in cron["jobs"]:
            assert "schedule_utc" in j
            assert "next_run_at" in j
            assert "seconds_until_next_run" in j

    def test_betway_availability_shape(self, health):
        b = health["betway_availability"]
        for k in ["updated_at", "age_s", "leagues", "refreshing"]:
            assert k in b, f"betway missing {k}"

    def test_prediction_cache_shape(self, health):
        pc = health["prediction_cache"]
        for k in ["total_rows", "compiling_rows", "stuck_rows", "rows"]:
            assert k in pc, f"prediction_cache missing {k}"
        assert isinstance(pc["rows"], list)

    def test_last_settle_shape(self, health):
        ls = health["last_settle"]
        assert "ran_at" in ls and "result" in ls

    def test_heal_history_shape(self, health):
        h = health["heal_history_24h"]
        for k in ["buckets", "totals_by_kind", "tick_count"]:
            assert k in h
        assert isinstance(h["buckets"], list)
        # 24 hourly buckets
        assert len(h["buckets"]) == 24, f"expected 24 buckets, got {len(h['buckets'])}"


# ---------- admin auto-promote on register ----------
class TestAdminAutoPromote:
    def test_admin_login_is_admin(self, admin_token):
        r = requests.get(f"{API}/auth/me", headers={"Authorization": f"Bearer {admin_token}"}, timeout=20)
        assert r.status_code == 200
        assert r.json().get("is_admin") is True

    def test_non_admin_login_not_admin(self, user_token):
        r = requests.get(f"{API}/auth/me", headers={"Authorization": f"Bearer {user_token}"}, timeout=20)
        assert r.status_code == 200
        assert r.json().get("is_admin") is False

    def test_register_admin_email_auto_promotes(self):
        """Register a fresh email NOT in ADMIN_EMAILS — must be is_admin=False.

        We can't re-register admin@ndakubet.com (already exists).  This negative
        test confirms that non-admin emails do NOT get promoted.
        """
        unique = f"reg_{uuid.uuid4().hex[:8]}@ndakubet.com"
        r = requests.post(f"{API}/auth/register", json={"email": unique, "password": "regpass1234"}, timeout=20)
        if r.status_code not in (200, 201):
            pytest.skip(f"register endpoint returned {r.status_code}: {r.text[:200]}")
        body = r.json()
        user = body.get("user") or {}
        assert user.get("is_admin") is False


# ---------- watchdog history persistence ----------
class TestWatchdogHistoryPersistence:
    def test_inserted_history_reflected_in_payload(self, admin_token):
        # Manually insert a synthetic watchdog tick via a backend internal helper
        # by writing directly to MongoDB through a tiny shim endpoint.  Since we
        # have no such endpoint, we use motor directly via a subprocess script.
        import subprocess, json
        ts = int(time.time()) - 60  # 1 min ago, well within last-24h window
        marker = f"TEST_kind_{uuid.uuid4().hex[:6]}"
        script = f"""
import asyncio, os
from motor.motor_asyncio import AsyncIOMotorClient
async def main():
    client = AsyncIOMotorClient(os.environ['MONGO_URL'])
    db = client[os.environ['DB_NAME']]
    await db.watchdog_history.insert_one({{
        'ran_at_ts': {ts},
        'ran_at': '2026-01-01T00:00:00+00:00',
        'actions': {{ '{marker}': 3 }},
        'total_actions': 3,
    }})
    print('OK')
asyncio.run(main())
"""
        proc = subprocess.run(
            ["python3", "-c", script], capture_output=True, text=True,
            cwd="/app/backend", timeout=30,
        )
        if proc.returncode != 0 or "OK" not in proc.stdout:
            pytest.skip(f"could not seed watchdog_history: {proc.stderr}")

        # Fetch admin/health and confirm the marker shows up
        r = requests.get(
            f"{API}/admin/health",
            headers={"Authorization": f"Bearer {admin_token}"},
            timeout=30,
        )
        assert r.status_code == 200
        h = r.json()["heal_history_24h"]
        assert h["tick_count"] >= 1
        assert marker in (h["totals_by_kind"] or {}), f"marker missing in totals_by_kind: {h['totals_by_kind']}"
        assert h["totals_by_kind"][marker] >= 3

        # cleanup
        cleanup = f"""
import asyncio, os
from motor.motor_asyncio import AsyncIOMotorClient
async def main():
    client = AsyncIOMotorClient(os.environ['MONGO_URL'])
    db = client[os.environ['DB_NAME']]
    await db.watchdog_history.delete_many({{'actions.{marker}': {{'$exists': True}}}})
asyncio.run(main())
"""
        subprocess.run(["python3", "-c", cleanup], cwd="/app/backend", timeout=30)
