"""Iter 209f — verify the Prediction Archive UI now distinguishes
won / lost / void / pending instead of lumping every ungradable row
into "pending".  Validates `daily_archive._attach_outcomes` and the
archived-market UNION in `accuracy_tracker.update_results_for_finished_matches`.
"""
from __future__ import annotations

import asyncio
import os
import pathlib
import sys
import uuid

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))


def _db():
    from motor.motor_asyncio import AsyncIOMotorClient
    cli = AsyncIOMotorClient(os.environ.get("MONGO_URL", "mongodb://localhost:27017"))
    return cli, cli[f"test_iter209f_{uuid.uuid4().hex[:8]}"]


def test_attach_outcomes_labels_won_lost_void_pending():
    """Cover all four outcome_state cases on a single fixture."""
    async def _go():
        from daily_archive import _attach_outcomes
        cli, db = _db()
        try:
            await db.prediction_results.insert_one({
                "fixture_id": 7001,
                "actual_score": {"home": 1, "away": 1},
                "settled_at": "2026-06-15T20:00:00+00:00",
                "results": [
                    # Hit
                    {"market_type": "Both Teams to Score (BTTS)",
                     "prediction": "Yes", "outcome": True},
                    # Miss
                    {"market_type": "1X2", "prediction": "Home Win",
                     "outcome": False},
                    # Push (draw on a DNB) — outcome is None but the
                    # fixture is graded, so this is void not pending.
                    {"market_type": "Draw No Bet (DNB)",
                     "prediction": "Home Win (Draw Refunded)",
                     "outcome": None},
                ],
            })
            preds_input = [{
                "fixture_id": 7001,
                "home_team": "A", "away_team": "B",
                "markets": [
                    {"market_type": "Both Teams to Score (BTTS)", "prediction": "Yes"},
                    {"market_type": "1X2", "prediction": "Home Win"},
                    {"market_type": "Draw No Bet (DNB)", "prediction": "Home Win (Draw Refunded)"},
                    # Market NOT in the prediction_results row — must
                    # surface as "void" (graded fixture, missing market)
                    # NOT as "pending".
                    {"market_type": "Cards", "prediction": "Over 5.5 Cards"},
                ],
            }]
            out = await _attach_outcomes(db, preds_input)
            assert out[0]["is_settled"] is True
            states = {mk["market_type"]: mk["outcome_state"]
                      for mk in out[0]["markets"]}
            assert states["Both Teams to Score (BTTS)"] == "won"
            assert states["1X2"] == "lost"
            assert states["Draw No Bet (DNB)"] == "void"
            assert states["Cards"] == "void"
        finally:
            await cli.drop_database(db.name); cli.close()
    asyncio.run(_go())


def test_attach_outcomes_pending_when_no_results_doc():
    """If the fixture has no prediction_results entry, all markets are
    pending — NOT void."""
    async def _go():
        from daily_archive import _attach_outcomes
        cli, db = _db()
        try:
            preds_input = [{
                "fixture_id": 7002,
                "home_team": "X", "away_team": "Y",
                "markets": [
                    {"market_type": "BTTS", "prediction": "No"},
                    {"market_type": "1X2", "prediction": "Draw"},
                ],
            }]
            out = await _attach_outcomes(db, preds_input)
            assert out[0]["is_settled"] is False
            for mk in out[0]["markets"]:
                assert mk["outcome_state"] == "pending"
                assert mk["outcome"] is None
        finally:
            await cli.drop_database(db.name); cli.close()
    asyncio.run(_go())


def test_settler_unions_archive_markets_into_predictions():
    """Iter 209f — the settler must union markets from db.daily_archive
    when db.predictions has fewer markets than the archive snapshot.
    """
    async def _go():
        from accuracy_tracker import update_results_for_finished_matches
        cli, db = _db()
        try:
            # Predictions doc has ONLY HT BTTS
            await db.predictions.insert_one({
                "fixture_id": 8001,
                "generated_at": "2026-06-15T10:00:00+00:00",
                "markets": [{"market_type": "HT BTTS", "prediction": "No",
                             "confidence": 65}],
            })
            # Archive snapshot has the original 4 markets
            await db.daily_archive.insert_one({
                "date": "2026-06-15", "day_key": "today",
                "predictions": [{
                    "fixture_id": 8001,
                    "match_id": "abc",
                    "markets": [
                        {"market_type": "HT BTTS", "prediction": "No",
                         "confidence": 65},
                        {"market_type": "1X2", "prediction": "Home Win",
                         "confidence": 50},
                        {"market_type": "Both Teams to Score (BTTS)",
                         "prediction": "Yes", "confidence": 58},
                        {"market_type": "HT O/U 0.5", "prediction": "Over 0.5",
                         "confidence": 70},
                    ],
                }],
            })
            await db.matches.insert_one({
                "fixture_id": 8001, "status": "FT",
                "goals_home": 2, "goals_away": 1,
                "ht_home": 1, "ht_away": 0,
                "date": "2026-06-15T10:00:00+00:00",
                "league": {"name": "Test League", "id": 1},
                "home_team": {"id": 1, "name": "A"},
                "away_team": {"id": 2, "name": "B"},
            })
            await update_results_for_finished_matches(
                db, api_key="DUMMY", target_fixture_ids=[8001],
            )
            pr = await db.prediction_results.find_one({"fixture_id": 8001})
            assert pr is not None
            mts = {r["market_type"] for r in pr["results"]}
            # All 4 archived markets must be graded, not just the 1 in db.predictions.
            assert "HT BTTS" in mts
            assert "1X2" in mts
            assert "Both Teams to Score (BTTS)" in mts
            assert "HT O/U 0.5" in mts
        finally:
            await cli.drop_database(db.name); cli.close()
    asyncio.run(_go())


def test_full_backlog_includes_under_graded_fixtures():
    """The cohort_b path: a fixture WITH prediction_results but FEWER
    rows than the archive's market count must still be re-picked up
    by full_backlog=True.
    """
    async def _go():
        from accuracy_tracker import update_results_for_finished_matches
        cli, db = _db()
        try:
            await db.predictions.insert_one({
                "fixture_id": 9001,
                "generated_at": "2026-06-15T10:00:00+00:00",
                "markets": [{"market_type": "HT BTTS", "prediction": "No",
                             "confidence": 65}],
            })
            await db.daily_archive.insert_one({
                "date": "2026-06-15", "day_key": "today",
                "predictions": [{
                    "fixture_id": 9001,
                    "markets": [
                        {"market_type": "HT BTTS", "prediction": "No"},
                        {"market_type": "Double Chance",
                         "prediction": "Home Win or Draw"},
                        {"market_type": "BTTS", "prediction": "Yes"},
                    ],
                }],
            })
            await db.matches.insert_one({
                "fixture_id": 9001, "status": "FT",
                "goals_home": 1, "goals_away": 0,
                "ht_home": 0, "ht_away": 0,
                "date": "2026-06-15T10:00:00+00:00",
                "league": {"name": "T"},
                "home_team": {"name": "H"}, "away_team": {"name": "A"},
            })
            # Pre-create a SPARSE prediction_results doc (1 result only)
            await db.prediction_results.insert_one({
                "fixture_id": 9001,
                "results": [{"market_type": "HT BTTS", "prediction": "No",
                             "outcome": True}],
                "settled_at": "2026-06-15T13:00:00+00:00",
            })
            # full_backlog must recognise this as an under-graded fixture
            r = await update_results_for_finished_matches(
                db, api_key="DUMMY", full_backlog=True,
            )
            assert r["fixtures_processed"] >= 1, r
            pr = await db.prediction_results.find_one({"fixture_id": 9001})
            mts = {x["market_type"] for x in pr["results"]}
            assert "Double Chance" in mts
            assert "BTTS" in mts
            assert "HT BTTS" in mts
        finally:
            await cli.drop_database(db.name); cli.close()
    asyncio.run(_go())
