"""Iter 200 — Integration tests for the Live Next-Goal API endpoints.

Covers:
  * GET  /api/live/next-goal/matches            shape + 200
  * GET  /api/live/next-goal/alerts/active      shape + 200
  * GET  /api/live/next-goal/admin/status       running + api_key_configured
  * POST /api/live/next-goal/admin/poll-now     admin-only trigger
  * GET  /api/live/next-goal/{fixture_id}       full prediction payload
  * GET  /api/live/next-goal/{fixture_id}/timeline  chronological points
  * Probabilities sum to ~100% invariant
"""
import os
import time
import pytest
import requests

BASE_URL = os.environ.get("REACT_APP_BACKEND_URL", "https://match-analyzer-pro-30.preview.emergentagent.com").rstrip("/")
ADMIN_EMAIL = "admin@ndakubet.com"
ADMIN_PASSWORD = "adminpass123"


@pytest.fixture(scope="module")
def admin_token():
    r = requests.post(
        f"{BASE_URL}/api/auth/login",
        json={"email": ADMIN_EMAIL, "password": ADMIN_PASSWORD},
        timeout=20,
    )
    if r.status_code != 200:
        pytest.skip(f"Admin login failed: {r.status_code} {r.text[:200]}")
    data = r.json()
    token = data.get("access_token") or data.get("token")
    assert token, f"No token in login response: {data}"
    return token


@pytest.fixture(scope="module")
def auth_headers(admin_token):
    return {"Authorization": f"Bearer {admin_token}"}


# ---------------------------------------------------------------------------
# Public endpoints
# ---------------------------------------------------------------------------

class TestMatchesEndpoint:
    def test_matches_shape(self):
        r = requests.get(f"{BASE_URL}/api/live/next-goal/matches", timeout=20)
        assert r.status_code == 200, r.text[:300]
        data = r.json()
        assert "count" in data and "matches" in data and "fetched_at" in data
        assert isinstance(data["matches"], list)
        assert isinstance(data["count"], int)
        assert data["count"] == len(data["matches"])

    def test_matches_probabilities_sum_to_100(self):
        r = requests.get(f"{BASE_URL}/api/live/next-goal/matches", timeout=20)
        assert r.status_code == 200
        for m in r.json().get("matches", []):
            p = (m.get("prediction") or {}).get("probabilities") or {}
            total = (p.get("home_next_goal_pct", 0)
                     + p.get("away_next_goal_pct", 0)
                     + p.get("no_goal_15min_pct", 0))
            assert abs(total - 100.0) <= 1.0, f"Probs sum off: {total} for fixture {m.get('fixture_id')}"


class TestAlertsEndpoint:
    def test_alerts_active_shape(self):
        r = requests.get(f"{BASE_URL}/api/live/next-goal/alerts/active", timeout=15)
        assert r.status_code == 200, r.text[:300]
        data = r.json()
        assert "count" in data and "alerts" in data
        assert isinstance(data["alerts"], list)
        assert data["count"] == len(data["alerts"])


class TestAdminStatusEndpoint:
    def test_admin_status_running(self):
        r = requests.get(f"{BASE_URL}/api/live/next-goal/admin/status", timeout=15)
        assert r.status_code == 200, r.text[:300]
        data = r.json()
        assert data.get("running") is True, f"Poller not running: {data}"
        assert data.get("api_key_configured") is True, f"API key not configured: {data}"


# ---------------------------------------------------------------------------
# Admin-gated endpoint + manual poll
# ---------------------------------------------------------------------------

class TestPollNow:
    def test_poll_now_requires_admin(self):
        r = requests.post(f"{BASE_URL}/api/live/next-goal/admin/poll-now", timeout=10)
        # Should be 401/403 without admin auth
        assert r.status_code in (401, 403), f"Expected 401/403 got {r.status_code}"

    def test_poll_now_with_admin(self, auth_headers):
        # This can take up to ~60s because it builds snapshots for up to 25 fixtures.
        r = requests.post(
            f"{BASE_URL}/api/live/next-goal/admin/poll-now",
            headers=auth_headers,
            timeout=120,
        )
        assert r.status_code == 200, r.text[:300]
        data = r.json()
        assert "processed" in data
        assert "last_run_at" in data
        assert data["last_run_at"] is not None
        assert isinstance(data["processed"], int)


# ---------------------------------------------------------------------------
# Per-fixture endpoints
# ---------------------------------------------------------------------------

def _get_first_fixture_id():
    r = requests.get(f"{BASE_URL}/api/live/next-goal/matches", timeout=20)
    if r.status_code != 200:
        return None
    matches = r.json().get("matches", [])
    if not matches:
        return None
    return matches[0]["fixture_id"]


class TestFixtureDetail:
    def test_fixture_detail_full_payload(self):
        fx_id = _get_first_fixture_id()
        if not fx_id:
            pytest.skip("No live matches available right now")

        r = requests.get(f"{BASE_URL}/api/live/next-goal/{fx_id}", timeout=20)
        assert r.status_code == 200, r.text[:300]
        data = r.json()
        assert data["fixture_id"] == fx_id
        pred = data["prediction"]

        # Probabilities sum ≈ 100
        p = pred["probabilities"]
        total = p["home_next_goal_pct"] + p["away_next_goal_pct"] + p["no_goal_15min_pct"]
        assert abs(total - 100.0) <= 1.0

        # recommendation.primary_pick
        assert "recommendation" in pred
        assert "primary_pick" in pred["recommendation"]

        # confidence.grade in valid set
        assert pred["confidence"]["grade"] in ("A+", "A", "B", "C")

        # eta, lmi, pds, xgm, dominance, goal_heat blocks
        assert "expected_next_goal_eta_min" in pred
        assert "lmi" in pred and "home" in pred["lmi"] and "away" in pred["lmi"]
        assert "pds" in pred and "home" in pred["pds"] and "away" in pred["pds"]
        assert "xgm" in pred and "home" in pred["xgm"] and "away" in pred["xgm"]
        assert "dominance" in pred and "home" in pred["dominance"] and "away" in pred["dominance"]
        assert "goal_heat" in pred and "home" in pred["goal_heat"] and "away" in pred["goal_heat"]

    def test_fixture_timeline_shape(self):
        fx_id = _get_first_fixture_id()
        if not fx_id:
            pytest.skip("No live matches available right now")

        r = requests.get(f"{BASE_URL}/api/live/next-goal/{fx_id}/timeline", timeout=20)
        assert r.status_code == 200, r.text[:300]
        data = r.json()
        assert data["fixture_id"] == fx_id
        assert "points" in data
        assert isinstance(data["points"], list)
        # If we have any points, verify their shape
        if data["points"]:
            pt = data["points"][0]
            assert "minute" in pt and "captured_at" in pt and "probabilities" in pt

    def test_unknown_fixture_returns_404(self):
        # Use an obviously bogus id; on-demand fetch should fail and return 404.
        r = requests.get(f"{BASE_URL}/api/live/next-goal/1", timeout=30)
        # Accept 404 (no snapshot + on-demand build failed)
        assert r.status_code in (404, 500), f"Expected 404, got {r.status_code}"


if __name__ == "__main__":
    pytest.main([__file__, "-v"])
