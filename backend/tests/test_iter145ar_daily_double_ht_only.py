"""Iter 145ar — Daily Double is HT-intelligence-only + regenerate.

Tests:
  - `_candidate_picks` returns ONLY HT-market entries (any FT-market
    pick is filtered at source).
  - `exclude_fixture_ids` skips the listed fixtures entirely.
  - `min_kickoff_iso` drops past-kickoff matches.
  - `regenerate_daily_double` is non-persistent (does NOT touch
    `db.daily_double_slip`).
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


@pytest.fixture
def loop():
    loop = asyncio.new_event_loop()
    yield loop
    loop.close()


@pytest.fixture
def db_and_cleanup(loop):
    client = AsyncIOMotorClient(MONGO_URL)
    db = client[DB_NAME]
    sentinel_key = "predictions_today_1997-07-07"

    async def cleanup():
        await db.prediction_cache.delete_many({"cache_key": sentinel_key})
        await db.daily_double_slip.delete_many({"date": "1997-07-07"})

    loop.run_until_complete(cleanup())
    yield db, sentinel_key
    loop.run_until_complete(cleanup())
    client.close()


def _seed_predictions(db, cache_key: str, predictions: list):
    return db.prediction_cache.insert_one({
        "cache_key": cache_key,
        "predictions": predictions,
    })


def _pred(fid: int, kickoff_iso: str, market: str, prediction: str, conf: float, odds: float):
    return {
        "match": {
            "fixture_id": fid,
            "home_team": {"name": f"H{fid}"},
            "away_team": {"name": f"A{fid}"},
            "league": {"name": "L"},
            "date": kickoff_iso,
        },
        "top_predictions": [
            {
                "market_type": market,
                "prediction": prediction,
                "confidence": conf,
                "odds": odds,
                "bookmaker": "TestBook",
            },
        ],
    }


class TestHTOnlyCandidates:
    def test_ft_markets_are_filtered_out(self, loop, db_and_cleanup):
        db, key = db_and_cleanup
        future = (datetime.now(timezone.utc) + timedelta(hours=6)).isoformat()
        # Mix of FT (Match Winner, Over/Under 2.5, BTTS) + HT picks.
        loop.run_until_complete(_seed_predictions(db, key, [
            _pred(7777001, future, "Match Winner", "Home Win", 90.0, 1.35),
            _pred(7777002, future, "Over/Under 2.5 Goals", "Over 2.5", 88.0, 1.45),
            _pred(7777003, future, "BTTS", "Yes", 85.0, 1.55),
            _pred(7777004, future, "HT BTTS", "No", 87.0, 1.30),
            _pred(7777005, future, "HT O/U 0.5", "Over 0.5", 86.0, 1.25),
        ]))

        from daily_double_compiler import _candidate_picks
        picks = loop.run_until_complete(_candidate_picks(db, "1997-07-07"))
        # All non-HT keys must be gone.
        keys = sorted({p["_odds_key"] for p in picks})
        assert all(k.startswith("ht_") for k in keys), (
            f"Daily Double must be HT-only; got keys: {keys}"
        )
        fids = sorted(p["fixture_id"] for p in picks)
        assert fids == [7777004, 7777005], (
            f"Only HT picks 7777004 & 7777005 must survive; got {fids}"
        )

    def test_exclude_fixture_ids_skips_them(self, loop, db_and_cleanup):
        db, key = db_and_cleanup
        future = (datetime.now(timezone.utc) + timedelta(hours=6)).isoformat()
        loop.run_until_complete(_seed_predictions(db, key, [
            _pred(7777010, future, "HT BTTS", "No", 90.0, 1.30),
            _pred(7777011, future, "HT BTTS", "No", 85.0, 1.40),
            _pred(7777012, future, "HT BTTS", "No", 80.0, 1.50),
        ]))
        from daily_double_compiler import _candidate_picks
        picks = loop.run_until_complete(
            _candidate_picks(db, "1997-07-07", exclude_fixture_ids=[7777010, 7777012])
        )
        assert [p["fixture_id"] for p in picks] == [7777011]

    def test_min_kickoff_drops_past_matches(self, loop, db_and_cleanup):
        db, key = db_and_cleanup
        now = datetime.now(timezone.utc)
        past = (now - timedelta(hours=3)).isoformat()
        future = (now + timedelta(hours=3)).isoformat()
        loop.run_until_complete(_seed_predictions(db, key, [
            _pred(7777020, past,   "HT BTTS", "No", 90.0, 1.30),
            _pred(7777021, future, "HT BTTS", "No", 85.0, 1.40),
        ]))
        from daily_double_compiler import _candidate_picks
        picks = loop.run_until_complete(
            _candidate_picks(db, "1997-07-07", min_kickoff_iso=now.isoformat())
        )
        assert [p["fixture_id"] for p in picks] == [7777021]


class TestRegenerateDoesNotPersist:
    def test_regenerate_returns_payload_without_touching_db_slot(self, loop, db_and_cleanup):
        db, _ = db_and_cleanup
        today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        # Snapshot whatever's currently in the slot (could be from real cron).
        before = loop.run_until_complete(
            db.daily_double_slip.find_one({"date": today}, {"_id": 0, "compiled_at": 1})
        )
        from daily_double_compiler import regenerate_daily_double
        result = loop.run_until_complete(regenerate_daily_double(db, exclude_fixture_ids=[]))
        after = loop.run_until_complete(
            db.daily_double_slip.find_one({"date": today}, {"_id": 0, "compiled_at": 1})
        )
        # Persisted doc must not have been mutated by the regenerate call.
        assert before == after, (
            f"regenerate_daily_double must NOT mutate db.daily_double_slip; "
            f"before={before} after={after}"
        )
        # Result shape sanity — always returns a status field.
        assert "status" in result


class TestRegenerateDiversity:
    """Iter 145as — `_pick_combination(diversify=True)` must yield
    different combinations on successive calls when more than one
    qualifying combo exists, AND must never put two legs from the
    same fixture on the same slip."""

    def test_diversify_yields_varied_combinations(self):
        """Five qualifying combos exist — successive diversify calls
        must surface more than one of them."""
        from daily_double_compiler import _pick_combination
        # Five HT BTTS No legs at safe odds. 4-leg combos are the only
        # ones in [2.00, 3.00] band; there are C(5,4)=5 such combos.
        legs = [
            {"fixture_id": i, "market": "HT BTTS", "prediction": "No",
             "confidence": 85.0 - i, "odds": 1.20, "_odds_key": "ht_btts_no",
             "home_team": {}, "away_team": {}, "league": {}, "kickoff": ""}
            for i in range(1, 6)
        ]
        seen_combos = set()
        for _ in range(30):
            r = _pick_combination(legs, diversify=True)
            assert r is not None, "Diversify must always find a combo when qualifying ones exist"
            fid_set = frozenset(l["fixture_id"] for l in r["legs"])
            seen_combos.add(fid_set)
        assert len(seen_combos) > 1, (
            f"Diversify must surface multiple combos across 30 calls; got only {len(seen_combos)}"
        )

    def test_combo_never_double_legs_same_fixture(self):
        """Pool has 3 HT picks on the SAME fixture (BTTS No, O/U 0.5
        Over, O/U 1.5 Under).  Combo must never put two of them on the
        same slip — that's correlated bookmaker risk."""
        from daily_double_compiler import _pick_combination
        legs = [
            {"fixture_id": 1, "market": "HT BTTS", "prediction": "No",
             "confidence": 90.0, "odds": 1.40, "_odds_key": "ht_btts_no",
             "home_team": {}, "away_team": {}, "league": {}, "kickoff": ""},
            {"fixture_id": 1, "market": "HT O/U 0.5", "prediction": "Over 0.5",
             "confidence": 80.0, "odds": 1.45, "_odds_key": "ht_over_05",
             "home_team": {}, "away_team": {}, "league": {}, "kickoff": ""},
            {"fixture_id": 1, "market": "HT O/U 1.5", "prediction": "Under 1.5",
             "confidence": 75.0, "odds": 1.50, "_odds_key": "ht_under_15",
             "home_team": {}, "away_team": {}, "league": {}, "kickoff": ""},
            {"fixture_id": 2, "market": "HT BTTS", "prediction": "No",
             "confidence": 85.0, "odds": 1.45, "_odds_key": "ht_btts_no",
             "home_team": {}, "away_team": {}, "league": {}, "kickoff": ""},
        ]
        r = _pick_combination(legs)
        assert r is not None
        fids = [l["fixture_id"] for l in r["legs"]]
        assert len(set(fids)) == len(fids), (
            f"Slip must never have two legs from the same fixture; got fids {fids}"
        )
