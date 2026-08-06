"""Unit tests for the strategy & Betway-bet settler."""
from __future__ import annotations

import pytest
from unittest.mock import AsyncMock, MagicMock

import strategy_settler as ss


def test_verdict_won_when_all_true():
    assert ss._verdict_for_parlay([True, True, True]) == "won"


def test_verdict_lost_when_any_false():
    assert ss._verdict_for_parlay([True, False, True]) == "lost"


def test_verdict_pending_when_any_none():
    assert ss._verdict_for_parlay([True, None, False]) == "pending"


def test_verdict_lost_when_all_outcomes_false():
    assert ss._verdict_for_parlay([False, False]) == "lost"


def test_verdict_pending_for_empty_list():
    assert ss._verdict_for_parlay([]) == "pending"


def test_candidate_markets_double_chance():
    cands = ss._candidate_markets("Double Chance")
    assert "double chance" in cands


def test_candidate_markets_btts_aliases():
    cands = ss._candidate_markets("BTTS")
    assert any("both teams" in c for c in cands)


def test_candidate_picks_short_codes():
    assert "home win or draw" in ss._candidate_picks("1X")
    assert "away win or draw" in ss._candidate_picks("X2")
    assert "draw" in ss._candidate_picks("X")


def test_match_result_row_matches_dc_short_code():
    rows = [
        {"market_type": "Double Chance",
         "prediction": "Home Win or Draw", "outcome": True},
        {"market_type": "BTTS",
         "prediction": "Yes", "outcome": False},
    ]
    row = ss._match_result_row(rows, "Double Chance", "1X")
    assert row is not None
    assert row["outcome"] is True


def test_match_result_row_returns_none_when_no_market_match():
    rows = [
        {"market_type": "BTTS", "prediction": "Yes", "outcome": True}
    ]
    row = ss._match_result_row(rows, "Asian Handicap", "Home -0.5")
    assert row is None


@pytest.mark.asyncio
async def test_grade_single_bet_pending_when_results_missing():
    db = MagicMock()
    db.prediction_results.find_one = AsyncMock(return_value=None)
    bet = {
        "id": "b1", "stake": 5.0,
        "selections": [{
            "match_id": "m1", "fixture_id": 12345,
            "home_team": "Spain", "away_team": "Saudi Arabia",
            "market_label": "Double Chance", "pick": "1X",
        }],
        "skipped_selections": [],
    }
    res = await ss._grade_single_bet(db, bet)
    assert res is None  # pending → caller skips writing


@pytest.mark.asyncio
async def test_grade_single_bet_won_returns_payout():
    db = MagicMock()
    db.prediction_results.find_one = AsyncMock(return_value={
        "fixture_id": 12345,
        "results": [{
            "market_type": "Double Chance",
            "prediction": "Home Win or Draw",
            "outcome": True,
        }],
    })
    bet = {
        "id": "b1", "stake": 5.0,
        "selections": [{
            "match_id": "m1", "fixture_id": 12345,
            "home_team": "Spain", "away_team": "Saudi Arabia",
            "market_label": "Double Chance", "pick": "1X",
            "odds": 1.5,
        }],
        "skipped_selections": [],
    }
    verdict, payout, _ = await ss._grade_single_bet(db, bet)
    assert verdict == "won"
    assert payout == 7.5  # 5 × 1.5


@pytest.mark.asyncio
async def test_grade_single_bet_lost_returns_zero_payout():
    db = MagicMock()
    db.prediction_results.find_one = AsyncMock(return_value={
        "fixture_id": 12345,
        "results": [{
            "market_type": "Double Chance",
            "prediction": "Home Win or Draw",
            "outcome": False,
        }],
    })
    bet = {
        "id": "b1", "stake": 5.0,
        "selections": [{
            "match_id": "m1", "fixture_id": 12345,
            "home_team": "Spain", "away_team": "Saudi Arabia",
            "market_label": "Double Chance", "pick": "1X",
            "odds": 2.0,
        }],
        "skipped_selections": [],
    }
    verdict, payout, _ = await ss._grade_single_bet(db, bet)
    assert verdict == "lost"
    assert payout == 0.0


@pytest.mark.asyncio
async def test_grade_single_bet_skips_skipped_selections():
    """Legs the bot removed at placement time shouldn't drag the
    parlay into 'pending' forever."""
    db = MagicMock()
    db.prediction_results.find_one = AsyncMock(return_value={
        "fixture_id": 12345,
        "results": [{
            "market_type": "Double Chance",
            "prediction": "Home Win or Draw",
            "outcome": True,
        }],
    })
    bet = {
        "id": "b1", "stake": 5.0,
        "selections": [
            {"fixture_id": 12345, "home_team": "Spain", "away_team": "Saudi Arabia",
             "market_label": "Double Chance", "pick": "1X", "odds": 1.5},
            {"fixture_id": 99999, "home_team": "Belgium", "away_team": "Iran",
             "market_label": "Double Chance", "pick": "1X"},
        ],
        "skipped_selections": [
            {"home_team": "Belgium", "away_team": "Iran"}
        ],
    }
    verdict, payout, leg_results = await ss._grade_single_bet(db, bet)
    assert verdict == "won"
    assert len(leg_results) == 1  # Belgium leg dropped
    assert payout == 7.5
