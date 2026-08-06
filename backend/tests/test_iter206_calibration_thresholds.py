"""Iter 206 — calibration regression suite.

Locks in the new abs-aware high-delta thresholds and the
very-high-delta tier so the BTTS / HT Result / Quantum under-confidence
fixes don't regress.
"""
import pytest

from calibration import (
    _blend_weight_for,
    BLEND_WEIGHT_DEFAULT,
    BLEND_WEIGHT_HIGH_DELTA,
    BLEND_WEIGHT_VERY_HIGH_DELTA,
    HIGH_DELTA_THRESHOLD_PP,
    VERY_HIGH_DELTA_THRESHOLD_PP,
    calibrate_confidence,
    set_high_delta_markets,
    set_very_high_delta_markets,
)


@pytest.fixture(autouse=True)
def _reset_flags():
    set_high_delta_markets([])
    set_very_high_delta_markets([])
    yield
    set_high_delta_markets([])
    set_very_high_delta_markets([])


def test_default_blend_for_well_calibrated_market():
    assert _blend_weight_for("HT BTTS") == BLEND_WEIGHT_DEFAULT


def test_heavy_blend_for_high_delta_market():
    set_high_delta_markets(["Both Teams to Score (BTTS)"])
    assert _blend_weight_for("Both Teams to Score (BTTS)") == BLEND_WEIGHT_HIGH_DELTA


def test_very_heavy_blend_for_very_high_delta_market():
    set_high_delta_markets(["HT Result"])
    set_very_high_delta_markets(["HT Result"])
    # very_high beats high.
    assert _blend_weight_for("HT Result") == BLEND_WEIGHT_VERY_HIGH_DELTA


def test_thresholds_are_abs_aware():
    """Thresholds are constants — confirm they're positive numbers we
    apply via abs(delta).  Iter 206 tightened 15→10 and added 18 tier."""
    assert HIGH_DELTA_THRESHOLD_PP == 10.0
    assert VERY_HIGH_DELTA_THRESHOLD_PP == 18.0


def test_btts_overconfident_yes_gets_calibrated_down():
    """Classic BTTS-Yes scenario: raw 75% but real hit rate ~40%.
    With BTTS in high_delta, heavy blend (0.70) should pull it down."""
    set_high_delta_markets(["Both Teams to Score (BTTS)"])
    market_table = {
        "_GLOBAL_": {
            70: {"actual_hit_rate": 40.0, "weighted_hit_rate": 40.0,
                 "samples": 200, "hits": 80},
        }
    }
    out = calibrate_confidence(
        raw=75.0,
        market_table=market_table,
        market_type="Both Teams to Score (BTTS)",
    )
    # blended = 0.30*75 + 0.70*40 = 22.5 + 28 = 50.5
    # cap = min(50.5, 40+5) = 45.0
    assert 44.0 <= out <= 46.0


def test_quantum_underconfident_btts_gets_calibrated_up():
    """Quantum BTTS scenario: raw 60% but real hit rate 75%.
    With BTTS in high_delta, heavy blend (0.70) should pull it UP.
    Cap is hist+5pp so blended (70.5) is allowed; final ≈ 70.5."""
    set_high_delta_markets(["Both Teams to Score (BTTS)"])
    market_table = {
        "_GLOBAL_": {
            60: {"actual_hit_rate": 75.0, "weighted_hit_rate": 75.0,
                 "samples": 500, "hits": 375},
        }
    }
    out = calibrate_confidence(
        raw=60.0,
        market_table=market_table,
        market_type="Both Teams to Score (BTTS)",
    )
    # blended = 0.30*60 + 0.70*75 = 18 + 52.5 = 70.5
    # cap = min(70.5, 75+5) = 70.5
    assert 69.5 <= out <= 71.5


def test_ht_result_very_high_delta_near_total_override():
    """Classic HT Result: raw 70% but real 40% (−30pp).  With
    very_high_delta blend (0.85), the result should be almost the
    historical rate, then capped to hist+5pp."""
    set_high_delta_markets(["HT Result"])
    set_very_high_delta_markets(["HT Result"])
    market_table = {
        "_GLOBAL_": {
            70: {"actual_hit_rate": 40.0, "weighted_hit_rate": 40.0,
                 "samples": 300, "hits": 120},
        }
    }
    out = calibrate_confidence(
        raw=70.0,
        market_table=market_table,
        market_type="HT Result",
    )
    # blended = 0.15*70 + 0.85*40 = 10.5 + 34 = 44.5
    # cap = min(44.5, 40+5) = 44.5
    assert 44.0 <= out <= 45.5


def test_well_calibrated_market_barely_moves():
    """Sanity check: a market that's NOT in the high-delta set still
    gets the soft 0.30 blend — confidence shouldn't swing wildly."""
    market_table = {
        "_GLOBAL_": {
            70: {"actual_hit_rate": 68.0, "weighted_hit_rate": 68.0,
                 "samples": 500, "hits": 340},
        }
    }
    out = calibrate_confidence(
        raw=70.0,
        market_table=market_table,
        market_type="Some Market",
    )
    # blended = 0.70*70 + 0.30*68 = 49 + 20.4 = 69.4
    assert 69.0 <= out <= 70.0
