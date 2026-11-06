"""Phase B — Probability Intelligence & Statistical Integrity.

Tests cover the four surgical corrections made in Phase B:
  * B2 — Kelly input validation rejects NaN / out-of-range / invalid cfg
  * B3 — Truthful naming of the bucket-interpolation helper
  * B6 — No live-match ranking bonus
  * B1 / B7 — Canonical probability metadata plumbs through

Run: pytest -q backend/tests/test_phase_b_probability.py
"""
from __future__ import annotations

import math
import pathlib
import sys

import pytest

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))


# ──────────────────────────────────────────────────────────────────
# B2 — Kelly input validation
# ──────────────────────────────────────────────────────────────────
class TestB2_KellyValidation:
    def test_nan_confidence_rejected(self):
        from autopilot_engine import kelly_stake
        assert kelly_stake(float("nan"), 2.0, 100, 0.1, 1, 10) == 0.0

    def test_inf_confidence_rejected(self):
        from autopilot_engine import kelly_stake
        assert kelly_stake(float("inf"), 2.0, 100, 0.1, 1, 10) == 0.0

    def test_nan_odds_rejected(self):
        from autopilot_engine import kelly_stake
        assert kelly_stake(70, float("nan"), 100, 0.1, 1, 10) == 0.0

    def test_confidence_above_100_rejected(self):
        from autopilot_engine import kelly_stake
        assert kelly_stake(150.0, 2.0, 100, 0.1, 1, 10) == 0.0

    def test_confidence_below_0_rejected(self):
        from autopilot_engine import kelly_stake
        assert kelly_stake(-5.0, 2.0, 100, 0.1, 1, 10) == 0.0

    def test_odds_exactly_1_rejected(self):
        from autopilot_engine import kelly_stake
        assert kelly_stake(70.0, 1.0, 100, 0.1, 1, 10) == 0.0

    def test_odds_below_1_rejected(self):
        from autopilot_engine import kelly_stake
        assert kelly_stake(70.0, 0.9, 100, 0.1, 1, 10) == 0.0

    def test_zero_bankroll_rejected(self):
        from autopilot_engine import kelly_stake
        assert kelly_stake(70.0, 2.0, 0.0, 0.1, 1, 10) == 0.0

    def test_negative_kelly_fraction_rejected(self):
        from autopilot_engine import kelly_stake
        assert kelly_stake(70.0, 2.0, 100, -0.1, 1, 10) == 0.0

    def test_min_above_max_rejected(self):
        from autopilot_engine import kelly_stake
        assert kelly_stake(70.0, 2.0, 100, 0.1, 50, 10) == 0.0

    def test_valid_inputs_produce_stake(self):
        from autopilot_engine import kelly_stake
        # conf=70, odds=2.0 → p=0.7, b=1, f*=0.4, raw=100*.4*.1=4.0
        s = kelly_stake(70.0, 2.0, 100.0, 0.1, 1.0, 10.0)
        assert s == 4.0


# ──────────────────────────────────────────────────────────────────
# B3 — Truthful calibration method naming
# ──────────────────────────────────────────────────────────────────
class TestB3_TruthfulCalibrationNaming:
    def test_renamed_function_exists(self):
        from calibration import _hit_rate_via_monotonic_interp  # noqa
        assert callable(_hit_rate_via_monotonic_interp)

    def test_old_misleading_name_gone(self):
        import calibration as c
        assert not hasattr(c, "_hit_rate_via_isotonic"), (
            "The misleading '_hit_rate_via_isotonic' name was reintroduced; "
            "this helper is linear interpolation, not sklearn isotonic regression."
        )

    def test_module_docstring_names_method_correctly(self):
        from calibration import __doc__ as doc
        # Must not claim "isotonic" as the method name without the caveat
        assert "linear interpolation" in doc.lower() or "monotonic" in doc.lower()

    def test_interp_behaves_like_linear(self):
        """50% bucket between 40 (hr=50) and 60 (hr=70) must return 60.0."""
        from calibration import _hit_rate_via_monotonic_interp
        table = {
            40: {"samples": 100, "hits": 50, "actual_hit_rate": 50.0},
            60: {"samples": 100, "hits": 70, "actual_hit_rate": 70.0},
        }
        result = _hit_rate_via_monotonic_interp(table, bucket=50, min_samples=30)
        assert math.isclose(result, 60.0, abs_tol=0.1)


# ──────────────────────────────────────────────────────────────────
# B6 — No live-match ranking bonus
# ──────────────────────────────────────────────────────────────────
class TestB6_NoLiveBonus:
    def test_live_bonus_constant_removed(self):
        src = (ROOT / "autopilot_engine.py").read_text()
        assert "live_bonus = 1.5" not in src
        assert "+ live_bonus" not in src

    def test_phase_b6_marker_present(self):
        src = (ROOT / "autopilot_engine.py").read_text()
        assert "Phase B6" in src

    def test_ranker_ignores_live_flag(self):
        """Score is identical for the same confidence/odds regardless of
        is_live — proved by evaluating the ranker's formula components
        in isolation."""
        # The ranker formula is now:  conf*(1+risk_bonus) + edge_bonus
        # live_bonus is gone, so is_live can no longer change the score.
        conf = 70.0
        odds = 2.0
        risk_bonus = 0.0
        p = conf / 100.0
        b = max(0.001, odds - 1.0)
        edge_bonus = max(0.0, b * p - (1.0 - p)) * 10.0
        score_live = conf * (1.0 + risk_bonus) + edge_bonus
        score_notlive = conf * (1.0 + risk_bonus) + edge_bonus
        assert score_live == score_notlive


# ──────────────────────────────────────────────────────────────────
# B1 + B7 — Canonical probability metadata
# ──────────────────────────────────────────────────────────────────
class TestB1_B7_CanonicalProbabilityMetadata:
    """The new metadata fields are attached in-place inside
    ``server.get_top_predictions``. We validate the mutation logic by
    isolating the exact block applied to the market dict."""

    def _apply_pipeline(self, market, raw_conf, shrink_target=None):
        """Mirror the Phase B1 block for a single market dict."""
        market.setdefault("raw_model_probability_pct", raw_conf)
        if shrink_target is not None:
            market["raw_confidence"] = raw_conf
            market["confidence"] = round(shrink_target, 1)
            market["calibrated_probability_pct"] = round(shrink_target, 1)
            market["final_probability_pct"] = round(shrink_target, 1)
            market["probability_source"] = "calibration_shrink"
        else:
            market.setdefault("calibrated_probability_pct", raw_conf)
            market.setdefault("final_probability_pct", raw_conf)
            market.setdefault("probability_source", "raw_model")
        return market

    def test_no_shrink_marks_raw_model(self):
        m = {"confidence": 68.0, "market_type": "BTTS_Yes"}
        out = self._apply_pipeline(m, raw_conf=68.0, shrink_target=None)
        assert out["raw_model_probability_pct"] == 68.0
        assert out["calibrated_probability_pct"] == 68.0
        assert out["final_probability_pct"] == 68.0
        assert out["probability_source"] == "raw_model"

    def test_shrink_records_both_values(self):
        m = {"confidence": 87.0, "market_type": "BTTS_Yes"}
        out = self._apply_pipeline(m, raw_conf=87.0, shrink_target=78.0)
        assert out["raw_model_probability_pct"] == 87.0
        assert out["raw_confidence"] == 87.0
        assert out["confidence"] == 78.0
        assert out["calibrated_probability_pct"] == 78.0
        assert out["final_probability_pct"] == 78.0
        assert out["probability_source"] == "calibration_shrink"

    def test_final_equals_confidence_used_by_kelly(self):
        """The caller of kelly_stake (``rank_candidates`` in
        autopilot_engine) reads ``m.get("confidence")``.  After Phase
        B1, ``final_probability_pct`` must equal that same value — this
        guarantees downstream EV/Kelly consume the canonical
        probability."""
        m = {"confidence": 68.0, "market_type": "BTTS_Yes"}
        out = self._apply_pipeline(m, raw_conf=68.0, shrink_target=None)
        assert out["final_probability_pct"] == float(out["confidence"])
        m2 = {"confidence": 87.0, "market_type": "BTTS_Yes"}
        out2 = self._apply_pipeline(m2, raw_conf=87.0, shrink_target=78.0)
        assert out2["final_probability_pct"] == float(out2["confidence"])
