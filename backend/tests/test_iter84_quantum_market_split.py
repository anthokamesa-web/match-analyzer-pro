"""Iter 84 — Quantum accuracy `by_market` splits binary-side markets
into independent rows (BTTS Yes/No, HT BTTS Yes/No, HT O/U 0.5, Goal
Before 15' Yes/No, Over/Under 1.5, Over/Under 2.5, Over/Under 3.5).

Tests cover the shared `_display_market_key` helper end-to-end; the
Mongo aggregation itself is exercised by a smoke test at the route
level via the live endpoint.
"""
from __future__ import annotations

from accuracy_tracker import _display_market_key


# ────────────────────────────────────────────────────────────────
# BTTS + HT BTTS (already split in Iter 76 — regression coverage)
# ────────────────────────────────────────────────────────────────
def test_btts_yes_maps_to_btts_yes_row():
    assert _display_market_key("Both Teams to Score (BTTS)", "Yes - Both Teams Will Score") == "BTTS Yes"


def test_btts_no_maps_to_btts_no_row():
    assert _display_market_key("Both Teams to Score (BTTS)", "No - Both Teams Won't Score") == "BTTS No"


def test_ht_btts_yes_and_no_split():
    assert _display_market_key("HT BTTS", "Yes") == "HT BTTS Yes"
    assert _display_market_key("HT BTTS", "No") == "HT BTTS No"


# ────────────────────────────────────────────────────────────────
# Iter 84 — new binary-side markets
# ────────────────────────────────────────────────────────────────
def test_goal_before_15_yes_no_split():
    assert _display_market_key("Goal Before 15'", "Yes") == "Goal Before 15' Yes"
    assert _display_market_key("Goal Before 15'", "No") == "Goal Before 15' No"


def test_ht_over_under_05_split():
    assert _display_market_key("HT O/U 0.5", "Over 0.5 HT") == "HT Over 0.5 Goals"
    assert _display_market_key("HT O/U 0.5", "Under 0.5 HT") == "HT Under 0.5 Goals"


def test_ht_over_under_15_split():
    assert _display_market_key("HT O/U 1.5", "Over 1.5 HT") == "HT Over 1.5 Goals"
    assert _display_market_key("HT O/U 1.5", "Under 1.5 HT") == "HT Under 1.5 Goals"


def test_ft_over_under_15_split():
    assert _display_market_key("Over/Under 1.5", "Over 1.5 Goals") == "Over 1.5 Goals"
    assert _display_market_key("Over/Under 1.5", "Under 1.5 Goals") == "Under 1.5 Goals"


def test_ft_over_under_25_split():
    assert _display_market_key("Over/Under 2.5", "Over 2.5 Goals") == "Over 2.5 Goals"
    assert _display_market_key("Over/Under 2.5", "Under 2.5 Goals") == "Under 2.5 Goals"


def test_ft_over_under_35_split():
    assert _display_market_key("Over/Under 3.5", "Over 3.5 Goals") == "Over 3.5 Goals"
    assert _display_market_key("Over/Under 3.5", "Under 3.5 Goals") == "Under 3.5 Goals"


# ────────────────────────────────────────────────────────────────
# Non-split markets pass through unchanged
# ────────────────────────────────────────────────────────────────
def test_1x2_pass_through():
    assert _display_market_key("1X2", "Home Win") == "1X2"
    assert _display_market_key("1X2", "Away Win") == "1X2"


def test_correct_score_pass_through():
    assert _display_market_key("Correct Score", "1-1") == "Correct Score"


def test_dnb_pass_through():
    assert _display_market_key("Draw No Bet (DNB)", "Home Win (Draw Refunded)") == "Draw No Bet (DNB)"


def test_double_chance_pass_through():
    assert _display_market_key("Double Chance", "Home or Away (12)") == "Double Chance"


def test_ht_result_pass_through():
    """HT Result is NOT direction-split (it's 3-way, not binary)."""
    assert _display_market_key("HT Result", "Draw (HT)") == "HT Result"


def test_asian_handicap_pass_through():
    assert _display_market_key("Asian Handicap", "Home +1.5") == "Asian Handicap"


# ────────────────────────────────────────────────────────────────
# Edge cases
# ────────────────────────────────────────────────────────────────
def test_missing_prediction_keeps_generic_key():
    """When the prediction is missing / unrecognised, fall back to
    the raw market_type so we don't silently drop the row."""
    assert _display_market_key("Over/Under 2.5", None) == "Over/Under 2.5"
    assert _display_market_key("Over/Under 2.5", "") == "Over/Under 2.5"
    assert _display_market_key("Over/Under 2.5", "Unknown") == "Over/Under 2.5"


def test_case_insensitive_prediction_matching():
    """Prediction strings are case-insensitive when detecting side."""
    assert _display_market_key("BTTS", "yes") == "BTTS"          # BTTS alias not mapped — falls through
    assert _display_market_key("Both Teams to Score (BTTS)", "YES") == "BTTS Yes"
    assert _display_market_key("Over/Under 2.5", "OVER 2.5 Goals") == "Over 2.5 Goals"


def test_unknown_market_type_pass_through():
    """Unknown market_type strings pass through unchanged."""
    assert _display_market_key("Corners Over 9.5", "Over 9.5") == "Corners Over 9.5"
