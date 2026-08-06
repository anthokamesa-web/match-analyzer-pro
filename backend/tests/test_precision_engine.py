"""
Tests for precision_engine (Iter 92).
Pure math verification — no DB or upstream calls.
"""

import math
import pytest
from precision_engine import (
    recency_weighted_form_score,
    strength_of_schedule_factor,
    rest_days_factor,
    dominance_score,
    dominance_factor,
    split_strength,
    apply_precision,
)


# -------- recency-weighted form ---------------------------------------------
def test_recency_form_empty():
    assert recency_weighted_form_score([]) == 0.5


def test_recency_form_all_wins():
    matches = [{"result": "W"}] * 10
    s = recency_weighted_form_score(matches)
    assert 0.99 < s <= 1.0


def test_recency_form_all_losses():
    s = recency_weighted_form_score([{"result": "L"}] * 10)
    assert 0.0 <= s < 0.01


def test_recency_form_recent_matters_more():
    # Recent W, old Ls → should beat all-Ls
    recent_win = [{"result": "W"}] + [{"result": "L"}] * 9
    all_loss = [{"result": "L"}] * 10
    assert recency_weighted_form_score(recent_win) > recency_weighted_form_score(all_loss)


# -------- strength of schedule ----------------------------------------------
def test_sos_neutral_when_no_data():
    assert strength_of_schedule_factor([]) == 1.0


def test_sos_boost_for_strong_opponents():
    matches = [{"opponent_elo": 1700}] * 5  # +200 ELO
    f = strength_of_schedule_factor(matches)
    assert f > 1.0
    assert f <= 1.15  # cap


def test_sos_fade_for_weak_opponents():
    matches = [{"opponent_elo": 1300}] * 5  # -200 ELO
    f = strength_of_schedule_factor(matches)
    assert f < 1.0
    assert f >= 0.85


# -------- rest days ----------------------------------------------------------
def test_rest_days_neutral_when_missing():
    assert rest_days_factor(None, 1700_000_000) == 1.0
    assert rest_days_factor(1700_000_000, None) == 1.0


def test_rest_days_fatigue_for_short_turnaround():
    fixture = 1700_000_000
    last = fixture - 2 * 86400  # 2 days
    assert rest_days_factor(last, fixture) < 1.0


def test_rest_days_boost_for_long_rest():
    fixture = 1700_000_000
    last = fixture - 9 * 86400
    assert rest_days_factor(last, fixture) > 1.0


# -------- dominance ----------------------------------------------------------
def test_dominance_blowouts():
    matches = [{"goals_for": 4, "goals_against": 0}] * 5
    s = dominance_score(matches)
    assert s > 0.9


def test_dominance_neutral_mixed():
    matches = [
        {"goals_for": 2, "goals_against": 2},
        {"goals_for": 1, "goals_against": 3},
        {"goals_for": 3, "goals_against": 1},
    ]
    s = dominance_score(matches)
    assert -0.1 < s < 0.1


def test_dominance_factor_centred():
    assert dominance_factor(0, 0) == 1.0


def test_dominance_factor_caps():
    # Extreme spread shouldn't blow past the 0.92..1.08 band
    assert dominance_factor(1, -1) <= 1.08
    assert dominance_factor(-1, 1) >= 0.92


# -------- split strength -----------------------------------------------------
def test_split_falls_back_when_no_context():
    s = split_strength([], "home", overall_xg_for=1.5, overall_xg_against=1.2)
    assert s["xg_for"] == 1.5
    assert s["xg_against"] == 1.2


def test_split_blends_70_30():
    matches = [{"venue": "home", "goals_for": 3, "goals_against": 0}] * 5
    s = split_strength(matches, "home", overall_xg_for=1.0, overall_xg_against=1.0)
    # 0.7 * 3 + 0.3 * 1 = 2.4
    assert abs(s["xg_for"] - 2.4) < 1e-6


# -------- compose ------------------------------------------------------------
def _h(n_w, n_d, n_l, opp_elo=1500, gf=2, ga=1, venue="home"):
    matches = []
    for r, n in (("W", n_w), ("D", n_d), ("L", n_l)):
        for _ in range(n):
            matches.append({"result": r, "opponent_elo": opp_elo,
                            "goals_for": gf, "goals_against": ga, "venue": venue})
    return matches


def test_compose_no_change_for_balanced_inputs():
    res = apply_precision(
        base_probability=0.50,
        home_history=_h(3, 3, 3),
        away_history=_h(3, 3, 3, venue="away"),
    )
    assert abs(res["adjusted_probability"] - 0.50) < 0.05


def test_compose_strong_home_pushes_prob_up():
    res = apply_precision(
        base_probability=0.50,
        home_history=_h(8, 1, 1, opp_elo=1600, gf=3, ga=0),
        away_history=_h(1, 2, 7, opp_elo=1400, gf=0, ga=2, venue="away"),
    )
    assert res["adjusted_probability"] > 0.55
    assert res["precision_score"] > 0.5


def test_compose_caps_at_pp_limit():
    res = apply_precision(
        base_probability=0.50,
        home_history=_h(10, 0, 0, opp_elo=1900, gf=5, ga=0),
        away_history=_h(0, 0, 10, opp_elo=1100, gf=0, ga=4, venue="away"),
    )
    # Even with extreme inputs, cap is +15pp
    assert res["adjusted_probability"] <= 0.65 + 1e-6
    assert "factors" in res


if __name__ == "__main__":
    pytest.main([__file__, "-v"])
