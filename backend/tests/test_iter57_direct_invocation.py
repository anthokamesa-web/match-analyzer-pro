"""Iter 57 — Direct-invocation smoke of hardening helpers & full pipelines."""
import os
import sys
import asyncio
import pytest

sys.path.insert(0, "/app/backend")

from dotenv import load_dotenv
load_dotenv("/app/backend/.env")

from algo_hardening import (
    compute_opponent_adjusted_form,
    opponent_adjusted_delta,
    split_result_vs_performance_form,
    normalise_xg_to_league,
    compute_data_quality,
    evaluate_prediction_veto,
)

from motor.motor_asyncio import AsyncIOMotorClient

MONGO_URL = os.environ.get("MONGO_URL")
DB_NAME = os.environ.get("DB_NAME")


@pytest.fixture(scope="module")
def db():
    client = AsyncIOMotorClient(MONGO_URL)
    return client[DB_NAME]


def test_a_compute_opponent_adjusted_form(db):
    result = asyncio.run(
        compute_opponent_adjusted_form(
            db, team_id=2430, upcoming_kickoff_iso="2030-01-01T00:00:00Z"
        )
    )
    print("OAF result:", result)
    assert isinstance(result, dict)
    # Sample may be 0 if team has no history; then applied=False is acceptable
    if result.get("applied"):
        assert result["sample"] > 0
        assert "adjusted_ppg" in result
        assert "raw_ppg" in result
        assert "strength_of_schedule_elo" in result


def test_b_opponent_adjusted_delta(db):
    home = asyncio.run(compute_opponent_adjusted_form(db, 2430, "2030-01-01T00:00:00Z"))
    away = asyncio.run(compute_opponent_adjusted_form(db, 3943, "2030-01-01T00:00:00Z"))
    delta = opponent_adjusted_delta(home, away)
    print("OAF delta:", delta)
    assert isinstance(delta, dict)
    if delta.get("applied"):
        assert abs(delta.get("p_home_delta", 0.0)) <= 0.02 + 1e-9
        assert abs(delta.get("p_away_delta", 0.0)) <= 0.02 + 1e-9


def test_c_normalise_xg_to_league(db):
    # Function may be sync or async — try sync first
    res = normalise_xg_to_league(1.5, 1.3, league_id=131, db=db)
    if asyncio.iscoroutine(res):
        res = asyncio.run(res)
    print("league norm:", res)
    assert isinstance(res, dict)
    if res.get("applied"):
        assert 0.4 <= res["ratio"] <= 2.0
        assert res.get("league_avg_goals") is not None


def test_d_data_quality_populated_and_empty():
    populated = {
        "h2h": {"features": {"h2h_total_matches": 12, "home_wins": 6}},
        "scope_form": {
            "home_domestic": {"matches": 10},
            "away_domestic": {"matches": 10},
            "scope_ready": True,
        },
        "performance_form": {"xg_available": 1},
        "market_odds": {"home": 2.0, "draw": 3.4, "away": 3.5},
    }
    dq = compute_data_quality(populated)
    print("DQ populated:", dq)
    assert dq["score"] >= 0.7

    dq_empty = compute_data_quality({})
    print("DQ empty:", dq_empty)
    assert dq_empty["score"] < 0.6
    deficient = dq_empty.get("deficient", [])
    assert "h2h" in deficient and "form" in deficient


def test_e_evaluate_prediction_veto():
    veto = evaluate_prediction_veto(
        {"confidence": 82.0},
        data_quality={"score": 0.45},
        h2h_conflict=True,
        regression_flag="over_performing",
    )
    print("Veto:", veto)
    assert veto.get("veto_flag") is True
    dampen = veto.get("dampen_total_pct", 0.0)
    assert dampen <= 45.0 + 1e-9


def test_f_quantum_predict_match_meta():
    from quantum_engine.predictor import predict_match

    async def _run():
        client = AsyncIOMotorClient(MONGO_URL)
        _db = client[DB_NAME]
        try:
            return await predict_match(
                _db,
                home_team_id=2430,
                away_team_id=3943,
                home_team_name="Home",
                away_team_name="Away",
                league_id=131,
            )
        finally:
            client.close()

    result = asyncio.run(_run())
    if result is None:
        pytest.skip("quantum predict_match returned None (no fixture found)")
    meta = result.get("meta", {})
    print("Quantum meta keys:", list(meta.keys()))
    # Not strictly required to have all — but no crash
    assert isinstance(meta, dict)


def test_g_full_market_predict_all():
    from full_market_predictor import predict_all_markets

    async def _run():
        client = AsyncIOMotorClient(MONGO_URL)
        _db = client[DB_NAME]
        try:
            return await predict_all_markets(
                _db,
                fixture_id=999999,
                league_id=131,
                home_team_id=2430,
                away_team_id=3943,
            )
        finally:
            client.close()

    result = asyncio.run(_run())
    if result is None:
        pytest.skip("full_market predict returned None")
    print("Full market keys:", list(result.keys()))
    assert "hardening_intelligence" in result or "data_quality" in result or "veto" in result
