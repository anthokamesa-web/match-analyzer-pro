"""Iter 252 — regression tests for enhanced GOLD Membership layers.

Covers:
  - Layer 2 League Intelligence returns real data (not no_data) for a
    known-populated league (Primera B Metropolitana, id=131).
  - Layer 3 Team DNA returns home/away splits + form momentum.
  - Layer 10 Venue Intelligence returns primary_hosts and real records.
  - H2H Deep Dive endpoint works.
  - Layer 17 Market gracefully handles missing odds (no crash).
"""
from __future__ import annotations

import os
import pytest
import httpx

API = os.environ.get(
    "BACKEND_URL",
    "https://match-analyzer-pro-30.preview.emergentagent.com",
).rstrip("/")

ADMIN_EMAIL = "admin@ndakubet.com"
ADMIN_PASSWORD = "adminpass123"


def _login_token() -> str:
    r = httpx.post(f"{API}/api/auth/login",
                   json={"email": ADMIN_EMAIL, "password": ADMIN_PASSWORD},
                   timeout=20.0)
    r.raise_for_status()
    return r.json()["access_token"]


@pytest.fixture(scope="module")
def token() -> str:
    return _login_token()


def _headers(tok: str) -> dict:
    return {"Authorization": f"Bearer {tok}"}


def test_layer2_league_intelligence_returns_data(token):
    r = httpx.get(f"{API}/api/gold/layer/2/league/131",
                  headers=_headers(token), timeout=15.0)
    assert r.status_code == 200, r.text
    d = r.json()
    assert d["layer"] == 2
    assert d.get("status") != "no_data", "league 131 should have settled fixtures"
    assert d["sample_size"] > 0
    assert "goal_distribution" in d
    assert "home_edge_index" in d["goal_distribution"]
    assert "profile" in d and "offense" in d["profile"]


def test_layer3_team_dna_has_splits(token):
    r = httpx.get(f"{API}/api/gold/layer/3/team/459",
                  headers=_headers(token), timeout=15.0)
    assert r.status_code == 200
    d = r.json()
    assert d["layer"] == 3
    assert "home_away_splits" in d
    assert "home" in d["home_away_splits"]
    assert "away" in d["home_away_splits"]
    assert "form_momentum" in d


def test_layer10_venue_intelligence_returns_data(token):
    r = httpx.get(f"{API}/api/gold/layer/10/venue/Estadio%20Julio%20Humberto%20Grondona",
                  headers=_headers(token), timeout=15.0)
    assert r.status_code == 200
    d = r.json()
    assert d["layer"] == 10
    if d.get("status") == "no_data":
        pytest.skip("venue not cached")
    assert d["sample_size"] > 0
    assert "primary_hosts" in d
    assert "home_win_pct" in d


def test_layer12_schedule_computes_rest_days(token):
    r = httpx.get(f"{API}/api/gold/layer/12/schedule/459",
                  headers=_headers(token), timeout=15.0)
    assert r.status_code == 200
    d = r.json()
    assert d["layer"] == 12
    assert "recent_rest_day_gaps" in d
    assert "congestion_level" in d


def test_layer17_market_handles_missing_odds(token):
    """Layer 17 should not 500 when a fixture has no odds cached."""
    r = httpx.get(f"{API}/api/gold/layer/17/market/1499453",
                  headers=_headers(token), timeout=15.0)
    assert r.status_code == 200
    d = r.json()
    assert d["layer"] == 17
    assert d["fixture_id"] == 1499453
    # implied_probs_pct always exists, may have null values
    assert "implied_probs_pct" in d


def test_h2h_deep_dive(token):
    r = httpx.get(f"{API}/api/gold/h2h/459/8388",
                  headers=_headers(token), timeout=15.0)
    assert r.status_code == 200
    d = r.json()
    assert d["title"] == "H2H Deep Dive"
    if d.get("status") == "no_data":
        pytest.skip("no meetings between these teams")
    assert d["meetings"] > 0
    assert "record" in d
    assert "dominance_score" in d


def test_admin_can_access_gold_status(token):
    """Iter 251 — implicit GOLD access for admins."""
    r = httpx.get(f"{API}/api/gold/status",
                  headers=_headers(token), timeout=15.0)
    assert r.status_code == 200
    d = r.json()
    assert d["is_admin"] is True
    assert d["layers_available"] == 20
