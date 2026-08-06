"""
Iter 250 · Phase C expansion — tests for the API-Sports feature hydrator.

Uses mongomock_motor + monkeypatched `_get` so we never hit the real
API-Sports endpoint from CI.
"""
from __future__ import annotations

import pytest
import pytest_asyncio

try:
    from mongomock_motor import AsyncMongoMockClient
    _HAS_MOCK = True
except ImportError:
    _HAS_MOCK = False

pytestmark = pytest.mark.skipif(not _HAS_MOCK, reason="mongomock_motor not installed")


@pytest_asyncio.fixture
async def db():
    if not _HAS_MOCK:
        pytest.skip("mongomock_motor required")
    client = AsyncMongoMockClient()
    return client["ndakubet_test"]


# Fake API-Sports responses used by the monkeypatched _get
FAKE_STANDINGS = {
    "response": [{
        "league": {
            "standings": [[
                {"rank": 1, "team": {"id": 42},
                 "all": {"played": 20, "win": 15, "draw": 3, "lose": 2,
                         "goals": {"for": 48, "against": 15}},
                 "points": 48, "form": "WWWDW"},
                {"rank": 4, "team": {"id": 50},
                 "all": {"played": 20, "win": 12, "draw": 5, "lose": 3,
                         "goals": {"for": 38, "against": 20}},
                 "points": 41, "form": "WWDWL"},
            ]],
        },
    }],
}
FAKE_TEAM_STATS = {
    "response": {
        "fixtures": {"played": {"total": 20},
                     "wins": {"total": 15},
                     "draws": {"total": 3},
                     "loses": {"total": 2}},
        "goals": {"for": {"total": {"total": 48}},
                  "against": {"total": {"total": 15}}},
        "clean_sheet": {"total": 8},
        "failed_to_score": {"total": 2},
    },
}
FAKE_H2H = {
    "response": [
        {"score": {"fulltime": {"home": 2, "away": 1}}},
        {"score": {"fulltime": {"home": 0, "away": 0}}},
        {"score": {"fulltime": {"home": 3, "away": 2}}},
        {"score": {"fulltime": {"home": 1, "away": 1}}},
    ],
}
FAKE_INJURIES = {"response": [{"player": {"name": "Player X"}}]}  # 1 injured
FAKE_COACH = {"response": [{"career": [{"team": {"id": 42},
                                        "start": "2024-06-01"}]}]}
FAKE_ODDS = {
    "response": [{
        "bookmakers": [{"bets": [
            {"name": "Match Winner", "values": [
                {"value": "Home", "odd": "1.85"},
                {"value": "Draw", "odd": "3.60"},
                {"value": "Away", "odd": "4.20"},
            ]},
            {"name": "Both Teams Score", "values": [
                {"value": "Yes", "odd": "1.72"},
                {"value": "No", "odd": "2.10"},
            ]},
        ]}],
    }],
}


def _fake_get(endpoint, params, api_key):
    if "standings" in endpoint:
        return FAKE_STANDINGS
    if "teams/statistics" in endpoint:
        return FAKE_TEAM_STATS
    if "headtohead" in endpoint:
        return FAKE_H2H
    if "injuries" in endpoint:
        return FAKE_INJURIES
    if "coachs" in endpoint:
        return FAKE_COACH
    if "odds" in endpoint:
        return FAKE_ODDS
    return None


@pytest.mark.asyncio
async def test_hydrate_fills_all_supported_families(db, monkeypatch):
    import apisports_feature_collector as apisports
    monkeypatch.setattr(apisports, "_get", _fake_get)
    monkeypatch.setattr(apisports, "_api_key", lambda: "fake-key")

    hydrator = apisports.ApiSportsFeatureHydrator(db)
    # Force api_key since the class captures it in __init__
    hydrator.api_key = "fake-key"

    match_doc = {
        "fixture_id": 9001,
        "home_team": {"id": 42, "name": "Arsenal"},
        "away_team": {"id": 50, "name": "Man City"},
        "league": {"id": 39, "name": "Premier League", "season": 2025},
    }
    res = await hydrator.hydrate_fixture(9001, match_doc)
    assert res["fixture_id"] == 9001
    assert res["keys_written"] > 15
    keys = set(res["keys"])

    # Standings family
    assert {"table_home_pos", "table_away_pos", "table_pos_gap",
            "table_home_ppg_season", "table_home_form_index"}.issubset(keys)
    # Team stats family
    assert {"form_h_wins_l10", "form_h_ppg_l10", "form_h_gf_l10",
            "form_a_wins_l10", "form_a_gf_l10"}.issubset(keys)
    # H2H family
    assert {"h2h_meetings_l10", "h2h_btts_pct_l10",
            "h2h_over_25_pct_l10", "h2h_avg_goals_l10"}.issubset(keys)
    # Squad family
    assert {"squad_home_key_players_out",
            "squad_away_key_players_out",
            "squad_home_manager_days_in_role"}.issubset(keys)
    # Market family
    assert {"mkt_closing_1x2_home", "mkt_btts_yes_odds",
            "mkt_closing_1x2_draw"}.issubset(keys)


@pytest.mark.asyncio
async def test_hydrate_persists_to_feature_store(db, monkeypatch):
    import apisports_feature_collector as apisports
    from betsapi_feature_collector import FeatureStore
    monkeypatch.setattr(apisports, "_get", _fake_get)
    monkeypatch.setattr(apisports, "_api_key", lambda: "fake-key")

    store = FeatureStore(db)
    hydrator = apisports.ApiSportsFeatureHydrator(db, store)
    hydrator.api_key = "fake-key"

    match_doc = {
        "fixture_id": 9002,
        "home_team": {"id": 42, "name": "Arsenal"},
        "away_team": {"id": 50, "name": "Man City"},
        "league": {"id": 39, "season": 2025},
    }
    await hydrator.hydrate_fixture(9002, match_doc)

    doc = await store.get(9002)
    assert doc is not None
    features = doc.get("features") or {}
    # Sanity — h2h_meetings_l10 from FAKE_H2H should be 4
    assert features.get("h2h_meetings_l10") == 4
    # h2h_avg_goals_l10 = (3+0+5+2)/4 = 2.5
    assert abs(features.get("h2h_avg_goals_l10") - 2.5) < 1e-6
    # h2h_btts_pct_l10 = 3/4 (2-1, 3-2, 1-1 all have both≥1; 0-0 doesn't) = 75.0
    assert features.get("h2h_btts_pct_l10") == 75.0


@pytest.mark.asyncio
async def test_hydrate_survives_missing_ids(db, monkeypatch):
    import apisports_feature_collector as apisports
    monkeypatch.setattr(apisports, "_get", _fake_get)

    hydrator = apisports.ApiSportsFeatureHydrator(db)
    hydrator.api_key = "fake-key"

    # Missing away team id — should short-circuit cleanly
    match_doc = {"fixture_id": 9003, "home_team": {"id": 42},
                 "away_team": {}, "league": {"id": 39}}
    res = await hydrator.hydrate_fixture(9003, match_doc)
    assert res["status"] == "insufficient_ids"


@pytest.mark.asyncio
async def test_hydrate_no_api_key_shortcircuits(db, monkeypatch):
    import apisports_feature_collector as apisports
    monkeypatch.setattr(apisports, "_get", _fake_get)

    hydrator = apisports.ApiSportsFeatureHydrator(db)
    hydrator.api_key = None
    res = await hydrator.hydrate_fixture(9004, {"fixture_id": 9004})
    assert res["status"] == "no_api_key"


@pytest.mark.asyncio
async def test_combined_hydrator_merges_both_sources(db, monkeypatch):
    import apisports_feature_collector as apisports
    monkeypatch.setattr(apisports, "_get", _fake_get)
    monkeypatch.setattr(apisports, "_api_key", lambda: "fake-key")

    # Seed a match doc so CombinedFeatureHydrator finds it
    await db["matches"].insert_one({
        "fixture_id": 9005,
        "home_team": {"id": 42, "name": "Arsenal"},
        "away_team": {"id": 50, "name": "Man City"},
        "league": {"id": 39, "season": 2025},
    })

    combined = apisports.CombinedFeatureHydrator(db)
    # Force API key on the sub-hydrator
    combined.apisports.api_key = "fake-key"
    # Kill BetsAPI to isolate the test
    combined.bets.b365 = None

    res = await combined.hydrate_fixture(9005)
    assert res["fixture_id"] == 9005
    assert "apisports" in res
    assert res.get("total_keys_filled", 0) > 15
    assert res.get("schema_coverage_pct", 0) > 5.0
