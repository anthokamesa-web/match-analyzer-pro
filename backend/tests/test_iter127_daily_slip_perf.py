"""
Iter 127 backend regression tests.

Covers:
  1. Performance + shape regressions for the refactored
     /api/account/daily-slip/today, /history, /roi endpoints.
  2. Earnings endpoints regression (/api/me/earnings/{monthly,summary,POST,DELETE})

Run:
    pytest /app/backend/tests/test_iter127_daily_slip_perf.py -v --tb=short \
        --junitxml=/app/test_reports/pytest/iter127_results.xml
"""
import os
import time
import asyncio
import pytest
import requests
import concurrent.futures
from datetime import datetime

BASE_URL = os.environ.get("REACT_APP_BACKEND_URL", "").rstrip("/")
if not BASE_URL:
    # Fallback only for direct local dev; CI/E2E uses the env var.
    BASE_URL = "https://match-analyzer-pro-30.preview.emergentagent.com"

EMAIL = "testuser1@ndakubet.com"
PASSWORD = "strongpass123"


# ------------------- shared fixtures -------------------

@pytest.fixture(scope="session")
def auth_token():
    r = requests.post(
        f"{BASE_URL}/api/auth/login",
        json={"email": EMAIL, "password": PASSWORD},
        timeout=15,
    )
    if r.status_code != 200:
        pytest.skip(f"Auth failed ({r.status_code}): {r.text[:200]}")
    tok = r.json().get("access_token") or r.json().get("token")
    if not tok:
        pytest.skip(f"No token in login response: {r.json()}")
    return tok


@pytest.fixture(scope="session")
def auth_headers(auth_token):
    return {"Authorization": f"Bearer {auth_token}", "Content-Type": "application/json"}


# ------------------- /today shape -------------------

class TestDailySlipToday:
    def test_today_shape_and_perf(self, auth_headers):
        t0 = time.time()
        r = requests.get(f"{BASE_URL}/api/account/daily-slip/today", headers=auth_headers, timeout=15)
        elapsed = time.time() - t0
        assert r.status_code == 200, f"status={r.status_code} body={r.text[:500]}"
        data = r.json()
        assert "today" in data
        # Either morning or evening must be present
        assert data.get("morning") or data.get("evening"), "neither morning nor evening slip returned"
        if data.get("morning"):
            m = data["morning"]
            assert "legs" in m and isinstance(m["legs"], list)
            assert "leg_rollup" in m
            assert "status" in m
            for k in ("won", "lost", "void", "live", "pending", "total"):
                assert k in m["leg_rollup"], f"missing leg_rollup.{k}"
        # Sub-5s
        assert elapsed < 5.0, f"/today took {elapsed:.2f}s (>5s budget)"
        print(f"[today] {elapsed:.3f}s status=200")


# ------------------- /history shape + perf -------------------

class TestDailySlipHistory:
    def _validate_history(self, data, days):
        assert "count" in data and isinstance(data["count"], int)
        assert "slips" in data and isinstance(data["slips"], list)
        assert data["count"] == len(data["slips"])
        for s in data["slips"]:
            assert "legs" in s and isinstance(s["legs"], list), f"slip missing legs: {s.get('slip_id')}"
            assert "leg_rollup" in s, f"slip missing leg_rollup: {s.get('slip_id')}"
            r = s["leg_rollup"]
            for k in ("won", "lost", "void", "live", "pending", "total"):
                assert k in r, f"slip {s.get('slip_id')} leg_rollup missing {k}"

    def test_history_30_days(self, auth_headers):
        t0 = time.time()
        r = requests.get(
            f"{BASE_URL}/api/account/daily-slip/history?days=30",
            headers=auth_headers, timeout=15,
        )
        elapsed = time.time() - t0
        assert r.status_code == 200, f"status={r.status_code} body={r.text[:500]}"
        self._validate_history(r.json(), 30)
        # Warm-cache budget is 3s; allow 6s for cold.
        assert elapsed < 6.0, f"/history?days=30 took {elapsed:.2f}s (>6s cold budget)"
        print(f"[history days=30] {elapsed:.3f}s count={r.json()['count']}")

    def test_history_180_days(self, auth_headers):
        t0 = time.time()
        r = requests.get(
            f"{BASE_URL}/api/account/daily-slip/history?days=180",
            headers=auth_headers, timeout=20,
        )
        elapsed = time.time() - t0
        assert r.status_code == 200, f"status={r.status_code} body={r.text[:500]}"
        self._validate_history(r.json(), 180)
        # The hard budget per Iter 127 refactor is 8s (was 504 before).
        assert elapsed < 8.5, f"/history?days=180 took {elapsed:.2f}s (>8.5s budget)"
        print(f"[history days=180] {elapsed:.3f}s count={r.json()['count']}")

    def test_history_settlement_quality(self, auth_headers):
        """At least some non-PENDING settlements must show up on yesterday's
        slip if there are finished matches.  We sample up to 10 legs from
        the 2 most recent slips and assert that not 100% of them are
        PENDING (which would mean enrichment broke)."""
        r = requests.get(
            f"{BASE_URL}/api/account/daily-slip/history?days=30",
            headers=auth_headers, timeout=15,
        )
        assert r.status_code == 200
        slips = r.json().get("slips", [])
        if len(slips) < 2:
            pytest.skip("Not enough slips to evaluate settlement quality")

        # Skip today's slip (first one if dated today) — focus on settled
        today_str = datetime.utcnow().strftime("%Y-%m-%d")
        past_slips = [s for s in slips if s.get("date") != today_str][:3]
        if not past_slips:
            pytest.skip("No past slips to evaluate")

        statuses = []
        for s in past_slips:
            for leg in (s.get("legs") or [])[:10]:
                st = (leg.get("settlement") or {}).get("status")
                statuses.append(st)
        if not statuses:
            pytest.skip("No legs in past slips")

        non_pending = [s for s in statuses if s and s != "PENDING"]
        print(f"[history settlement] sampled={len(statuses)} non_pending={len(non_pending)} "
              f"distribution={ {x: statuses.count(x) for x in set(statuses)} }")
        # Soft check: at least 1 leg should be settled in past 3 slips (if matches finished).
        # Don't hard-fail if matches haven't finished but log it.
        assert len(non_pending) > 0, (
            f"ALL {len(statuses)} sampled legs from past slips are PENDING — "
            f"settlement enrichment may be broken (Iter 127 bulk path regression?)"
        )


# ------------------- /roi shape + perf -------------------

class TestDailySlipROI:
    def _validate_roi(self, data):
        assert "days" in data
        for slot in ("morning", "evening", "all"):
            assert slot in data, f"missing slot block: {slot}"
            blk = data[slot]
            for k in (
                "settled_slips", "won_slips", "lost_slips", "pending_slips",
                "stake_units", "return_units", "profit_units", "roi_pct",
            ):
                assert k in blk, f"{slot} block missing {k}"

    def test_roi_30_days(self, auth_headers):
        t0 = time.time()
        r = requests.get(
            f"{BASE_URL}/api/account/daily-slip/roi?days=30",
            headers=auth_headers, timeout=15,
        )
        elapsed = time.time() - t0
        assert r.status_code == 200, f"status={r.status_code} body={r.text[:500]}"
        self._validate_roi(r.json())
        assert elapsed < 5.0, f"/roi?days=30 took {elapsed:.2f}s (>5s cold budget)"
        print(f"[roi days=30] {elapsed:.3f}s")

    def test_roi_180_days(self, auth_headers):
        t0 = time.time()
        r = requests.get(
            f"{BASE_URL}/api/account/daily-slip/roi?days=180",
            headers=auth_headers, timeout=20,
        )
        elapsed = time.time() - t0
        assert r.status_code == 200, f"status={r.status_code} body={r.text[:500]}"
        self._validate_roi(r.json())
        assert elapsed < 8.5, f"/roi?days=180 took {elapsed:.2f}s (>8.5s budget)"
        print(f"[roi days=180] {elapsed:.3f}s")


# ------------------- parallel-load smoke -------------------

class TestParallelLoad:
    def test_parallel_history_and_roi(self, auth_token):
        """Fire 6 concurrent requests across /history + /roi to ensure
        the bulk path holds under load (no thundering-herd 504s)."""
        headers = {"Authorization": f"Bearer {auth_token}"}
        urls = [
            f"{BASE_URL}/api/account/daily-slip/history?days=30",
            f"{BASE_URL}/api/account/daily-slip/roi?days=30",
            f"{BASE_URL}/api/account/daily-slip/history?days=90",
            f"{BASE_URL}/api/account/daily-slip/roi?days=90",
            f"{BASE_URL}/api/account/daily-slip/history?days=30",
            f"{BASE_URL}/api/account/daily-slip/roi?days=30",
        ]
        def _go(u):
            t0 = time.time()
            r = requests.get(u, headers=headers, timeout=20)
            return u, r.status_code, time.time() - t0

        with concurrent.futures.ThreadPoolExecutor(max_workers=6) as ex:
            results = list(ex.map(_go, urls))

        for u, code, elapsed in results:
            print(f"[parallel] {code} {elapsed:.3f}s  {u}")
            assert code == 200, f"{u} returned {code}"
            assert elapsed < 12.0, f"{u} took {elapsed:.2f}s under parallel load"


# ------------------- earnings regression -------------------

class TestEarnings:
    def test_monthly(self, auth_headers):
        r = requests.get(
            f"{BASE_URL}/api/me/earnings/monthly?year=2026&month=5",
            headers=auth_headers, timeout=15,
        )
        assert r.status_code == 200, f"status={r.status_code} body={r.text[:500]}"
        data = r.json()
        for k in ("entries", "summary", "days_in_month", "first_weekday"):
            assert k in data, f"missing {k}; got keys={list(data.keys())}"
        assert isinstance(data["entries"], list)
        assert "pnl" in data["summary"]
        assert "roi_pct" in data["summary"]

    def test_summary(self, auth_headers):
        r = requests.get(
            f"{BASE_URL}/api/me/earnings/summary",
            headers=auth_headers, timeout=15,
        )
        assert r.status_code == 200, f"status={r.status_code} body={r.text[:500]}"
        data = r.json()
        for k in (
            "current_streak", "best_streak", "pnl", "win_rate_pct",
            "win_days", "days_tracked", "records", "cumulative",
        ):
            assert k in data, f"missing key {k}; got keys={list(data.keys())}"
        assert isinstance(data["cumulative"], list)
        # records is a dict of {best_day, worst_day, biggest_comeback}
        assert isinstance(data["records"], dict)

    def test_create_and_delete_entry(self, auth_headers):
        # Use a far-future / test date to avoid polluting real data.
        test_date = "2030-06-15"
        # Schema (Iter 125): {date, stake, return_amount, note?, currency?}
        payload = {"date": test_date, "stake": 100, "return_amount": 250, "note": "TEST_iter127"}
        # Create
        r = requests.post(
            f"{BASE_URL}/api/me/earnings",
            headers=auth_headers, json=payload, timeout=15,
        )
        assert r.status_code in (200, 201), f"create failed {r.status_code}: {r.text[:500]}"
        entry = r.json()
        assert entry.get("date") == test_date
        assert entry.get("stake") == 100.0
        assert entry.get("return_amount") == 250.0
        assert entry.get("pnl") == 150.0  # 250 - 100

        # Verify it appears in monthly
        r2 = requests.get(
            f"{BASE_URL}/api/me/earnings/monthly?year=2030&month=6",
            headers=auth_headers, timeout=15,
        )
        assert r2.status_code == 200
        dates = [e.get("date") for e in r2.json().get("entries", [])]
        assert test_date in dates, f"created entry not in monthly entries: {dates}"

        # Delete
        r3 = requests.delete(
            f"{BASE_URL}/api/me/earnings/{test_date}",
            headers=auth_headers, timeout=15,
        )
        assert r3.status_code in (200, 204), f"delete failed {r3.status_code}: {r3.text[:500]}"

        # Confirm removed
        r4 = requests.get(
            f"{BASE_URL}/api/me/earnings/monthly?year=2030&month=6",
            headers=auth_headers, timeout=15,
        )
        assert r4.status_code == 200
        dates_after = [e.get("date") for e in r4.json().get("entries", [])]
        assert test_date not in dates_after, f"entry not deleted: still in {dates_after}"
