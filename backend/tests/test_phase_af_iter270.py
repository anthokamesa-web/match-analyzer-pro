"""
Iter 270 — Phase A/B/C/D integration tests.
"""
import pytest
from pitfall_engine import (
    apply_pitfall_weight_override,
    apply_pitfall_probability_floor,
)
from referee_intelligence import apply_referee_bias
from stat_projections import (
    _poisson_over, project_next_goal_prematch,
)
from context_layers import _bounded_add, LAYER_ADJ_CAP


def test_pitfall_weight_override_shifts_mass_to_form():
    base = {"elo": 0.15, "rule": 0.15, "poisson": 0.20,
            "dixon_coles": 0.15, "monte_carlo": 0.20, "market": 0.15}
    pits = [{"action": "boost_form_h2h_weight"}]
    result = apply_pitfall_weight_override(base, pits)
    assert result["rule"] > base["rule"], "rule sub-model must gain weight"
    assert result["market"] < base["market"], "market sub-model must lose weight"
    assert abs(sum(result.values()) - 1.0) < 1e-6, "weights must renormalise"


def test_pitfall_probability_floor_favours_form_gap():
    pits = [{"action": "boost_form_h2h_weight", "cause": "predictable_missed"}]
    p_before = (0.30, 0.30, 0.40)
    (h, d, a), notes = apply_pitfall_probability_floor(
        p_before, pits, form_home_ppg=2.4, form_away_ppg=1.0,
    )
    assert h > p_before[0], "home prob should rise given +1.4 PPG form gap"
    assert notes, "adjustment should be logged"
    assert abs(h + d + a - 1.0) < 1e-6


def test_pitfall_probability_floor_skipped_when_no_pitfall():
    p_before = (0.30, 0.30, 0.40)
    out, notes = apply_pitfall_probability_floor(p_before, [], form_home_ppg=2.4, form_away_ppg=1.0)
    assert out == p_before and notes == []


def test_referee_bias_home_shift():
    p = (0.30, 0.25, 0.45)
    bias = {"gp": 40, "home_pct": 62.0, "away_pct": 20.0, "bias": "home"}
    (h, _d, a), note = apply_referee_bias(p, bias)
    assert h > p[0]
    assert a < p[2]
    assert note and note.startswith("ref_home_bias")


def test_referee_bias_skipped_below_sample():
    p = (0.30, 0.25, 0.45)
    bias = {"gp": 5, "home_pct": 80.0, "away_pct": 10.0, "bias": "home"}
    out, note = apply_referee_bias(p, bias)
    assert out == p and note is None


def test_context_bounded_add_respects_cap():
    p = (0.4, 0.3, 0.3)
    out = _bounded_add(p, 0.5, 0.0, -0.5)  # extreme values should clip
    delta = out[0] - p[0]
    assert delta <= LAYER_ADJ_CAP + 1e-6
    assert abs(sum(out) - 1.0) < 1e-6


def test_poisson_over_matches_expected():
    # P(X > 8.5 | mu=10) ~ 0.667 (standard Poisson tail)
    p = _poisson_over(10.0, 8.5)
    assert 0.60 < p < 0.72


def test_next_goal_prematch_home_dominant():
    import asyncio
    result = asyncio.run(project_next_goal_prematch(None, p_1x2=(0.7, 0.15, 0.15)))
    assert result["recommended_side"] == "home"
    assert result["confidence"] >= 60


def test_next_goal_prematch_none_option_never_leads_when_favourite():
    import asyncio
    result = asyncio.run(project_next_goal_prematch(None, p_1x2=(0.6, 0.2, 0.2)))
    assert result["recommended_side"] != "none"
