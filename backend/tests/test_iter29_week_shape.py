"""Iter 29 — Halftime betslip week (predictions_available + fixtures_scheduled),
BTTS uniformity regression, WhatsApp + admin regression.

Run:
    pytest /app/backend/tests/test_iter29_week_shape.py -v \
      --junitxml=/app/test_reports/pytest/iter29_results.xml
"""
import os
import requests
import pytest
from dotenv import load_dotenv

load_dotenv("/app/frontend/.env")
_url = os.environ.get("REACT_APP_BACKEND_URL")
assert _url, "REACT_APP_BACKEND_URL not set"
BASE_URL = _url.rstrip("/")
API = f"{BASE_URL}/api"
ADMIN = ("admin@ndakubet.com", "adminpass123")
USER = ("testuser1@ndakubet.com", "strongpass123")


# ---------- helpers ----------
def _login(email, password):
    r = requests.post(f"{API}/auth/login", json={"email": email, "password": password}, timeout=30)
    assert r.status_code == 200, f"login failed: {r.status_code} {r.text}"
    return r.json()["access_token"]


@pytest.fixture(scope="module")
def admin_token():
    return _login(*ADMIN)


@pytest.fixture(scope="module")
def user_token():
    return _login(*USER)


# ---------- Halftime week — NEW shape ----------
class TestHalftimeWeekShape:
    def test_week_returns_7_days_with_new_fields(self):
        r = requests.get(f"{API}/halftime-betslip/week", params={"days": 7}, timeout=180)
        assert r.status_code == 200, r.text
        body = r.json()
        assert "days" in body and "today" in body
        days = body["days"]
        assert isinstance(days, list)
        assert len(days) == 7, f"expected 7 days, got {len(days)}"

        # Each day must include the NEW fields predictions_available + fixtures_scheduled
        required_keys = {"date", "n_picks", "summary", "settled",
                         "predictions_available", "fixtures_scheduled"}
        for i, d in enumerate(days):
            missing = required_keys - set(d.keys())
            assert not missing, f"day[{i}] {d.get('date')} missing keys: {missing}"
            assert isinstance(d["predictions_available"], bool), \
                f"day[{i}] predictions_available not bool: {type(d['predictions_available'])}"
            assert isinstance(d["fixtures_scheduled"], int), \
                f"day[{i}] fixtures_scheduled not int: {type(d['fixtures_scheduled'])}"
            assert d["fixtures_scheduled"] >= 0
            assert isinstance(d["n_picks"], int) and d["n_picks"] >= 0

    def test_today_has_predictions_available_true(self):
        r = requests.get(f"{API}/halftime-betslip/week", params={"days": 7}, timeout=60)
        assert r.status_code == 200
        body = r.json()
        today = body["today"]
        today_doc = next((d for d in body["days"] if d["date"] == today), None)
        assert today_doc is not None, f"today {today} not in days[]"
        assert today_doc["predictions_available"] is True, \
            f"today should have predictions_available=true: {today_doc}"
        assert today_doc["fixtures_scheduled"] > 0, \
            f"today should have fixtures_scheduled>0: {today_doc}"

    def test_far_future_day_has_int_fixtures_scheduled(self):
        r = requests.get(f"{API}/halftime-betslip/week", params={"days": 7}, timeout=60)
        assert r.status_code == 200
        days = r.json()["days"]
        far = days[-1]  # today + 6
        assert isinstance(far["fixtures_scheduled"], int)
        assert isinstance(far["predictions_available"], bool)
        # 0 is acceptable for days too far out — just must be a valid doc, no error


# ---------- BTTS uniformity regression ----------
class TestBttsUniformity:
    def test_btts_not_uniform_in_top15(self):
        r = requests.get(f"{API}/predictions/top15", params={"day": "today"}, timeout=60)
        assert r.status_code == 200, r.text
        body = r.json()
        items = body if isinstance(body, list) else body.get("predictions") or body.get("items") or []
        assert items, f"no predictions returned: {body}"

        btts_picks, btts_confs = [], []
        for p in items:
            for tp in (p.get("top_predictions") or []):
                mt = str(tp.get("market_type", "")).upper()
                if "BTTS" in mt:  # matches 'HT BTTS' and any plain 'BTTS'
                    pick = tp.get("prediction")
                    conf = tp.get("confidence")
                    if pick is not None:
                        btts_picks.append(str(pick).strip().lower())
                    if conf is not None:
                        try:
                            btts_confs.append(round(float(conf), 4))
                        except (TypeError, ValueError):
                            pass

        assert btts_picks, f"no BTTS picks parsed from {len(items)} items"
        normalized = {("yes" if v in ("yes", "true", "1") else "no" if v in ("no", "false", "0") else v)
                      for v in btts_picks}
        assert "yes" in normalized and "no" in normalized, \
            f"BTTS uniform — only {normalized} appears across {len(btts_picks)} picks"
        unique_confs = set(btts_confs)
        assert len(unique_confs) >= 3, \
            f"BTTS confidences not diverse — {len(unique_confs)} unique: {sorted(unique_confs)[:10]}"


# ---------- WhatsApp + admin regression ----------
class TestWhatsAppRegression:
    TEST_PHONE = "+254712345678"

    def test_subscribe_bad_phone_400(self):
        r = requests.post(f"{API}/whatsapp/subscribe", json={"phone": "notaphone"}, timeout=15)
        assert r.status_code == 400, f"expected 400 got {r.status_code} {r.text}"

    def test_subscribe_good_phone_then_unsubscribe(self):
        r = requests.post(f"{API}/whatsapp/subscribe", json={"phone": self.TEST_PHONE}, timeout=15)
        assert r.status_code == 200, r.text
        body = r.json()
        assert body.get("active") is True
        assert body.get("phone") == self.TEST_PHONE

        r2 = requests.post(f"{API}/whatsapp/unsubscribe", json={"phone": self.TEST_PHONE}, timeout=15)
        assert r2.status_code == 200, r2.text
        body2 = r2.json()
        assert body2.get("active") is False

    def test_admin_subscribers_requires_auth(self):
        r = requests.get(f"{API}/admin/whatsapp/subscribers", timeout=15)
        assert r.status_code == 401, f"expected 401 got {r.status_code}"

    def test_admin_subscribers_with_admin_200(self, admin_token):
        r = requests.get(f"{API}/admin/whatsapp/subscribers",
                         headers={"Authorization": f"Bearer {admin_token}"}, timeout=15)
        assert r.status_code == 200, r.text
        body = r.json()
        assert "subscribers" in body or isinstance(body, list)

    def test_admin_broadcast_with_admin_200(self, admin_token):
        r = requests.post(f"{API}/admin/whatsapp/broadcast",
                          headers={"Authorization": f"Bearer {admin_token}"},
                          json={"message": "TEST_iter29 ping (ignore)"}, timeout=30)
        assert r.status_code == 200, r.text


# ---------- Halftime today (regression) ----------
class TestHalftimeToday:
    def test_today_default(self):
        r = requests.get(f"{API}/halftime-betslip/today", timeout=60)
        assert r.status_code == 200, r.text
        body = r.json()
        assert "date" in body
        assert "picks" in body or "items" in body or "predictions" in body or "n_picks" in body

    def test_today_future_date_returns_valid_doc(self):
        from datetime import datetime, timedelta, timezone
        future = (datetime.now(timezone.utc) + timedelta(days=5)).strftime("%Y-%m-%d")
        r = requests.get(f"{API}/halftime-betslip/today", params={"date": future}, timeout=60)
        assert r.status_code == 200, f"future date {future} returned {r.status_code}: {r.text}"
        body = r.json()
        assert "date" in body
