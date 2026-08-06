"""
Iter 250 · endpoint tests for hydrate + hydrate-batch admin routes
+ auth enforcement + non-regression checks.
"""
from __future__ import annotations

import os
import pytest
import requests

BASE_URL = os.environ.get("REACT_APP_BACKEND_URL", "https://match-analyzer-pro-30.preview.emergentagent.com").rstrip("/")
ADMIN_EMAIL = "admin@ndakubet.com"
ADMIN_PASSWORD = "adminpass123"


@pytest.fixture(scope="module")
def admin_token():
    r = requests.post(f"{BASE_URL}/api/auth/login",
                      json={"email": ADMIN_EMAIL, "password": ADMIN_PASSWORD},
                      timeout=20)
    assert r.status_code == 200, f"admin login failed: {r.status_code} {r.text[:200]}"
    tok = r.json().get("access_token") or r.json().get("token")
    assert tok, f"no token in response: {r.json()}"
    return tok


@pytest.fixture(scope="module")
def admin_headers(admin_token):
    return {"Authorization": f"Bearer {admin_token}"}


@pytest.fixture(scope="module")
def a_real_fixture_id():
    """Grab an NS fixture id from /api/matches or /api/live/snapshot."""
    # Try live snapshot first
    r = requests.get(f"{BASE_URL}/api/live/snapshot", timeout=20)
    if r.status_code == 200:
        data = r.json()
        matches = data.get("matches") or data.get("live") or []
        if isinstance(matches, list) and matches:
            for m in matches:
                fid = m.get("fixture_id") or m.get("id")
                if fid:
                    return int(fid)
    # Fallback to /api/matches
    r = requests.get(f"{BASE_URL}/api/matches", timeout=20)
    if r.status_code == 200:
        data = r.json()
        matches = data.get("matches") if isinstance(data, dict) else data
        if isinstance(matches, list):
            for m in matches:
                fid = m.get("fixture_id") or m.get("id")
                if fid:
                    return int(fid)
    # Known live smoke test fixture as last resort
    return 1525184


# --- Auth enforcement ---
class TestAuthEnforcement:
    def test_hydrate_fixture_requires_auth(self, a_real_fixture_id):
        r = requests.post(f"{BASE_URL}/api/admin/ensemble/features/hydrate/{a_real_fixture_id}", timeout=20)
        assert r.status_code in (401, 403), f"expected 401/403, got {r.status_code}: {r.text[:200]}"

    def test_hydrate_batch_requires_auth(self):
        r = requests.post(f"{BASE_URL}/api/admin/ensemble/features/hydrate-batch?limit=3", timeout=20)
        assert r.status_code in (401, 403), f"expected 401/403, got {r.status_code}: {r.text[:200]}"


# --- Hydrate endpoints ---
class TestHydrateEndpoints:
    def test_hydrate_fixture_returns_200(self, admin_headers, a_real_fixture_id):
        r = requests.post(f"{BASE_URL}/api/admin/ensemble/features/hydrate/{a_real_fixture_id}",
                          headers=admin_headers, timeout=90)
        assert r.status_code == 200, f"status {r.status_code}: {r.text[:300]}"
        data = r.json()
        assert data.get("fixture_id") == a_real_fixture_id
        # Betsapi + apisports blocks must be present (even if error inside)
        assert "betsapi" in data or "apisports" in data
        # Even if API-Sports 429s, we expect the endpoint to reply with the merged shape
        # total_keys_filled / schema_coverage_pct might be missing if no doc was written
        print(f"hydrate response keys: {list(data.keys())}, total_keys_filled={data.get('total_keys_filled')}, coverage={data.get('schema_coverage_pct')}")

    def test_hydrate_batch_returns_200(self, admin_headers):
        r = requests.post(f"{BASE_URL}/api/admin/ensemble/features/hydrate-batch?limit=3",
                          headers=admin_headers, timeout=180)
        assert r.status_code == 200, f"status {r.status_code}: {r.text[:300]}"
        data = r.json()
        assert "results" in data
        results = data["results"]
        assert isinstance(results, list)
        assert len(results) <= 3
        for row in results:
            assert "coverage_pct" in row, f"missing coverage_pct in {row}"
        print(f"batch processed={data.get('processed')}, first={results[0] if results else None}")


# --- Previous admin routes non-regression ---
class TestPreviousAdminRoutes:
    def test_ensemble_status(self, admin_headers):
        r = requests.get(f"{BASE_URL}/api/admin/ensemble/status", headers=admin_headers, timeout=20)
        assert r.status_code == 200
        data = r.json()
        assert "team_ratings_count" in data
        assert "engine" in data
        print(f"team_ratings_count={data.get('team_ratings_count')}")

    def test_features_coverage(self, admin_headers):
        r = requests.get(f"{BASE_URL}/api/admin/ensemble/features/coverage", headers=admin_headers, timeout=20)
        assert r.status_code == 200


# --- Non-regression user endpoints ---
class TestNonRegression:
    def test_live_snapshot(self):
        r = requests.get(f"{BASE_URL}/api/live/snapshot", timeout=20)
        assert r.status_code == 200, f"status {r.status_code}: {r.text[:200]}"

    def test_predictions_top15(self):
        r = requests.get(f"{BASE_URL}/api/predictions/top15", timeout=30)
        assert r.status_code == 200, f"status {r.status_code}: {r.text[:200]}"

    def test_live_match(self, a_real_fixture_id):
        r = requests.get(f"{BASE_URL}/api/live/match/{a_real_fixture_id}", timeout=20)
        # This may 404 if fixture isn't live; accept 200 or 404 (both are valid HTTP responses)
        assert r.status_code in (200, 404), f"status {r.status_code}: {r.text[:200]}"
