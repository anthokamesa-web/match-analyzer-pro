"""Iter 145au — Stateless grader for user-generated Daily Double slips.

The grader is used by the device-local "Your manual slips" track-record
section.  It must:
  - Grade each leg per the same rules as the persisted-slip settle.
  - Compute slip-level outcome (won/lost/pending) idempotently.
  - NEVER touch db.daily_double_slip — one user's history can't alter
    the global daily slot or another user's view.
"""
from __future__ import annotations

import asyncio
import os
from datetime import datetime, timezone, timedelta

import pytest
from dotenv import load_dotenv
load_dotenv("/app/backend/.env")

from motor.motor_asyncio import AsyncIOMotorClient

MONGO_URL = os.environ["MONGO_URL"]
DB_NAME = os.environ["DB_NAME"]

TEST_FIDS = [9_990_001, 9_990_002, 9_990_003]


@pytest.fixture
def loop():
    loop = asyncio.new_event_loop()
    yield loop
    loop.close()


@pytest.fixture
def db_and_cleanup(loop):
    client = AsyncIOMotorClient(MONGO_URL)
    db = client[DB_NAME]

    async def cleanup():
        await db.matches.delete_many({"fixture_id": {"$in": TEST_FIDS}})

    loop.run_until_complete(cleanup())
    yield db
    loop.run_until_complete(cleanup())
    client.close()


def _seed_match(db, fid, *, status, gh=None, ga=None, hh=None, ha=None):
    return db.matches.insert_one({
        "fixture_id": fid,
        "status": status,
        "goals_home": gh, "goals_away": ga,
        "ht_home": hh, "ht_away": ha,
        "home_team": {"name": f"H{fid}"},
        "away_team": {"name": f"A{fid}"},
        "league": {"name": "L"},
    })


def _leg(fid, market, prediction, odds=1.40, conf=85.0):
    return {
        "fixture_id": fid,
        "home_team": {"name": f"H{fid}"},
        "away_team": {"name": f"A{fid}"},
        "league": {"name": "L"},
        "kickoff": "2020-01-01T00:00:00",
        "market": market, "prediction": prediction,
        "confidence": conf, "odds": odds, "bookmaker": "10Bet",
        "outcome": "pending",
    }


class TestStatelessGrader:
    def test_all_hit_slip_wins(self, loop, db_and_cleanup):
        db = db_and_cleanup
        # Two HT legs at HT status with finalised HT scores.
        loop.run_until_complete(_seed_match(db, TEST_FIDS[0], status="HT", hh=1, ha=0))
        loop.run_until_complete(_seed_match(db, TEST_FIDS[1], status="HT", hh=0, ha=2))
        from daily_double_compiler import grade_legs_stateless
        res = loop.run_until_complete(grade_legs_stateless(db, [
            _leg(TEST_FIDS[0], "HT O/U 0.5", "Over 0.5"),
            _leg(TEST_FIDS[1], "HT O/U 0.5", "Over 0.5"),
        ]))
        assert res["outcome"] == "won"
        assert res["settled"] is True
        assert [l["outcome"] for l in res["legs"]] == ["hit", "hit"]

    def test_one_miss_slip_loses(self, loop, db_and_cleanup):
        db = db_and_cleanup
        loop.run_until_complete(_seed_match(db, TEST_FIDS[0], status="HT", hh=0, ha=0))  # miss: Over 0.5
        loop.run_until_complete(_seed_match(db, TEST_FIDS[1], status="HT", hh=1, ha=1))  # hit
        from daily_double_compiler import grade_legs_stateless
        res = loop.run_until_complete(grade_legs_stateless(db, [
            _leg(TEST_FIDS[0], "HT O/U 0.5", "Over 0.5"),
            _leg(TEST_FIDS[1], "HT O/U 0.5", "Over 0.5"),
        ]))
        assert res["outcome"] == "lost"
        assert res["settled"] is True

    def test_pending_when_match_not_started(self, loop, db_and_cleanup):
        db = db_and_cleanup
        loop.run_until_complete(_seed_match(db, TEST_FIDS[0], status="NS", hh=None, ha=None))
        from daily_double_compiler import grade_legs_stateless
        res = loop.run_until_complete(grade_legs_stateless(db, [
            _leg(TEST_FIDS[0], "HT BTTS", "No"),
        ]))
        assert res["outcome"] == "pending"
        assert res["settled"] is False
        assert res["legs"][0]["outcome"] == "pending"

    def test_does_not_mutate_db_daily_double_slip(self, loop, db_and_cleanup):
        """The stateless grader must NEVER write to db.daily_double_slip."""
        db = db_and_cleanup
        before = loop.run_until_complete(
            db.daily_double_slip.count_documents({})
        )
        loop.run_until_complete(_seed_match(db, TEST_FIDS[0], status="HT", hh=1, ha=0))
        from daily_double_compiler import grade_legs_stateless
        loop.run_until_complete(grade_legs_stateless(db, [
            _leg(TEST_FIDS[0], "HT BTTS", "No"),
        ]))
        after = loop.run_until_complete(
            db.daily_double_slip.count_documents({})
        )
        assert before == after, (
            "grade_legs_stateless must NOT add/modify rows in db.daily_double_slip"
        )

    def test_empty_legs_returns_pending_zero_legs(self, loop, db_and_cleanup):
        db = db_and_cleanup
        from daily_double_compiler import grade_legs_stateless
        res = loop.run_until_complete(grade_legs_stateless(db, []))
        assert res["n_legs"] == 0
        assert res["outcome"] == "pending"
        assert res["legs"] == []
