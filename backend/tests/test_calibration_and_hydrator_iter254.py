"""Iter 254 — regression tests for:

1. Ensemble calibration boost (`ensemble_engine.py` + market_calibration)
2. Stats density hydrator (`stats_density_hydrator.py` populating
   fixture_statistics + backfilling formation/referee/venue_city)

Runs against a live Mongo instance via env vars.
"""
from __future__ import annotations

import os
import pytest
import pytest_asyncio
from dotenv import load_dotenv

load_dotenv("/app/backend/.env")

from motor.motor_asyncio import AsyncIOMotorClient  # noqa: E402


@pytest_asyncio.fixture
async def db():
    c = AsyncIOMotorClient(os.environ["MONGO_URL"])
    yield c[os.environ["DB_NAME"]]
    c.close()


@pytest.mark.asyncio
async def test_ensemble_reports_calibration_when_bucket_exists(db):
    """When a league+market+bucket has ≥10 calibration samples, the
    ensemble result includes a `calibration` block and shifts confidence.
    """
    from ensemble_engine import EnsembleEngine
    from dynamic_ratings import TeamRatingStore
    from league_weights import LeagueWeights
    engine = EnsembleEngine(db, TeamRatingStore(db), LeagueWeights(db))
    r = await engine.predict(
        league_id=39,          # Premier League
        home_team_id=42,       # Arsenal
        away_team_id=33,       # Man Utd
        home_xg=2.1, away_xg=1.3,
        rule_probs_1x2=(0.55, 0.25, 0.20),
        odds=None,
    )
    # 1X2 must have calibration attempted (may be null if no matching bucket,
    # but the FIELD must exist)
    assert "calibrated_confidence" in r["1X2"]
    assert "calibration" in r["1X2"]
    # If calibration exists, shift must be within guardrails
    cal = r["1X2"].get("calibration")
    if cal:
        assert -15.0 <= cal["shift_pp"] <= 15.0
        assert cal["samples"] >= 10
        # calibrated confidence differs from raw when shift != 0
        if cal["shift_pp"] != 0:
            assert r["1X2"]["calibrated_confidence"] != r["1X2"]["confidence"]


@pytest.mark.asyncio
async def test_ensemble_meta_reflects_calibrated_engine(db):
    from ensemble_engine import EnsembleEngine
    from dynamic_ratings import TeamRatingStore
    from league_weights import LeagueWeights
    engine = EnsembleEngine(db, TeamRatingStore(db), LeagueWeights(db))
    r = await engine.predict(
        league_id=39, home_team_id=42, away_team_id=33,
        home_xg=1.5, away_xg=1.2, rule_probs_1x2=(0.4, 0.3, 0.3), odds=None,
    )
    meta = r.get("_meta", {})
    assert meta.get("engine") == "adaptive_ensemble_v1_calibrated"
    assert meta.get("calibration_active") is True


@pytest.mark.asyncio
async def test_stats_hydrator_is_idempotent(db):
    """Running the hydrator twice on the same fixture should skip on
    second pass (via `already_hydrated`)."""
    from stats_density_hydrator import hydrate_one_fixture
    # Pick a fixture that has stats — 1379341 is EPL Arsenal fixture
    fixture_id = 1379341
    key = os.environ.get("RAPIDAPI_KEY")
    assert key, "RAPIDAPI_KEY missing"
    r1 = await hydrate_one_fixture(db, fixture_id, key)
    r2 = await hydrate_one_fixture(db, fixture_id, key)
    # Second call: must be 'already_hydrated' OR both succeed (if first didn't write)
    if r1.get("stats_teams_written", 0) > 0:
        assert r2.get("status") == "already_hydrated", r2


@pytest.mark.asyncio
async def test_stats_hydrator_populates_expected_fields(db):
    """After hydration, fixture_statistics entries have shot/possession/card fields."""
    doc = await db["fixture_statistics"].find_one({})
    if not doc:
        pytest.skip("no fixture_statistics yet — trigger hydrator first")
    # Must have team_id, fixture_id + at least a few stat keys
    assert "team_id" in doc
    assert "fixture_id" in doc
    # At least one of these should be populated for a settled fixture
    has_any_stat = any(
        k in doc for k in ("shots", "shots_on_target", "possession", "corners", "fouls")
    )
    assert has_any_stat, f"no stats keys populated: {list(doc.keys())}"


@pytest.mark.asyncio
async def test_stats_hydrator_backfills_referee(db):
    """Hydrator's meta-fetch step should populate matches.referee where
    the API-Sports fixture object contains one."""
    n_with_ref = await db["matches"].count_documents(
        {"referee": {"$ne": None, "$exists": True}}
    )
    # Post-Iter 253 backfill + Iter 254 cron, we should have at least a few.
    # This is a lower-bound sanity check.
    assert n_with_ref >= 1, f"expected referees populated, got {n_with_ref}"
