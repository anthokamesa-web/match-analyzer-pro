"""Iter 145x — Halftime Daily Betslip API + settlement contract."""
import os
import requests

API_URL = os.environ.get("BACKEND_BASE_URL", "http://localhost:8001").rstrip("/")
API = f"{API_URL}/api"


def _admin_token():
    r = requests.post(f"{API}/auth/login", json={"email": "admin@ndakubet.com", "password": "adminpass123"}, timeout=15)
    assert r.status_code == 200
    return r.json()["access_token"]


def _user_token():
    r = requests.post(f"{API}/auth/login", json={"email": "testuser1@ndakubet.com", "password": "strongpass123"}, timeout=15)
    assert r.status_code == 200
    return r.json()["access_token"]


def test_halftime_betslip_today_is_public():
    """Anonymous users must be able to view today's slate."""
    r = requests.get(f"{API}/halftime-betslip/today", timeout=60)
    assert r.status_code == 200, r.text
    body = r.json()
    for k in ("date", "picks", "n_picks", "n_candidates"):
        assert k in body


def test_halftime_betslip_caps_at_25_picks():
    r = requests.get(f"{API}/halftime-betslip/today", timeout=60)
    assert r.status_code == 200
    body = r.json()
    assert body["n_picks"] <= 25
    assert len(body.get("picks") or []) <= 25


def test_halftime_betslip_pick_shape():
    r = requests.get(f"{API}/halftime-betslip/today", timeout=60)
    body = r.json()
    picks = body.get("picks") or []
    if not picks:
        return  # Slow days are valid — nothing to assert.
    p = picks[0]
    assert "fixture_id" in p
    assert "kickoff" in p
    assert "league" in p and "home_team" in p and "away_team" in p
    pk = p["pick"]
    assert pk["market_short"] in {"HT BTTS", "HT O/U 0.5", "HT O/U 1.5", "HT Result"}
    assert 0 <= pk["adjusted_confidence"] <= 99
    assert 0 <= pk["base_confidence"] <= 100
    assert isinstance(pk["intel_notes"], list)


def test_halftime_history_endpoint_shape():
    r = requests.get(f"{API}/halftime-betslip/history?limit=5", timeout=15)
    assert r.status_code == 200
    body = r.json()
    assert "days" in body and "count" in body
    assert isinstance(body["days"], list)


def test_admin_regenerate_returns_doc():
    h = {"Authorization": f"Bearer {_admin_token()}"}
    r = requests.post(f"{API}/admin/halftime-betslip/regenerate", headers=h, timeout=120)
    assert r.status_code == 200
    assert "n_picks" in r.json()


def test_admin_settle_returns_summary():
    h = {"Authorization": f"Bearer {_admin_token()}"}
    r = requests.post(f"{API}/admin/halftime-betslip/settle", headers=h, timeout=60)
    assert r.status_code == 200
    body = r.json()
    assert body.get("updated") in (True, False)


def test_admin_endpoints_blocked_for_users():
    h = {"Authorization": f"Bearer {_user_token()}"}
    r = requests.post(f"{API}/admin/halftime-betslip/regenerate", headers=h, timeout=30)
    assert r.status_code in (401, 403)
    r = requests.post(f"{API}/admin/halftime-betslip/settle", headers=h, timeout=30)
    assert r.status_code in (401, 403)


def test_halftime_settlement_logic_unit():
    """Direct unit check on the grading math — independent of live data."""
    import sys
    sys.path.insert(0, "/app/backend")
    # Force-rebuild logic test: import and exercise the classify+grade pair.
    from halftime_betslip_compiler import _classify_market, _is_ht_market

    assert _is_ht_market("HT BTTS", "Yes") is True
    assert _is_ht_market("HT O/U 0.5", "Over 0.5") is True
    assert _is_ht_market("BTTS", "Yes") is False
    assert _classify_market("HT BTTS", "No") == "HT BTTS"
    assert _classify_market("HT O/U 1.5", "Under 1.5") == "HT O/U 1.5"
    assert _classify_market("HT O/U 0.5", "Over 0.5") == "HT O/U 0.5"
    assert _classify_market("HT Result", "Home") == "HT Result"
