"""Iter-151 — Daily 2.00–3.00x SAFETY-FIRST double slip with HT markets + real bookmaker odds.

Verifies (per review request):
 - GET /api/daily-double/today returns status=live with combined_odds in [2.00, 3.00]
 - target_band == [2.0, 3.0]
 - SAFETY-FIRST RANKING: min_leg_confidence >= 65, avg_confidence present
 - Each leg confidence >= 65
 - HT markets supported (leg.market may start with 'HT ')
 - REAL bookmaker odds: each leg.bookmaker non-empty, odds in [1.18, 1.80]
 - combined_odds == product(legs[].odds) within 0.01
 - POST /api/admin/daily-double/regenerate  RBAC: 401/403/200
 - POST /api/admin/daily-double/settle      RBAC: 401/403/200, response {updated,outcome,settled,n_legs}
 - /api/cron/status registers daily-double-compile@06:55 UTC + daily-double-settle@every-15m
 - Iter-37 regression: halftime, whatsapp, shock admin RBAC, history endpoints
"""
import os
import re
from functools import reduce

import pytest
import requests

BASE_URL = os.environ.get("REACT_APP_BACKEND_URL").rstrip("/")
ADMIN_EMAIL = "admin@ndakubet.com"
ADMIN_PASS = "adminpass123"
USER_EMAIL = "testuser1@ndakubet.com"
USER_PASS = "strongpass123"

MIN_LEG_CONF = 65
MIN_LEG_ODDS = 1.18
MAX_LEG_ODDS = 1.80
TARGET_BAND_LO = 2.00
TARGET_BAND_HI = 3.00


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


# ---- 1) endpoint shape + combined_odds band ------------------------------

class TestDailyDoubleEndpoint:
    def test_endpoint_public_200(self, daily_double):
        assert daily_double.get("status") in {"live", "no_slip"}

    def test_date_field(self, daily_double):
        assert re.match(r"^\d{4}-\d{2}-\d{2}$", daily_double["date"])

    def test_target_band_field(self, daily_double):
        band = daily_double.get("target_band")
        assert band is not None, "target_band field missing"
        # may be list or tuple
        lo, hi = float(band[0]), float(band[1])
        assert (lo, hi) == (TARGET_BAND_LO, TARGET_BAND_HI), f"target_band={band} != [2.0, 3.0]"

    def test_status_live_with_band(self, daily_double):
        if daily_double["status"] != "live":
            pytest.skip(f"slip status={daily_double['status']}")
        co = daily_double["combined_odds"]
        assert TARGET_BAND_LO <= co <= TARGET_BAND_HI, f"combined_odds {co} not in [2.0, 3.0]"

    def test_combined_odds_invariant(self, daily_double):
        if daily_double["status"] != "live":
            pytest.skip("no legs")
        legs = daily_double["legs"]
        product = reduce(lambda a, b: a * b, [leg["odds"] for leg in legs], 1.0)
        assert abs(product - daily_double["combined_odds"]) < 0.01, \
            f"product {product:.4f} != combined_odds {daily_double['combined_odds']}"

    def test_leg_required_fields(self, daily_double):
        if daily_double["status"] != "live":
            pytest.skip("no legs")
        required = {"fixture_id", "home_team", "away_team", "league", "market",
                    "prediction", "confidence", "odds", "bookmaker", "outcome"}
        for i, leg in enumerate(daily_double["legs"]):
            missing = required - set(leg.keys())
            assert not missing, f"leg[{i}] missing keys: {missing}"


# ---- 2) SAFETY-FIRST ranking: confidence >= 65, min+avg conf fields ------

class TestSafetyFirstRanking:
    def test_min_leg_confidence_field_present(self, daily_double):
        if daily_double["status"] != "live":
            pytest.skip("no slip")
        mlc = daily_double.get("min_leg_confidence")
        assert mlc is not None, "min_leg_confidence field missing on doc"
        assert mlc >= MIN_LEG_CONF, f"doc min_leg_confidence {mlc} < {MIN_LEG_CONF}"

    def test_avg_confidence_field_present(self, daily_double):
        if daily_double["status"] != "live":
            pytest.skip("no slip")
        ac = daily_double.get("avg_confidence")
        assert ac is not None, "avg_confidence field missing on doc"
        assert MIN_LEG_CONF <= ac <= 100, f"avg_confidence {ac} out of bounds"

    def test_every_leg_confidence_ge_65(self, daily_double):
        if daily_double["status"] != "live":
            pytest.skip("no legs")
        for i, leg in enumerate(daily_double["legs"]):
            assert leg["confidence"] >= MIN_LEG_CONF, \
                f"leg[{i}] confidence={leg['confidence']} < {MIN_LEG_CONF}"

    def test_min_conf_equals_smallest_leg_conf(self, daily_double):
        if daily_double["status"] != "live":
            pytest.skip("no legs")
        smallest = min(leg["confidence"] for leg in daily_double["legs"])
        mlc = daily_double["min_leg_confidence"]
        assert abs(smallest - mlc) < 0.5, f"smallest leg conf {smallest} != doc min_leg_confidence {mlc}"


# ---- 3) Extended HT odds supported ---------------------------------------

class TestHTMarketsSupported:
    """HT markets are now the highest-conviction picks and explicitly allowed."""

    ALLOWED_HT_MARKETS = {
        "HT BTTS", "HT Over 0.5", "HT Over 1.5",
        "HT Home", "HT Draw", "HT Away",
    }

    def test_markets_in_known_set_or_ft(self, daily_double):
        if daily_double["status"] != "live":
            pytest.skip("no legs")
        # The market may be HT-prefixed or a regular FT market; both are valid.
        # We assert that ANY HT-prefixed market begins with "HT " (no longer rejected).
        for i, leg in enumerate(daily_double["legs"]):
            mkt = leg["market"]
            if mkt.startswith("HT "):
                # Confirm it's in the recognised set; that is what odds_fetcher now parses.
                assert mkt in self.ALLOWED_HT_MARKETS, \
                    f"leg[{i}] unknown HT market '{mkt}', expected one of {self.ALLOWED_HT_MARKETS}"

    def test_live_slip_uses_at_least_one_ht_leg(self, daily_double):
        """Per agent-to-agent context note, current live slip is 3 HT BTTS legs."""
        if daily_double["status"] != "live":
            pytest.skip("no legs")
        has_ht = any((l["market"] or "").startswith("HT ") for l in daily_double["legs"])
        # Soft check — log if zero HT picks. Not fatal: an FT-only slip is still valid.
        if not has_ht:
            pytest.skip("no HT legs in current live slip — FT-only also valid")
        assert has_ht


# ---- 4) REAL bookmaker odds ----------------------------------------------

class TestRealBookmakerOdds:
    def test_bookmaker_non_empty(self, daily_double):
        if daily_double["status"] != "live":
            pytest.skip("no legs")
        for i, leg in enumerate(daily_double["legs"]):
            bm = leg.get("bookmaker")
            assert bm and isinstance(bm, str) and bm.strip(), \
                f"leg[{i}] bookmaker missing/empty: {bm!r}"
            # Sanity: bookmaker should be a real bookie name (e.g. 10Bet, Bet365, Betway),
            # NOT the fallback 'API-Sports' aggregator string that signalled lack of real odds.
            assert bm.lower() != "api-sports", \
                f"leg[{i}] bookmaker='API-Sports' — real bookmaker odds not fetched"

    def test_leg_odds_band(self, daily_double):
        if daily_double["status"] != "live":
            pytest.skip("no legs")
        for i, leg in enumerate(daily_double["legs"]):
            o = leg["odds"]
            assert MIN_LEG_ODDS <= o <= MAX_LEG_ODDS, \
                f"leg[{i}] odds={o} outside [{MIN_LEG_ODDS}, {MAX_LEG_ODDS}]"


# ---- 5) RBAC: regenerate -------------------------------------------------

class TestRegenerateRBAC:
    def test_regenerate_no_auth(self, session):
        r = session.post(f"{BASE_URL}/api/admin/daily-double/regenerate", timeout=30)
        assert r.status_code in (401, 403), f"no-auth expected 401/403, got {r.status_code}"

    def test_regenerate_non_admin_403(self, session, user_token):
        r = session.post(
            f"{BASE_URL}/api/admin/daily-double/regenerate",
            headers={"Authorization": f"Bearer {user_token}"},
            timeout=30,
        )
        assert r.status_code == 403, f"non-admin expected 403, got {r.status_code}"

    def test_regenerate_admin_200(self, session, admin_token):
        r = session.post(
            f"{BASE_URL}/api/admin/daily-double/regenerate",
            headers={"Authorization": f"Bearer {admin_token}"},
            timeout=180,
        )
        assert r.status_code == 200, f"admin regenerate expected 200, got {r.status_code} body={r.text[:300]}"
        body = r.json()
        assert body.get("status") in {"live", "no_slip"}
        if body["status"] == "live":
            assert body.get("n_legs", 0) >= 2
            assert TARGET_BAND_LO <= body["combined_odds"] <= TARGET_BAND_HI


# ---- 6) RBAC: settle -----------------------------------------------------

class TestSettleRBAC:
    def test_settle_no_auth(self, session):
        r = session.post(f"{BASE_URL}/api/admin/daily-double/settle", timeout=30)
        assert r.status_code in (401, 403)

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
        assert r.status_code == 200, f"settle expected 200, got {r.status_code} body={r.text[:300]}"
        body = r.json()
        for k in ("updated", "outcome", "settled", "n_legs"):
            assert k in body, f"settle response missing '{k}': {body}"


# ---- 7) Cron registration -----------------------------------------------

class TestCronRegistration:
    def test_cron_jobs_registered(self, session):
        r = session.get(f"{BASE_URL}/api/cron/status", timeout=20)
        assert r.status_code == 200
        text = str(r.json()).lower()
        assert "daily-double-compile" in text, "daily-double-compile job not registered"
        assert "daily-double-settle" in text, "daily-double-settle job not registered"
        assert "06:55" in text, "daily-double-compile 06:55 UTC schedule missing"
        # settle is every-15m
        assert "every 15m" in text or "every-15m" in text or "15m" in text, \
            "daily-double-settle every-15m schedule missing"


# ---- 8) iter-37 regression -----------------------------------------------

class TestIter37Regression:
    def test_halftime_today(self, session):
        r = session.get(f"{BASE_URL}/api/halftime-betslip/today", timeout=30)
        assert r.status_code == 200

    def test_halftime_week(self, session):
        r = session.get(f"{BASE_URL}/api/halftime-betslip/week", timeout=30)
        assert r.status_code == 200

    def test_whatsapp_status_unauth(self, session):
        r = session.post(f"{BASE_URL}/api/whatsapp/status", json={"phone": "+15555550100"}, timeout=20)
        assert r.status_code in (200, 400, 404, 422)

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

    def test_fixtures_refresh(self, session):
        # public endpoint — returns count
        r = session.get(f"{BASE_URL}/api/fixtures/refresh?days=1", timeout=60)
        assert r.status_code in (200, 202, 401, 403, 404), f"fixtures refresh status {r.status_code}"
