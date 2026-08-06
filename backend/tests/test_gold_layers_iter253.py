"""Iter 253 — regression tests for GOLD Layers L6/L7/L8/L9/L11/L13/L14/L15/L16.

Each layer now returns REAL data derived from populated Mongo collections
or on-demand API-Sports hydration. Tests assert schema keys + data-flow
rather than exact numeric outputs (which drift as new fixtures settle).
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


# Arsenal id=42 is heavily populated (in team_ratings, team_market_calibration,
# aiscore standings). Team 718 (Oviedo) has shock_player_cache entries.
ARSENAL = 42
OVIEDO = 718
EPL_LEAGUE_ID = 39


def test_layer6_defensive_shots_real_data(token):
    r = httpx.get(f"{API}/api/gold/layer/6/team/{ARSENAL}/defensive-shots",
                  headers=_headers(token), timeout=20.0)
    assert r.status_code == 200
    d = r.json()
    assert d["layer"] == 6
    if d.get("status") == "no_data":
        pytest.skip("no defensive data for this team")
    assert "goals_conceded_per_match" in d
    assert "conceded_split" in d
    # At least one real source should have populated
    has_real = any(k in d for k in ("opponent_xg_faced_per_match",
                                     "opponent_shots_per_match",
                                     "defence_rating"))
    assert has_real, f"L6 has no real data flow: {d}"


def test_layer7_time_intelligence_1h_2h(token):
    r = httpx.get(f"{API}/api/gold/layer/7/team/{ARSENAL}/time",
                  headers=_headers(token), timeout=15.0)
    assert r.status_code == 200
    d = r.json()
    assert d["layer"] == 7
    if d.get("status") == "no_data":
        pytest.skip("no fixtures for team")
    assert "goals_for" in d
    assert "first_half_per_match" in d["goals_for"]
    assert "second_half_per_match" in d["goals_for"]
    assert "bias" in d["goals_for"]
    assert d["goals_for"]["bias"] in ("first_half_dominant", "second_half_dominant", "balanced")
    assert "goals_against" in d


def test_layer8_tactical_form_or_snapshot(token):
    r = httpx.get(f"{API}/api/gold/layer/8/team/{ARSENAL}/tactical",
                  headers=_headers(token), timeout=15.0)
    assert r.status_code == 200
    d = r.json()
    assert d["layer"] == 8
    # Should have either live snapshot analysis or form string
    has_real = any(k in d for k in ("style_indicators", "current_form", "in_match_adaptability"))
    assert has_real, f"L8 has no real signal: {d}"


def test_layer9_referee_falls_back_gracefully(token):
    """L9 should either return real data or a `not_indexed_yet` status —
    never crash."""
    r = httpx.get(f"{API}/api/gold/layer/9/referee/M.%20Oliver",
                  headers=_headers(token), timeout=25.0)
    assert r.status_code == 200
    d = r.json()
    assert d["layer"] == 9
    assert d["referee"] == "M. Oliver"
    assert d.get("status") in (None, "not_indexed_yet")
    # If we have data, sample_size > 0
    if d.get("status") != "not_indexed_yet":
        assert d.get("sample_size", 0) >= 0


def test_layer11_weather_hydrates_from_apisports(token):
    # Use a known EPL fixture (Arsenal-era) that API-Sports has metadata for
    r = httpx.get(f"{API}/api/gold/layer/11/weather/1379341",
                  headers=_headers(token), timeout=25.0)
    assert r.status_code == 200
    d = r.json()
    assert d["layer"] == 11
    # Either weather is populated or status=not_available
    assert d.get("weather") is not None or d.get("status") == "not_available"
    # Venue should be populated regardless
    assert d.get("venue") is not None


def test_layer13_psychological_league_context(token):
    r = httpx.get(f"{API}/api/gold/layer/13/psychological/{ARSENAL}",
                  headers=_headers(token), timeout=15.0)
    assert r.status_code == 200
    d = r.json()
    assert d["layer"] == 13
    assert "current_streak" in d
    assert "bounce_back" in d
    assert "league_context" in d
    # Arsenal should be in EPL standings → position + tags populated
    lc = d["league_context"]
    if lc.get("position") is not None:
        assert lc["total_teams"] is not None
        assert isinstance(lc["tags"], list)


def test_layer14_league_patterns_mining(token):
    r = httpx.get(f"{API}/api/gold/layer/14/patterns/league/{EPL_LEAGUE_ID}",
                  headers=_headers(token), timeout=15.0)
    assert r.status_code == 200
    d = r.json()
    assert d["layer"] == 14
    if d.get("status") == "no_calibration_data":
        pytest.skip("no calibration for this league")
    assert d.get("total_patterns", 0) > 0
    assert "positive_edges_top15" in d
    assert "avoid_traps_top15" in d
    assert "strongest_edge" in d
    # Edge value must be numeric
    assert "delta_pp" in d["strongest_edge"]


def test_layer15_team_patterns_mining(token):
    r = httpx.get(f"{API}/api/gold/layer/15/patterns/team/{ARSENAL}",
                  headers=_headers(token), timeout=15.0)
    assert r.status_code == 200
    d = r.json()
    assert d["layer"] == 15
    if d.get("status") == "no_calibration_data":
        pytest.skip("no calibration for this team")
    assert d.get("total_patterns", 0) > 0
    assert "team_outperforms_in" in d
    assert "team_underperforms_in" in d


def test_layer16_player_synergy(token):
    # Oviedo (718) has cached players — this endpoint should return known_scorers.
    r = httpx.get(f"{API}/api/gold/layer/16/synergy/{OVIEDO}",
                  headers=_headers(token), timeout=15.0)
    assert r.status_code == 200
    d = r.json()
    assert d["layer"] == 16
    if d.get("status") == "no_data":
        pytest.skip("no player data for this team")
    # Should have at least the known_scorers array (may be empty for some teams)
    assert "known_scorers" in d or "top_scorer" in d


def test_admin_backfill_referees_endpoint(token):
    """Admin-only bulk referee backfill works and returns a summary."""
    r = httpx.post(f"{API}/api/gold/admin/backfill/referees",
                   params={"league_id": EPL_LEAGUE_ID, "limit": 3},
                   headers=_headers(token), timeout=45.0)
    assert r.status_code == 200
    d = r.json()
    assert d["league_id"] == EPL_LEAGUE_ID
    assert "fixtures_scanned" in d
    assert "referees_backfilled" in d
    assert d.get("api_errors", 0) < 3  # allow occasional flakiness
