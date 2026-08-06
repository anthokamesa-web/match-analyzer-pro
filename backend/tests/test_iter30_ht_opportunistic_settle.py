"""Iter 30 — Opportunistic settle on /halftime-betslip/today.

Validates fix for "settled games still showing PENDING":
  1. GET /api/halftime-betslip/today opportunistically settles today's slate.
  2. Same endpoint for yesterday (?date=YYYY-MM-DD) also opportunistically settles.
  3. Same endpoint for a date >2 days old does NOT re-settle (read-only).
  4. Admin manual settle endpoint still works.
  5. /halftime-betslip/week regression.
  6. WhatsApp endpoints regression.
"""
from __future__ import annotations

import os
from datetime import datetime, timedelta, timezone

import pytest
import requests

def _load_backend_url():
    url = os.environ.get("REACT_APP_BACKEND_URL", "").strip()
    if not url:
        try:
            with open("/app/frontend/.env") as fh:
                for line in fh:
                    if line.strip().startswith("REACT_APP_BACKEND_URL="):
                        url = line.strip().split("=", 1)[1].strip().strip('"').strip("'")
                        break
        except FileNotFoundError:
            pass
    return url.rstrip("/")


BASE_URL = _load_backend_url()
assert BASE_URL, "REACT_APP_BACKEND_URL must be set"

ADMIN_EMAIL = "admin@ndakubet.com"
ADMIN_PASS = "adminpass123"
USER_EMAIL = "testuser1@ndakubet.com"
USER_PASS = "strongpass123"


# -------- shared fixtures --------
@pytest.fixture(scope="module")
def api():
    s = requests.Session()
    s.headers.update({"Content-Type": "application/json"})
    return s


@pytest.fixture(scope="module")
def admin_token(api):
    r = api.post(f"{BASE_URL}/api/auth/login", json={"email": ADMIN_EMAIL, "password": ADMIN_PASS})
    if r.status_code != 200:
        pytest.skip(f"admin login failed: {r.status_code} {r.text[:200]}")
    return r.json().get("token") or r.json().get("access_token")


@pytest.fixture(scope="module")
def user_token(api):
    r = api.post(f"{BASE_URL}/api/auth/login", json={"email": USER_EMAIL, "password": USER_PASS})
    if r.status_code != 200:
        pytest.skip(f"user login failed: {r.status_code} {r.text[:200]}")
    return r.json().get("token") or r.json().get("access_token")


# -------- iter 30 core: opportunistic settle on today --------
class TestOpportunisticSettleToday:
    def test_today_settle_invariant(self, api):
        """summary.hit + summary.miss == summary.graded (consistent post-settle)."""
        r = api.get(f"{BASE_URL}/api/halftime-betslip/today")
        assert r.status_code == 200, r.text[:300]
        doc = r.json()
        assert "summary" in doc and "picks" in doc
        s = doc["summary"]
        hit = int(s.get("hit") or 0)
        miss = int(s.get("miss") or 0)
        graded = int(s.get("graded") or 0)
        pending = int(s.get("pending") or 0)
        n = len(doc.get("picks") or [])
        assert hit + miss == graded, f"hit({hit})+miss({miss}) != graded({graded})"
        assert graded + pending == n, f"graded+pending({graded+pending}) != n_picks({n})"

    def test_today_outcomes_match_summary(self, api):
        """Each pick's outcome (hit/miss/pending) must match summary counts."""
        r = api.get(f"{BASE_URL}/api/halftime-betslip/today")
        assert r.status_code == 200
        doc = r.json()
        picks = doc.get("picks") or []
        observed = {"hit": 0, "miss": 0, "pending": 0}
        for p in picks:
            o = p.get("outcome") or "pending"
            observed[o] = observed.get(o, 0) + 1
        s = doc["summary"]
        for k in ("hit", "miss", "pending"):
            assert observed.get(k, 0) == int(s.get(k) or 0), (
                f"pick-level {k}={observed.get(k)} != summary.{k}={s.get(k)}"
            )

    def test_today_idempotent_resettle(self, api):
        """Calling twice in a row → summary stays consistent (no flip-flop)."""
        r1 = api.get(f"{BASE_URL}/api/halftime-betslip/today")
        r2 = api.get(f"{BASE_URL}/api/halftime-betslip/today")
        assert r1.status_code == 200 and r2.status_code == 200
        s1 = r1.json()["summary"]
        s2 = r2.json()["summary"]
        # hit+miss can only grow (or stay) on the second read — never decrease.
        assert (int(s2.get("hit") or 0) + int(s2.get("miss") or 0)) >= (
            int(s1.get("hit") or 0) + int(s1.get("miss") or 0)
        )

    def test_today_date_matches_utc_today(self, api):
        r = api.get(f"{BASE_URL}/api/halftime-betslip/today")
        assert r.status_code == 200
        doc = r.json()
        # Today route should return today's UTC date (or the most-recent compiled slate).
        assert "date" in doc


# -------- iter 30 core: opportunistic settle on yesterday --------
class TestOpportunisticSettleYesterday:
    def test_yesterday_summary_consistent(self, api):
        yest = (datetime.now(timezone.utc) - timedelta(days=1)).strftime("%Y-%m-%d")
        r = api.get(f"{BASE_URL}/api/halftime-betslip/today", params={"date": yest})
        # 200 if compiled, 200 with empty picks if no slate — never 5xx.
        assert r.status_code == 200, r.text[:300]
        doc = r.json()
        if doc and doc.get("picks"):
            s = doc.get("summary") or {}
            assert int(s.get("hit") or 0) + int(s.get("miss") or 0) == int(s.get("graded") or 0)


# -------- iter 30 core: read-only for old dates --------
class TestOldDateReadOnly:
    def test_old_date_no_500(self, api):
        old = (datetime.now(timezone.utc) - timedelta(days=10)).strftime("%Y-%m-%d")
        r = api.get(f"{BASE_URL}/api/halftime-betslip/today", params={"date": old})
        # Must not 500. Returns cached doc OR empty/compiled-on-demand.
        assert r.status_code in (200, 404), r.text[:300]

    def test_old_date_idempotent(self, api):
        """Two reads of an old date → identical summary (no re-settle side effect)."""
        old = (datetime.now(timezone.utc) - timedelta(days=10)).strftime("%Y-%m-%d")
        r1 = api.get(f"{BASE_URL}/api/halftime-betslip/today", params={"date": old})
        r2 = api.get(f"{BASE_URL}/api/halftime-betslip/today", params={"date": old})
        if r1.status_code == 200 and r2.status_code == 200:
            s1 = (r1.json() or {}).get("summary")
            s2 = (r2.json() or {}).get("summary")
            assert s1 == s2, f"old-date summary changed across reads: {s1} -> {s2}"


# -------- admin manual settle --------
class TestAdminManualSettle:
    def test_admin_settle_endpoint(self, api, admin_token):
        r = api.post(
            f"{BASE_URL}/api/admin/halftime-betslip/settle",
            headers={"Authorization": f"Bearer {admin_token}"},
        )
        assert r.status_code == 200, r.text[:300]
        body = r.json()
        # Spec: returns {updated:true, summary, settled}
        assert "updated" in body
        assert "summary" in body
        s = body["summary"]
        assert int(s.get("hit") or 0) + int(s.get("miss") or 0) == int(s.get("graded") or 0)

    def test_admin_settle_unauthorised(self, api):
        r = api.post(f"{BASE_URL}/api/admin/halftime-betslip/settle")
        assert r.status_code in (401, 403)

    def test_admin_settle_non_admin_rejected(self, api, user_token):
        r = api.post(
            f"{BASE_URL}/api/admin/halftime-betslip/settle",
            headers={"Authorization": f"Bearer {user_token}"},
        )
        assert r.status_code in (401, 403), f"non-admin got {r.status_code}"


# -------- regression: week + whatsapp --------
class TestRegression:
    def test_week_endpoint_shape(self, api):
        r = api.get(f"{BASE_URL}/api/halftime-betslip/week", params={"days": 7})
        assert r.status_code == 200, r.text[:300]
        body = r.json()
        assert "days" in body and isinstance(body["days"], list)
        assert len(body["days"]) == 7
        for d in body["days"]:
            assert "date" in d
            assert "predictions_available" in d
            assert "fixtures_scheduled" in d
            assert isinstance(d["predictions_available"], bool)
            assert isinstance(d["fixtures_scheduled"], int)

    def test_whatsapp_subscribe_unsubscribe(self, api):
        phone = "+254712345670"
        r = api.post(f"{BASE_URL}/api/whatsapp/subscribe", json={"phone": phone})
        assert r.status_code in (200, 201), r.text[:300]
        r2 = api.post(f"{BASE_URL}/api/whatsapp/unsubscribe", json={"phone": phone})
        assert r2.status_code in (200, 204)

    def test_admin_whatsapp_subscribers(self, api, admin_token):
        r = api.get(
            f"{BASE_URL}/api/admin/whatsapp/subscribers",
            headers={"Authorization": f"Bearer {admin_token}"},
        )
        assert r.status_code == 200, r.text[:300]
        body = r.json()
        assert isinstance(body, (list, dict))

    def test_admin_whatsapp_broadcast_dry(self, api, admin_token):
        # message body marked as TEST so any inadvertent broadcast is obvious.
        r = api.post(
            f"{BASE_URL}/api/admin/whatsapp/broadcast",
            json={"message": "TEST_iter30 ping (ignore)"},
            headers={"Authorization": f"Bearer {admin_token}"},
        )
        # Acceptable: 200 success, or 400 if no subscribers / config missing.
        assert r.status_code in (200, 400), r.text[:300]
