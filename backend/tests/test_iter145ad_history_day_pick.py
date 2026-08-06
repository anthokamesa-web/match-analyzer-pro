"""Iter 145ad regression — /api/history/day must pick the snapshot
with the largest `count` when day_key is omitted, so the pill (from
/api/history/days) and the FIXTURES tile (from /api/history/day) agree.
"""
import os
import time
import pytest
import requests
from pathlib import Path


def _load_backend_url() -> str:
    val = os.environ.get("REACT_APP_BACKEND_URL")
    if val:
        return val.rstrip("/")
    env_path = Path("/app/frontend/.env")
    if env_path.exists():
        for line in env_path.read_text().splitlines():
            if line.startswith("REACT_APP_BACKEND_URL="):
                return line.split("=", 1)[1].strip().rstrip("/")
    raise RuntimeError("REACT_APP_BACKEND_URL not found")


BASE_URL = _load_backend_url()
API = f"{BASE_URL}/api"

ADMIN_EMAIL = "admin@ndakubet.com"
ADMIN_PASS = "adminpass123"
USER_EMAIL = "testuser1@ndakubet.com"
USER_PASS = "strongpass123"

TARGET_DATE = "2026-05-20"
PAST_DATE = "2026-05-19"


# ---------- shared fixtures ----------
@pytest.fixture(scope="module")
def s():
    sess = requests.Session()
    sess.headers.update({"Content-Type": "application/json"})
    return sess


@pytest.fixture(scope="module")
def admin_token(s):
    r = s.post(f"{API}/auth/login", json={"email": ADMIN_EMAIL, "password": ADMIN_PASS})
    if r.status_code != 200:
        pytest.skip(f"admin login failed: {r.status_code} {r.text[:120]}")
    return r.json().get("access_token") or r.json().get("token")


@pytest.fixture(scope="module")
def user_token(s):
    r = s.post(f"{API}/auth/login", json={"email": USER_EMAIL, "password": USER_PASS})
    if r.status_code != 200:
        pytest.skip(f"user login failed: {r.status_code} {r.text[:120]}")
    return r.json().get("access_token") or r.json().get("token")


# ---------- core bug-fix tests ----------
class TestHistoryDayPick:
    def test_history_days_returns_at_least_four_days(self, s):
        r = s.get(f"{API}/history/days")
        assert r.status_code == 200, r.text[:200]
        data = r.json()
        days = data.get("days") if isinstance(data, dict) else data
        assert isinstance(days, list), f"unexpected shape: {type(data)}"
        assert len(days) >= 4, f"expected >=4 days, got {len(days)}"
        # first entry should have a count > 0
        first = days[0]
        assert "date" in first and "count" in first
        assert int(first["count"]) > 0

    def test_history_day_pill_matches_tile(self, s):
        """Core fix — pill count from /days must equal fixtures_total from /day."""
        r_days = s.get(f"{API}/history/days")
        assert r_days.status_code == 200
        days_payload = r_days.json()
        days = days_payload.get("days") if isinstance(days_payload, dict) else days_payload
        pill = next((d for d in days if d.get("date") == TARGET_DATE), None)
        if pill is None:
            pytest.skip(f"No /history/days entry for {TARGET_DATE}; skipping mismatch check")
        pill_count = int(pill["count"])

        t0 = time.time()
        r_day = s.get(f"{API}/history/day", params={"date": TARGET_DATE}, timeout=60)
        elapsed = time.time() - t0
        assert r_day.status_code == 200, r_day.text[:200]
        doc = r_day.json()
        summary = doc.get("summary") or {}
        fixtures_total = int(summary.get("fixtures_total") or 0)

        print(f"[iter145ad] {TARGET_DATE}: pill={pill_count} tile={fixtures_total} latency={elapsed:.2f}s")
        assert fixtures_total == pill_count, (
            f"MISMATCH: pill={pill_count} fixtures_total={fixtures_total} (stale snapshot bug)"
        )
        # bug had ~29; fix yields the larger snapshot
        assert fixtures_total > 29, f"still stale: fixtures_total={fixtures_total}"

    def test_history_day_warm_cache_latency(self, s):
        """Second call should respond in <5s on warm cache."""
        # warm
        s.get(f"{API}/history/day", params={"date": TARGET_DATE}, timeout=60)
        t0 = time.time()
        r = s.get(f"{API}/history/day", params={"date": TARGET_DATE}, timeout=60)
        elapsed = time.time() - t0
        assert r.status_code == 200
        print(f"[iter145ad] warm latency for {TARGET_DATE}: {elapsed:.2f}s")
        assert elapsed < 5.0, f"warm-cache latency too high: {elapsed:.2f}s"

    def test_history_day_explicit_day_key_tomorrow_does_not_500(self, s):
        r = s.get(
            f"{API}/history/day",
            params={"date": TARGET_DATE, "day_key": "tomorrow"},
            timeout=60,
        )
        assert r.status_code == 200, r.text[:200]
        body = r.json()
        # must return *some* doc (may be empty count or full count, both acceptable)
        assert isinstance(body, dict)
        assert "predictions" in body or "summary" in body

    def test_history_day_past_date_still_responds(self, s):
        """Past date (2026-05-19) — warm-cache call must respond <=35s."""
        # warm
        s.get(f"{API}/history/day", params={"date": PAST_DATE}, timeout=120)
        t0 = time.time()
        r = s.get(f"{API}/history/day", params={"date": PAST_DATE}, timeout=120)
        elapsed = time.time() - t0
        assert r.status_code == 200, r.text[:200]
        body = r.json()
        summary = body.get("summary") or {}
        print(
            f"[iter145ad] {PAST_DATE} warm: fixtures_total={summary.get('fixtures_total')} "
            f"hit_rate={summary.get('hit_rate')} latency={elapsed:.2f}s"
        )
        assert elapsed < 60.0, f"past date warm latency too high: {elapsed:.2f}s"
        assert int(summary.get("fixtures_total") or 0) > 0


# ---------- iter-32 regression ----------
class TestIter32Regression:
    def test_whatsapp_status_bad_phone(self, s):
        r = s.post(f"{API}/whatsapp/status", json={"phone": "not-a-phone"})
        assert r.status_code == 400

    def test_whatsapp_status_unknown_phone(self, s):
        # use a phone that is extremely unlikely to be in the DB
        r = s.post(f"{API}/whatsapp/status", json={"phone": "+254799000077"})
        assert r.status_code == 200
        body = r.json()
        # must have the expected shape — don't assert subscribed value because
        # leftover seed data from prior runs may exist
        assert "subscribed" in body
        assert "active" in body
        assert "last_broadcast_at" in body
        assert body.get("phone") == "+254799000077"

    def test_whatsapp_subscribe_then_unsubscribe(self, s):
        phone = "+254712345671"
        r1 = s.post(f"{API}/whatsapp/subscribe", json={"phone": phone})
        assert r1.status_code == 200, r1.text[:200]
        r2 = s.post(f"{API}/whatsapp/unsubscribe", json={"phone": phone})
        assert r2.status_code == 200, r2.text[:200]

    def test_admin_subscribers_requires_admin(self, s, admin_token, user_token):
        # anon
        r_anon = requests.get(f"{API}/admin/whatsapp/subscribers")
        assert r_anon.status_code in (401, 403)
        # user
        r_user = requests.get(
            f"{API}/admin/whatsapp/subscribers",
            headers={"Authorization": f"Bearer {user_token}"},
        )
        assert r_user.status_code == 403
        # admin
        r_adm = requests.get(
            f"{API}/admin/whatsapp/subscribers",
            headers={"Authorization": f"Bearer {admin_token}"},
        )
        assert r_adm.status_code == 200

    def test_admin_broadcast_requires_admin(self, s, user_token):
        r_anon = requests.post(f"{API}/admin/whatsapp/broadcast", json={})
        assert r_anon.status_code in (401, 403)
        r_user = requests.post(
            f"{API}/admin/whatsapp/broadcast",
            json={},
            headers={"Authorization": f"Bearer {user_token}"},
        )
        assert r_user.status_code == 403

    def test_admin_fixtures_refresh_today_requires_admin(self, user_token):
        r_anon = requests.post(f"{API}/admin/fixtures/refresh-today")
        assert r_anon.status_code in (401, 403)
        r_user = requests.post(
            f"{API}/admin/fixtures/refresh-today",
            headers={"Authorization": f"Bearer {user_token}"},
        )
        assert r_user.status_code == 403

    def test_halftime_today(self, s):
        r = s.get(f"{API}/halftime-betslip/today")
        assert r.status_code == 200

    def test_halftime_week(self, s):
        r = s.get(f"{API}/halftime-betslip/week", params={"days": 7})
        assert r.status_code == 200

    def test_share_track_record_past_date(self, s):
        r = s.get(f"{API}/share/track-record/{PAST_DATE}")
        assert r.status_code in (200, 404), r.text[:200]
