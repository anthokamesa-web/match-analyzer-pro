"""Iter 51 — Auto-settle pipeline E2E: verify settler flips outcomes
across all 3 Schedule snapshot types (top20, x5, easywin) simultaneously.

Simulates: a game finished → accuracy supervisor wrote FT outcomes into
`prediction_results.results[]` → `picks_snapshot_settler.settle_snapshots_for_date_range`
should propagate those outcomes into every matching snapshot pick,
regardless of `type`.
"""
from __future__ import annotations

import asyncio
from datetime import datetime, timezone

import pytest

try:
    from mongomock_motor import AsyncMongoMockClient
    _HAS_MOCK = True
except ImportError:
    _HAS_MOCK = False
    AsyncMongoMockClient = None


def _run(coro):
    return asyncio.new_event_loop().run_until_complete(coro)


async def _e2e_all_three_types():
    from picks_snapshot_settler import settle_snapshots_for_date_range

    client = AsyncMongoMockClient()
    db = client["test_iter51_all_types"]

    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")

    # Two finished fixtures → two match rows and two prediction_results.
    await db.matches.insert_many([
        {"id": "match-1", "fixture_id": 900001},
        {"id": "match-2", "fixture_id": 900002},
    ])
    await db.prediction_results.insert_many([
        {
            "fixture_id": 900001,
            "results": [
                {"market_type": "Double Chance", "prediction": "1X", "outcome": True},
                {"market_type": "HT BTTS", "prediction": "No", "outcome": False},
                {"market_type": "1X2", "prediction": "Home", "outcome": True},
            ],
        },
        {
            "fixture_id": 900002,
            "results": [
                {"market_type": "Double Chance", "prediction": "X2", "outcome": False},
                {"market_type": "BTTS", "prediction": "Yes", "outcome": True},
            ],
        },
    ])

    # Seed 3 snapshots, one for each type. Each contains picks referencing
    # fixtures whose outcomes we just wrote.
    snap_common = {
        "date": today,
        "list_key": "default",
        "created_at": datetime.now(timezone.utc),
    }
    await db.daily_picks_snapshots.insert_many([
        {
            **snap_common,
            "type": "top20",
            "picks": [
                {"match_id": "match-1", "market_type": "1X2", "prediction": "Home",
                 "outcome": None, "confidence": 82.0},
                {"match_id": "match-2", "market_type": "BTTS", "prediction": "Yes",
                 "outcome": None, "confidence": 78.0},
            ],
        },
        {
            **snap_common,
            "type": "x5",
            "picks": [
                {"match_id": "match-1", "market_type": "Double Chance",
                 "prediction": "1X", "outcome": None, "confidence": 80.0},
                {"match_id": "match-1", "market_type": "HT BTTS",
                 "prediction": "No", "outcome": None, "confidence": 75.0},
                {"match_id": "match-2", "market_type": "Double Chance",
                 "prediction": "X2", "outcome": None, "confidence": 70.0},
            ],
        },
        {
            **snap_common,
            "type": "easywin",
            "picks": [
                {"match_id": "match-1", "market_type": "Double Chance",
                 "prediction": "1X", "outcome": None, "confidence": 85.0},
                # Unresolvable pick — kept pending (no matching market_type in results).
                {"match_id": "match-2", "market_type": "Over/Under 2.5",
                 "prediction": "Over 2.5", "outcome": None, "confidence": 60.0},
            ],
        },
    ])

    # Run the settler exactly as the cron does.
    result = await settle_snapshots_for_date_range(db, lookback_days=90)

    # All three snapshots had at least one pending pick → all three walked.
    assert result["snapshots_scanned"] == 3
    # All three had at least one resolvable pick → all three updated.
    assert result["snapshots_updated"] == 3
    # 2 (top20) + 3 (x5) + 1 (easywin resolvable) = 6 flips.
    assert result["picks_flipped"] == 6

    # top20 assertions
    top20 = await db.daily_picks_snapshots.find_one({"type": "top20"})
    assert top20["picks"][0]["outcome"] is True  # match-1 1X2 Home → won
    assert top20["picks"][1]["outcome"] is True  # match-2 BTTS Yes → won
    assert "settled_at" in top20

    # x5 assertions
    x5 = await db.daily_picks_snapshots.find_one({"type": "x5"})
    assert x5["picks"][0]["outcome"] is True   # match-1 DC 1X → won
    assert x5["picks"][1]["outcome"] is False  # match-1 HT BTTS No → lost
    assert x5["picks"][2]["outcome"] is False  # match-2 DC X2 → lost

    # easywin assertions
    ew = await db.daily_picks_snapshots.find_one({"type": "easywin"})
    assert ew["picks"][0]["outcome"] is True   # match-1 DC 1X → won
    assert ew["picks"][1]["outcome"] is None   # No O/U result → stays pending

    # Idempotency: running again produces no additional flips.
    result2 = await settle_snapshots_for_date_range(db, lookback_days=90)
    assert result2["picks_flipped"] == 0


def test_settler_flips_across_all_three_snap_types():
    if not _HAS_MOCK:
        pytest.skip("mongomock_motor not installed")
    _run(_e2e_all_three_types())


def test_cron_registered_with_2m_cadence_and_90d_lookback():
    """Static-source check: verify cron_jobs.py registers the picks
    snapshot settler as `picks-snapshot-settle@every-2m` with lookback_days=90."""
    from pathlib import Path
    src = Path("/app/backend/cron_jobs.py").read_text()
    assert '"picks-snapshot-settle@every-2m"' in src
    assert "2 * 60, picks_snapshot_settle_job" in src
    assert "settle_snapshots_for_date_range(db, lookback_days=90)" in src


def test_live_pick_tracker_uses_span_not_button():
    """Regression: LivePickTracker score element must be a <span role='button'>
    to avoid nested <button> hydration warnings."""
    from pathlib import Path
    src = Path("/app/frontend/src/components/LivePickTracker.js").read_text()
    # The score anchor must NOT be a <button> tag.
    # It should be a <span> with role="button" and tabIndex={0}.
    assert 'data-testid={`${testidPrefix}-score-' in src
    # Extract the block around the score element and confirm it's a <span>.
    idx = src.index("data-testid={`${testidPrefix}-score-")
    # Walk backwards to find the opening tag.
    tag_open = src.rfind("<", 0, idx)
    tag_slice = src[tag_open: tag_open + 6]
    assert tag_slice.startswith("<span"), (
        f"score element should be <span>, got: {tag_slice!r}"
    )
    # And still has role='button' + tabIndex + keyboard handler.
    block = src[tag_open: idx + 400]
    assert 'role="button"' in block
    assert "tabIndex={0}" in block
    assert "onKeyDown" in block
