"""Iter 145ab — Tests for the new fixtures-today-refresh cron + admin endpoint.

Covers:
- GET /api/cron/status registers `fixtures-today-refresh@every-60min`
- POST /api/admin/fixtures/refresh-today auth matrix (401/403/200)
- Response shape + invariant against /api/halftime-betslip/today
- Regression: iter-30 endpoints (halftime-betslip today/week, whatsapp)
- Soft-check: all 5+ new cron jobs from recent sessions are registered
"""
import os
import re
from datetime import datetime, timezone, timedelta

import pytest
import requests

BASE_URL = os.environ.get("REACT_APP_BACKEND_URL", "https://match-analyzer-pro-30.preview.emergentagent.com").rstrip("/")
ADMIN_EMAIL = "admin@ndakubet.com"
ADMIN_PASSWORD = "adminpass123"
USER_EMAIL = "testuser1@ndakubet.com"
USER_PASSWORD = "strongpass123"
TIMEOUT = 90


@pytest.fixture(scope="session")
def api():
    s = requests.Session()
    s.headers.update({"Content-Type": "application/json"})
    return s


def _login(api, email, password):
    r = api.post(f"{BASE_URL}/api/auth/login", json={"email": email, "password": password}, timeout=30)
    assert r.status_code == 200, f"login failed for {email}: {r.status_code} {r.text[:200]}"
    return r.json().get("access_token") or r.json().get("token")


@pytest.fixture(scope="session")
def admin_token(api):
    return _login(api, ADMIN_EMAIL, ADMIN_PASSWORD)


@pytest.fixture(scope="session")
def user_token(api):
    return _login(api, USER_EMAIL, USER_PASSWORD)


# ---------- Cron status ----------
class TestCronStatus:
    def test_cron_status_returns_jobs(self, api):
        r = api.get(f"{BASE_URL}/api/cron/status", timeout=30)
        assert r.status_code == 200
        data = r.json()
        assert "jobs" in data
        assert isinstance(data["jobs"], list)
        assert len(data["jobs"]) > 0

    def test_fixtures_today_refresh_job_registered(self, api):
        r = api.get(f"{BASE_URL}/api/cron/status", timeout=30)
        jobs = r.json()["jobs"]
        names = [j.get("name") for j in jobs]
        assert "fixtures-today-refresh@every-60min" in names, f"missing job; names={names}"

        job = next(j for j in jobs if j.get("name") == "fixtures-today-refresh@every-60min")
        schedule = job.get("schedule_utc") or job.get("schedule") or ""
        assert isinstance(schedule, str) and schedule.lower().startswith("every"), f"bad schedule: {schedule!r}"

        nxt = job.get("next_run_at")
        assert nxt, f"missing next_run_at on {job}"
        # Parse ISO timestamp
        nxt_dt = datetime.fromisoformat(nxt.replace("Z", "+00:00"))
        now = datetime.now(timezone.utc)
        delta = (nxt_dt - now).total_seconds()
        # next_run_at must be in the future (or just-passed) and within 60 minutes
        assert -120 <= delta <= 60 * 60 + 5, f"next_run_at {nxt} not within 60min of now ({delta}s)"

    def test_all_new_cron_jobs_present(self, api):
        """Soft check that recent iters' cron jobs are all still registered."""
        r = api.get(f"{BASE_URL}/api/cron/status", timeout=30)
        names = [j.get("name", "") for j in r.json()["jobs"]]
        expected_prefixes = [
            "halftime-betslip-compile@06:45",
            "halftime-betslip-settle@every-15min",
            "halftime-betslip-precompile-tomorrow@23:30",
            "whatsapp-daily25-broadcast@06:50",
            "cache-24h-refresh@02:30",
            "fixtures-today-refresh@every-60min",
        ]
        missing = [p for p in expected_prefixes if not any(n.startswith(p) for n in names)]
        assert not missing, f"missing cron jobs: {missing}. Have: {sorted(names)}"


# ---------- Admin refresh endpoint auth matrix ----------
class TestRefreshTodayAuth:
    def test_no_auth_returns_401(self, api):
        r = api.post(f"{BASE_URL}/api/admin/fixtures/refresh-today", timeout=30)
        assert r.status_code == 401, f"expected 401, got {r.status_code}: {r.text[:200]}"

    def test_non_admin_returns_403(self, api, user_token):
        r = requests.post(
            f"{BASE_URL}/api/admin/fixtures/refresh-today",
            headers={"Authorization": f"Bearer {user_token}", "Content-Type": "application/json"},
            timeout=30,
        )
        assert r.status_code == 403, f"expected 403, got {r.status_code}: {r.text[:200]}"


# ---------- Admin refresh: happy path + shape + invariant ----------
class TestRefreshTodayHappyPath:
    def test_admin_refresh_returns_expected_shape(self, api, admin_token):
        r = requests.post(
            f"{BASE_URL}/api/admin/fixtures/refresh-today",
            headers={"Authorization": f"Bearer {admin_token}", "Content-Type": "application/json"},
            timeout=TIMEOUT,
        )
        assert r.status_code == 200, f"status={r.status_code} body={r.text[:300]}"
        data = r.json()

        assert "refresh" in data and "settle" in data, f"keys={list(data.keys())}"
        refresh = data["refresh"]
        # refresh: {refreshed: int>=0, fetched: int>=0, date: 'YYYY-MM-DD'}
        assert isinstance(refresh.get("refreshed"), int) and refresh["refreshed"] >= 0
        assert isinstance(refresh.get("fetched"), int) and refresh["fetched"] >= 0
        assert re.match(r"^\d{4}-\d{2}-\d{2}$", refresh.get("date", "")), f"bad date: {refresh.get('date')}"

        settle = data["settle"]
        # settle: {updated: bool, summary: {hit, miss, pending, graded, hit_rate}, settled: bool}
        assert isinstance(settle.get("updated"), bool), f"updated not bool: {settle.get('updated')!r}"
        assert isinstance(settle.get("settled"), bool), f"settled not bool: {settle.get('settled')!r}"
        summary = settle.get("summary") or {}
        for k in ("hit", "miss", "pending", "graded", "hit_rate"):
            assert k in summary, f"summary missing {k}: {summary}"
        for k in ("hit", "miss", "pending", "graded"):
            assert isinstance(summary[k], int) and summary[k] >= 0
        assert isinstance(summary["hit_rate"], (int, float))
        # invariant: hit + miss == graded
        assert summary["hit"] + summary["miss"] == summary["graded"], summary

    def test_refresh_then_today_endpoint_matches(self, api, admin_token):
        rr = requests.post(
            f"{BASE_URL}/api/admin/fixtures/refresh-today",
            headers={"Authorization": f"Bearer {admin_token}", "Content-Type": "application/json"},
            timeout=TIMEOUT,
        )
        assert rr.status_code == 200
        settle_summary = rr.json()["settle"]["summary"]

        r = api.get(f"{BASE_URL}/api/halftime-betslip/today", timeout=30)
        assert r.status_code == 200
        today_doc = r.json()
        today_summary = today_doc.get("summary") or {}
        # Same hit/miss/graded counts
        for k in ("hit", "miss", "graded"):
            assert today_summary.get(k) == settle_summary.get(k), (
                f"mismatch on {k}: today={today_summary.get(k)} settle={settle_summary.get(k)}"
            )


# ---------- Iter-30 regression ----------
class TestIter30Regression:
    def test_halftime_today(self, api):
        r = api.get(f"{BASE_URL}/api/halftime-betslip/today", timeout=30)
        assert r.status_code == 200
        body = r.json()
        assert "summary" in body
        assert "date" in body or "picks" in body

    def test_halftime_today_with_date_param(self, api):
        d = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        r = api.get(f"{BASE_URL}/api/halftime-betslip/today", params={"date": d}, timeout=30)
        assert r.status_code == 200

    def test_halftime_week(self, api):
        r = api.get(f"{BASE_URL}/api/halftime-betslip/week", params={"days": 7}, timeout=30)
        assert r.status_code == 200
        body = r.json()
        # Should return an array-like of day rows or a dict with days
        assert isinstance(body, (list, dict))

    def test_whatsapp_subscribe_then_unsubscribe(self, api):
        phone = "+254712345678"
        r1 = api.post(f"{BASE_URL}/api/whatsapp/subscribe", json={"phone": phone}, timeout=30)
        assert r1.status_code in (200, 201), f"subscribe status={r1.status_code} {r1.text[:200]}"
        r2 = api.post(f"{BASE_URL}/api/whatsapp/unsubscribe", json={"phone": phone}, timeout=30)
        assert r2.status_code in (200, 204), f"unsubscribe status={r2.status_code} {r2.text[:200]}"

    def test_admin_whatsapp_subscribers(self, api, admin_token):
        r = requests.get(
            f"{BASE_URL}/api/admin/whatsapp/subscribers",
            headers={"Authorization": f"Bearer {admin_token}"},
            timeout=30,
        )
        assert r.status_code == 200
        body = r.json()
        assert isinstance(body, (list, dict))

    def test_admin_whatsapp_broadcast(self, api, admin_token):
        r = requests.post(
            f"{BASE_URL}/api/admin/whatsapp/broadcast",
            headers={"Authorization": f"Bearer {admin_token}", "Content-Type": "application/json"},
            json={"message": "TEST_iter145ab ping (ignore)"},
            timeout=60,
        )
        assert r.status_code in (200, 202), f"broadcast status={r.status_code} {r.text[:200]}"
