"""Backend tests: /api/auth/* and /api/betway/* plus regression sanity checks."""
import os
import time
import uuid
import pytest
import requests

BASE_URL = os.environ.get("REACT_APP_BACKEND_URL", "https://match-analyzer-pro-30.preview.emergentagent.com").rstrip("/")
API = f"{BASE_URL}/api"

EXISTING_EMAIL = "testuser1@ndakubet.com"
EXISTING_PASSWORD = "strongpass123"


@pytest.fixture(scope="session")
def session():
    s = requests.Session()
    s.headers.update({"Content-Type": "application/json"})
    return s


@pytest.fixture(scope="session")
def fresh_user(session):
    email = f"TEST_{uuid.uuid4().hex[:10]}@ndakubet.com"
    password = "strongpass123"
    r = session.post(f"{API}/auth/register", json={"email": email, "password": password}, timeout=20)
    assert r.status_code == 200, f"register failed: {r.status_code} {r.text}"
    data = r.json()
    assert "access_token" in data and "user" in data
    return {"email": email, "password": password, "token": data["access_token"], "user": data["user"]}


def _auth_headers(token):
    return {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}


# ---------- AUTH -----------------------------------------------------------

class TestAuth:
    def test_register_success(self, fresh_user):
        u = fresh_user["user"]
        assert u["email"] == fresh_user["email"].lower()
        assert u["has_betway_account"] is False
        assert "id" in u and "created_at" in u
        assert "_id" not in u
        # No password-related fields leaked
        for k in ("password", "password_hash"):
            assert k not in u

    def test_register_lowercases_email(self, session):
        local = f"TEST_{uuid.uuid4().hex[:8]}"
        mixed = f"MiXeD_{local}@NDakubet.com"
        r = session.post(f"{API}/auth/register", json={"email": mixed, "password": "strongpass123"}, timeout=20)
        assert r.status_code == 200
        assert r.json()["user"]["email"] == mixed.lower()

    def test_register_short_password_rejected(self, session):
        email = f"TEST_short_{uuid.uuid4().hex[:6]}@ndakubet.com"
        r = session.post(f"{API}/auth/register", json={"email": email, "password": "short"}, timeout=20)
        assert r.status_code == 422  # pydantic validation

    def test_register_duplicate_email(self, session, fresh_user):
        r = session.post(f"{API}/auth/register",
                         json={"email": fresh_user["email"], "password": "strongpass123"}, timeout=20)
        assert r.status_code == 400
        assert "already registered" in r.text.lower()

    def test_login_success(self, session):
        r = session.post(f"{API}/auth/login",
                         json={"email": EXISTING_EMAIL, "password": EXISTING_PASSWORD}, timeout=20)
        assert r.status_code == 200, r.text
        data = r.json()
        assert "access_token" in data
        assert data["user"]["email"] == EXISTING_EMAIL
        assert "_id" not in data["user"]

    def test_login_wrong_password(self, session):
        r = session.post(f"{API}/auth/login",
                         json={"email": EXISTING_EMAIL, "password": "WRONG_wrong_wrong"}, timeout=60)
        assert r.status_code == 401
        assert "invalid" in r.text.lower()

    def test_me_with_token(self, session, fresh_user):
        r = session.get(f"{API}/auth/me", headers=_auth_headers(fresh_user["token"]), timeout=60)
        assert r.status_code == 200
        u = r.json()
        assert u["email"] == fresh_user["email"].lower()
        assert "_id" not in u
        assert "password_hash" not in u

    def test_me_without_token(self, session):
        r = session.get(f"{API}/auth/me", timeout=20)
        assert r.status_code in (401, 403)

    def test_me_invalid_token(self, session):
        r = session.get(f"{API}/auth/me",
                        headers={"Authorization": "Bearer not.a.real.token"}, timeout=20)
        assert r.status_code == 401


# ---------- BETWAY ACCOUNT -------------------------------------------------

class TestBetwayAccount:
    def test_fresh_user_no_account(self, session, fresh_user):
        r = session.get(f"{API}/betway/account", headers=_auth_headers(fresh_user["token"]), timeout=20)
        assert r.status_code == 200
        assert r.json() == {"linked": False}

    def test_save_account_masks_username(self, session, fresh_user):
        r = session.post(f"{API}/betway/account",
                         headers=_auth_headers(fresh_user["token"]),
                         json={"username": "mybetway_user", "password": "betwaypass"}, timeout=20)
        assert r.status_code == 200, r.text
        data = r.json()
        assert data["linked"] is True
        masked = data["username_masked"]
        # Should be first + stars + last (e.g. 'm***********r')
        assert masked.startswith("m") and masked.endswith("r")
        assert "*" in masked
        assert "mybetway_user" not in masked

    def test_get_account_linked(self, session, fresh_user):
        r = session.get(f"{API}/betway/account", headers=_auth_headers(fresh_user["token"]), timeout=20)
        assert r.status_code == 200
        data = r.json()
        assert data["linked"] is True
        assert "username_masked" in data
        assert "updated_at" in data
        assert "_id" not in data
        # Plain password/username must not leak
        assert "password" not in data
        assert "enc_password" not in data

    def test_me_reports_has_betway_true(self, session, fresh_user):
        r = session.get(f"{API}/auth/me", headers=_auth_headers(fresh_user["token"]), timeout=20)
        assert r.status_code == 200
        assert r.json()["has_betway_account"] is True

    def test_delete_account(self, session, fresh_user):
        r = session.delete(f"{API}/betway/account", headers=_auth_headers(fresh_user["token"]), timeout=20)
        assert r.status_code == 200
        assert r.json().get("deleted") is True
        r2 = session.get(f"{API}/betway/account", headers=_auth_headers(fresh_user["token"]), timeout=20)
        assert r2.json() == {"linked": False}


# ---------- BETWAY PARLAY --------------------------------------------------

class TestBetwayParlay:
    @pytest.fixture(scope="class")
    def linked_user(self, session):
        email = f"TEST_{uuid.uuid4().hex[:10]}@ndakubet.com"
        r = session.post(f"{API}/auth/register",
                         json={"email": email, "password": "strongpass123"}, timeout=20)
        assert r.status_code == 200
        token = r.json()["access_token"]
        session.post(f"{API}/betway/account",
                     headers=_auth_headers(token),
                     json={"username": "mybetway_user", "password": "betwaypass"}, timeout=20)
        return {"email": email, "token": token}

    def _selection(self):
        return {
            "home_team": "Arsenal",
            "away_team": "Chelsea",
            "market_label": "Match Winner",
            "pick": "Home",
            "odds": 1.80,
            "confidence": 72.0,
        }

    def test_parlay_requires_disclaimer(self, session, linked_user):
        r = session.post(f"{API}/betway/parlay",
                         headers=_auth_headers(linked_user["token"]),
                         json={"stake": 10, "bet_type": "accumulator",
                               "accepted_disclaimer": False,
                               "selections": [self._selection()]}, timeout=20)
        assert r.status_code == 400

    def test_parlay_requires_linked_account(self, session, fresh_user):
        # fresh_user had its account deleted in TestBetwayAccount
        r = session.post(f"{API}/betway/parlay",
                         headers=_auth_headers(fresh_user["token"]),
                         json={"stake": 10, "bet_type": "accumulator",
                               "accepted_disclaimer": True,
                               "selections": [self._selection()]}, timeout=20)
        assert r.status_code == 400
        assert "betway" in r.text.lower()

    def test_parlay_submit_transitions(self, session, linked_user):
        r = session.post(f"{API}/betway/parlay",
                         headers=_auth_headers(linked_user["token"]),
                         json={"stake": 10, "bet_type": "accumulator",
                               "accepted_disclaimer": True,
                               "selections": [self._selection(), {
                                   **self._selection(),
                                   "home_team": "Liverpool", "away_team": "Man United"
                               }]}, timeout=30)
        assert r.status_code == 200, r.text
        data = r.json()
        assert data["status"] == "pending"
        bet_id = data["bet_id"]

        # Poll up to ~180s for transition
        deadline = time.time() + 180
        last_status = None
        while time.time() < deadline:
            gr = session.get(f"{API}/betway/parlay/{bet_id}",
                             headers=_auth_headers(linked_user["token"]), timeout=20)
            assert gr.status_code == 200
            doc = gr.json()
            last_status = doc["status"]
            assert "_id" not in doc
            if last_status in ("placed", "failed"):
                assert doc.get("stage")
                assert doc.get("message")
                # In sandbox it likely fails; either is OK
                return
            time.sleep(5)
        pytest.fail(f"Parlay did not transition out of pending/running within 180s (last={last_status})")

    def test_list_parlays_strips_screenshot(self, session, linked_user):
        r = session.get(f"{API}/betway/parlays",
                        headers=_auth_headers(linked_user["token"]), timeout=20)
        assert r.status_code == 200
        data = r.json()
        assert "bets" in data
        assert isinstance(data["bets"], list)
        assert len(data["bets"]) >= 1
        for b in data["bets"]:
            assert "_id" not in b
            assert "screenshot_b64" not in b, "screenshot_b64 must be stripped from list"
        # Sorted newest first
        created = [b["created_at"] for b in data["bets"]]
        assert created == sorted(created, reverse=True)


# ---------- REGRESSION -----------------------------------------------------

class TestRegression:
    @pytest.mark.parametrize("path", [
        "/predictions/top15",
        "/cron/status",
        "/history/days",
        "/accuracy/track_record",
        "/live/now-playing",
    ])
    def test_existing_endpoints_ok(self, session, path):
        r = session.get(f"{API}{path}", timeout=30)
        assert r.status_code == 200, f"{path} -> {r.status_code} {r.text[:200]}"
