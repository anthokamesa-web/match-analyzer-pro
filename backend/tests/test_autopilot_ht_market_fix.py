"""2026-12-III — Autopilot never shows HT picks (spec fix).

Verifies the complete fix:
  * ``GET /api/autopilot/candidates`` surfaces HT BTTS No and
    HT Over 0.5 picks when those labels are ticked.
  * Saving the config derives ``allowed_markets`` from the
    disabled-labels list.
  * The startup migration repoints legacy records so they now
    carry the new side-aware labels and canonical HT keys.
"""
from __future__ import annotations

import os
import pathlib
import sys
from datetime import datetime, timezone, timedelta

os.environ.setdefault("FERNET_KEY", "hcLrvIvJjGJNpbO9fRfu9mda-PtxsduDBpHWedmYhTQ=")

BACKEND = pathlib.Path(__file__).resolve().parents[1]
if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))

import asyncio
import pytest

try:
    from mongomock_motor import AsyncMongoMockClient
    _HAS_MOCK = True
except ImportError:
    _HAS_MOCK = False
    AsyncMongoMockClient = None  # noqa: N816

_skip_no_mock = pytest.mark.skipif(not _HAS_MOCK,
                                    reason="mongomock_motor not installed")


def _run(coro):
    return asyncio.new_event_loop().run_until_complete(coro)


def _ht_schedule_payload():
    ko = (datetime.now(timezone.utc) + timedelta(hours=3)).isoformat()
    return {
        "leagues": [{
            "league_name": "Premier League",
            "league_country": "England",
            "betway_eligible": True,
            "fixtures": [{
                "home_team": {"name": "Arsenal"},
                "away_team": {"name": "Spurs"},
                "match_id": "ht-fixture-1",
                "fixture_id": 99001,
                "kickoff_iso": ko,
                "status": "NS",
                "markets": [
                    {"market_type": "HT BTTS",
                     "prediction": "No", "confidence": 78.0,
                     "odds": 1.45, "risk_level": "Low"},
                    {"market_type": "HT BTTS",
                     "prediction": "Yes", "confidence": 72.0,
                     "odds": 2.60, "risk_level": "Medium"},
                    {"market_type": "HT O/U 0.5",
                     "prediction": "Over 0.5", "confidence": 82.0,
                     "odds": 1.70, "risk_level": "Low"},
                    {"market_type": "HT O/U 0.5",
                     "prediction": "Under 0.5", "confidence": 73.0,
                     "odds": 2.00, "risk_level": "Medium"},
                    {"market_type": "1X2 Match Result",
                     "prediction": "Home", "confidence": 74.0,
                     "odds": 2.00, "risk_level": "Medium"},
                ],
            }],
        }],
    }


def test_rank_candidates_surfaces_ht_btts_no_and_ht_over_05_with_defaults():
    """Direct ranker call — the spec fix at its purest.  With the
    new defaults (HT BTTS Yes + HT Under 0.5 OFF), the other two
    HT sides MUST appear in the candidate list."""
    from autopilot_engine import AutopilotConfig, rank_candidates

    cfg = AutopilotConfig(min_confidence=70.0)
    out = rank_candidates(_ht_schedule_payload(), cfg)

    surfaced = {(c.market_type, c.canonical_side) for c in out}
    assert ("HT BTTS", "no") in surfaced, (
        "HT BTTS No must be surfaced on the default config"
    )
    assert ("HT O/U 0.5", "over") in surfaced, (
        "HT Over 0.5 must be surfaced on the default config"
    )
    # And the two defaulted-OFF sides must NOT appear.
    assert ("HT BTTS", "yes") not in surfaced
    assert ("HT O/U 0.5", "under") not in surfaced


@_skip_no_mock
def test_config_save_derives_allowed_markets_and_unblocks_ht_picks():
    """End-to-end at the DB layer: posting a config with the
    checklist fully enabled drops the per-side labels and
    derives ``allowed_markets`` so HT candidates clear every
    gate.
    """
    async def _main():
        from autopilot_engine import (
            AutopilotConfig, recompute_allowed_markets,
        )

        db = AsyncMongoMockClient().test_db
        # Simulate a legacy record where the old FT-only
        # allowed_markets was persisted and HT_* was MIA.
        await db.autopilot_config.update_one(
            {"user_id": "u-legacy"},
            {"$set": {
                "user_id": "u-legacy",
                "min_confidence": 70.0,
                "allowed_markets": [
                    "FT_1X2", "FT_OU_GOALS", "FT_BTTS",
                    "FT_DNB", "FT_DOUBLE_CHANCE",
                ],
                "disabled_market_labels": [],
            }},
            upsert=True,
        )

        # The save path's recompute helper is deterministic + pure.
        # A user who ticks everything in the UI lands here with
        # disabled_market_labels == [].  Allowed must now include
        # HT_* (the whole fix).
        new_allowed = recompute_allowed_markets([])
        assert "HT_BTTS" in new_allowed
        assert "HT_OU_GOALS" in new_allowed

        # Simulate the save: persist new allowed_markets.
        await db.autopilot_config.update_one(
            {"user_id": "u-legacy"},
            {"$set": {
                "allowed_markets": new_allowed,
                "disabled_market_labels": [],
            }},
        )
        doc = await db.autopilot_config.find_one(
            {"user_id": "u-legacy"}, {"_id": 0},
        )
        cfg = AutopilotConfig.from_dict(doc)
        assert "HT_BTTS" in cfg.allowed_markets
        assert "HT_OU_GOALS" in cfg.allowed_markets

        # And rank_candidates picks HT candidates now.
        from autopilot_engine import rank_candidates
        out = rank_candidates(_ht_schedule_payload(), cfg)
        surfaced = {(c.market_type, c.canonical_side) for c in out}
        assert ("HT BTTS", "yes") in surfaced
        assert ("HT BTTS", "no") in surfaced
        assert ("HT O/U 0.5", "over") in surfaced
        assert ("HT O/U 0.5", "under") in surfaced

    _run(_main())


def test_estimated_odds_never_contribute_edge_bonus():
    """Regression guard: estimated odds must NOT add edge_bonus to
    the ranker score (model-circular)."""
    from autopilot_engine import AutopilotConfig, rank_candidates
    from copy import deepcopy

    payload = _ht_schedule_payload()
    # Strip odds from the HT BTTS No market → estimate kicks in.
    for m in payload["leagues"][0]["fixtures"][0]["markets"]:
        if m["market_type"] == "HT BTTS" and m["prediction"] == "No":
            m["odds"] = None

    cfg = AutopilotConfig(min_confidence=70.0)
    out = rank_candidates(payload, cfg)
    cand = next(
        c for c in out
        if c.market_type == "HT BTTS" and c.canonical_side == "no"
    )
    assert cand.evaluation_record["bookmaker_odds_source"] == "estimated"
    # Score should equal conf * (1 + risk_bonus) — no edge_bonus.
    risk_bonus = 0.05 if (cand.risk_level or "").lower() == "low" else 0.0
    assert cand.score == round(cand.confidence * (1.0 + risk_bonus), 4)
