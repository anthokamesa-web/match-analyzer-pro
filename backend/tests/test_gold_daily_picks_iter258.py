"""Iter 258 — Tests for GOLD Daily Picks (compile + settle + accuracy overview)."""
import pytest
from datetime import datetime, timezone

from gold_daily_picks import (
    _extract_main_pick,
    _extract_ht_pick,
    _extract_dc_pick,
    _extract_btts_pick,
    _extract_ht_btts_pick,
    _grade_pick,
    _summarise,
)


def test_extract_main_pick_from_1x2():
    pred = {"markets": {"1x2": {"prediction": "Home Win", "confidence": 78.5}}}
    out = _extract_main_pick(pred)
    assert out is not None
    market, label, conf = out
    assert market == "1X2"
    assert label == "Home Win"
    assert conf == 78.5


def test_extract_main_pick_upgrades_draw_to_dnb_if_dnb_stronger():
    pred = {"markets": {
        "1x2": {"prediction": "Draw", "confidence": 40.0},
        "draw_no_bet": {"home": 0.6, "away": 0.4, "recommended": "home"},
    }}
    out = _extract_main_pick(pred)
    assert out is not None
    market, label, conf = out
    assert market == "DNB"
    assert label == "Home"
    assert conf == 60.0


def test_extract_ht_pick_prefers_ht_over_under_when_high():
    pred = {"markets": {
        "half_time_result": {"home": 0.30, "draw": 0.55, "away": 0.15},
        "first_half_goals": {"over_0_5": 0.85, "over_1_5": 0.40},
    }}
    out = _extract_ht_pick(pred)
    assert out is not None
    market, label, conf = out
    # HT draw is skipped; HT Over 0.5 (85%) beats HT Under 1.5 (60%)
    assert market == "HT Over/Under 0.5"
    assert label == "Over 0.5"
    assert conf == 85.0


def test_extract_dc_pick_picks_max():
    pred = {"markets": {"double_chance": {"1X": 0.65, "12": 0.55, "X2": 0.75}}}
    out = _extract_dc_pick(pred)
    assert out is not None
    _, label, conf = out
    assert "X2" in label
    assert conf == 75.0


def test_extract_btts_pick_prefers_yes_when_higher():
    pred = {"markets": {"btts": {"yes": 0.72, "no": 0.28}}}
    market, label, conf = _extract_btts_pick(pred)
    assert market == "BTTS"
    assert label == "Yes"
    assert conf == 72.0


def test_extract_btts_pick_prefers_no_when_higher():
    pred = {"markets": {"btts": {"yes": 0.35, "no": 0.65}}}
    market, label, conf = _extract_btts_pick(pred)
    assert market == "BTTS"
    assert label == "No"
    assert conf == 65.0


def test_extract_ht_btts_pick_returns_ht_prefix():
    pred = {"markets": {"half_time_btts": {"yes": 0.15, "no": 0.85}}}
    market, label, conf = _extract_ht_btts_pick(pred)
    assert market == "HT BTTS"
    assert label == "No"
    assert conf == 85.0


def test_grade_pick_btts_yes_hit():
    pick = {"market_type": "BTTS", "prediction": "Yes"}
    assert _grade_pick(pick, {"status": "FT", "goals_home": 2, "goals_away": 1}) == "hit"
    assert _grade_pick(pick, {"status": "FT", "goals_home": 3, "goals_away": 0}) == "miss"


def test_grade_pick_ht_btts_no_hit():
    pick = {"market_type": "HT BTTS", "prediction": "No"}
    # HT 0-0, FT 2-2 → HT BTTS No hits
    assert _grade_pick(pick, {"status": "FT", "goals_home": 2, "goals_away": 2,
                               "ht_home": 0, "ht_away": 0}) == "hit"
    # HT 1-1, FT 2-2 → HT BTTS Yes → No misses
    assert _grade_pick(pick, {"status": "FT", "goals_home": 2, "goals_away": 2,
                               "ht_home": 1, "ht_away": 1}) == "miss"


def test_grade_pick_hit_1x2_home_win():
    pick = {"market_type": "1X2", "prediction": "Home Win"}
    m = {"status": "FT", "goals_home": 2, "goals_away": 1}
    assert _grade_pick(pick, m) == "hit"


def test_grade_pick_miss_1x2_home_win_when_away():
    pick = {"market_type": "1X2", "prediction": "Home Win"}
    m = {"status": "FT", "goals_home": 0, "goals_away": 2}
    assert _grade_pick(pick, m) == "miss"


def test_grade_pick_dnb_void_on_draw():
    pick = {"market_type": "DNB", "prediction": "Home"}
    m = {"status": "FT", "goals_home": 1, "goals_away": 1}
    assert _grade_pick(pick, m) == "void"


def test_grade_pick_pending_when_not_finished():
    pick = {"market_type": "1X2", "prediction": "Home Win"}
    m = {"status": "NS", "goals_home": None, "goals_away": None}
    assert _grade_pick(pick, m) == "pending"


def test_grade_pick_double_chance_1x():
    pick = {"market_type": "Double Chance", "prediction": "Home Win or Draw (1X)"}
    # Home wins → 1X hits
    assert _grade_pick(pick, {"status": "FT", "goals_home": 2, "goals_away": 1}) == "hit"
    # Draw → 1X hits
    assert _grade_pick(pick, {"status": "FT", "goals_home": 1, "goals_away": 1}) == "hit"
    # Away wins → 1X misses
    assert _grade_pick(pick, {"status": "FT", "goals_home": 0, "goals_away": 2}) == "miss"


def test_grade_pick_ht_over_under():
    pick = {"market_type": "HT Over/Under 1.5", "prediction": "Under 1.5"}
    # HT 0-0 → total 0 < 1.5 → hit
    assert _grade_pick(pick, {"status": "FT", "goals_home": 0, "goals_away": 0,
                               "ht_home": 0, "ht_away": 0}) == "hit"
    # HT 1-1 → total 2 > 1.5 → miss
    assert _grade_pick(pick, {"status": "FT", "goals_home": 1, "goals_away": 1,
                               "ht_home": 1, "ht_away": 1}) == "miss"


def test_summarise_computes_hit_rate():
    picks = [
        {"outcome": "hit", "confidence": 80},
        {"outcome": "hit", "confidence": 85},
        {"outcome": "miss", "confidence": 70},
        {"outcome": "void", "confidence": 65},
        {"outcome": "pending", "confidence": 60},
    ]
    s = _summarise(picks, [], [])
    assert s["main"]["hits"] == 2
    assert s["main"]["misses"] == 1
    assert s["main"]["voids"] == 1
    assert s["main"]["pending"] == 1
    assert s["main"]["graded"] == 3
    assert s["main"]["hit_rate_pct"] == 66.7
    assert s["main"]["avg_confidence"] == 72.0
