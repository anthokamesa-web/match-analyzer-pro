"""Iter 249 backend regression: admin ensemble routes, auth enforcement, non-regression."""
import os
import pytest
import requests

BASE_URL = os.environ.get("REACT_APP_BACKEND_URL", "https://match-analyzer-pro-30.preview.emergentagent.com").rstrip("/")
ADMIN_EMAIL = "admin@ndakubet.com"
ADMIN_PW = "adminpass123"


@pytest.fixture(scope="module")
def admin_token():
    r = requests.post(f"{BASE_URL}/api/auth/login", json={"email": ADMIN_EMAIL, "password": ADMIN_PW}, timeout=15)
    assert r.status_code == 200, f"admin login failed: {r.status_code} {r.text[:200]}"
    tok = r.json().get("access_token") or r.json().get("token")
    assert tok, f"no token in login response: {r.json()}"
    return tok


@pytest.fixture(scope="module")
def admin_headers(admin_token):
    return {"Authorization": f"Bearer {admin_token}"}


# ---- AUTH ENFORCEMENT (must be 401 without bearer) ----
@pytest.mark.parametrize("path", [
    "/api/admin/ensemble/status",
    "/api/admin/ensemble/ratings/top",
    "/api/admin/ensemble/weights",
    "/api/admin/ensemble/drift",
    "/api/admin/ensemble/features/coverage",
    "/api/admin/ensemble/backtest?limit=50",
])
def test_admin_ensemble_requires_auth(path):
    r = requests.get(f"{BASE_URL}{path}", timeout=15)
    assert r.status_code in (401, 403), f"{path} returned {r.status_code} without auth (should be 401/403)"


# ---- STATUS endpoint schema ----
def test_admin_ensemble_status_schema(admin_headers):
    r = requests.get(f"{BASE_URL}/api/admin/ensemble/status", headers=admin_headers, timeout=20)
    assert r.status_code == 200, f"{r.status_code} {r.text[:200]}"
    data = r.json()
    for k in ("enabled", "team_ratings_count", "league_weights_count", "match_features_count", "drift", "engine"):
        assert k in data, f"missing key '{k}' in status; got {list(data.keys())}"
    assert isinstance(data["enabled"], bool)


def test_admin_ensemble_ratings_top(admin_headers):
    r = requests.get(f"{BASE_URL}/api/admin/ensemble/ratings/top", headers=admin_headers, timeout=20)
    assert r.status_code == 200, f"{r.status_code} {r.text[:200]}"


def test_admin_ensemble_weights(admin_headers):
    r = requests.get(f"{BASE_URL}/api/admin/ensemble/weights", headers=admin_headers, timeout=20)
    assert r.status_code == 200, f"{r.status_code} {r.text[:200]}"


def test_admin_ensemble_drift(admin_headers):
    r = requests.get(f"{BASE_URL}/api/admin/ensemble/drift", headers=admin_headers, timeout=20)
    assert r.status_code == 200, f"{r.status_code} {r.text[:200]}"


def test_admin_ensemble_features_coverage(admin_headers):
    r = requests.get(f"{BASE_URL}/api/admin/ensemble/features/coverage", headers=admin_headers, timeout=20)
    assert r.status_code == 200, f"{r.status_code} {r.text[:200]}"


def test_admin_ensemble_backtest(admin_headers):
    r = requests.get(f"{BASE_URL}/api/admin/ensemble/backtest?limit=50", headers=admin_headers, timeout=60)
    assert r.status_code == 200, f"{r.status_code} {r.text[:200]}"


# ---- FEATURE FLAG TOGGLE (idempotent restore) ----
def test_feature_flag_toggle_persists(admin_headers):
    # initial state
    r0 = requests.get(f"{BASE_URL}/api/admin/ensemble/status", headers=admin_headers, timeout=20)
    initial_enabled = r0.json().get("enabled", False)

    # Enable
    r1 = requests.post(f"{BASE_URL}/api/admin/ensemble/enable", headers=admin_headers, timeout=20)
    assert r1.status_code == 200, f"enable failed: {r1.status_code} {r1.text[:200]}"
    d1 = r1.json()
    assert d1.get("enabled") is True, f"enable did not set enabled=true: {d1}"

    # Confirm persisted via status
    r_stat = requests.get(f"{BASE_URL}/api/admin/ensemble/status", headers=admin_headers, timeout=20)
    assert r_stat.json().get("enabled") is True

    # Disable
    r2 = requests.post(f"{BASE_URL}/api/admin/ensemble/disable", headers=admin_headers, timeout=20)
    assert r2.status_code == 200, f"disable failed: {r2.status_code} {r2.text[:200]}"
    assert r2.json().get("enabled") is False

    # Restore original state (best-effort)
    if initial_enabled:
        requests.post(f"{BASE_URL}/api/admin/ensemble/enable", headers=admin_headers, timeout=20)


# ---- NON-REGRESSION: existing public endpoints ----
def test_live_snapshot_still_works():
    r = requests.get(f"{BASE_URL}/api/live/snapshot", timeout=30)
    assert r.status_code == 200, f"live snapshot broken: {r.status_code} {r.text[:200]}"


def test_predictions_tiered_still_works():
    # NOTE: /api/predictions/today does not exist in this codebase; using tiered as a proxy
    r = requests.get(f"{BASE_URL}/api/predictions/tiered", timeout=60)
    assert r.status_code == 200, f"predictions/tiered broken: {r.status_code} {r.text[:200]}"


def test_predictions_top15_still_works():
    r = requests.get(f"{BASE_URL}/api/predictions/top15", timeout=60)
    assert r.status_code == 200, f"predictions/top15 broken: {r.status_code} {r.text[:200]}"


def test_live_match_fetch_a_fid():
    # pick a fid from snapshot; fall back to skip if none
    snap = requests.get(f"{BASE_URL}/api/live/snapshot", timeout=20)
    if snap.status_code != 200:
        pytest.skip("snapshot unavailable")
    body = snap.json()
    # Try to extract a fixture id
    fid = None
    def walk(o):
        nonlocal fid
        if fid is not None:
            return
        if isinstance(o, dict):
            for k, v in o.items():
                if k in ("fixture_id", "fid", "id") and isinstance(v, (int, str)):
                    fid = v
                    return
                walk(v)
        elif isinstance(o, list):
            for it in o:
                walk(it)
    walk(body)
    if not fid:
        pytest.skip("no fixture id found in snapshot payload")
    r = requests.get(f"{BASE_URL}/api/live/match/{fid}", timeout=30)
    assert r.status_code in (200, 404), f"live/match returned {r.status_code}"


# ---- PREVIEW endpoint (best-effort against a real matches doc) ----
def test_admin_ensemble_preview(admin_headers):
    # Use a known fixture_id from db.matches (any real fixture works — preview is stateless)
    fid = 1499452
    r = requests.get(f"{BASE_URL}/api/admin/ensemble/preview/{fid}", headers=admin_headers, timeout=30)
    assert r.status_code == 200, f"preview returned {r.status_code}: {r.text[:300]}"
    d = r.json()
    assert d.get("fixture_id") == fid, f"fixture_id mismatch: {d.get('fixture_id')}"
    assert "teams" in d, f"preview missing teams: {list(d.keys())}"
    assert "ensemble" in d, f"preview missing ensemble: {list(d.keys())}"
    ens = d["ensemble"]
    assert "1X2" in ens, f"ensemble missing 1X2: {list(ens.keys())}"
    assert "_meta" in ens, f"ensemble missing _meta: {list(ens.keys())}"
    meta = ens["_meta"]
    assert "elo" in meta, f"_meta missing elo: {list(meta.keys())}"
    assert meta.get("engine") == "adaptive_ensemble_v1"
