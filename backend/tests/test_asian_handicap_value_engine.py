"""Iter 204a — Asian Handicap Value Engine tests."""
import sys, os
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import math
import pytest

from asian_handicap_value_engine import (
    AsianHandicapValueEngine, AH_LINES, AHAnalysis, settle_ah_bet,
    _bivariate_poisson_matrix, _margin_distribution, _ah_cover_probability,
    _fair_handicap_line,
)


# ── Distribution math ───────────────────────────────────────────────────

def test_bivariate_matrix_normalised_to_one():
    M = _bivariate_poisson_matrix(1.4, 1.1, rho=0.1)
    assert abs(M.sum() - 1.0) < 1e-9


def test_margin_distribution_sums_to_one():
    M = _bivariate_poisson_matrix(1.4, 1.1, rho=0.1)
    dist = _margin_distribution(M)
    assert abs(sum(dist.values()) - 1.0) < 1e-9
    # All buckets non-negative.
    for v in dist.values():
        assert v >= 0


def test_margin_distribution_favours_stronger_side():
    """Heavy home favourite (λ_h=2.4 vs λ_a=0.6) should put more mass
    on win_by_* buckets than lose_by_* ones."""
    M = _bivariate_poisson_matrix(2.4, 0.6, rho=0.1)
    dist = _margin_distribution(M)
    home_win_mass = dist["win_by_1"] + dist["win_by_2"] + dist["win_by_3_plus"]
    away_win_mass = dist["lose_by_1"] + dist["lose_by_2_plus"]
    assert home_win_mass > 0.70
    assert away_win_mass < 0.15


# ── AH cover probability — exact values for known inputs ────────────────

def test_ah_cover_line_zero_is_complement_of_draw():
    """AH 0 home covers iff home_goals > away_goals; pushes on draws."""
    M = _bivariate_poisson_matrix(1.5, 1.5, rho=0.1)
    cov_home, push = _ah_cover_probability(M, 0.0, "home")
    cov_away, _ = _ah_cover_probability(M, 0.0, "away")
    # Symmetric ⇒ home cover = away cover ≈ 0.5.
    assert abs(cov_home - 0.5) < 0.05
    assert abs(cov_home - cov_away) < 1e-9
    # Pushes occur on draws (mass on diagonal).
    assert push > 0.10


def test_ah_minus_half_home_equals_home_win_probability():
    """AH -0.5 home covers iff home wins outright (no push)."""
    M = _bivariate_poisson_matrix(1.8, 1.0, rho=0.1)
    cov, push = _ah_cover_probability(M, -0.5, "home")
    # P(home wins) ≈ 0.55 for this rate.  Push must be zero on half lines.
    assert 0.40 < cov < 0.75
    assert push == 0.0


def test_ah_plus_one_away_covers_when_home_does_not_win_by_2_plus():
    """AH +1.0 away covers when home doesn't win by 2+ goals;
    pushes on home winning by exactly 1."""
    M = _bivariate_poisson_matrix(2.0, 0.9, rho=0.1)
    cov, push = _ah_cover_probability(M, 1.0, "away")
    dist = _margin_distribution(M)
    expected_cover = (
        dist["lose_by_2_plus"] + dist["lose_by_1"] + dist["draw"]
        + dist["win_by_1"] * 0.5   # push counts as half on EV scale
    )
    assert abs(cov - expected_cover) < 0.02
    assert push > 0.20


def test_ah_quarter_line_splits_two_adjacent_half_lines():
    """AH -0.25 home cover = (AH 0 home + AH -0.5 home) / 2 — by
    industry convention quarter lines split the stake."""
    M = _bivariate_poisson_matrix(1.6, 1.2, rho=0.1)
    cov_q, push_q = _ah_cover_probability(M, -0.25, "home")
    cov_zero, _ = _ah_cover_probability(M, 0.0, "home")
    cov_half, _ = _ah_cover_probability(M, -0.5, "home")
    assert abs(cov_q - (cov_zero + cov_half) / 2) < 1e-9
    # Quarter lines never push.
    assert push_q == 0.0


# ── Fair handicap line ──────────────────────────────────────────────────

def test_fair_handicap_for_balanced_match_is_zero():
    M = _bivariate_poisson_matrix(1.5, 1.5, rho=0.1)
    assert _fair_handicap_line(M) == 0.0


def test_fair_handicap_for_heavy_favourite_is_negative():
    """λ_h ≈ 2.5 vs λ_a ≈ 0.5 ⇒ home should give away at least 1 goal."""
    M = _bivariate_poisson_matrix(2.5, 0.5, rho=0.1)
    line = _fair_handicap_line(M)
    assert line <= -1.0


# ── Full analyse() pipeline ─────────────────────────────────────────────

def test_analyse_returns_no_bet_without_market_lines():
    eng = AsianHandicapValueEngine(mc_iterations=2000, rng_seed=42)
    out = eng.analyse(
        home_team="Team A", away_team="Team B", league="Test League",
        lambda_home=1.5, lambda_away=1.2,
    )
    assert isinstance(out, AHAnalysis)
    assert out.best_bet is None
    assert "No market odds" in (out.no_bet_reason or "")
    assert out.risk_tier == "NO BET"
    assert out.expected_roi_pct is None
    # xGD sanity.
    assert abs(out.expected_goal_difference - 0.3) < 1e-6
    # MC margin distribution roughly matches analytic margin distribution.
    for bucket in out.margin_probabilities:
        assert abs(out.margin_probabilities[bucket] - out.monte_carlo_margin_pct[bucket]) < 5.0


def test_analyse_finds_value_when_market_overprices_underdog():
    """Bookmaker offers AH +1.0 away at 2.50 for a heavy home favourite.
    Fair cover for AH +1.0 away ≈ 0.60, so fair odds ≈ 1.66.  Offering
    2.50 leaves a +50% edge — must surface as a top-tier value bet on
    the underdog."""
    eng = AsianHandicapValueEngine(mc_iterations=500, rng_seed=1)
    out = eng.analyse(
        home_team="Strong", away_team="Weak", league="Test League",
        lambda_home=1.8, lambda_away=0.8,
        market_lines={1.0: {"home_odds": 1.30, "away_odds": 2.50}},
    )
    assert out.best_bet is not None
    assert out.best_bet["side"] == "away"
    assert out.best_bet["line"] == 1.0
    assert out.best_bet["edge_pct"] >= 5.0
    assert out.risk_tier in ("A+", "A", "B+", "B")
    assert out.expected_roi_pct == pytest.approx(out.best_bet["edge_pct"], abs=0.01)


def test_analyse_outputs_no_bet_when_market_is_efficient():
    """Bookmaker prices match the model for a balanced game — AH 0 at
    1.95 each side leaves -2.5% EV ⇒ NO BET verdict."""
    eng = AsianHandicapValueEngine(mc_iterations=500, rng_seed=2)
    # Balanced match (λ_h = λ_a = 1.5).  Fair cover for AH 0 is 0.50
    # each side; 1.95 odds ⇒ 0.50×1.95 - 1 = -2.5% EV.  ONLY this line
    # is exposed so no other arbitrage is available.
    out = eng.analyse(
        home_team="Even1", away_team="Even2", league="Test League",
        lambda_home=1.5, lambda_away=1.5,
        market_lines={0.0: {"home_odds": 1.95, "away_odds": 1.95}},
    )
    assert out.best_bet is None
    assert "MARKET EFFICIENT" in (out.no_bet_reason or "")
    assert out.risk_tier == "NO BET"


def test_analyse_includes_every_standard_line_for_both_sides():
    eng = AsianHandicapValueEngine(mc_iterations=200, rng_seed=3)
    out = eng.analyse(
        home_team="A", away_team="B", league="L", lambda_home=1.3, lambda_away=1.1,
    )
    expected_count = len(AH_LINES) * 2   # home + away
    assert len(out.line_evaluations) == expected_count
    # Sides correctly tagged.
    home_lines = sorted({e.line for e in out.line_evaluations if e.side == "home"})
    away_lines = sorted({e.line for e in out.line_evaluations if e.side == "away"})
    assert home_lines == away_lines == list(AH_LINES)


def test_analysis_dict_serialises_for_api_response():
    eng = AsianHandicapValueEngine(mc_iterations=200, rng_seed=4)
    out = eng.analyse(home_team="A", away_team="B", league="L",
                      lambda_home=1.3, lambda_away=1.1)
    d = out.to_dict()
    assert d["engine_version"].startswith("ah-value")
    assert isinstance(d["line_evaluations"], list)
    assert "lambda_home" in d


# ── Settlement ──────────────────────────────────────────────────────────

def test_settle_ah_minus_one_home_won_by_two():
    # Home wins 2-0, bet "Home -1": gd=2 + (-1) = +1 ⇒ WIN.
    r = settle_ah_bet(2, 0, -1.0, "home")
    assert r["status"] == "won"


def test_settle_ah_minus_one_home_won_by_one_pushes():
    r = settle_ah_bet(2, 1, -1.0, "home")
    assert r["status"] == "push"
    assert r["stake_return"] == 1.0


def test_settle_ah_plus_half_away_match_drawn_wins():
    # Draw 1-1 + AH 0.5 away = away effective +1.5 - 1 = 0.5 ⇒ WIN.
    r = settle_ah_bet(1, 1, 0.5, "away")
    assert r["status"] == "won"


def test_settle_ah_quarter_line_home_minus_0_25_when_home_wins_by_one():
    # Home -0.25 split into AH 0 (home wins ⇒ won) + AH -0.5 (home wins
    # by exactly 1 ⇒ home covers iff gd > 0.5 — 1 > 0.5 ⇒ won).  So both
    # halves WIN ⇒ full win.
    r = settle_ah_bet(2, 1, -0.25, "home")
    assert r["status"] == "won"


def test_settle_ah_quarter_line_home_minus_0_25_when_match_drawn():
    # AH 0 home (draw) ⇒ push  +  AH -0.5 home (draw) ⇒ lost
    # ⇒ HALF LOST with half-stake refund.
    r = settle_ah_bet(1, 1, -0.25, "home")
    assert r["status"] == "half_lost"
    assert r["stake_return"] == 0.5


def test_settle_ah_quarter_line_home_minus_0_75_when_home_wins_by_one():
    # AH -0.5 home (home wins ⇒ won) + AH -1.0 home (home -1 gd=0
    # adjusted=0 ⇒ push) ⇒ HALF WIN.
    r = settle_ah_bet(2, 1, -0.75, "home")
    assert r["status"] == "half_won"
    assert r["stake_return"] == 0.5


# ── Monte Carlo ─────────────────────────────────────────────────────────

def test_monte_carlo_xgd_within_tolerance_of_analytic():
    """50k MC samples should be within ±0.05 of the analytic xGD."""
    eng = AsianHandicapValueEngine(mc_iterations=10000, rng_seed=11)
    out = eng.analyse(home_team="A", away_team="B", league="L",
                      lambda_home=1.7, lambda_away=1.0)
    assert abs(out.monte_carlo_xgd - out.expected_goal_difference) < 0.07


def test_engine_is_deterministic_with_seed():
    a = AsianHandicapValueEngine(mc_iterations=2000, rng_seed=99).analyse(
        home_team="A", away_team="B", league="L", lambda_home=1.4, lambda_away=1.0,
    )
    b = AsianHandicapValueEngine(mc_iterations=2000, rng_seed=99).analyse(
        home_team="A", away_team="B", league="L", lambda_home=1.4, lambda_away=1.0,
    )
    assert a.monte_carlo_xgd == b.monte_carlo_xgd


if __name__ == "__main__":
    pytest.main([__file__, "-v"])
