"""Iter 209 — verify Direction-aware BTTS calibration.

* ``calibration_key`` returns separate keys for BTTS Yes vs BTTS No
  while leaving non-BTTS markets alone.
* ``rebuild_calibration_table`` writes one row per direction so a
  bucket with 40% Yes-hit-rate and 64% No-hit-rate is no longer
  pooled into a single 52% row.
"""
from __future__ import annotations

import asyncio
import pathlib
import sys

from motor.motor_asyncio import AsyncIOMotorClient
import os
import uuid

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))


def test_calibration_key_splits_btts_yes_no():
    from calibration import calibration_key

    assert calibration_key("Both Teams to Score (BTTS)", "Yes") == \
        "Both Teams to Score (BTTS) - Yes"
    assert calibration_key("Both Teams to Score (BTTS)", "No") == \
        "Both Teams to Score (BTTS) - No"
    assert calibration_key("BTTS", "Yes") == "BTTS - Yes"
    assert calibration_key("HT BTTS", "No") == "HT BTTS - No"


def test_calibration_key_leaves_non_btts_alone():
    from calibration import calibration_key

    assert calibration_key("1X2", "Home") == "1X2"
    assert calibration_key("Over/Under 2.5", "Over 2.5") == "Over/Under 2.5"
    assert calibration_key("HT Result", "Draw") == "HT Result"
    assert calibration_key("Asian Handicap", "Home -0.5") == "Asian Handicap"


def test_calibration_key_handles_none_inputs():
    from calibration import calibration_key

    assert calibration_key(None, None) == ""
    assert calibration_key("1X2", None) == "1X2"
    assert calibration_key("Both Teams to Score (BTTS)", None) == \
        "Both Teams to Score (BTTS)"


def test_calibration_key_normalises_messy_yes_no():
    """Calibration key should still split BTTS even when the prediction
    string has trailing whitespace or appended explanations."""
    from calibration import calibration_key

    assert calibration_key("Both Teams to Score (BTTS)", "Yes  ") == \
        "Both Teams to Score (BTTS) - Yes"
    assert calibration_key("Both Teams to Score (BTTS)", "no") == \
        "Both Teams to Score (BTTS) - No"


def test_rebuild_calibration_table_splits_btts_directions():
    async def _inner():
        from calibration import rebuild_calibration_table, GLOBAL_KEY

        cli = AsyncIOMotorClient(
            os.environ.get("MONGO_URL", "mongodb://localhost:27017")
        )
        test_db_name = f"test_iter209_{uuid.uuid4().hex[:8]}"
        db = cli[test_db_name]

        # Seed prediction_results with 10 BTTS-Yes outcomes (all losses) and
        # 10 BTTS-No outcomes (all wins).  Pre-split, the pooled row would
        # show 50% (10/20).  Post-split we want two rows: Yes @ 0% and No
        # @ 100%, in clearly separate calibration keys.
        docs = []
        for i in range(10):
            docs.append({
                "fixture_id": 10_000 + i,
                "settled_at": "2025-10-01T00:00:00+00:00",
                "league_name": "Premier League",
                "results": [
                    {"market_type": "Both Teams to Score (BTTS)",
                     "prediction": "Yes", "confidence": 72.0,
                     "outcome": False, "league_name": "Premier League",
                     "home_team_name": "H", "away_team_name": "A"},
                ],
            })
        for i in range(10):
            docs.append({
                "fixture_id": 20_000 + i,
                "settled_at": "2025-10-02T00:00:00+00:00",
                "league_name": "Premier League",
                "results": [
                    {"market_type": "Both Teams to Score (BTTS)",
                     "prediction": "No", "confidence": 72.0,
                     "outcome": True, "league_name": "Premier League",
                     "home_team_name": "H", "away_team_name": "A"},
                ],
            })

        try:
            await db.prediction_results.insert_many(docs)
            result = await rebuild_calibration_table(db)
            assert result["rows_written"] > 0

            # Pull the two direction-aware rows and the global fallback row.
            yes_row = await db.market_calibration.find_one({
                "market_type": "Both Teams to Score (BTTS) - Yes",
                "league_name": GLOBAL_KEY,
            })
            no_row = await db.market_calibration.find_one({
                "market_type": "Both Teams to Score (BTTS) - No",
                "league_name": GLOBAL_KEY,
            })
            # No pooled row under the un-split key should exist any more.
            pooled = await db.market_calibration.find_one({
                "market_type": "Both Teams to Score (BTTS)",
                "league_name": GLOBAL_KEY,
            })

            assert yes_row is not None, "BTTS-Yes calibration row missing"
            assert no_row is not None, "BTTS-No calibration row missing"
            assert pooled is None, "Pooled BTTS row should be gone after split"

            assert yes_row["samples"] == 10
            assert yes_row["hits"] == 0
            assert yes_row["actual_hit_rate"] == 0.0

            assert no_row["samples"] == 10
            assert no_row["hits"] == 10
            assert no_row["actual_hit_rate"] == 100.0
        finally:
            await cli.drop_database(test_db_name)
            cli.close()

    asyncio.run(_inner())
