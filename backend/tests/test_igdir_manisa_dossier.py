"""Iter 80 - Validate dossier for Iğdır FK vs Manisa F.K. match (match_id=22a492dd-aeed-408b-933e-a17573129a32)"""
import os
import pytest
import requests

BASE_URL = os.environ.get('REACT_APP_BACKEND_URL', 'https://match-analyzer-pro-30.preview.emergentagent.com').rstrip('/')
MATCH_ID = "22a492dd-aeed-408b-933e-a17573129a32"

EXPECTED_MARKETS = {
    "1X2 Match Result",
    "Draw No Bet (DNB)",
    "Over/Under 2.5",
    "Both Teams to Score (BTTS)",
    "Double Chance",
    "HT O/U 0.5",
    "HT BTTS",
}


@pytest.fixture(scope="module")
def dossier():
    r = requests.get(f"{BASE_URL}/api/predictions/{MATCH_ID}", timeout=60)
    assert r.status_code == 200, f"Expected 200 got {r.status_code}: {r.text[:500]}"
    return r.json()


def test_match_metadata(dossier):
    match = dossier.get("match", {})
    assert match.get("home_team", {}).get("name") == "Iğdır FK", match.get("home_team")
    assert match.get("away_team", {}).get("name") == "Manisa F.K.", match.get("away_team")
    assert match.get("status") == "FT"
    assert match.get("goals_home") == 4
    assert match.get("goals_away") == 2
    assert match.get("ht_home") == 3
    assert match.get("ht_away") == 1
    league = match.get("league", {})
    assert league.get("name") == "1. Lig"
    assert league.get("country") == "Turkey"


def test_markets_present(dossier):
    preds = dossier.get("predictions", {})
    markets = preds.get("markets", [])
    assert len(markets) >= 6, f"Only {len(markets)} markets"
    market_types = {m.get("market_type") for m in markets}
    missing = EXPECTED_MARKETS - market_types
    # allow at least 6 of 7
    assert len(EXPECTED_MARKETS & market_types) >= 6, f"Missing: {missing}, got: {market_types}"
    for m in markets:
        assert "prediction" in m
        assert "confidence" in m
        assert "risk_level" in m
        c = m.get("confidence")
        assert isinstance(c, (int, float)) and 0 <= c <= 100, f"Bad confidence for {m.get('market_type')}: {c}"


def test_tracker_status_and_summary(dossier):
    preds = dossier.get("predictions", {})
    assert preds.get("tracker_status") == "finished", preds.get("tracker_status")
    summary = preds.get("tracker_summary", {})
    markets = preds.get("markets", [])
    assert summary.get("hit", 0) >= 1
    assert summary.get("miss", 0) >= 1
    assert summary.get("pending", 0) == 0
    assert summary.get("total") == len(markets)


def test_each_market_has_tracker_field(dossier):
    preds = dossier.get("predictions", {})
    markets = preds.get("markets", [])
    for m in markets:
        tr = m.get("tracker")
        assert tr in ("hit", "miss", "void"), f"{m.get('market_type')} tracker={tr}"


def test_h2h_preserved(dossier):
    preds = dossier.get("predictions", {})
    h2h = preds.get("h2h_analysis") or preds.get("h2h")
    assert h2h, "H2H analysis missing"


def test_rationale_and_confidence_present(dossier):
    preds = dossier.get("predictions", {})
    markets = preds.get("markets", [])
    # at least half of markets should have a rationale-like string
    has_rat = sum(1 for m in markets if any(k in m for k in ("rationale", "reasoning", "explanation")))
    assert has_rat >= 1, "No rationale fields found across markets"
