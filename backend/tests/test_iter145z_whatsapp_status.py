"""Iter 145z — POST /api/whatsapp/status + regression on iter-31 WhatsApp/halftime endpoints."""
import os
import time
import pytest
import requests

BASE_URL = os.environ.get("REACT_APP_BACKEND_URL", "https://match-analyzer-pro-30.preview.emergentagent.com").rstrip("/")
API = f"{BASE_URL}/api"

ADMIN_EMAIL = "admin@ndakubet.com"
ADMIN_PASS = "adminpass123"
USER_EMAIL = "testuser1@ndakubet.com"
USER_PASS = "strongpass123"

TEST_PHONE = "+254700099912"  # flow phone
UNKNOWN_PHONE = "+255700000099"


# ---------- fixtures ----------
@pytest.fixture(scope="session")
def session():
    s = requests.Session()
    s.headers.update({"Content-Type": "application/json"})
    return s


def _login(s, email, pwd):
    r = s.post(f"{API}/auth/login", json={"email": email, "password": pwd}, timeout=15)
    assert r.status_code == 200, f"login failed: {r.status_code} {r.text}"
    return r.json().get("token") or r.json().get("access_token")


@pytest.fixture(scope="session")
def admin_token(session):
    return _login(session, ADMIN_EMAIL, ADMIN_PASS)


@pytest.fixture(scope="session")
def user_token(session):
    return _login(session, USER_EMAIL, USER_PASS)


def _cleanup(s, phone):
    try:
        s.post(f"{API}/whatsapp/unsubscribe", json={"phone": phone}, timeout=10)
    except Exception:
        pass


# ---------- POST /whatsapp/status validation ----------
class TestWhatsappStatusValidation:
    def test_status_bad_phone_returns_400(self, session):
        r = session.post(f"{API}/whatsapp/status", json={"phone": "bogus"}, timeout=15)
        assert r.status_code == 400, f"expected 400 got {r.status_code} {r.text}"
        body = r.json()
        detail = body.get("detail", "")
        assert detail.startswith("Phone must be in E.164 format"), f"unexpected detail: {detail!r}"

    def test_status_unknown_phone_returns_default_doc(self, session):
        r = session.post(f"{API}/whatsapp/status", json={"phone": UNKNOWN_PHONE}, timeout=15)
        assert r.status_code == 200, f"got {r.status_code} {r.text}"
        body = r.json()
        assert body["phone"] == UNKNOWN_PHONE
        assert body["subscribed"] is False
        assert body["active"] is False
        assert body["subscribed_at"] is None
        assert body["last_broadcast_at"] is None


# ---------- subscribe → status → unsubscribe → status → resubscribe → status ----------
class TestWhatsappStatusFlow:
    def test_subscribe_status_unsubscribe_status_resub(self, session):
        # ensure clean
        _cleanup(session, TEST_PHONE)

        # subscribe
        r = session.post(f"{API}/whatsapp/subscribe", json={"phone": TEST_PHONE}, timeout=15)
        assert r.status_code == 200, r.text

        # status → subscribed, active
        r = session.post(f"{API}/whatsapp/status", json={"phone": TEST_PHONE}, timeout=15)
        assert r.status_code == 200
        b = r.json()
        assert b["phone"] == TEST_PHONE
        assert b["subscribed"] is True
        assert b["active"] is True
        assert b["subscribed_at"] is not None and isinstance(b["subscribed_at"], str)
        assert b["last_broadcast_at"] is None

        # unsubscribe
        r = session.post(f"{API}/whatsapp/unsubscribe", json={"phone": TEST_PHONE}, timeout=15)
        assert r.status_code == 200, r.text

        # status → subscribed True, active False
        r = session.post(f"{API}/whatsapp/status", json={"phone": TEST_PHONE}, timeout=15)
        assert r.status_code == 200
        b = r.json()
        assert b["subscribed"] is True
        assert b["active"] is False

        # re-subscribe
        r = session.post(f"{API}/whatsapp/subscribe", json={"phone": TEST_PHONE}, timeout=15)
        assert r.status_code == 200

        # status → active again
        r = session.post(f"{API}/whatsapp/status", json={"phone": TEST_PHONE}, timeout=15)
        assert r.status_code == 200
        b = r.json()
        assert b["subscribed"] is True
        assert b["active"] is True

        # cleanup
        _cleanup(session, TEST_PHONE)


# ---------- broadcast stamps last_broadcast_at ----------
class TestWhatsappBroadcastStamps:
    def test_broadcast_stamps_last_broadcast_at(self, session, admin_token):
        _cleanup(session, TEST_PHONE)
        # subscribe
        r = session.post(f"{API}/whatsapp/subscribe", json={"phone": TEST_PHONE}, timeout=15)
        assert r.status_code == 200

        # broadcast as admin
        headers = {"Authorization": f"Bearer {admin_token}"}
        r = session.post(f"{API}/admin/whatsapp/broadcast", json={}, headers=headers, timeout=60)
        # Broadcast endpoint should respond 200 regardless of Twilio success counts
        assert r.status_code == 200, f"broadcast got {r.status_code} {r.text}"
        bres = r.json()
        # may have keys like sent / failed / recipients
        print(f"broadcast result: {bres}")

        # small wait for any async stamping to settle (broadcast loop is awaited synchronously)
        time.sleep(1.0)

        r = session.post(f"{API}/whatsapp/status", json={"phone": TEST_PHONE}, timeout=15)
        assert r.status_code == 200
        b = r.json()
        # Twilio may fail for sandbox numbers — acceptable per spec
        if b.get("last_broadcast_at") is None:
            pytest.skip(f"Twilio sandbox did not deliver to {TEST_PHONE}; last_broadcast_at stayed null (acceptable). broadcast={bres}")
        assert isinstance(b["last_broadcast_at"], str)
        # cleanup
        _cleanup(session, TEST_PHONE)


# ---------- regression: iter-31 endpoints ----------
class TestIter31Regression:
    def test_subscribe_bad_phone_400(self, session):
        r = session.post(f"{API}/whatsapp/subscribe", json={"phone": "nope"}, timeout=15)
        assert r.status_code == 400

    def test_subscribe_good_phone_200(self, session):
        ph = "+254700099991"
        _cleanup(session, ph)
        r = session.post(f"{API}/whatsapp/subscribe", json={"phone": ph}, timeout=15)
        assert r.status_code == 200
        _cleanup(session, ph)

    def test_admin_subscribers_rbac(self, session, admin_token, user_token):
        # anon
        r = session.get(f"{API}/admin/whatsapp/subscribers", timeout=15)
        assert r.status_code in (401, 403), r.text
        # regular user
        r = session.get(
            f"{API}/admin/whatsapp/subscribers",
            headers={"Authorization": f"Bearer {user_token}"},
            timeout=15,
        )
        assert r.status_code == 403
        # admin
        r = session.get(
            f"{API}/admin/whatsapp/subscribers",
            headers={"Authorization": f"Bearer {admin_token}"},
            timeout=15,
        )
        assert r.status_code == 200
        b = r.json()
        assert "subscribers" in b and "count" in b

    def test_admin_broadcast_rbac(self, session, user_token):
        r = session.post(f"{API}/admin/whatsapp/broadcast", json={}, timeout=15)
        assert r.status_code in (401, 403)
        r = session.post(
            f"{API}/admin/whatsapp/broadcast",
            json={},
            headers={"Authorization": f"Bearer {user_token}"},
            timeout=15,
        )
        assert r.status_code == 403

    def test_admin_fixtures_refresh_today_rbac(self, session, user_token):
        r = session.post(f"{API}/admin/fixtures/refresh-today", json={}, timeout=15)
        assert r.status_code in (401, 403)
        r = session.post(
            f"{API}/admin/fixtures/refresh-today",
            json={},
            headers={"Authorization": f"Bearer {user_token}"},
            timeout=15,
        )
        assert r.status_code == 403

    def test_halftime_betslip_today_200(self, session):
        r = session.get(f"{API}/halftime-betslip/today", timeout=20)
        assert r.status_code == 200
        b = r.json()
        assert isinstance(b, dict)

    def test_halftime_betslip_week_200(self, session):
        r = session.get(f"{API}/halftime-betslip/week?days=7", timeout=30)
        assert r.status_code == 200
        b = r.json()
        # accept dict {"days":[...]} or list
        assert b is not None
