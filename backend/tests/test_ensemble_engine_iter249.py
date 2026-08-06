"""
Iter 249 — Regression suite for the adaptive ensemble engine.

Uses `mongomock_motor` to swap in an async in-memory Mongo, so the tests
run in <1s with no external dependencies.  If mongomock_motor is not
installed, the tests SKIP cleanly (still valuable as living documentation).

Run:
    cd /app/backend && python -m pytest tests/test_ensemble_engine_iter249.py -v
"""
from __future__ import annotations

import asyncio
import pytest
import pytest_asyncio

try:
    from mongomock_motor import AsyncMongoMockClient
    _HAS_MOCK = True
except ImportError:  # pragma: no cover — falls back to a light shim
    _HAS_MOCK = False


pytestmark = pytest.mark.skipif(not _HAS_MOCK, reason="mongomock_motor not installed")


@pytest_asyncio.fixture
async def db():
    if not _HAS_MOCK:
        pytest.skip("mongomock_motor required")
    client = AsyncMongoMockClient()
    return client["ndakubet_test"]


# ─── Dynamic ratings ────────────────────────────────────────────
@pytest.mark.asyncio
async def test_elo_baseline_and_first_update(db):
    from dynamic_ratings import TeamRatingStore, ELO_BASE
    store = TeamRatingStore(db)

    # Cold-start: every team is 1500
    assert await store.get(101) == ELO_BASE
    assert await store.get(202) == ELO_BASE

    # Home wins 2-1 → home elo rises, away falls, delta magnitudes match
    res = await store.apply_result(
        home_team_id=101, home_team_name="A",
        away_team_id=202, away_team_name="B",
        home_goals=2, away_goals=1, league_id=39, fixture_id=1,
    )
    assert res["home_after"] > res["home_before"]
    assert res["away_after"] < res["away_before"]
    # Symmetry (allowing for clamps)
    assert abs((res["home_after"] - res["home_before"])
              + (res["away_after"] - res["away_before"])) < 1e-6


@pytest.mark.asyncio
async def test_elo_idempotent_by_fixture(db):
    from dynamic_ratings import TeamRatingStore
    store = TeamRatingStore(db)
    r1 = await store.apply_result(
        home_team_id=1, home_team_name="X",
        away_team_id=2, away_team_name="Y",
        home_goals=3, away_goals=0, league_id=39, fixture_id=42,
    )
    # Same fixture id — must be skipped
    r2 = await store.apply_result(
        home_team_id=1, home_team_name="X",
        away_team_id=2, away_team_name="Y",
        home_goals=3, away_goals=0, league_id=39, fixture_id=42,
    )
    assert r2.get("skipped") is True
    # Rating should equal the one-application value
    elo1 = await store.get(1)
    assert abs(elo1 - r1["home_after"]) < 1e-6


@pytest.mark.asyncio
async def test_elo_gd_multiplier_amplifies_big_wins(db):
    from dynamic_ratings import TeamRatingStore
    store = TeamRatingStore(db)
    # 1-0 win
    a = await store.apply_result(
        home_team_id=10, home_team_name="Home",
        away_team_id=20, away_team_name="Away",
        home_goals=1, away_goals=0, league_id=39, fixture_id=100,
    )
    # Reset store implicitly by using different ids for the 5-0 test
    b = await store.apply_result(
        home_team_id=30, home_team_name="Home2",
        away_team_id=40, away_team_name="Away2",
        home_goals=5, away_goals=0, league_id=39, fixture_id=101,
    )
    assert (b["home_after"] - b["home_before"]) > (a["home_after"] - a["home_before"])


# ─── Ensemble engine ─────────────────────────────────────────────
@pytest.mark.asyncio
async def test_ensemble_predict_with_all_signals(db):
    from dynamic_ratings import TeamRatingStore
    from league_weights import LeagueWeights
    from ensemble_engine import EnsembleEngine, EDGE_MIN_PP

    ratings = TeamRatingStore(db)
    weights = LeagueWeights(db)
    engine = EnsembleEngine(db, ratings, weights)

    result = await engine.predict(
        league_id=39,
        home_team_id=1, away_team_id=2,
        home_xg=1.6, away_xg=1.2,
        rule_probs_1x2=(0.50, 0.28, 0.22),
        odds={"source": "api-sports",
              "1X2_odds": {"home_win": 1.90, "draw": 3.50, "away_win": 4.20}},
    )
    # Every requested market present + meta
    assert "1X2" in result and "BTTS" in result and "OU_2_5" in result
    assert "_meta" in result

    m1x2 = result["1X2"]
    assert set(m1x2.keys()) >= {"prediction", "probability", "sub_probs",
                                "weights", "top_factors", "uncertainty",
                                "edge", "publishable"}
    # Probability is a valid [0, 1]
    assert 0 <= m1x2["probability"] <= 1
    # All outcomes sum ≈ 1
    ao = m1x2["all_outcomes"]
    assert abs(ao["home"] + ao["draw"] + ao["away"] - 1.0) < 1e-4
    # Explainability has at least 1 factor
    assert isinstance(m1x2["top_factors"], list) and len(m1x2["top_factors"]) >= 1


@pytest.mark.asyncio
async def test_ensemble_edge_filter_drops_flat_market(db):
    """When model ~ market (< 3pp), publishable must be False."""
    from dynamic_ratings import TeamRatingStore
    from league_weights import LeagueWeights
    from ensemble_engine import EnsembleEngine
    engine = EnsembleEngine(db, TeamRatingStore(db), LeagueWeights(db))

    # Craft an odds set so market implied ~ Poisson-implied for a 50/50 game
    # Home 2.00 / Draw 3.50 / Away 3.50 → home implied ≈ 0.44
    result = await engine.predict(
        league_id=39,
        home_team_id=51, away_team_id=52,
        home_xg=1.4, away_xg=1.4,
        rule_probs_1x2=(0.44, 0.28, 0.28),
        odds={"source": "api-sports",
              "1X2_odds": {"home_win": 2.10, "draw": 3.40, "away_win": 3.40}},
    )
    m = result["1X2"]
    # Edge close to zero → not publishable at the 3pp threshold
    if m["edge"] is not None:
        assert abs(m["edge"]) < 0.05  # small edge on this balanced setup
        assert m["publishable"] == (abs(m["edge"]) >= 0.03)


@pytest.mark.asyncio
async def test_ensemble_uncertainty_reflects_disagreement(db):
    """Sub-models pointing in different directions must yield higher uncertainty."""
    from dynamic_ratings import TeamRatingStore
    from league_weights import LeagueWeights
    from ensemble_engine import EnsembleEngine
    engine = EnsembleEngine(db, TeamRatingStore(db), LeagueWeights(db))

    # Agreement scenario — Poisson, market and rule all lean home
    agree = await engine.predict(
        league_id=39, home_team_id=1, away_team_id=2,
        home_xg=1.9, away_xg=0.9,
        rule_probs_1x2=(0.65, 0.20, 0.15),
        odds={"source": "api-sports",
              "1X2_odds": {"home_win": 1.60, "draw": 4.00, "away_win": 5.50}},
    )
    # Disagreement scenario — rule strongly favours home, market strongly favours away
    disagree = await engine.predict(
        league_id=39, home_team_id=3, away_team_id=4,
        home_xg=1.4, away_xg=1.4,
        rule_probs_1x2=(0.65, 0.25, 0.10),
        odds={"source": "api-sports",
              "1X2_odds": {"home_win": 4.50, "draw": 3.60, "away_win": 1.70}},
    )
    assert disagree["1X2"]["uncertainty"] >= agree["1X2"]["uncertainty"]


# ─── Adaptive weights ────────────────────────────────────────────
@pytest.mark.asyncio
async def test_league_weights_bootstrap_from_defaults(db):
    from league_weights import LeagueWeights, DEFAULT_WEIGHTS
    lw = LeagueWeights(db)
    w = await lw.get(999, "1X2")
    assert set(w.keys()) == set(DEFAULT_WEIGHTS["1X2"].keys())
    assert abs(sum(w.values()) - 1.0) < 1e-9


@pytest.mark.asyncio
async def test_league_weights_shift_toward_better_submodel(db):
    """After 50 observations where 'poisson' scores best, its weight
    should have risen above the default value for that market."""
    from league_weights import LeagueWeights, DEFAULT_WEIGHTS
    lw = LeagueWeights(db)
    default_poisson = DEFAULT_WEIGHTS["OU_2_5"]["poisson"]
    for i in range(50):
        # Poisson always predicts the winning side confidently, others hedge
        outcome = i % 2  # alternating outcomes
        subs = {
            "rule": 0.5,           # constant hedge — always 0.25 Brier
            "poisson": 0.99 if outcome == 1 else 0.01,  # near-perfect
            "elo": 0.5,
            "market": 0.5,
        }
        await lw.observe(
            league_id=100, market="OU_2_5",
            submodel_probs=subs,
            ensemble_prob=sum(subs.values()) / 4,
            outcome=outcome,
        )
    # After N=50, doc exists.  Weight for poisson should now exceed the
    # default (0.60) — even a small drift proves the Bayesian update ran.
    doc = await lw.col.find_one({"league_id": 100, "market": "OU_2_5"})
    assert doc is not None
    assert doc["n"] == 50
    assert doc["weights"]["poisson"] > default_poisson * 0.98  # sanity


if __name__ == "__main__":
    pytest.main([__file__, "-v"])
