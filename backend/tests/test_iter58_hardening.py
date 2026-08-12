"""Iter 58 — Hardening chip + Lineup ingestion tests."""
import os
import pytest
import requests

BASE_URL = os.environ.get("REACT_APP_BACKEND_URL", "https://match-analyzer-pro-30.preview.emergentagent.com").rstrip("/")
ADMIN_EMAIL = "admin@ndakubet.com"
ADMIN_PASSWORD = "adminpass123"
FIXTURE = 1544674


@pytest.fixture(scope="module")
def token():
    r = requests.post(f"{BASE_URL}/api/auth/login",
                      json={"email": ADMIN_EMAIL, "password": ADMIN_PASSWORD}, timeout=30)
    assert r.status_code == 200, f"login failed: {r.status_code} {r.text[:200]}"
    return r.json().get("access_token") or r.json().get("token")


@pytest.fixture(scope="module")
def auth_headers(token):
    return {"Authorization": f"Bearer {token}"}


# ---------- /api/gold/hardening/{fixture_id} ----------
class TestHardeningEndpoint:
    def test_hardening_ok(self, auth_headers):
        r = requests.get(f"{BASE_URL}/api/gold/hardening/{FIXTURE}", headers=auth_headers, timeout=90)
        assert r.status_code == 200, f"expected 200 got {r.status_code}: {r.text[:400]}"
        data = r.json()
        # Top-level keys
        for k in ("hardening", "data_quality", "veto", "lineup"):
            assert k in data, f"missing key {k}; got {list(data.keys())}"
        h = data["hardening"] or {}
        for k in ("opponent_adjusted_home", "opponent_adjusted_away", "opponent_adj_delta", "league_norm", "audit"):
            assert k in h, f"hardening missing {k}"
        dq = data["data_quality"] or {}
        assert "score" in dq and "components" in dq and "deficient" in dq
        for c in ("h2h", "form", "xg", "lineup", "scope", "odds"):
            assert c in dq["components"], f"data_quality.components missing {c}"
        vt = data["veto"] or {}
        for k in ("veto_flag", "adjusted_confidence_pct", "original_confidence_pct",
                  "dampen_total_pct", "rules_fired", "audit"):
            assert k in vt, f"veto missing {k}"
        ln = data["lineup"] or {}
        for k in ("status", "lineup_quality", "home_missing_key", "away_missing_key",
                  "formation_home", "formation_away", "audit"):
            assert k in ln, f"lineup missing {k}"
        # Linkage: data_quality.components.lineup == lineup_intelligence.lineup_quality
        assert abs(float(dq["components"]["lineup"]) - float(ln["lineup_quality"])) < 1e-6, \
            f"lineup DQ ({dq['components']['lineup']}) != lineup_intelligence.lineup_quality ({ln['lineup_quality']})"
        # OAF sanity
        assert 0.0 <= float(ln["lineup_quality"]) <= 1.0

    def test_hardening_404(self, auth_headers):
        r = requests.get(f"{BASE_URL}/api/gold/hardening/999999999", headers=auth_headers, timeout=60)
        assert r.status_code in (404, 400), f"expected 404, got {r.status_code}: {r.text[:200]}"

    def test_hardening_requires_auth(self):
        r = requests.get(f"{BASE_URL}/api/gold/hardening/{FIXTURE}", timeout=30)
        assert r.status_code in (401, 403), f"expected auth-required, got {r.status_code}"


# ---------- Regression endpoints ----------
class TestRegressions:
    def test_top15(self):
        r = requests.get(f"{BASE_URL}/api/predictions/top15", timeout=60)
        assert r.status_code == 200

    def test_schedule_today(self):
        from datetime import date, timedelta
        for offset in (0, -1, 1):
            d = (date.today() + timedelta(days=offset)).isoformat()
            r = requests.get(f"{BASE_URL}/api/schedule/day", params={"date": d}, timeout=60)
            assert r.status_code == 200, f"schedule/day {d} → {r.status_code}"

    def test_quantum_history(self):
        r = requests.get(f"{BASE_URL}/api/quantum/history/days", timeout=30)
        assert r.status_code == 200

    def test_quantum_stats(self):
        r = requests.get(f"{BASE_URL}/api/quantum/accuracy/stats", timeout=30)
        assert r.status_code == 200


# ---------- Dossier includes hardening layer ----------
class TestDossier:
    def test_dossier_has_hardening(self, auth_headers):
        r = requests.get(f"{BASE_URL}/api/gold/dossier/{FIXTURE}", headers=auth_headers, timeout=120)
        assert r.status_code == 200, f"dossier {r.status_code}: {r.text[:300]}"
        data = r.json()
        layers = data.get("layers") or {}
        assert "hardening" in layers, f"layers missing 'hardening'; got keys: {list(layers.keys())}"
        # hardening layer should be a dict (not None) with expected keys OR contain error
        hb = layers["hardening"]
        assert hb is not None
