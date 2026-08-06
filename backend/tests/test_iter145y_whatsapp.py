"""Iter 145y — WhatsApp broadcast + Halftime Daily-25 week endpoint + RBAC + regression."""
import os
import pytest
import requests

BASE = os.environ.get("REACT_APP_BACKEND_URL")
if not BASE:
    # Load from frontend .env if not exported
    with open("/app/frontend/.env") as f:
        for line in f:
            if line.startswith("REACT_APP_BACKEND_URL="):
                BASE = line.split("=", 1)[1].strip()
                break
BASE = BASE.rstrip("/")
API = f"{BASE}/api"

ADMIN_EMAIL = "admin@ndakubet.com"
ADMIN_PASS = "adminpass123"
USER_EMAIL = "testuser1@ndakubet.com"
USER_PASS = "strongpass123"
TEST_PHONE = "+254712345678"


def _login(email, password):
    r = requests.post(f"{API}/auth/login", json={"email": email, "password": password}, timeout=15)
    assert r.status_code == 200, f"login failed for {email}: {r.status_code} {r.text}"
    body = r.json()
    tok = body.get("token") or body.get("access_token")
    assert tok, f"no token in login response: {body}"
    return tok


@pytest.fixture(scope="module")
def admin_token():
    return _login(ADMIN_EMAIL, ADMIN_PASS)


@pytest.fixture(scope="module")
def user_token():
    return _login(USER_EMAIL, USER_PASS)


# ---------- Halftime Betslip Week ----------
class TestHalftimeBetslipWeek:
    def test_week_default(self):
        r = requests.get(f"{API}/halftime-betslip/week?days=7", timeout=180)
        assert r.status_code == 200, r.text
        body = r.json()
        assert "days" in body, body
        assert "today" in body, body
        # today in YYYY-MM-DD format
        import re
        assert re.match(r"^\d{4}-\d{2}-\d{2}$", body["today"]), body["today"]
        assert isinstance(body["days"], list)
        assert len(body["days"]) == 7, f"expected 7 days, got {len(body['days'])}"
        for d in body["days"]:
            assert "date" in d
            assert "n_picks" in d
            assert "summary" in d
            assert "settled" in d
            assert re.match(r"^\d{4}-\d{2}-\d{2}$", d["date"])

    def test_week_no_auth_required(self):
        # Explicitly send no Authorization header (already none, but be explicit)
        r = requests.get(f"{API}/halftime-betslip/week", timeout=180, headers={})
        assert r.status_code == 200


# ---------- Halftime Betslip Today (regression) ----------
class TestHalftimeBetslipToday:
    def test_today_default(self):
        r = requests.get(f"{API}/halftime-betslip/today", timeout=60)
        assert r.status_code == 200, r.text
        body = r.json()
        # Should have date + picks/summary
        assert "date" in body or "picks" in body or "summary" in body, body

    def test_today_with_future_date(self):
        from datetime import datetime, timedelta, timezone
        future = (datetime.now(timezone.utc) + timedelta(days=2)).strftime("%Y-%m-%d")
        r = requests.get(f"{API}/halftime-betslip/today?date={future}", timeout=60)
        assert r.status_code == 200, r.text


# ---------- WhatsApp public endpoints ----------
class TestWhatsAppSubscribe:
    def test_subscribe_bad_phone(self):
        r = requests.post(f"{API}/whatsapp/subscribe", json={"phone": "notvalid"}, timeout=15)
        assert r.status_code == 400, r.text
        detail = r.json().get("detail", "")
        assert detail.startswith("Phone must be in E.164 format"), f"unexpected detail: {detail}"

    def test_subscribe_good_phone(self):
        r = requests.post(f"{API}/whatsapp/subscribe", json={"phone": TEST_PHONE}, timeout=15)
        assert r.status_code == 200, r.text
        body = r.json()
        assert body.get("ok") is True
        assert body.get("phone") == TEST_PHONE
        assert body.get("active") is True

    def test_unsubscribe_same_phone(self):
        r = requests.post(f"{API}/whatsapp/unsubscribe", json={"phone": TEST_PHONE}, timeout=15)
        assert r.status_code == 200, r.text
        body = r.json()
        assert body.get("ok") is True
        assert body.get("phone") == TEST_PHONE
        assert body.get("active") is False
        # matched should be present
        assert "matched" in body


# ---------- RBAC: admin subscribers list ----------
class TestAdminSubscribers:
    def test_no_auth_returns_401(self):
        r = requests.get(f"{API}/admin/whatsapp/subscribers", timeout=15)
        assert r.status_code == 401, f"expected 401, got {r.status_code}: {r.text}"

    def test_non_admin_returns_403(self, user_token):
        r = requests.get(
            f"{API}/admin/whatsapp/subscribers",
            headers={"Authorization": f"Bearer {user_token}"},
            timeout=15,
        )
        assert r.status_code == 403, f"expected 403, got {r.status_code}: {r.text}"

    def test_admin_returns_200(self, admin_token):
        r = requests.get(
            f"{API}/admin/whatsapp/subscribers",
            headers={"Authorization": f"Bearer {admin_token}"},
            timeout=15,
        )
        assert r.status_code == 200, r.text
        body = r.json()
        assert "subscribers" in body
        assert "count" in body
        assert isinstance(body["subscribers"], list)
        assert body["count"] == len(body["subscribers"])


# ---------- RBAC: admin broadcast ----------
class TestAdminBroadcast:
    def test_no_auth_returns_401(self):
        r = requests.post(f"{API}/admin/whatsapp/broadcast", timeout=30)
        assert r.status_code == 401, f"expected 401, got {r.status_code}: {r.text}"

    def test_admin_returns_200(self, admin_token):
        r = requests.post(
            f"{API}/admin/whatsapp/broadcast",
            headers={"Authorization": f"Bearer {admin_token}"},
            timeout=60,
        )
        assert r.status_code == 200, r.text
        body = r.json()
        # Shape: {sent, failed?, n_subscribers?, reason?}
        # Either has 'sent' field, or has 'reason' like 'no subscribers'
        assert ("sent" in body) or ("reason" in body), f"unexpected shape: {body}"


# ---------- Regression: existing endpoints ----------
class TestRegression:
    def test_halftime_betslip_history(self):
        r = requests.get(f"{API}/halftime-betslip/history?limit=5", timeout=15)
        assert r.status_code == 200, r.text
        body = r.json()
        assert "days" in body
        assert "count" in body

    def test_predictions_top15_tomorrow(self):
        r = requests.get(f"{API}/predictions/top15?day=tomorrow", timeout=60)
        assert r.status_code == 200, r.text

    def test_auth_login(self):
        r = requests.post(f"{API}/auth/login", json={"email": USER_EMAIL, "password": USER_PASS}, timeout=15)
        assert r.status_code == 200

    def test_auth_me(self, user_token):
        r = requests.get(f"{API}/auth/me", headers={"Authorization": f"Bearer {user_token}"}, timeout=15)
        assert r.status_code == 200
        body = r.json()
        assert body.get("email") == USER_EMAIL

    def test_live_now_playing(self):
        r = requests.get(f"{API}/live/now-playing", timeout=30)
        assert r.status_code == 200, r.text

    def test_shock_games_today(self):
        r = requests.get(f"{API}/shock-games/today", timeout=30)
        assert r.status_code == 200, r.text

    def test_halftime_by_id_smoke(self):
        # try to pick any HT id from history if available, otherwise just confirm 404 for bogus
        r = requests.get(f"{API}/halftime/000000000000000000000000", timeout=15)
        # should be 404 or 400, not 500
        assert r.status_code in (200, 400, 404), f"unexpected: {r.status_code} {r.text}"
