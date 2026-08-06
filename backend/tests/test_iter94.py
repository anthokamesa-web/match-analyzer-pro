"""Iter 94 — pytest for tiered injury weighting + Wilson lower bound + slot drift."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))

from calibration import _wilson_lower_bound, _posterior_hit_rate_pct, POSTERIOR_SHRINK_THRESHOLD
from lineup_monitor import apply_lineup_alerts_to_markets


# ---------------------------------------------------------------------------
# B.5 — Beta-Bernoulli (Wilson lower bound) tests
# ---------------------------------------------------------------------------
def test_wilson_no_data():
    assert _wilson_lower_bound(0, 0) == 0.0


def test_wilson_perfect_small_sample_shrinks():
    # 5/5 raw = 100%, but small sample → much lower bound
    p = _wilson_lower_bound(5, 5)
    assert 0.40 < p < 0.70


def test_wilson_large_sample_converges():
    # 90/100 raw = 90%, lower bound stays close
    p = _wilson_lower_bound(90, 100)
    assert 0.80 < p < 0.92


def test_posterior_uses_shrinkage_below_threshold():
    n = POSTERIOR_SHRINK_THRESHOLD - 1
    raw = (n // 2) / n * 100
    posterior = _posterior_hit_rate_pct(n // 2, n)
    assert posterior < raw  # shrunk toward 0


def test_posterior_uses_point_estimate_at_threshold():
    n = POSTERIOR_SHRINK_THRESHOLD
    posterior = _posterior_hit_rate_pct(n // 2, n)
    assert abs(posterior - 50.0) < 0.1


# ---------------------------------------------------------------------------
# B.3 — Tiered injury weighting tests
# ---------------------------------------------------------------------------
def _market(mt, prediction, conf):
    return {"market_type": mt, "prediction": prediction, "confidence": conf, "rationale": ""}


def test_tiered_top_scorer_25_goals_caps_at_7pp():
    pred = {"markets": [_market("1X2 Match Result", "Home Win", 70.0)]}
    apply_lineup_alerts_to_markets(
        pred,
        [{"team_side": "home", "missing_players": [{"role": "top_scorer", "stat": 25, "name": "Erling"}]}],
    )
    assert pred["markets"][0]["confidence"] == 63.0  # -7pp


def test_tiered_top_scorer_15_goals_5pp():
    pred = {"markets": [_market("1X2 Match Result", "Home Win", 70.0)]}
    apply_lineup_alerts_to_markets(
        pred,
        [{"team_side": "home", "missing_players": [{"role": "top_scorer", "stat": 15, "name": "X"}]}],
    )
    assert pred["markets"][0]["confidence"] == 65.0  # -5pp


def test_tiered_top_scorer_5_goals_3pp():
    pred = {"markets": [_market("1X2 Match Result", "Home Win", 70.0)]}
    apply_lineup_alerts_to_markets(
        pred,
        [{"team_side": "home", "missing_players": [{"role": "top_scorer", "stat": 5, "name": "X"}]}],
    )
    assert pred["markets"][0]["confidence"] == 67.0  # -3pp


def test_tiered_assister_high_4pp():
    pred = {"markets": [_market("1X2 Match Result", "Home Win", 70.0)]}
    apply_lineup_alerts_to_markets(
        pred,
        [{"team_side": "home", "missing_players": [{"role": "top_assister", "stat": 12, "name": "Y"}]}],
    )
    assert pred["markets"][0]["confidence"] == 66.0  # -4pp


def test_tiered_compounding_capped():
    # Two missing stars should sum but cap at 10pp/side
    pred = {"markets": [_market("1X2 Match Result", "Home Win", 80.0)]}
    apply_lineup_alerts_to_markets(
        pred,
        [{"team_side": "home", "missing_players": [
            {"role": "top_scorer", "stat": 25, "name": "A"},  # 7
            {"role": "top_assister", "stat": 12, "name": "B"},  # 4 — should cap at 10
        ]}],
    )
    assert pred["markets"][0]["confidence"] == 70.0  # 80 - 10 (capped)


def test_tiered_opponent_dc_boost_scaled():
    # Big star out on home → opponent DC favouring away gets +50% of impact, max +4
    pred = {"markets": [_market("Double Chance", "Away Win or Draw", 60.0)]}
    apply_lineup_alerts_to_markets(
        pred,
        [{"team_side": "home", "missing_players": [{"role": "top_scorer", "stat": 25, "name": "A"}]}],  # impact=7
    )
    # Expected: +min(4, 7*0.5) = +3.5 → 63.5
    assert pred["markets"][0]["confidence"] == 63.5
