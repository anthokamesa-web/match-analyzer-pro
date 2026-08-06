"""Iter 209d — verify expanded `_evaluate_prediction` parser coverage.

We unblock the markets that were storing predictions but never producing
outcomes:
  * Classic / Quantum Correct Score (single + OR-list)
  * Quantum Asian Handicap (full line range incl. quarter lines)
  * Quantum Double Chance shorthand (1X / 12 / X2)
  * Quantum Goal Before 15' / 30' (first-goal minute)
  * O/U lines other than 2.5 (1.5 / 3.5)
"""
from __future__ import annotations

import pathlib
import sys

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from accuracy_tracker import _evaluate_prediction  # noqa: E402


def _m(mt, pred):
    return {"market_type": mt, "prediction": pred}


# ── Correct Score ───────────────────────────────────────────────────────
def test_correct_score_single_hit():
    assert _evaluate_prediction(_m("Correct Score", "1-1"), 1, 1) is True
    assert _evaluate_prediction(_m("Correct Score", "2-1"), 1, 1) is False


def test_correct_score_or_list_hit_first():
    # Classic-style "OR" list — True if ANY score matches.
    assert _evaluate_prediction(
        _m("Correct Score", "5-0 or 4-0 or 5-1"), 5, 0
    ) is True


def test_correct_score_or_list_hit_middle():
    assert _evaluate_prediction(
        _m("Correct Score", "5-0 or 4-0 or 5-1"), 4, 0
    ) is True


def test_correct_score_or_list_miss():
    assert _evaluate_prediction(
        _m("Correct Score", "5-0 or 4-0 or 5-1"), 1, 1
    ) is False


def test_correct_score_colon_separator():
    assert _evaluate_prediction(_m("Correct Score", "2:1"), 2, 1) is True


# ── Asian Handicap ──────────────────────────────────────────────────────
def test_ah_home_minus_half_wins_when_home_wins():
    # Pick "Home -0.5" → wins if home wins by any margin.
    assert _evaluate_prediction(_m("Asian Handicap", "Home -0.5"), 2, 1) is True


def test_ah_home_minus_half_loses_on_draw():
    assert _evaluate_prediction(_m("Asian Handicap", "Home -0.5"), 1, 1) is False


def test_ah_away_plus_one_half_covers_loss_by_one():
    # Pick "Away +1.5" → wins if away loses by <=1.
    assert _evaluate_prediction(_m("Asian Handicap", "Away +1.5"), 1, 0) is True
    # Away loses by 2 — loses.
    assert _evaluate_prediction(_m("Asian Handicap", "Away +1.5"), 3, 1) is False


def test_ah_home_zero_line_push_returns_none():
    # Pick "Home 0" with 1-1 draw → push (None / void).
    assert _evaluate_prediction(_m("Asian Handicap", "Home 0"), 1, 1) is None


def test_ah_home_minus_one_loses_on_one_goal_win():
    # Pick "Home -1" with 1-0 → push.  With 2-0 → win.  With 1-1 → loss.
    assert _evaluate_prediction(_m("Asian Handicap", "Home -1"), 1, 0) is None
    assert _evaluate_prediction(_m("Asian Handicap", "Home -1"), 2, 0) is True
    assert _evaluate_prediction(_m("Asian Handicap", "Home -1"), 1, 1) is False


# ── Double Chance (Quantum shorthand) ───────────────────────────────────
def test_dc_12_wins_when_no_draw():
    assert _evaluate_prediction(_m("Double Chance", "Home or Away (12)"), 2, 1) is True
    assert _evaluate_prediction(_m("Double Chance", "Home or Away (12)"), 0, 1) is True


def test_dc_12_loses_on_draw():
    assert _evaluate_prediction(_m("Double Chance", "Home or Away (12)"), 1, 1) is False


def test_dc_1x_wins_when_home_or_draw():
    assert _evaluate_prediction(_m("Double Chance", "(1X)"), 2, 0) is True
    assert _evaluate_prediction(_m("Double Chance", "(1X)"), 1, 1) is True
    assert _evaluate_prediction(_m("Double Chance", "(1X)"), 0, 2) is False


def test_dc_x2_wins_when_away_or_draw():
    assert _evaluate_prediction(_m("Double Chance", "(X2)"), 0, 2) is True
    assert _evaluate_prediction(_m("Double Chance", "(X2)"), 1, 1) is True
    assert _evaluate_prediction(_m("Double Chance", "(X2)"), 2, 0) is False


def test_dc_classic_long_form_still_works():
    assert _evaluate_prediction(
        _m("Double Chance", "Home Win or Draw"), 1, 1
    ) is True
    assert _evaluate_prediction(
        _m("Double Chance", "Away Win or Draw"), 0, 1
    ) is True


# ── Goal Before 15' / 30' ───────────────────────────────────────────────
def test_goal_before_15_yes_hits_when_first_goal_at_10():
    events = [{"minute": 10}, {"minute": 80}]
    assert _evaluate_prediction(
        _m("Goal Before 15'", "Yes"), 1, 1, events=events
    ) is True


def test_goal_before_15_yes_misses_when_first_goal_at_18():
    events = [{"minute": 18}]
    assert _evaluate_prediction(
        _m("Goal Before 15'", "Yes"), 1, 0, events=events
    ) is False


def test_goal_before_30_no_hits_when_no_first_half_goal():
    events = [{"minute": 65}]
    assert _evaluate_prediction(
        _m("Goal Before 30'", "No"), 1, 0, events=events
    ) is True


def test_goal_before_returns_none_without_events():
    # No events data → ungradable.
    assert _evaluate_prediction(
        _m("Goal Before 15'", "Yes"), 2, 0, events=None
    ) is None


def test_goal_before_no_goals_at_all():
    assert _evaluate_prediction(
        _m("Goal Before 15'", "Yes"), 0, 0, events=[]
    ) is False
    assert _evaluate_prediction(
        _m("Goal Before 15'", "No"), 0, 0, events=[]
    ) is True


# ── Over/Under at non-2.5 lines (Quantum O/U 1.5 + 3.5) ─────────────────
def test_ou_1_5_over():
    assert _evaluate_prediction(
        _m("Over/Under 1.5", "Over 1.5"), 1, 1
    ) is True
    assert _evaluate_prediction(
        _m("Over/Under 1.5", "Over 1.5"), 1, 0
    ) is False


def test_ou_3_5_under():
    assert _evaluate_prediction(
        _m("Over/Under 3.5", "Under 3.5"), 2, 1
    ) is True
    assert _evaluate_prediction(
        _m("Over/Under 3.5", "Under 3.5"), 3, 1
    ) is False
