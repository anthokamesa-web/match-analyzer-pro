"""
Iter 59 — Live Overlay + Team Pages + Daily Curated Slips regression tests.

Covers:
- GET /api/live/snapshot (TTL cache, fixtures map)
- GET /api/team/<slug> (arsenal, atletico-madrid, 404)
- POST /api/admin/daily-slip/rebuild (admin-only)
- GET /api/account/daily-slip/today (auth-required)
- GET /api/account/daily-slip/history?days=30
- GET /api/cron/status (daily-slip@06:00 UTC cron registered)
"""

import os
import pytest
import requests

BASE_URL = os.environ.get("REACT_APP_BACKEND_URL", "https://match-analyzer-pro-30.preview.emergentagent.com").rstrip("/")
ADMIN_EMAIL = "admin@ndakubet.com"
ADMIN_PASSWORD = "adminpass123"


# ---------- shared fixtures ----------
@pytest.fixture(scope="session")
def api():
    s = requests.Session()
    s.headers.update({"Content-Type": "application/json"})
    return s


@pytest.fixture(scope="session")
def admin_token(api):
    r = api.post(f"{BASE_URL}/api/auth/login", json={"email": ADMIN_EMAIL, "password": ADMIN_PASSWORD})
    if r.status_code != 200:
        pytest.skip(f"Admin login failed {r.status_code}: {r.text[:200]}")
    tok = r.json().get("token") or r.json().get("access_token")
    assert tok, f"No token in {r.json()}"
    return tok


@pytest.fixture(scope="session")
def auth_headers(admin_token):
    return {"Authorization": f"Bearer {admin_token}", "Content-Type": "application/json"}


# ---------- live snapshot ----------
class TestLiveSnapshot:
    def test_snapshot_returns_200_and_shape(self, api):
        r = api.get(f"{BASE_URL}/api/live/snapshot")
        assert r.status_code == 200
        d = r.json()
        assert "live_count" in d, d
        assert "fixtures" in d, d
        assert isinstance(d["fixtures"], dict)
        assert isinstance(d["live_count"], int)
        assert d["live_count"] == len(d["fixtures"])

    def test_snapshot_fixture_row_shape(self, api):
        r = api.get(f"{BASE_URL}/api/live/snapshot")
        d = r.json()
        if d["live_count"] == 0:
            pytest.skip("no live fixtures right now")
        # keys must be strings
        fid, row = next(iter(d["fixtures"].items()))
        assert isinstance(fid, str)
        for k in ("status", "minute", "home_score", "away_score", "score_str"):
            assert k in row, f"missing {k} in {row}"

    def test_snapshot_force_refresh(self, api):
        r = api.get(f"{BASE_URL}/api/live/snapshot?force=true")
        assert r.status_code == 200


# ---------- team pages ----------
class TestTeamPage:
    def test_arsenal_ok(self, api):
        r = api.get(f"{BASE_URL}/api/team/arsenal")
        assert r.status_code == 200
        d = r.json()
        # meta
        assert "team" in d, d
        assert d["team"].get("slug") == "arsenal"
        assert d["team"].get("name")
        # accuracy strip
        assert "accuracy" in d, d
        acc = d["accuracy"]
        for k in ("wins", "losses", "hit_rate_pct", "total_settled"):
            assert k in acc, f"accuracy missing {k}"
        # feeds
        assert "upcoming" in d and isinstance(d["upcoming"], list)
        assert "recent" in d and isinstance(d["recent"], list)
        # share meta
        assert "share" in d
        for k in ("title", "description", "canonical_url"):
            assert k in d["share"], f"share missing {k}"

    def test_unknown_team_404(self, api):
        r = api.get(f"{BASE_URL}/api/team/zzzzzz-not-a-real-team-xyz")
        assert r.status_code == 404

    def test_atletico_madrid_slug(self, api):
        r = api.get(f"{BASE_URL}/api/team/atletico-madrid")
        assert r.status_code == 200
        d = r.json()
        name = d.get("team", {}).get("name", "").lower()
        # accent-insensitive: DB name can be "Atletico Madrid" or "Atlético Madrid"
        assert "atletico" in name or "atlético" in name, f"unexpected team name {name}"


# ---------- daily slip ----------
class TestDailySlip:
    def test_admin_rebuild(self, api, auth_headers):
        r = api.post(f"{BASE_URL}/api/admin/daily-slip/rebuild", headers=auth_headers)
        assert r.status_code == 200, r.text[:300]
        d = r.json()
        assert "slip_id" in d, d
        assert "legs_count" in d
        assert "avg_leg_confidence" in d
        assert "combined_odds" in d
        assert d["legs_count"] >= 0
        assert 0 <= d["avg_leg_confidence"] <= 100

    def test_today_requires_auth(self, api):
        r = api.get(f"{BASE_URL}/api/account/daily-slip/today")
        assert r.status_code in (401, 403)

    def test_today_with_auth(self, api, auth_headers):
        r = api.get(f"{BASE_URL}/api/account/daily-slip/today", headers=auth_headers)
        assert r.status_code == 200, r.text[:300]
        d = r.json()
        # shape: slip object with legs
        assert "legs" in d or "slip" in d, d
        slip = d.get("slip", d)
        assert "legs" in slip
        assert isinstance(slip["legs"], list)
        assert slip["legs"], "expected at least 1 leg in today's slip"
        # each leg should carry a fixture_id + confidence
        leg = slip["legs"][0]
        assert "confidence" in leg or "confidence_pct" in leg

    def test_history_with_auth(self, api, auth_headers):
        r = api.get(f"{BASE_URL}/api/account/daily-slip/history?days=30", headers=auth_headers)
        assert r.status_code == 200, r.text[:300]
        d = r.json()
        slips = d.get("slips") if isinstance(d, dict) else d
        assert isinstance(slips, list)
        # today is freshly rebuilt so at least 1 slip expected
        assert len(slips) >= 1


# ---------- cron ----------
class TestCron:
    def test_daily_slip_cron_registered(self, api):
        r = api.get(f"{BASE_URL}/api/cron/status")
        assert r.status_code == 200
        d = r.json()
        jobs = d.get("jobs") or d.get("cron_jobs") or (d if isinstance(d, list) else [])
        if isinstance(jobs, dict):
            jobs = list(jobs.values())
        # find daily-slip entry
        found = None
        for j in jobs:
            name = (j.get("name") or j.get("id") or "").lower()
            if "daily" in name and "slip" in name:
                found = j
                break
        assert found, f"daily-slip cron not found in {jobs}"
        # schedule_utc 06:00
        sched = found.get("schedule_utc") or found.get("schedule") or ""
        assert "06:00" in str(sched), f"expected 06:00 in schedule, got {sched}"
        # next_run_at present
        assert found.get("next_run_at") or found.get("next_run"), f"no next_run field: {found}"
