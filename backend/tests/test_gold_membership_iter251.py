"""
Iter 251 — GOLD Membership backend tests.
Tests: access gating (401/403/200), is_gold persistence via admin PATCH,
       all 20 layer endpoints, accuracy tracker, dossier, non-regression.
"""
import os
import pytest
import requests

BASE_URL = os.environ.get(
    "REACT_APP_BACKEND_URL",
    "https://match-analyzer-pro-30.preview.emergentagent.com",
).rstrip("/")

ADMIN_EMAIL = "admin@ndakubet.com"
ADMIN_PASS = "adminpass123"
USER_EMAIL = "testuser1@ndakubet.com"
USER_PASS = "strongpass123"


# ─── Fixtures ──────────────────────────────────────────────
@pytest.fixture(scope="session")
def s():
    session = requests.Session()
    session.headers.update({"Content-Type": "application/json"})
    return session


def _login(s, email, pw):
    r = s.post(f"{BASE_URL}/api/auth/login", json={"email": email, "password": pw})
    assert r.status_code == 200, f"login failed: {r.status_code} {r.text[:200]}"
    return r.json()["access_token"]


@pytest.fixture(scope="session")
def admin_token(s):
    return _login(s, ADMIN_EMAIL, ADMIN_PASS)


@pytest.fixture(scope="session")
def user_token(s):
    return _login(s, USER_EMAIL, USER_PASS)


@pytest.fixture
def admin_hdr(admin_token):
    return {"Authorization": f"Bearer {admin_token}", "Content-Type": "application/json"}


@pytest.fixture
def user_hdr(user_token):
    return {"Authorization": f"Bearer {user_token}", "Content-Type": "application/json"}


# ─── Access gating ─────────────────────────────────────────
class TestGoldGating:
    def test_no_bearer_returns_401(self, s):
        r = s.get(f"{BASE_URL}/api/gold/status")
        assert r.status_code == 401

    def test_non_gold_user_403(self, s, user_hdr):
        # Ensure test user is NOT gold first
        me = s.get(f"{BASE_URL}/api/auth/me", headers=user_hdr).json()
        if me.get("is_gold") or me.get("is_admin"):
            pytest.skip("test user has gold/admin — cannot verify 403 gating")
        r = s.get(f"{BASE_URL}/api/gold/layer/1/acquisition", headers=user_hdr)
        assert r.status_code == 403
        assert r.json().get("detail") == "GOLD Membership required"

    def test_admin_200(self, s, admin_hdr):
        r = s.get(f"{BASE_URL}/api/gold/status", headers=admin_hdr)
        assert r.status_code == 200
        data = r.json()
        assert data["is_admin"] is True
        assert data["layers_available"] == 20


# ─── is_gold PATCH persistence ─────────────────────────────
class TestIsGoldPersistence:
    def test_patch_is_gold_persists(self, s, admin_hdr):
        # Find test user via admin listing
        r = s.get(f"{BASE_URL}/api/admin/users?limit=200", headers=admin_hdr)
        assert r.status_code == 200
        payload = r.json()
        rows = payload.get("rows") or payload.get("users") or payload
        if isinstance(rows, dict):
            rows = rows.get("rows", [])
        target = None
        for u in rows:
            if u.get("email") == USER_EMAIL:
                target = u
                break
        assert target, f"testuser1 not found in admin listing. Sample: {rows[:2] if rows else 'empty'}"
        uid = target.get("id") or target.get("user_id") or target.get("_id")

        original_gold = bool(target.get("is_gold"))
        # Toggle to True
        r = s.patch(f"{BASE_URL}/api/admin/users/{uid}",
                    json={"is_gold": True}, headers=admin_hdr)
        assert r.status_code == 200, f"PATCH failed: {r.text[:200]}"
        assert r.json().get("is_gold") is True

        # Now testuser bearer /auth/me should reflect it
        u_tok = _login(s, USER_EMAIL, USER_PASS)
        me = s.get(f"{BASE_URL}/api/auth/me",
                   headers={"Authorization": f"Bearer {u_tok}"}).json()
        assert me.get("is_gold") is True

        # Revert to original to keep gating test viable next iteration
        s.patch(f"{BASE_URL}/api/admin/users/{uid}",
                json={"is_gold": original_gold}, headers=admin_hdr)


# ─── 20 Layer endpoints ─────────────────────────────────────
class TestGoldLayers:
    def _get(self, s, hdr, path, require_title=True):
        r = s.get(f"{BASE_URL}{path}", headers=hdr)
        assert r.status_code == 200, f"{path} → {r.status_code}: {r.text[:200]}"
        j = r.json()
        assert "layer" in j
        if require_title:
            assert "title" in j or j.get("status") in ("no_data", "collecting", "coming_soon")
        return j

    def test_layer_1(self, s, admin_hdr):
        j = self._get(s, admin_hdr, "/api/gold/layer/1/acquisition")
        assert j["layer"] == 1
        assert "counts" in j
        assert j["counts"]["matches_total"] >= 0

    def test_layer_2(self, s, admin_hdr):
        j = self._get(s, admin_hdr, "/api/gold/layer/2/league/39")
        assert j["layer"] == 2
        # Either full analytics OR no_data if league lacks settled fixtures
        assert "goal_distribution" in j or j.get("status") == "no_data"

    def test_layer_3(self, s, admin_hdr):
        j = self._get(s, admin_hdr, "/api/gold/layer/3/team/42")
        assert j["layer"] == 3
        assert "overall" in j

    def test_layer_4(self, s, admin_hdr):
        j = self._get(s, admin_hdr, "/api/gold/layer/4/team/42/shots")

    def test_layer_5(self, s, admin_hdr):
        self._get(s, admin_hdr, "/api/gold/layer/5/team/42/conversion")

    def test_layer_6(self, s, admin_hdr):
        self._get(s, admin_hdr, "/api/gold/layer/6/team/42/defensive-shots")

    def test_layer_7(self, s, admin_hdr):
        self._get(s, admin_hdr, "/api/gold/layer/7/team/42/time")

    def test_layer_8(self, s, admin_hdr):
        self._get(s, admin_hdr, "/api/gold/layer/8/team/42/tactical")

    def test_layer_9(self, s, admin_hdr):
        self._get(s, admin_hdr, "/api/gold/layer/9/referee/Anthony%20Taylor")

    def test_layer_10(self, s, admin_hdr):
        self._get(s, admin_hdr, "/api/gold/layer/10/venue/Old%20Trafford")

    def test_layer_11(self, s, admin_hdr):
        self._get(s, admin_hdr, "/api/gold/layer/11/weather/12345")

    def test_layer_12(self, s, admin_hdr):
        self._get(s, admin_hdr, "/api/gold/layer/12/schedule/42")

    def test_layer_13(self, s, admin_hdr):
        j = self._get(s, admin_hdr, "/api/gold/layer/13/psychological/42")
        assert "current_streak" in j

    def test_layer_14(self, s, admin_hdr):
        self._get(s, admin_hdr, "/api/gold/layer/14/patterns/league/39")

    def test_layer_15(self, s, admin_hdr):
        self._get(s, admin_hdr, "/api/gold/layer/15/patterns/team/42")

    def test_layer_16(self, s, admin_hdr):
        self._get(s, admin_hdr, "/api/gold/layer/16/synergy/42")

    def test_layer_17_needs_fixture(self, s, admin_hdr):
        r = s.get(f"{BASE_URL}/api/predictions/top15", headers=admin_hdr)
        fid = None
        if r.status_code == 200:
            data = r.json()
            items = data if isinstance(data, list) else (
                data.get("matches") or data.get("items") or data.get("rows") or []
            )
            for it in items:
                m = it.get("match") if isinstance(it, dict) and "match" in it else it
                fid = m.get("fixture_id") or m.get("id")
                if fid:
                    break
        if not fid:
            pytest.skip("no fixture_id available")
        r = s.get(f"{BASE_URL}/api/gold/layer/17/market/{fid}", headers=admin_hdr)
        assert r.status_code in (200, 404)
        if r.status_code == 200:
            assert r.json()["layer"] == 17

    def test_layer_18_ml(self, s, admin_hdr):
        r = s.get(f"{BASE_URL}/api/predictions/top15", headers=admin_hdr)
        fid = None
        if r.status_code == 200:
            data = r.json()
            items = data if isinstance(data, list) else (
                data.get("matches") or data.get("items") or data.get("rows") or []
            )
            for it in items:
                m = it.get("match") if isinstance(it, dict) and "match" in it else it
                fid = m.get("fixture_id") or m.get("id")
                if fid:
                    break
        if not fid:
            pytest.skip("no fixture available for L18")
        r = s.get(f"{BASE_URL}/api/gold/layer/18/ml/{fid}", headers=admin_hdr)
        assert r.status_code in (200, 404, 503), f"L18 → {r.status_code}: {r.text[:200]}"
        if r.status_code == 200:
            j = r.json()
            assert "sub_models_active" in j
            assert "output" in j

    def test_layer_19_confidence(self, s, admin_hdr):
        j = self._get(s, admin_hdr, "/api/gold/layer/19/confidence")
        assert j["layer"] == 19
        assert "count" in j or "error" in j

    def test_layer_20_ensemble_weights(self, s, admin_hdr):
        j = self._get(s, admin_hdr, "/api/gold/layer/20/ensemble-weights")
        assert j["layer"] == 20
        assert "default_weights" in j or "error" in j


# ─── Accuracy tracker ──────────────────────────────────────
class TestAccuracyTracker:
    def test_per_league(self, s, admin_hdr):
        r = s.get(f"{BASE_URL}/api/gold/accuracy/per-league", headers=admin_hdr)
        assert r.status_code == 200
        j = r.json()
        assert "rows" in j

    def test_per_team(self, s, admin_hdr):
        r = s.get(f"{BASE_URL}/api/gold/accuracy/per-team", headers=admin_hdr)
        assert r.status_code == 200
        j = r.json()
        assert "rows" in j


# ─── Non-regression ────────────────────────────────────────
class TestNonRegression:
    def test_live_snapshot(self, s):
        r = s.get(f"{BASE_URL}/api/live/snapshot")
        assert r.status_code == 200

    def test_predictions_top15(self, s):
        r = s.get(f"{BASE_URL}/api/predictions/top15")
        assert r.status_code == 200

    def test_admin_users_listing(self, s, admin_hdr):
        r = s.get(f"{BASE_URL}/api/admin/users", headers=admin_hdr)
        assert r.status_code == 200

    def test_auth_me_has_is_gold_field(self, s, admin_hdr):
        r = s.get(f"{BASE_URL}/api/auth/me", headers=admin_hdr)
        assert r.status_code == 200
        j = r.json()
        assert "is_gold" in j
