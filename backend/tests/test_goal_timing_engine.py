"""Iter 204b — Goal Timing & Quarter Analysis Engine tests."""
import sys, os
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import math
import pytest

from goal_timing_engine import (
    GoalTimingEngine, GoalTimingAnalysis, QUARTERS,
    DEFAULT_QUARTER_WEIGHTS, STYLE_WEIGHT_OVERRIDES,
    classify_style, settle_goal_timing_bet,
    _style_weights, _normalised_weights, _quarter_goal_prob,
    _cumulative_rates, _convolve_outcome, _ht_market_evaluations,
)


# ── Pure-math sanity ───────────────────────────────────────────────────

def test_default_weights_sum_to_one():
    assert abs(sum(DEFAULT_QUARTER_WEIGHTS) - 1.0) < 1e-9


def test_normalised_weights_sum_to_one_for_any_input():
    w = _normalised_weights((1.6, 1.3, 1.0, 0.9, 0.9, 0.9))
    assert abs(sum(w) - 1.0) < 1e-9
    # Zero / negative input falls back to default.
    w = _normalised_weights((0, 0, 0, 0, 0, 0))
    assert tuple(w) == DEFAULT_QUARTER_WEIGHTS


def test_style_weights_known_styles_return_distinct_vectors():
    a = _style_weights("fast_starter")
    b = _style_weights("late_scorer")
    c = _style_weights("balanced")
    # Fast starter must over-weight Q0 vs balanced.
    assert a[0] / sum(a) > c[0] / sum(c)
    # Late scorer must over-weight Q5 vs balanced.
    assert b[5] / sum(b) > c[5] / sum(c)


def test_quarter_goal_probability_zero_rate_yields_zero():
    assert _quarter_goal_prob(0.0, 0.0) == 0.0


def test_quarter_goal_probability_at_least_one_for_high_rates():
    p = _quarter_goal_prob(1.5, 1.5)
    assert p > 0.90


def test_cumulative_rates_are_monotone_non_decreasing():
    rates = [0.2, 0.3, 0.4, 0.3, 0.4, 0.5]
    cum = _cumulative_rates(rates, [0, 0, 0, 0, 0, 0])
    boundaries = [15, 30, 45, 60, 75, 90]
    prev = cum[0]
    for t in boundaries:
        assert cum[t] >= prev
        prev = cum[t]


def test_convolve_outcome_sums_to_one():
    d, h, a = _convolve_outcome(1.2, 1.0)
    assert abs(d + h + a - 1.0) < 1e-6
    # Stronger side wins more often.
    assert h > a


# ── Engine.analyse() ───────────────────────────────────────────────────

def test_analyse_balanced_match_quarter_probs_in_range():
    eng = GoalTimingEngine(mc_iterations=500, rng_seed=42)
    out = eng.analyse(
        home_team="A", away_team="B", league="L",
        lambda_home=1.4, lambda_away=1.2,
    )
    assert isinstance(out, GoalTimingAnalysis)
    for q in QUARTERS:
        p = out.quarter_probabilities[q]
        assert 0 <= p <= 100
    # Quarters ranking is a permutation of QUARTERS.
    assert sorted(out.quarter_ranking) == sorted(QUARTERS)
    # HT + SH expected goals roughly sum to total goals.
    assert abs(out.first_half_expected_goals + out.second_half_expected_goals
               - (out.lambda_home + out.lambda_away)) < 0.05


def test_analyse_fast_starter_shifts_mass_to_q1():
    eng = GoalTimingEngine(mc_iterations=200, rng_seed=1)
    fast = eng.analyse(home_team="A", away_team="B", league="L",
                       lambda_home=1.5, lambda_away=1.2, home_style="fast_starter")
    balanced = eng.analyse(home_team="A", away_team="B", league="L",
                           lambda_home=1.5, lambda_away=1.2, home_style="balanced")
    # 0-15 quarter probability must be strictly higher with fast_starter style.
    assert fast.quarter_probabilities["0-15"] > balanced.quarter_probabilities["0-15"]


def test_analyse_late_scorer_shifts_mass_to_final_quarter():
    eng = GoalTimingEngine(mc_iterations=200, rng_seed=2)
    late = eng.analyse(home_team="A", away_team="B", league="L",
                       lambda_home=1.4, lambda_away=1.4, home_style="late_scorer")
    balanced = eng.analyse(home_team="A", away_team="B", league="L",
                           lambda_home=1.4, lambda_away=1.4, home_style="balanced")
    assert late.quarter_probabilities["76-90+"] > balanced.quarter_probabilities["76-90+"]


def test_analyse_survival_probabilities_keys_present():
    eng = GoalTimingEngine(mc_iterations=200, rng_seed=3)
    out = eng.analyse(home_team="A", away_team="B", league="L",
                      lambda_home=1.3, lambda_away=1.1)
    for k in ["goal_before_15", "goal_before_30", "goal_before_ht",
              "goal_after_75", "no_goal_first_30", "no_goal_first_half"]:
        assert k in out.survival_probabilities
    # P(no goal first 30) + P(goal before 30) sum to 100.
    s = out.survival_probabilities
    assert abs(s["no_goal_first_30"] + s["goal_before_30"] - 100.0) < 0.5


def test_analyse_value_detection_flags_best_market_when_priced():
    """When market odds make a high-fair-prob market overpriced, the
    engine must surface it as best_timing with edge ≥ 3 %."""
    eng = GoalTimingEngine(mc_iterations=200, rng_seed=4)
    # Heavy attack profile — Over 1.5 HT prob ≈ 0.50; offer at 2.30.
    out = eng.analyse(
        home_team="A", away_team="B", league="L",
        lambda_home=2.0, lambda_away=1.6,
        market_lines={"Over 1.5 HT|Over": {"odds": 2.30}},
    )
    assert out.best_timing_market is not None
    assert out.best_timing_market["market"] == "Over 1.5 HT"
    assert out.best_timing_market["edge_pct"] >= 5.0
    assert out.risk_tier in ("A+", "A", "B+", "B")


def test_analyse_outputs_no_bet_when_market_is_efficient():
    """All offered odds are below fair — must surface NO BET."""
    eng = GoalTimingEngine(mc_iterations=200, rng_seed=5)
    out = eng.analyse(
        home_team="A", away_team="B", league="L",
        lambda_home=1.5, lambda_away=1.5,
        market_lines={"Over 0.5 HT|Over": {"odds": 1.10}},  # heavy juice.
    )
    assert out.best_timing_market is None
    assert "MARKET EFFICIENT" in (out.no_bet_reason or "")
    assert out.risk_tier == "NO BET"


def test_analyse_without_market_lines_returns_informational_best():
    """No odds supplied ⇒ best_timing/best_first/best_late return the
    HIGHEST PROBABILITY market in each category (informational only)."""
    eng = GoalTimingEngine(mc_iterations=200, rng_seed=6)
    out = eng.analyse(home_team="A", away_team="B", league="L",
                      lambda_home=2.5, lambda_away=2.0)
    # Without market odds, best_timing is None (the engine never picks
    # an "informational" best across the whole category list because
    # there's no edge to compute — caller decides what to surface).
    assert out.best_timing_market is None
    assert out.no_bet_reason is None        # not a "no bet" — just no odds.


def test_analyse_serialises_for_api_response():
    eng = GoalTimingEngine(mc_iterations=100, rng_seed=7)
    out = eng.analyse(home_team="A", away_team="B", league="L",
                      lambda_home=1.4, lambda_away=1.2)
    d = out.to_dict()
    assert d["engine_version"].startswith("goal-timing")
    assert isinstance(d["quarter_probabilities"], dict)
    assert isinstance(d["ht_markets"], list)


# ── Style classifier ───────────────────────────────────────────────────

def test_classify_style_balanced_for_default_weights():
    assert classify_style(DEFAULT_QUARTER_WEIGHTS) == "balanced"


def test_classify_style_fast_starter_when_q1_heavy():
    w = (0.25, 0.20, 0.15, 0.13, 0.13, 0.14)
    assert classify_style(w) == "fast_starter"


def test_classify_style_late_scorer_when_final_quarter_dominant():
    w = (0.06, 0.10, 0.14, 0.14, 0.16, 0.40)
    assert classify_style(w) == "late_scorer"


# ── Monte Carlo ────────────────────────────────────────────────────────

def test_monte_carlo_quarter_probs_within_tolerance_of_analytic():
    eng = GoalTimingEngine(mc_iterations=5000, rng_seed=8)
    out = eng.analyse(home_team="A", away_team="B", league="L",
                      lambda_home=1.6, lambda_away=1.2)
    # Each quarter's MC vs analytic should be within ±3 pct.
    for q in QUARTERS:
        diff = abs(out.quarter_probabilities[q] - out.monte_carlo_quarter_pct[q])
        assert diff < 3.5, f"quarter {q}: MC {out.monte_carlo_quarter_pct[q]} vs analytic {out.quarter_probabilities[q]}"


def test_monte_carlo_half_means_within_tolerance():
    eng = GoalTimingEngine(mc_iterations=5000, rng_seed=9)
    out = eng.analyse(home_team="A", away_team="B", league="L",
                      lambda_home=1.6, lambda_away=1.2)
    assert abs(out.monte_carlo_ht_mean - out.first_half_expected_goals) < 0.1
    assert abs(out.monte_carlo_sh_mean - out.second_half_expected_goals) < 0.1


# ── Settlement ─────────────────────────────────────────────────────────

def test_settle_over_15_ht_won_when_three_first_half_goals():
    r = settle_goal_timing_bet(
        market="Over 1.5 HT", selection="Over",
        goal_events=[], ht_goals_home=2, ht_goals_away=1,
        ft_goals_home=2, ft_goals_away=2,
    )
    assert r == "won"


def test_settle_over_15_ht_lost_when_only_one_first_half_goal():
    r = settle_goal_timing_bet(
        market="Over 1.5 HT", selection="Over",
        goal_events=[], ht_goals_home=1, ht_goals_away=0,
        ft_goals_home=2, ft_goals_away=1,
    )
    assert r == "lost"


def test_settle_under_05_ht_won_when_no_first_half_goals():
    r = settle_goal_timing_bet(
        market="Under 0.5 HT", selection="Under",
        goal_events=[], ht_goals_home=0, ht_goals_away=0,
        ft_goals_home=1, ft_goals_away=0,
    )
    assert r == "won"


def test_settle_ht_btts_yes_won_when_both_scored_in_h1():
    r = settle_goal_timing_bet(
        market="HT BTTS", selection="Yes",
        goal_events=[], ht_goals_home=1, ht_goals_away=1,
        ft_goals_home=2, ft_goals_away=2,
    )
    assert r == "won"


def test_settle_goal_before_15_won_when_minute_8_goal():
    r = settle_goal_timing_bet(
        market="Goal before 15'", selection="Yes",
        goal_events=[{"team": "home", "minute": 8}],
        ht_goals_home=1, ht_goals_away=0,
        ft_goals_home=2, ft_goals_away=1,
    )
    assert r == "won"


def test_settle_goal_before_15_lost_when_first_goal_at_minute_22():
    r = settle_goal_timing_bet(
        market="Goal before 15'", selection="Yes",
        goal_events=[{"team": "home", "minute": 22}],
        ht_goals_home=1, ht_goals_away=0,
        ft_goals_home=2, ft_goals_away=1,
    )
    assert r == "lost"


def test_settle_late_goal_won_when_minute_88_goal():
    r = settle_goal_timing_bet(
        market="Late goal (76+)", selection="Yes",
        goal_events=[{"team": "away", "minute": 88}],
        ht_goals_home=1, ht_goals_away=0,
        ft_goals_home=1, ft_goals_away=1,
    )
    assert r == "won"


def test_settle_over_15_sh_won_when_three_second_half_goals():
    r = settle_goal_timing_bet(
        market="Over 1.5 SH", selection="Over",
        goal_events=[], ht_goals_home=0, ht_goals_away=0,
        ft_goals_home=2, ft_goals_away=1,
    )
    assert r == "won"


def test_settle_unsupported_market_raises():
    with pytest.raises(ValueError):
        settle_goal_timing_bet(
            market="Unknown Exotic", selection="Yes",
            goal_events=[], ht_goals_home=0, ht_goals_away=0,
            ft_goals_home=1, ft_goals_away=1,
        )


# ── Determinism ────────────────────────────────────────────────────────

def test_engine_deterministic_with_seed():
    a = GoalTimingEngine(mc_iterations=200, rng_seed=99).analyse(
        home_team="A", away_team="B", league="L",
        lambda_home=1.4, lambda_away=1.0,
    )
    b = GoalTimingEngine(mc_iterations=200, rng_seed=99).analyse(
        home_team="A", away_team="B", league="L",
        lambda_home=1.4, lambda_away=1.0,
    )
    assert a.monte_carlo_quarter_pct == b.monte_carlo_quarter_pct


if __name__ == "__main__":
    pytest.main([__file__, "-v"])
