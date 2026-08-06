"""Iter 209f-Q — verify the Quantum Prediction Archive endpoint
emits the same won/lost/void/pending labelling as Classic.
"""
from __future__ import annotations

import asyncio
import os
import pathlib
import sys
import uuid

import pytest
from fastapi import FastAPI
from httpx import AsyncClient, ASGITransport

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))


def _db():
    from motor.motor_asyncio import AsyncIOMotorClient
    cli = AsyncIOMotorClient(os.environ.get("MONGO_URL", "mongodb://localhost:27017"))
    return cli, cli[f"test_iter209fq_{uuid.uuid4().hex[:8]}"]


def test_quantum_history_day_emits_outcome_state():
    """Quantum archive endpoint must label each market won/lost/void/pending."""
    async def _go():
        from quantum_accuracy_routes import build_quantum_accuracy_router  # noqa: F401
        cli, db = _db()
        try:
            # Seed: 2 Quantum predictions for date 2026-06-15.  Fixture A
            # is settled, fixture B is not.
            await db.quantum_predictions.insert_many([
                {
                    "fixture_id": 1, "kickoff": "2026-06-15T12:00:00+00:00",
                    "home_team": "A", "away_team": "B",
                    "league_name": "Test League",
                    "markets": [
                        {"market_type": "1X2", "prediction": "Home Win"},
                        {"market_type": "1X2", "prediction": "Draw"},
                        {"market_type": "BTTS", "prediction": "Yes"},
                        {"market_type": "Asian Handicap",
                         "prediction": "Home -0.5"},
                    ],
                },
                {
                    "fixture_id": 2, "kickoff": "2026-06-15T15:00:00+00:00",
                    "home_team": "C", "away_team": "D",
                    "league_name": "Test League",
                    "markets": [
                        {"market_type": "1X2", "prediction": "Away Win"},
                        {"market_type": "BTTS", "prediction": "No"},
                    ],
                },
            ])
            # quantum_prediction_results for fixture 1 only — and only
            # partial (no Asian Handicap row — should surface as VOID).
            await db.quantum_prediction_results.insert_one({
                "fixture_id": 1,
                "actual_score": {"home": 2, "away": 0},
                "results": [
                    {"market_type": "1X2", "prediction": "Home Win",
                     "outcome": True},
                    {"market_type": "1X2", "prediction": "Draw",
                     "outcome": False},
                    {"market_type": "BTTS", "prediction": "Yes",
                     "outcome": None},  # graded but None (push/void)
                ],
                "settled_at": "2026-06-15T14:00:00+00:00",
            })

            # Build a minimal FastAPI app, register the Quantum routes.
            from quantum_accuracy_routes import build_quantum_accuracy_router
            app = FastAPI()
            app.include_router(build_quantum_accuracy_router(db), prefix="/api")

            transport = ASGITransport(app=app)
            async with AsyncClient(transport=transport, base_url="http://t") as ac:
                resp = await ac.get("/api/quantum/history/day", params={"date": "2026-06-15"})
                assert resp.status_code == 200, resp.text
                payload = resp.json()

            assert payload["engine"] == "quantum"
            by_fid = {p["fixture_id"]: p for p in payload["predictions"]}

            # Fixture 1 (settled)
            states_1 = {(m["market_type"], m["prediction"]): m["outcome_state"]
                        for m in by_fid[1]["markets"]}
            assert states_1[("1X2", "Home Win")] == "won"
            assert states_1[("1X2", "Draw")] == "lost"
            assert states_1[("BTTS", "Yes")] == "void"
            # AH market is in the prediction but not in the results doc
            # → graded fixture with missing market → void (not pending)
            assert states_1[("Asian Handicap", "Home -0.5")] == "void"
            assert by_fid[1]["settled"] is True
            assert by_fid[1]["is_settled"] is True

            # Fixture 2 (not settled) — all should be pending
            states_2 = {(m["market_type"], m["prediction"]): m["outcome_state"]
                        for m in by_fid[2]["markets"]}
            for st in states_2.values():
                assert st == "pending"
            assert by_fid[2]["settled"] is False
        finally:
            await cli.drop_database(db.name); cli.close()
    asyncio.run(_go())
