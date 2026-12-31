# Billing / Stripe membership API regression tests (billing OFF state)
import os
import pytest
import requests
from dotenv import dotenv_values

_ENV = dotenv_values("/app/backend/.env")
_FE = dotenv_values("/app/frontend/.env")
BASE_URL = (os.environ.get("REACT_APP_BACKEND_URL") or _FE.get("REACT_APP_BACKEND_URL")).rstrip("/")
U1 = ("testuser1@ndakubet.com", os.environ.get("TESTUSER1_PASSWORD") or _ENV.get("TESTUSER1_PASSWORD"))
ADM = ("admin@ndakubet.com", os.environ.get("ADMIN_PASSWORD") or _ENV.get("ADMIN_PASSWORD"))


def _login(creds):
    r = requests.post(f"{BASE_URL}/api/auth/login", json={"email": creds[0], "password": creds[1]}, timeout=90)
    if r.status_code != 200:
        pytest.skip(f"login failed {creds[0]}: {r.status_code}")
    d = r.json()
    tok = d.get("access_token") or d.get("token")
    s = requests.Session()
    s.headers.update({"Authorization": f"Bearer {tok}"})
    return s


@pytest.fixture(scope="module")
def user_s():
    return _login(U1)


@pytest.fixture(scope="module")
def admin_s():
    return _login(ADM)


# Public endpoints
class TestPublic:
    def test_plans(self):
        r = requests.get(f"{BASE_URL}/api/billing/plans", timeout=90)
        assert r.status_code == 200
        d = r.json()
        assert d["billing_enabled"] is False
        assert [p["tier"] for p in d["plans"]] == ["basic", "plus", "pro", "gold", "elite"]
        amounts = {p["tier"]: p["amount"] for p in d["plans"]}
        assert amounts == {"basic": 900, "plus": 1900, "pro": 3900, "gold": 6900, "elite": 14900}
        assert d["trial_days"] == 5 and d["period_days"] == 30
        assert all("lookup_key" not in p for p in d["plans"])
        assert next(p for p in d["plans"] if p["tier"] == "pro").get("recommended") is True

    def test_featured_match(self):
        r = requests.get(f"{BASE_URL}/api/public/featured-match", timeout=90)
        assert r.status_code == 200
        m = r.json()["match"]
        if m:
            assert m["home"] and m["away"]
            assert "logo" not in str(m).lower()

    def test_status_unknown_session(self):
        r = requests.get(f"{BASE_URL}/api/billing/status/cs_test_unknown", timeout=90)
        assert r.status_code == 404

    def test_webhook_forged(self):
        r = requests.post(f"{BASE_URL}/api/stripe/webhook", data='{"id":"evt_fake_123","type":"charge.refunded"}',
                          headers={"Stripe-Signature": "t=1,v1=deadbeef", "Content-Type": "application/json"}, timeout=90)
        assert r.status_code == 400

    def test_webhook_garbage(self):
        r = requests.post(f"{BASE_URL}/api/stripe/webhook", data="not json", timeout=90)
        assert r.status_code == 400

    def test_checkout_requires_auth(self):
        r = requests.post(f"{BASE_URL}/api/billing/checkout", json={"tier": "pro", "origin_url": BASE_URL}, timeout=90)
        assert r.status_code in (401, 403)


# Signed-in non-admin
class TestUser:
    def test_checkout_blocked(self, user_s):
        r = user_s.post(f"{BASE_URL}/api/billing/checkout", json={"tier": "pro", "origin_url": BASE_URL}, timeout=90)
        assert r.status_code == 409
        assert "launched" in r.json()["detail"]

    def test_change_plan_blocked(self, user_s):
        r = user_s.post(f"{BASE_URL}/api/billing/change-plan", json={"tier": "gold"}, timeout=90)
        assert r.status_code == 409

    def test_admin_endpoints_forbidden(self, user_s):
        for path in ("/api/billing/admin/members", "/api/billing/admin/elite"):
            assert user_s.get(f"{BASE_URL}{path}", timeout=90).status_code == 403
        r = user_s.post(f"{BASE_URL}/api/billing/admin/refund", json={"user_id": "x"}, timeout=90)
        assert r.status_code == 403

    def test_me_refunded(self, user_s):
        r = user_s.get(f"{BASE_URL}/api/billing/me", timeout=90)
        assert r.status_code == 200
        d = r.json()
        assert d["billing_enabled"] is False
        assert d["subscription"]["status"] == "refunded"
        assert d["trial_available"] is False

    def test_invoices(self, user_s):
        r = user_s.get(f"{BASE_URL}/api/billing/invoices", timeout=60)
        assert r.status_code == 200
        inv = r.json()["invoices"]
        paid = sorted(i["amount_paid"] for i in inv if i["status"] == "paid")
        assert paid == [0, 3900], inv
        assert "sk_" not in r.text and "whsec_" not in r.text

    def test_auth_me_still_valid(self, user_s):
        assert user_s.get(f"{BASE_URL}/api/auth/me", timeout=90).status_code == 200


# Admin
class TestAdmin:
    def test_bad_origin(self, admin_s):
        r = admin_s.post(f"{BASE_URL}/api/billing/checkout", json={"tier": "pro", "origin_url": "https://evil.example.com"}, timeout=90)
        assert r.status_code == 400

    def test_bad_scheme(self, admin_s):
        r = admin_s.post(f"{BASE_URL}/api/billing/checkout", json={"tier": "pro", "origin_url": "javascript:alert(1)"}, timeout=90)
        assert r.status_code == 400

    def test_unknown_tier(self, admin_s):
        r = admin_s.post(f"{BASE_URL}/api/billing/checkout", json={"tier": "platinum", "origin_url": BASE_URL}, timeout=90)
        assert r.status_code == 400

    def test_basic_without_terms(self, admin_s):
        me = admin_s.get(f"{BASE_URL}/api/billing/me", timeout=90).json()
        if not me["trial_available"]:
            pytest.skip("admin trial already used")
        r = admin_s.post(f"{BASE_URL}/api/billing/checkout", json={"tier": "basic", "origin_url": BASE_URL, "accept_terms": False}, timeout=60)
        assert r.status_code == 400
        assert "trial terms" in r.json()["detail"]

    def test_elite_checkout_needs_quote(self, admin_s):
        me = admin_s.get(f"{BASE_URL}/api/billing/me", timeout=90).json()
        if (me.get("elite_application") or {}).get("status") == "approved":
            pytest.skip("admin already approved")
        r = admin_s.post(f"{BASE_URL}/api/billing/checkout", json={"tier": "elite", "origin_url": BASE_URL}, timeout=60)
        assert r.status_code == 409

    def test_members(self, admin_s):
        r = admin_s.get(f"{BASE_URL}/api/billing/admin/members", timeout=90)
        assert r.status_code == 200
        d = r.json()
        assert d["billing_enabled"] is False
        row = next((m for m in d["members"] if m.get("email") == U1[0]), None)
        assert row and row["status"] == "refunded"
        assert "_id" not in row

    def test_me_admin(self, admin_s):
        d = admin_s.get(f"{BASE_URL}/api/billing/me", timeout=90).json()
        assert d["tier"] == "elite" and d["source"] == "admin"

    def test_approve_price_below_min(self, admin_s):
        r = admin_s.post(f"{BASE_URL}/api/billing/admin/elite/nonexistent/approve", json={"price_cents": 100}, timeout=90)
        assert r.status_code == 422

    def test_reject_nonexistent(self, admin_s):
        r = admin_s.post(f"{BASE_URL}/api/billing/admin/elite/nonexistent/reject", timeout=90)
        assert r.status_code == 409


# Iter 74 fixes: elite apply blocked while billing off; status route returns only 3 fields
class TestIter74:
    def test_elite_apply_blocked_for_user(self, user_s):
        r = user_s.post(f"{BASE_URL}/api/billing/elite/apply", json={"message": "TEST_ iter74 should be blocked"}, timeout=90)
        assert r.status_code == 409, r.text
        assert "launch" in r.text.lower() or "soon" in r.text.lower()

    def test_status_fields_only(self):
        from pymongo import MongoClient
        db = MongoClient(_ENV["MONGO_URL"])[_ENV["DB_NAME"]]
        rec = db.payment_transactions.find_one({}, {"_id": 0, "session_id": 1}, sort=[("created_at", -1)])
        if not rec:
            pytest.skip("no payment_transactions")
        r = requests.get(f"{BASE_URL}/api/billing/status/{rec['session_id']}", timeout=90)
        assert r.status_code == 200
        assert set(r.json().keys()) == {"session_id", "status", "payment_status"}
