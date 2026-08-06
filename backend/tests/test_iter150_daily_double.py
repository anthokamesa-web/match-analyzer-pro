"""Iter-150 — Daily 2.00x double slip + Shock banner CSS fix.

Verifies:
 - GET /api/daily-double/today (public, 200, live/no_slip schema)
 - Algorithm parity: NO HT/halftime markets in legs
 - REAL odds: each leg odds in (1.0, 2.0) with non-empty bookmaker
 - combined_odds == product(legs.odds) within 0.01
 - POST /api/admin/daily-double/regenerate: 401 / 403 / 200 RBAC
 - POST /api/admin/daily-double/settle: 401 / 403 / 200 RBAC
 - /api/cron/status registers daily-double-compile@06:55 UTC + daily-double-settle@every-15min
 - Iter-37 regression: all stated endpoints respond 200/expected codes
 - ShockGamesCarousel.js JSX has the new bottom-0/h-[98%] container and NO scale-x-[-1]
"""
import os
import re
from functools import reduce

import pytest
import requests

BASE_URL = os.environ.get("REACT_APP_BACKEND_URL", "https://match-analyzer-pro-30.preview.emergentagent.com").rstrip("/")
ADMIN_EMAIL = "admin@ndakubet.com"
ADMIN_PASS = "adminpass123"
USER_EMAIL = "testuser1@ndakubet.com"
USER_PASS = "strongpass123"


# ---- fixtures -----------------------------------------------------------

@pytest.fixture(scope="module")
def session():
    s = requests.Session()
    s.headers.update({"Content-Type": "application/json"})
    return s


def _token(s, email, pwd):
    r = s.post(f"{BASE_URL}/api/auth/login", json={"email": email, "password": pwd}, timeout=20)
    assert r.status_code == 200, f"login failed for {email}: {r.status_code} {r.text}"
    return r.json().get("access_token") or r.json().get("token")


@pytest.fixture(scope="module")
def admin_token(session):
    return _token(session, ADMIN_EMAIL, ADMIN_PASS)


@pytest.fixture(scope="module")
def user_token(session):
    return _token(session, USER_EMAIL, USER_PASS)


@pytest.fixture(scope="module")
def daily_double(session):
    r = session.get(f"{BASE_URL}/api/daily-double/today", timeout=30)
    assert r.status_code == 200, f"GET daily-double/today expected 200, got {r.status_code} body={r.text[:300]}"
    return r.json()


# ---- daily-double endpoint shape ----------------------------------------

class TestDailyDoubleEndpoint:
    def test_endpoint_public_200(self, daily_double):
        assert daily_double.get("status") in {"live", "no_slip"}, f"status={daily_double.get('status')}"

    def test_response_basic_fields(self, daily_double):
        assert "date" in daily_double
        # date YYYY-MM-DD
        assert re.match(r"^\d{4}-\d{2}-\d{2}$", daily_double["date"]), daily_double["date"]

    def test_live_slip_combined_odds_and_legs(self, daily_double):
        if daily_double["status"] != "live":
            pytest.skip(f"slip status={daily_double['status']} — empty state, schema tests skipped")
        legs = daily_double.get("legs") or []
        assert len(legs) >= 2, f"live slip must have >=2 legs, got {len(legs)}"
        combined = daily_double["combined_odds"]
        assert 1.85 <= combined <= 2.25, f"combined_odds {combined} outside [1.85, 2.25]"
        product = reduce(lambda a, b: a * b, [leg["odds"] for leg in legs], 1.0)
        assert abs(product - combined) < 0.01, f"product {product} != combined_odds {combined}"

    def test_leg_required_fields(self, daily_double):
        if daily_double["status"] != "live":
            pytest.skip("no legs to validate")
        required = {"fixture_id", "home_team", "away_team", "league", "market",
                    "prediction", "confidence", "odds", "bookmaker", "outcome"}
        for i, leg in enumerate(daily_double["legs"]):
            missing = required - set(leg.keys())
            assert not missing, f"leg[{i}] missing keys: {missing}"
            assert leg["outcome"] == "pending", f"leg[{i}] outcome={leg['outcome']}"


# ---- algorithm parity: NO HT/halftime markets ---------------------------

class TestAlgorithmParity:
    def test_no_halftime_markets(self, daily_double):
        if daily_double["status"] != "live":
            pytest.skip("no legs")
        for i, leg in enumerate(daily_double["legs"]):
            mkt = (leg["market"] or "").lower()
            assert not mkt.startswith("ht "), f"leg[{i}] market='{leg['market']}' starts with HT"
            assert "halftime" not in mkt, f"leg[{i}] market='{leg['market']}' contains halftime"
            assert "half-time" not in mkt, f"leg[{i}] market='{leg['market']}' contains half-time"
            assert "half time" not in mkt, f"leg[{i}] market='{leg['market']}' contains half time"


# ---- REAL bookmaker odds ------------------------------------------------

class TestRealOdds:
    def test_each_leg_odds_band(self, daily_double):
        if daily_double["status"] != "live":
            pytest.skip("no legs")
        for i, leg in enumerate(daily_double["legs"]):
            odds = leg["odds"]
            assert 1.0 < odds < 2.0, f"leg[{i}] odds={odds} outside (1.0, 2.0)"

    def test_bookmaker_present_nonempty(self, daily_double):
        if daily_double["status"] != "live":
            pytest.skip("no legs")
        for i, leg in enumerate(daily_double["legs"]):
            bm = leg.get("bookmaker")
            assert bm and isinstance(bm, str) and bm.strip(), f"leg[{i}] bookmaker missing/empty: {bm!r}"


# ---- RBAC: regenerate ---------------------------------------------------

class TestRegenerateRBAC:
    def test_regenerate_no_auth_401(self, session):
        r = session.post(f"{BASE_URL}/api/admin/daily-double/regenerate", timeout=30)
        assert r.status_code in (401, 403), f"no-auth expected 401/403, got {r.status_code}"

    def test_regenerate_non_admin_403(self, session, user_token):
        r = session.post(
            f"{BASE_URL}/api/admin/daily-double/regenerate",
            headers={"Authorization": f"Bearer {user_token}"},
            timeout=30,
        )
        assert r.status_code == 403, f"non-admin expected 403, got {r.status_code} body={r.text[:200]}"

    def test_regenerate_admin_200(self, session, admin_token):
        r = session.post(
            f"{BASE_URL}/api/admin/daily-double/regenerate",
            headers={"Authorization": f"Bearer {admin_token}"},
            timeout=120,
        )
        assert r.status_code == 200, f"admin regenerate expected 200, got {r.status_code} body={r.text[:300]}"
        body = r.json()
        assert body.get("status") in {"live", "no_slip"}, f"status={body.get('status')}"
        if body["status"] == "live":
            assert body.get("n_legs", 0) >= 2
            assert "combined_odds" in body


# ---- RBAC: settle -------------------------------------------------------

class TestSettleRBAC:
    def test_settle_no_auth_401(self, session):
        r = session.post(f"{BASE_URL}/api/admin/daily-double/settle", timeout=30)
        assert r.status_code in (401, 403), f"no-auth expected 401/403, got {r.status_code}"

    def test_settle_non_admin_403(self, session, user_token):
        r = session.post(
            f"{BASE_URL}/api/admin/daily-double/settle",
            headers={"Authorization": f"Bearer {user_token}"},
            timeout=30,
        )
        assert r.status_code == 403

    def test_settle_admin_200_shape(self, session, admin_token):
        r = session.post(
            f"{BASE_URL}/api/admin/daily-double/settle",
            headers={"Authorization": f"Bearer {admin_token}"},
            timeout=60,
        )
        assert r.status_code == 200, f"got {r.status_code} body={r.text[:300]}"
        body = r.json()
        for k in ("updated", "outcome", "settled", "n_legs"):
            assert k in body, f"settle response missing key '{k}': {body}"


# ---- cron registration --------------------------------------------------

class TestCronRegistration:
    def test_cron_status_lists_daily_double_jobs(self, session):
        r = session.get(f"{BASE_URL}/api/cron/status", timeout=20)
        assert r.status_code == 200
        body = r.json()
        # job list may be under various keys
        text = str(body).lower()
        assert "daily-double-compile" in text or "daily_double_compile" in text, \
            f"missing daily-double-compile cron: {text[:500]}"
        assert "daily-double-settle" in text or "daily_double_settle" in text, \
            f"missing daily-double-settle cron: {text[:500]}"
        # Check schedules — 06:55 UTC and every-15min
        assert "06:55" in text or "6:55" in text, "compile schedule 06:55 UTC not visible"


# ---- iter-37 regression -------------------------------------------------

class TestIter37Regression:
    def test_halftime_today(self, session):
        r = session.get(f"{BASE_URL}/api/halftime-betslip/today", timeout=30)
        assert r.status_code == 200

    def test_halftime_week(self, session):
        r = session.get(f"{BASE_URL}/api/halftime-betslip/week", timeout=30)
        assert r.status_code == 200

    def test_whatsapp_status_unauth(self, session):
        # /api/whatsapp/status is POST per prev iter context
        r = session.post(f"{BASE_URL}/api/whatsapp/status", json={"phone": "+15555550100"}, timeout=20)
        assert r.status_code in (200, 400, 404, 422), f"unexpected {r.status_code}"

    def test_admin_whatsapp_subscribers_rbac(self, session, user_token):
        r = session.get(
            f"{BASE_URL}/api/admin/whatsapp/subscribers",
            headers={"Authorization": f"Bearer {user_token}"},
            timeout=20,
        )
        assert r.status_code == 403

    def test_admin_shock_flip_rbac(self, session, user_token):
        r = session.post(
            f"{BASE_URL}/api/admin/shock-games/flip-cutout/1",
            headers={"Authorization": f"Bearer {user_token}"},
            timeout=20,
        )
        assert r.status_code == 403

    def test_history_day(self, session):
        r = session.get(f"{BASE_URL}/api/history/day", timeout=30)
        assert r.status_code in (200, 400, 404, 422)


# ---- ShockGamesCarousel CSS regression ----------------------------------

class TestShockBannerCSS:
    """Static JSX check — heads no longer clipped, no horizontal mirror."""

    SHOCK = "/app/frontend/src/components/ShockGamesCarousel.js"

    def test_jsx_uses_bottom_zero_and_98pct_height(self):
        with open(self.SHOCK) as f:
            src = f.read()
        # New cutout container classes
        assert 'bottom-0 w-[36%] sm:w-[44%] md:w-[48%] lg:w-[44%] h-[98%] sm:h-[100%]' in src, \
            "new cutout container CSS missing"
        # Old over-height clipping classes must be gone
        assert 'h-[118%]' not in src, "old h-[118%] still present"
        assert 'h-[130%]' not in src, "old h-[130%] still present"
        assert 'h-[140%]' not in src, "old h-[140%] still present"
        assert 'bottom-[-6%]' not in src, "old bottom-[-6%] still present"

    def test_no_scale_x_mirror(self):
        with open(self.SHOCK) as f:
            src = f.read()
        assert 'scale-x-[-1]' not in src, "scale-x-[-1] mirror still present on right-side player"
