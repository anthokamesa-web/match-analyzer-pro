"""Iter 58 — direct-invocation tests for lineups_ingest and full_market_predictor."""
import asyncio
import os
import sys
import pytest

sys.path.insert(0, "/app/backend")

FIXTURE = 1544674


@pytest.fixture(scope="module")
def db():
    from motor.motor_asyncio import AsyncIOMotorClient
    client = AsyncIOMotorClient(os.environ["MONGO_URL"])
    return client[os.environ["DB_NAME"]]


def test_fetch_lineup_shape_and_cache(db):
    from lineups_ingest import fetch_lineup

    async def run():
        r1 = await fetch_lineup(db, FIXTURE)
        assert isinstance(r1, dict)
        assert r1.get("status") in ("ok", "unavailable", "error")
        assert int(r1.get("fixture_id")) == FIXTURE
        # cache-hit on 2nd call
        r2 = await fetch_lineup(db, FIXTURE)
        assert r2.get("fixture_id") == FIXTURE
        # fetched_at should be same on cache hit
        assert r2.get("fetched_at") == r1.get("fetched_at"), "cache hit expected"
        return r1

    r = asyncio.get_event_loop().run_until_complete(run())
    print("fetch_lineup status:", r.get("status"))


def test_evaluate_lineup_quality_shape(db):
    from lineups_ingest import evaluate_lineup_quality

    async def run():
        r = await evaluate_lineup_quality(db, FIXTURE, home_team_id=10, away_team_id=20)
        assert isinstance(r, dict)
        assert "lineup_quality" in r
        q = float(r["lineup_quality"])
        assert 0.0 <= q <= 1.0
        assert "status" in r
        assert isinstance(r.get("audit"), list)
        assert isinstance(r.get("home_missing_key"), list)
        assert isinstance(r.get("away_missing_key"), list)
        return r

    r = asyncio.get_event_loop().run_until_complete(run())
    print("evaluate_lineup_quality:", r.get("status"), r.get("lineup_quality"))


def test_predict_all_markets_lineup_intelligence(db):
    from full_market_predictor import predict_all_markets

    async def run():
        r = await predict_all_markets(db, fixture_id=FIXTURE, league_id=39, home_team_id=10, away_team_id=20)
        assert isinstance(r, dict)
        assert "lineup_intelligence" in r, f"missing lineup_intelligence; keys={list(r.keys())}"
        assert "hardening_intelligence" in r
        assert "data_quality" in r
        assert "veto" in r
        li = r["lineup_intelligence"]
        dq = r["data_quality"]
        assert "lineup_quality" in li
        assert "components" in dq
        # LINKAGE: data_quality.components.lineup == lineup_intelligence.lineup_quality
        assert abs(float(dq["components"]["lineup"]) - float(li["lineup_quality"])) < 1e-6
        return r

    r = asyncio.get_event_loop().run_until_complete(run())
    print("predict linkage OK; lineup_quality =", r["lineup_intelligence"]["lineup_quality"])
