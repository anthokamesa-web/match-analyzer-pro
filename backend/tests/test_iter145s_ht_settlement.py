"""Iter 145s — Verify HT-market settlement uses HT score, not FT.

The bug: the frontend `computeLiveEdge` was checking the full-match
running score for HT BTTS / HT Result / HT Over-Under markets, so a
2nd-half goal could flip a correctly-predicted 1st-half pick from
"Pending" to "Lost".  The backend grader was already correct — this
test pins that correctness so it doesn't regress.
"""
import sys

sys.path.insert(0, "/app/backend")
from accuracy_tracker import _evaluate_prediction


def test_ht_btts_no_with_one_goal_in_first_half_is_a_win():
    """User's reported bug: HT 0-1, HT BTTS=No must grade as WIN."""
    m = {"market_type": "HT BTTS", "prediction": "No"}
    assert _evaluate_prediction(m, home_goals=1, away_goals=1, ht_home=0, ht_away=1) is True


def test_ht_btts_no_with_both_scoring_in_first_half_is_a_loss():
    m = {"market_type": "HT BTTS", "prediction": "No"}
    assert _evaluate_prediction(m, home_goals=2, away_goals=2, ht_home=1, ht_away=1) is False


def test_ht_btts_yes_with_one_team_scoring_in_first_half_is_a_loss():
    m = {"market_type": "HT BTTS", "prediction": "Yes"}
    assert _evaluate_prediction(m, home_goals=2, away_goals=1, ht_home=0, ht_away=1) is False


def test_full_btts_no_with_1_1_ft_is_a_loss():
    """Full-match BTTS must still use the FT goals."""
    m = {
        "market_type": "Both Teams to Score (BTTS)",
        "prediction": "No - Both Teams Won't Score",
    }
    assert _evaluate_prediction(m, home_goals=1, away_goals=1, ht_home=0, ht_away=1) is False


def test_ht_ou_05_over_with_one_first_half_goal_is_a_win():
    m = {"market_type": "HT O/U 0.5", "prediction": "Over 0.5"}
    assert _evaluate_prediction(m, home_goals=2, away_goals=2, ht_home=0, ht_away=1) is True


def test_ht_ou_05_under_with_no_first_half_goals_is_a_win():
    m = {"market_type": "HT O/U 0.5", "prediction": "Under 0.5"}
    assert _evaluate_prediction(m, home_goals=3, away_goals=3, ht_home=0, ht_away=0) is True


def test_ht_result_home_with_home_leading_at_ht_is_a_win():
    m = {"market_type": "HT Result", "prediction": "Home"}
    # Away come back in 2H — must still grade as WIN by HT.
    assert _evaluate_prediction(m, home_goals=1, away_goals=3, ht_home=1, ht_away=0) is True


def test_ht_market_with_missing_ht_score_is_ungraded():
    """If HT score isn't available we must NOT guess — return None."""
    m = {"market_type": "HT BTTS", "prediction": "No"}
    assert _evaluate_prediction(m, home_goals=1, away_goals=1, ht_home=None, ht_away=None) is None
