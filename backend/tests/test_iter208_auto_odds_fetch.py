"""Iter 208 — verify the AH + Goal Timing auto-odds-fetch wiring.

Mocks `odds_fetcher.fetch_ah_lines` / `fetch_goal_timing_lines` to
confirm the analyze endpoints call them with the right fixture_id and
honour the `odds_source` field downstream.
"""
import asyncio
from unittest.mock import patch

from fastapi import FastAPI
from fastapi.testclient import TestClient
from motor.motor_asyncio import AsyncIOMotorClient
import os


def _make_client():
    """Build a minimal FastAPI app mounting just the AH + GT routers."""
    app = FastAPI()
    cli = AsyncIOMotorClient(os.environ.get("MONGO_URL", "mongodb://localhost:27017"))
    db = cli[os.environ.get("DB_NAME", "test_db_208")]

    def _fake_user():
        return {"id": "test-user", "email": "test@x.com"}

    from routes.asian_handicap_routes import build_asian_handicap_router
    from routes.goal_timing_routes import build_goal_timing_router
    app.include_router(build_asian_handicap_router(db, _fake_user), prefix="/api")
    app.include_router(build_goal_timing_router(db, _fake_user), prefix="/api")
    return TestClient(app)


def test_ah_endpoint_auto_fetches_odds_when_fixture_id_supplied():
    client = _make_client()
    fake_lines = {-0.5: {"home_odds": 2.10, "away_odds": 1.80},
                  0.0:  {"home_odds": 1.95, "away_odds": 1.95}}
    with patch.dict(os.environ, {"RAPIDAPI_KEY": "test_key"}), \
         patch("odds_fetcher.fetch_ah_lines", return_value=fake_lines) as mocked:
        r = client.post("/api/asian-handicap/analyze", json={
            "home_team": "Coritiba", "away_team": "Bahia",
            "league": "Serie A",
            "lambda_home": 1.35, "lambda_away": 1.50, "rho": 0.10,
            "fixture_id": 1492271,
            "mc_iterations": 1000,
        })
    assert r.status_code == 200
    body = r.json()
    assert body.get("odds_source") == "api-sports"
    assert mocked.called
    # And the called fixture_id matches.
    args, _ = mocked.call_args
    assert args[1] == 1492271


def test_ah_endpoint_skips_autofetch_when_market_lines_provided():
    client = _make_client()
    with patch("odds_fetcher.fetch_ah_lines") as mocked:
        r = client.post("/api/asian-handicap/analyze", json={
            "home_team": "X", "away_team": "Y", "league": "L",
            "lambda_home": 1.4, "lambda_away": 1.2, "rho": 0.10,
            "market_lines": {"-0.5": {"home_odds": 2.0, "away_odds": 1.9}},
            "fixture_id": 12345,
            "mc_iterations": 1000,
        })
    assert r.status_code == 200
    assert r.json().get("odds_source") == "manual"
    assert not mocked.called


def test_ah_endpoint_no_odds_source_when_provider_empty():
    client = _make_client()
    with patch("odds_fetcher.fetch_ah_lines", return_value=None), \
         patch("odds_fetcher.fetch_ah_lines_betsapi", return_value=None):
        r = client.post("/api/asian-handicap/analyze", json={
            "home_team": "X", "away_team": "Y", "league": "L",
            "lambda_home": 1.4, "lambda_away": 1.2, "rho": 0.10,
            "fixture_id": 999999,
            "mc_iterations": 1000,
        })
    assert r.status_code == 200
    body = r.json()
    assert body.get("odds_source") is None
    # Honest no-bet message instead of "No market odds supplied".
    pick = body.get("top_pick")
    reason = (body.get("no_bet_reason") or "") + " " + str(pick or "")
    assert "API-Sports or BetsAPI" in (body.get("no_bet_reason") or "")


def test_goal_timing_endpoint_auto_fetches_when_fixture_id_supplied():
    client = _make_client()
    fake_lines = {
        "ht_over_0_5": {"odds": 1.65},
        "ht_btts":     {"odds": 4.20},
    }
    with patch.dict(os.environ, {"RAPIDAPI_KEY": "test_key"}), \
         patch("odds_fetcher.fetch_goal_timing_lines", return_value=fake_lines) as mocked:
        r = client.post("/api/goal-timing/analyze", json={
            "home_team": "X", "away_team": "Y", "league": "L",
            "lambda_home": 1.4, "lambda_away": 1.2,
            "fixture_id": 555,
            "mc_iterations": 1000,
        })
    assert r.status_code == 200
    assert r.json().get("odds_source") == "api-sports"
    assert mocked.called
    args, _ = mocked.call_args
    assert args[1] == 555
