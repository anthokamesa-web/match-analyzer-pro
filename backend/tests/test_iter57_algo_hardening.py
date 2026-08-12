"""Iter 57 — Algorithm hardening unit tests.

Covers the pure-function surface (opp-adj delta, result-vs-perf,
league norm audit, market-independence, data-quality, veto).
DB-backed `compute_opponent_adjusted_form` is exercised by the
endpoint test suite.
"""
from __future__ import annotations


# ── #1 Opponent-adjusted delta ─────────────────────────────────────
def test_opp_adj_delta_insufficient_sample():
    from algo_hardening import opponent_adjusted_delta
    d = opponent_adjusted_delta({"sample": 3, "outperformance": 0.5}, {"sample": 4, "outperformance": 0.0})
    assert d["applied"] is False
    assert d["reason"] == "insufficient_sample"


def test_opp_adj_delta_home_outperforms_shifts_toward_home():
    from algo_hardening import opponent_adjusted_delta
    d = opponent_adjusted_delta(
        {"sample": 8, "outperformance": 0.6},   # home team beat expectation
        {"sample": 8, "outperformance": -0.3},  # away team underperformed
    )
    assert d["applied"] is True
    assert d["p_home_delta"] > 0
    assert d["p_away_delta"] < 0
    # Bounded ±2pp
    assert abs(d["p_home_delta"]) <= 0.02
    assert abs(d["p_away_delta"]) <= 0.02


# ── #5 Result vs Performance form ──────────────────────────────────
def test_result_vs_perf_flags_over_performing_when_goal_diff_exceeds_xg():
    from algo_hardening import split_result_vs_performance_form
    # 3 wins with big score but modest xG — over-performing
    ms = [
        {"result": "W", "goals_for": 3, "goals_against": 0, "xg": 1.2, "xga": 0.9},
        {"result": "W", "goals_for": 2, "goals_against": 0, "xg": 1.0, "xga": 1.1},
        {"result": "W", "goals_for": 2, "goals_against": 1, "xg": 1.1, "xga": 1.4},
    ]
    r = split_result_vs_performance_form(ms)
    assert r["applied"] is True
    assert r["sample"] == 3
    assert r["result_form"]["ppg"] == 3.0
    assert r["performance_form"]["xg_available"] == 3
    assert r["divergence"] > 0.7
    assert r["regression_flag"] == "over_performing"


def test_result_vs_perf_flags_under_performing():
    from algo_hardening import split_result_vs_performance_form
    ms = [
        {"result": "L", "goals_for": 0, "goals_against": 1, "xg": 2.1, "xga": 0.4},
        {"result": "D", "goals_for": 1, "goals_against": 1, "xg": 2.0, "xga": 0.9},
        {"result": "L", "goals_for": 1, "goals_against": 2, "xg": 1.9, "xga": 1.2},
    ]
    r = split_result_vs_performance_form(ms)
    assert r["divergence"] < -0.7
    assert r["regression_flag"] == "under_performing"


def test_result_vs_perf_empty_returns_no_op():
    from algo_hardening import split_result_vs_performance_form
    r = split_result_vs_performance_form([])
    assert r["applied"] is False


# ── #12 Market-independent audit ────────────────────────────────────
def test_market_independent_valid_probs():
    from algo_hardening import assert_market_independent
    r = assert_market_independent("classic_base", (0.45, 0.28, 0.27), None)
    assert r["independent_ok"] is True
    assert r["market_odds_present"] is False
    assert r["base_p_home"] == 0.45


def test_market_independent_invalid_probs_sum():
    from algo_hardening import assert_market_independent
    r = assert_market_independent("bad", (0.7, 0.7, 0.1), None)
    assert r["independent_ok"] is False


# ── #15 Data-quality score ─────────────────────────────────────────
def test_data_quality_all_present_scores_high():
    from algo_hardening import compute_data_quality
    payload = {
        "h2h": {"features": {"h2h_total_matches": 12}},
        "scope_form": {
            "scope_ready": True,
            "home_domestic": {"matches": 15},
            "away_domestic": {"matches": 12},
        },
        "performance_form": {"xg_available": 8},
        "market_odds": {"home": 2.0, "draw": 3.4, "away": 3.8},
    }
    q = compute_data_quality(payload)
    assert q["score"] > 0.85
    assert q["components"]["h2h"] == 1.0
    assert q["components"]["form"] == 1.0
    assert q["components"]["xg"] == 1.0
    assert q["components"]["odds"] == 1.0


def test_data_quality_missing_hurts_score():
    from algo_hardening import compute_data_quality
    payload = {}  # nothing
    q = compute_data_quality(payload)
    assert q["score"] < 0.6
    # h2h + form must appear deficient
    assert "h2h" in q["deficient"]
    assert "form" in q["deficient"]


# ── #20 Prediction veto ─────────────────────────────────────────────
def test_veto_no_dampening_when_all_signals_healthy():
    from algo_hardening import evaluate_prediction_veto, compute_data_quality
    dq = {"score": 0.9}
    v = evaluate_prediction_veto(
        {"confidence": 72.0}, data_quality=dq,
        h2h_conflict=False, opponent_adjusted_gap=0.1, regression_flag=None,
    )
    assert v["veto_flag"] is False
    assert v["dampen_total_pct"] == 0.0
    assert v["adjusted_confidence_pct"] == 72.0


def test_veto_dampens_on_low_data_quality():
    from algo_hardening import evaluate_prediction_veto
    v = evaluate_prediction_veto(
        {"confidence": 80.0}, data_quality={"score": 0.4},
    )
    assert v["dampen_total_pct"] > 20
    assert "data_quality_low" in v["rules_fired"]


def test_veto_flags_high_conf_pick_with_multiple_rules_fired():
    from algo_hardening import evaluate_prediction_veto
    v = evaluate_prediction_veto(
        {"confidence": 82.0}, data_quality={"score": 0.45},
        h2h_conflict=True, regression_flag="over_performing",
    )
    assert v["veto_flag"] is True
    assert len(v["rules_fired"]) >= 2
    # Total dampening capped at 45%
    assert v["dampen_total_pct"] <= 45.0
    assert v["adjusted_confidence_pct"] < v["original_confidence_pct"]


def test_veto_does_not_flag_low_conf_picks():
    """Below 78% original confidence, we never veto (only dampen)."""
    from algo_hardening import evaluate_prediction_veto
    v = evaluate_prediction_veto(
        {"confidence": 68.0}, data_quality={"score": 0.4},
        h2h_conflict=True, regression_flag="over_performing",
    )
    assert v["veto_flag"] is False
    assert v["dampen_total_pct"] > 30
