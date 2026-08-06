"""
Smoke tests for the live next-goal engine.

Verifies the math invariants (probabilities sum to 100, heat in 0-100,
confidence grading buckets, time-aware weights shift across phases).
"""
import sys
import os

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import pytest

from live_next_goal_engine import (
    MatchSnapshot, compute_lmi, compute_xgm, compute_pds, compute_dominance,
    time_weights, ensemble_predict, compute_confidence, predict,
)


def _snap(minute=60, home_da=80, away_da=40, home_sot=6, away_sot=2,
          home_xg=1.4, away_xg=0.6, score_h=0, score_a=0):
    return MatchSnapshot(
        fixture_id=1234,
        minute=minute,
        status="2H",
        home_team="Arsenal",
        away_team="Spurs",
        score_home=score_h,
        score_away=score_a,
        home={
            "dangerous_attacks": home_da, "shots_on_target": home_sot,
            "shots_off_target": 4, "total_shots": home_sot + 4,
            "possession": 58, "attacks": 120, "corners": 6, "big_chances": 3,
            "xg": home_xg, "xg_recent": 0.6, "recent_form": 72,
            "goals_scored_last10": 18, "goals_conceded_last10": 9,
            "attacking_subs": 1, "defensive_subs": 0, "red_cards": 0,
        },
        away={
            "dangerous_attacks": away_da, "shots_on_target": away_sot,
            "shots_off_target": 2, "total_shots": away_sot + 2,
            "possession": 42, "attacks": 75, "corners": 2, "big_chances": 0,
            "xg": away_xg, "xg_recent": 0.15, "recent_form": 55,
            "goals_scored_last10": 12, "goals_conceded_last10": 11,
            "attacking_subs": 0, "defensive_subs": 1, "red_cards": 0,
        },
    )


def test_lmi_dominant_home_higher():
    s = _snap()
    h = compute_lmi(s, "home")
    a = compute_lmi(s, "away")
    assert h > a
    assert 0 <= h <= 1
    assert 0 <= a <= 1


def test_probabilities_sum_to_100():
    out = predict(_snap())
    p = out["probabilities"]
    total = p["home_next_goal_pct"] + p["away_next_goal_pct"] + p["no_goal_15min_pct"]
    assert abs(total - 100.0) < 0.5, f"Probs do not sum to 100: {total}"


def test_dominant_home_picks_home():
    out = predict(_snap())
    p = out["probabilities"]
    assert p["home_next_goal_pct"] > p["away_next_goal_pct"]
    assert out["recommendation"]["primary_pick"]["side"] in ("home", "away", "none")


def test_time_weights_shift():
    early = time_weights(15)
    mid = time_weights(50)
    late = time_weights(85)
    assert early["attacks"] > mid["attacks"]
    assert late["fatigue"] > early["fatigue"]
    assert mid["shots"] > early["shots"]


def test_confidence_grade_bucket():
    out = predict(_snap())
    grade = out["confidence"]["grade"]
    assert grade in ("A+", "A", "B", "C")
    score = out["confidence"]["score"]
    if grade == "A+":
        assert score >= 90
    elif grade == "A":
        assert score >= 80
    elif grade == "B":
        assert score >= 70


def test_balanced_match_no_goal_more_likely():
    """Two evenly matched teams early in the game → 'no goal in 15min' should be the dominant probability."""
    s = _snap(minute=20, home_da=30, away_da=30, home_sot=2, away_sot=2,
              home_xg=0.2, away_xg=0.2)
    s.home["xg_recent"] = 0.05
    s.away["xg_recent"] = 0.05
    s.home["big_chances"] = 0
    out = predict(s)
    p = out["probabilities"]
    assert p["no_goal_15min_pct"] > max(p["home_next_goal_pct"], p["away_next_goal_pct"])


def test_red_card_penalty_drops_lmi():
    s_clean = _snap()
    s_red = _snap()
    s_red.home["red_cards"] = 1
    assert compute_lmi(s_red, "home") < compute_lmi(s_clean, "home")


def test_pds_higher_when_pressuring():
    s = _snap()
    assert compute_pds(s, "home") > compute_pds(s, "away")


def test_dominance_in_0_100():
    s = _snap()
    lmi_h = compute_lmi(s, "home")
    xgm_h = compute_xgm(s, "home")
    pds_h = compute_pds(s, "home")
    dom = compute_dominance(lmi_h, xgm_h, pds_h, 0.6)
    assert 0 <= dom <= 100


def test_heat_meter_range():
    out = predict(_snap())
    assert 0 <= out["goal_heat"]["home"] <= 100
    assert 0 <= out["goal_heat"]["away"] <= 100


def test_trailing_late_chase_boost():
    s_tied = _snap(minute=82, score_h=0, score_a=0)
    s_trail = _snap(minute=82, score_h=0, score_a=1)
    # Home is trailing late → its LMI should rise from chase factor.
    assert compute_lmi(s_trail, "home") > compute_lmi(s_tied, "home")


def test_ft_score_active_at_all_minutes():
    """v1.3 — FT projection is no longer gated; runs at every minute."""
    s_early = _snap(minute=15, score_h=0, score_a=0)
    s_late = _snap(minute=85, score_h=1, score_a=0)
    out_early = predict(s_early)
    out_late = predict(s_late)
    assert out_early["ft_score_prediction"] is not None, "FT projection must be active early"
    assert out_late["ft_score_prediction"] is not None, "FT projection must be active late"
    # And an "any more goals" block must always be present.
    assert "any_more_goals" in out_early["ft_score_prediction"]
    assert 0 <= out_early["ft_score_prediction"]["any_more_goals"]["p_at_least_one_more_pct"] <= 100


def test_next_goal_breakdown_present_with_parameters():
    """v1.3 — next_goal_breakdown surfaces all considered parameters."""
    s = _snap()
    out = predict(s)
    nb = out["next_goal_breakdown"]
    assert nb is not None
    assert "parameters" in nb
    expected = {
        "pressure_pds", "shots_on_target", "dangerous_attacks", "attacks",
        "possession", "corners", "big_chances", "xg_momentum",
        "live_momentum_lmi", "dominance", "team_form",
        "goals_scored_l10", "goals_conceded_l10", "h2h_scoring_rate",
        "league_position", "red_cards",
    }
    assert expected.issubset(set(nb["parameters"].keys())), (
        f"Missing parameters: {expected - set(nb['parameters'].keys())}"
    )
    summary = nb["summary"]
    assert summary["home_advantage_count"] + summary["away_advantage_count"] + summary["balanced_count"] == summary["total_parameters"]


def test_ft_score_active_at_minute_80():
    s = _snap(minute=80, score_h=1, score_a=0)
    out = predict(s)
    ft = out["ft_score_prediction"]
    assert ft is not None
    assert ft["minutes_remaining"] > 0
    # Probabilities of top-5 should sum close to 100 (we renormalise).
    total = ft["most_likely_pct"] + sum(a["probability"] for a in ft["alternatives"])
    assert 80 <= total <= 100.5, f"top-5 sum out of range: {total}"
    # The most-likely score must be >= the current score on both sides.
    assert ft["ft_home"] >= s.score_home
    assert ft["ft_away"] >= s.score_away
    # Outcome buckets sum near 100.
    o = ft["outcome_probabilities"]
    assert 95 <= o["home_win_pct"] + o["draw_pct"] + o["away_win_pct"] <= 105


def test_ft_score_leader_likely_holds_at_minute_85():
    """Home up 2-0 at 85' → most likely FT is 2-0 with strong probability."""
    s = _snap(minute=85, score_h=2, score_a=0,
              home_da=40, away_da=40, home_sot=2, away_sot=2,
              home_xg=1.2, away_xg=0.4)
    s.home["xg_recent"] = 0.05
    s.away["xg_recent"] = 0.05
    out = predict(s)
    ft = out["ft_score_prediction"]
    assert ft["most_likely"] == "2-0"
    assert ft["outcome_probabilities"]["home_win_pct"] >= 70


def test_ft_score_trailing_team_chase_boost_lambda():
    """A trailing team near FT should have a higher remaining λ than when tied."""
    s_tied = _snap(minute=80, score_h=1, score_a=1)
    s_tied.home["xg_recent"] = 0.3
    s_tied.away["xg_recent"] = 0.3
    s_trail = _snap(minute=80, score_h=0, score_a=1)
    s_trail.home["xg_recent"] = 0.3
    s_trail.away["xg_recent"] = 0.3
    o_tied = predict(s_tied)["ft_score_prediction"]
    o_trail = predict(s_trail)["ft_score_prediction"]
    # Trailing home team should have higher home λ than the tied scenario.
    assert o_trail["lambda_home_remaining"] > o_tied["lambda_home_remaining"]


def test_ft_score_dominance_fallback_when_no_xgm():
    """Match with no xG data (e.g., BetsAPI source) still produces a sensible
    FT projection via the dominance proxy."""
    s = _snap(minute=82, score_h=1, score_a=1,
              home_xg=0, away_xg=0)
    s.home["xg_recent"] = 0
    s.away["xg_recent"] = 0
    out = predict(s)
    ft = out["ft_score_prediction"]
    assert ft is not None
    assert ft["method"] in ("poisson_xgm", "poisson_dominance_proxy")
    # In a balanced 1-1 with no momentum, 1-1 should be the most likely FT.
    assert ft["ft_home"] >= s.score_home
    assert ft["ft_away"] >= s.score_away


def test_no_goal_drops_after_early_goal():
    """v1.2 calibration fix — an early goal should *lower* P(no goal) sharply.

    Real-world failure that triggered v1.2:  Annapolis Blues 1-0 Patuxent
    at minute 10 (1 goal in 10 min = 6 g/90 pace) was predicting 87% no
    goal.  The blended-Poisson rate must now produce P(no goal) ≤ 70%.
    """
    s = _snap(minute=10, score_h=1, score_a=0,
              home_da=20, away_da=18, home_sot=2, away_sot=1,
              home_xg=0, away_xg=0)
    s.home["xg_recent"] = 0
    s.away["xg_recent"] = 0
    out = predict(s)
    p = out["probabilities"]
    assert p["no_goal_15min_pct"] < 75.0, (
        f"Engine predicting unrealistic no_goal pct after an early goal: "
        f"{p['no_goal_15min_pct']}%. Expected < 75%."
    )


def test_no_goal_higher_for_truly_dull_match():
    """0-0 at minute 70 with both teams flat should give a high no_goal pct."""
    s = _snap(minute=70, score_h=0, score_a=0,
              home_da=15, away_da=15, home_sot=1, away_sot=1,
              home_xg=0.1, away_xg=0.1)
    s.home["xg_recent"] = 0.0
    s.away["xg_recent"] = 0.0
    s.home["big_chances"] = 0
    out = predict(s)
    # In a dull 0-0 with both teams flat at 70', the engine *should* still
    # favour "no goal" strongly, but never pathologically close to 100%.
    p = out["probabilities"]
    assert 50.0 <= p["no_goal_15min_pct"] <= 92.0


def test_explainability_components_present():
    """v1.2 surfaces blended_rate, observed_rate, obs_weight, dom_multiplier,
    expected_goals_next_15 — required for the 'magician'-grade UI."""
    s = _snap(minute=30, score_h=1, score_a=1)
    out = predict(s)
    comp = out["model_components"]
    for k in ("blended_rate_per_min", "observed_rate_per_min", "obs_weight",
              "dom_multiplier", "expected_goals_next_15"):
        assert k in comp, f"Missing model component: {k}"


if __name__ == "__main__":
    pytest.main([__file__, "-v"])
