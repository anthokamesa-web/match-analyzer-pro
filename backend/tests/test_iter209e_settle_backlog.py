"""Iter 209e — verify the new idempotent full-backlog settle mode for
Classic, Quantum, and the AH/GT slates.

Before this fix, all four settlement paths used sliding windows
(48h kickoff for Classic, 5-day for Quantum, last-4-days for slates).
Any cron tick missed (rate-limit pause, supervisor restart, network
hiccup) would strand fixtures outside the window forever.  6,057
Classic + 3,760 Quantum + 81 slate picks were found stuck.

These tests assert the new mode picks up older fixtures regardless of
how long ago they kicked off.
"""
from __future__ import annotations

import asyncio
import os
import pathlib
import sys
import uuid
from datetime import datetime, timedelta, timezone

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))


def _db():
    from motor.motor_asyncio import AsyncIOMotorClient
    cli = AsyncIOMotorClient(os.environ.get("MONGO_URL", "mongodb://localhost:27017"))
    return cli, cli[f"test_iter209e_{uuid.uuid4().hex[:8]}"]


def test_classic_full_backlog_picks_up_old_fixture():
    """A predicted fixture that kicked off 30 days ago — outside the
    legacy 48h window — must be processed under full_backlog=True.
    """
    async def _go():
        from accuracy_tracker import update_results_for_finished_matches
        cli, db = _db()
        try:
            old_ko = (datetime.now(timezone.utc) - timedelta(days=30)).isoformat()
            await db.predictions.insert_one({
                "fixture_id": 999001,
                "generated_at": old_ko,
                "markets": [{"market_type": "1X2 Match Result",
                             "prediction": "Home Win", "confidence": 65.0}],
            })
            await db.matches.insert_one({
                "fixture_id": 999001,
                "status": "FT",
                "goals_home": 2,
                "goals_away": 1,
                "date": old_ko,
                "league": {"id": 39, "name": "Premier League", "country": "England"},
                "home_team": {"id": 1, "name": "Home FC"},
                "away_team": {"id": 2, "name": "Away FC"},
            })
            # full_backlog=True with NO api_key — should still settle from
            # the local db.matches cache via the iter 209e shortcut.
            result = await update_results_for_finished_matches(
                db, api_key="DUMMY",  # not actually called, shortcut wins
                full_backlog=True,
            )
            assert result["fixtures_processed"] == 1, result
            assert result["markets_settled_this_run"] == 1
            grade = await db.prediction_results.find_one({"fixture_id": 999001})
            assert grade is not None
            assert grade["results"][0]["outcome"] is True
        finally:
            await cli.drop_database(db.name); cli.close()
    asyncio.run(_go())


def test_classic_full_backlog_idempotent_second_run():
    """A second pass over the same fixture must NOT re-process it."""
    async def _go():
        from accuracy_tracker import update_results_for_finished_matches
        cli, db = _db()
        try:
            old_ko = (datetime.now(timezone.utc) - timedelta(days=15)).isoformat()
            await db.predictions.insert_one({
                "fixture_id": 999002, "generated_at": old_ko,
                "markets": [{"market_type": "Both Teams to Score (BTTS)",
                             "prediction": "Yes", "confidence": 60.0}],
            })
            await db.matches.insert_one({
                "fixture_id": 999002, "status": "FT",
                "goals_home": 1, "goals_away": 1, "date": old_ko,
                "league": {"name": "Test League"},
                "home_team": {"name": "A"}, "away_team": {"name": "B"},
            })
            await update_results_for_finished_matches(
                db, api_key="DUMMY", full_backlog=True,
            )
            r2 = await update_results_for_finished_matches(
                db, api_key="DUMMY", full_backlog=True,
            )
            assert r2["fixtures_processed"] == 0
        finally:
            await cli.drop_database(db.name); cli.close()
    asyncio.run(_go())


def test_classic_full_backlog_skips_unfinished_status():
    """A fixture with status="NS" must NOT be picked up even though
    the predicted fixture is in the backlog set."""
    async def _go():
        from accuracy_tracker import update_results_for_finished_matches
        cli, db = _db()
        try:
            future_ko = (datetime.now(timezone.utc) + timedelta(hours=3)).isoformat()
            await db.predictions.insert_one({
                "fixture_id": 999003, "generated_at": datetime.now(timezone.utc).isoformat(),
                "markets": [{"market_type": "1X2", "prediction": "Draw", "confidence": 30.0}],
            })
            await db.matches.insert_one({
                "fixture_id": 999003, "status": "NS",
                "goals_home": None, "goals_away": None, "date": future_ko,
                "league": {"name": "Test"},
                "home_team": {"name": "x"}, "away_team": {"name": "y"},
            })
            r = await update_results_for_finished_matches(
                db, api_key="DUMMY", full_backlog=True,
            )
            assert r["fixtures_processed"] == 0
        finally:
            await cli.drop_database(db.name); cli.close()
    asyncio.run(_go())


def test_ah_slate_voids_postponed_and_cancelled():
    """PST / CANC fixtures must collapse to push (void), not pending."""
    async def _go():
        from markets_value_compiler import settle_ah_slate_for_date
        cli, db = _db()
        try:
            await db.matches.insert_many([
                {"fixture_id": 991, "status": "PST",
                 "goals_home": None, "goals_away": None},
                {"fixture_id": 992, "status": "CANC",
                 "goals_home": None, "goals_away": None},
                {"fixture_id": 993, "status": "NS",
                 "goals_home": None, "goals_away": None},
            ])
            await db.ah_daily_slate.insert_one({
                "date": "2026-06-15",
                "picks": [
                    {"fixture_id": 991, "outcome": "pending",
                     "headline_pick": {"line": -0.5, "side": "home"}},
                    {"fixture_id": 992, "outcome": "pending",
                     "headline_pick": {"line": 0.5, "side": "away"}},
                    {"fixture_id": 993, "outcome": "pending",
                     "headline_pick": {"line": 0, "side": "home"}},
                ],
            })
            await settle_ah_slate_for_date(db, "2026-06-15")
            doc = await db.ah_daily_slate.find_one({"date": "2026-06-15"})
            outs = {p["fixture_id"]: p["outcome"] for p in doc["picks"]}
            assert outs[991] == "push"
            assert outs[992] == "push"
            assert outs[993] == "pending"
        finally:
            await cli.drop_database(db.name); cli.close()
    asyncio.run(_go())


def test_gt_slate_voids_postponed_and_cancelled():
    """Same for the Goal Timing slate."""
    async def _go():
        from markets_value_compiler import settle_goal_timing_slate_for_date
        cli, db = _db()
        try:
            await db.matches.insert_many([
                {"fixture_id": 881, "status": "PST",
                 "goals_home": None, "goals_away": None},
                {"fixture_id": 882, "status": "ABD",
                 "goals_home": None, "goals_away": None},
            ])
            await db.goal_timing_daily_slate.insert_one({
                "date": "2026-06-15",
                "picks": [
                    {"fixture_id": 881, "outcome": "pending",
                     "headline_pick": {"market": "scored_in_first_quarter",
                                       "side": "yes"}},
                    {"fixture_id": 882, "outcome": "pending",
                     "headline_pick": {"market": "scored_in_first_quarter",
                                       "side": "yes"}},
                ],
            })
            await settle_goal_timing_slate_for_date(db, "2026-06-15")
            doc = await db.goal_timing_daily_slate.find_one({"date": "2026-06-15"})
            outs = {p["fixture_id"]: p["outcome"] for p in doc["picks"]}
            assert outs[881] == "void"
            assert outs[882] == "void"
        finally:
            await cli.drop_database(db.name); cli.close()
    asyncio.run(_go())
