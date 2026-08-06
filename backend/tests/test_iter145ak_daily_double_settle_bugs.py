"""Iter 145ak — Regression tests for two daily-double settlement bugs:

(a) HT markets never settled correctly — `settle_daily_double` had no
    grading branch for `ht_over_05/15`, `ht_btts_yes/no`,
    `ht_home/draw/away`, so they always defaulted to won=False and
    marked MISS.

(b) Slip-level outcome flipped from "lost" → "won" on re-settle —
    the per-leg loop's `continue` skipped already-graded legs but
    only set `any_lost`/`all_won` inside the new-grade block, so
    after a re-run on an all-miss slip the flags reset to "all won".

Tests run against the real Mongo collection used by the compiler so
the actual grading path (db.matches → settle) is exercised end-to-end.
"""
from __future__ import annotations

import asyncio
import os
import pytest
from datetime import datetime, timezone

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
    test_date = "1999-01-01"  # Sentinel date — never collides with real slips.
    test_fids = [9_999_001, 9_999_002, 9_999_003]

    async def cleanup():
        await db.daily_double_slip.delete_many({"date": test_date})
        await db.matches.delete_many({"fixture_id": {"$in": test_fids}})

    loop.run_until_complete(cleanup())
    yield db, test_date, test_fids
    loop.run_until_complete(cleanup())
    client.close()


def _seed_match(db, fid: int, gh, ga, hh, ha, status: str = "FT"):
    return db.matches.insert_one({
        "fixture_id": fid,
        "id": fid,
        "status": status,
        "goals_home": gh,
        "goals_away": ga,
        "ht_home": hh,
        "ht_away": ha,
        "home_team": {"name": "H"},
        "away_team": {"name": "A"},
        "league": {"name": "L", "country": "X"},
    })


def _seed_slip(db, date: str, legs: list):
    return db.daily_double_slip.insert_one({
        "date": date,
        "status": "live",
        "outcome": "pending",
        "settled": False,
        "combined_odds": 2.0,
        "n_legs": len(legs),
        "avg_confidence": 80.0,
        "min_leg_confidence": 75.0,
        "legs": legs,
    })


class TestHTMarketSettlement:
    """Bug (a): HT markets must grade against db.matches.ht_home/ht_away."""

    def test_ht_over_05_hits_when_a_goal_in_first_half(self, loop, db_and_cleanup):
        db, date, fids = db_and_cleanup
        # 1-0 at HT → HT O/U 0.5 Over 0.5 must HIT.
        loop.run_until_complete(_seed_match(db, fids[0], 2, 1, 1, 0))
        loop.run_until_complete(_seed_slip(db, date, [{
            "fixture_id": fids[0],
            "home_team": {"name": "H"}, "away_team": {"name": "A"},
            "league": {"name": "L"}, "kickoff": "2020-01-01T00:00:00",
            "market": "HT O/U 0.5", "prediction": "Over 0.5",
            "confidence": 90.0, "odds": 1.3, "bookmaker": "10Bet",
            "outcome": "pending",
        }]))

        from daily_double_compiler import settle_daily_double
        res = loop.run_until_complete(settle_daily_double(db, date))
        assert res["updated"] is True
        assert res["outcome"] == "won", f"Expected won, got {res}"
        assert res["settled"] is True

        doc = loop.run_until_complete(db.daily_double_slip.find_one({"date": date}))
        assert doc["legs"][0]["outcome"] == "hit"

    def test_ht_btts_no_hits_when_only_one_team_scored_in_first_half(self, loop, db_and_cleanup):
        db, date, fids = db_and_cleanup
        # HT 2-0 → BTTS HT = No → HIT.
        loop.run_until_complete(_seed_match(db, fids[0], 2, 1, 2, 0))
        loop.run_until_complete(_seed_slip(db, date, [{
            "fixture_id": fids[0], "home_team": {"name": "H"}, "away_team": {"name": "A"},
            "league": {"name": "L"}, "kickoff": "2020-01-01T00:00:00",
            "market": "HT BTTS", "prediction": "No",
            "confidence": 85.0, "odds": 1.4, "bookmaker": "10Bet",
            "outcome": "pending",
        }]))

        from daily_double_compiler import settle_daily_double
        res = loop.run_until_complete(settle_daily_double(db, date))
        assert res["outcome"] == "won"
        doc = loop.run_until_complete(db.daily_double_slip.find_one({"date": date}))
        assert doc["legs"][0]["outcome"] == "hit"

    def test_ht_under_05_misses_when_goal_scored_in_first_half(self, loop, db_and_cleanup):
        db, date, fids = db_and_cleanup
        # HT 1-0 → HT O/U 0.5 Under 0.5 → MISS.
        loop.run_until_complete(_seed_match(db, fids[0], 1, 0, 1, 0))
        loop.run_until_complete(_seed_slip(db, date, [{
            "fixture_id": fids[0], "home_team": {"name": "H"}, "away_team": {"name": "A"},
            "league": {"name": "L"}, "kickoff": "2020-01-01T00:00:00",
            "market": "HT O/U 0.5", "prediction": "Under 0.5",
            "confidence": 90.0, "odds": 2.5, "bookmaker": "10Bet",
            "outcome": "pending",
        }]))

        from daily_double_compiler import settle_daily_double
        res = loop.run_until_complete(settle_daily_double(db, date))
        assert res["outcome"] == "lost"
        doc = loop.run_until_complete(db.daily_double_slip.find_one({"date": date}))
        assert doc["legs"][0]["outcome"] == "miss"


class TestSlipLevelOutcomeOnResettle:
    """Bug (b): re-settling a fully-graded slip must keep its outcome
    consistent — not flip "lost" → "won"."""

    def test_lost_slip_stays_lost_after_resettle(self, loop, db_and_cleanup):
        db, date, fids = db_and_cleanup
        # Two legs, both pre-graded as "miss".  Even with no new match
        # docs, slip outcome MUST be "lost", not "won".
        loop.run_until_complete(_seed_slip(db, date, [
            {
                "fixture_id": fids[0], "home_team": {"name": "H"}, "away_team": {"name": "A"},
                "league": {"name": "L"}, "kickoff": "2020-01-01T00:00:00",
                "market": "HT O/U 0.5", "prediction": "Over 0.5",
                "confidence": 94.0, "odds": 1.38, "bookmaker": "10Bet",
                "outcome": "miss", "actual": "0-0 (HT 0-0)",
            },
            {
                "fixture_id": fids[1], "home_team": {"name": "H2"}, "away_team": {"name": "A2"},
                "league": {"name": "L"}, "kickoff": "2020-01-01T00:00:00",
                "market": "HT O/U 0.5", "prediction": "Over 0.5",
                "confidence": 85.0, "odds": 1.62, "bookmaker": "10Bet",
                "outcome": "miss", "actual": "1-0 (HT 0-0)",
            },
        ]))

        from daily_double_compiler import settle_daily_double
        res = loop.run_until_complete(settle_daily_double(db, date))
        assert res["outcome"] == "lost", (
            f"Slip with two MISS legs must stay LOST on resettle; got {res}"
        )

    def test_mixed_slip_outcome_is_lost_not_won(self, loop, db_and_cleanup):
        db, date, fids = db_and_cleanup
        # One hit + one miss = lost (any loss kills an accumulator).
        loop.run_until_complete(_seed_slip(db, date, [
            {"fixture_id": fids[0], "home_team": {"name": "H"}, "away_team": {"name": "A"},
             "league": {"name": "L"}, "kickoff": "2020-01-01T00:00:00",
             "market": "HT O/U 0.5", "prediction": "Over 0.5",
             "confidence": 90.0, "odds": 1.4, "bookmaker": "10Bet", "outcome": "hit"},
            {"fixture_id": fids[1], "home_team": {"name": "H2"}, "away_team": {"name": "A2"},
             "league": {"name": "L"}, "kickoff": "2020-01-01T00:00:00",
             "market": "HT BTTS", "prediction": "No",
             "confidence": 80.0, "odds": 1.5, "bookmaker": "10Bet", "outcome": "miss"},
        ]))

        from daily_double_compiler import settle_daily_double
        res = loop.run_until_complete(settle_daily_double(db, date))
        assert res["outcome"] == "lost"

    def test_all_hit_slip_is_won_after_resettle(self, loop, db_and_cleanup):
        db, date, fids = db_and_cleanup
        loop.run_until_complete(_seed_slip(db, date, [
            {"fixture_id": fids[0], "home_team": {"name": "H"}, "away_team": {"name": "A"},
             "league": {"name": "L"}, "kickoff": "2020-01-01T00:00:00",
             "market": "HT O/U 0.5", "prediction": "Over 0.5",
             "confidence": 90.0, "odds": 1.4, "bookmaker": "10Bet", "outcome": "hit"},
            {"fixture_id": fids[1], "home_team": {"name": "H2"}, "away_team": {"name": "A2"},
             "league": {"name": "L"}, "kickoff": "2020-01-01T00:00:00",
             "market": "HT BTTS", "prediction": "No",
             "confidence": 80.0, "odds": 1.5, "bookmaker": "10Bet", "outcome": "hit"},
        ]))

        from daily_double_compiler import settle_daily_double
        res = loop.run_until_complete(settle_daily_double(db, date))
        assert res["outcome"] == "won"
        assert res["settled"] is True



class TestLiveHTSettlement:
    """Iter 145am: HT-market legs must settle as soon as the first half
    ends — status ∈ {HT, 2H, BT, P, ET, AET, PEN, FT, AWD} with
    ht_home/ht_away populated.  FT scores not yet required."""

    def test_ht_leg_settles_at_HT_status(self, loop, db_and_cleanup):
        # 1H 1-0 → match goes to HT, status='HT', FT goals not set yet.
        # HT O/U 0.5 Over 0.5 MUST grade as HIT immediately, slip WON.
        db, date, fids = db_and_cleanup
        loop.run_until_complete(_seed_match(
            db, fids[0], gh=None, ga=None, hh=1, ha=0, status="HT",
        ))
        loop.run_until_complete(_seed_slip(db, date, [{
            "fixture_id": fids[0], "home_team": {"name": "H"}, "away_team": {"name": "A"},
            "league": {"name": "L"}, "kickoff": "2020-01-01T00:00:00",
            "market": "HT O/U 0.5", "prediction": "Over 0.5",
            "confidence": 90.0, "odds": 1.3, "bookmaker": "10Bet",
            "outcome": "pending",
        }]))

        from daily_double_compiler import settle_daily_double
        res = loop.run_until_complete(settle_daily_double(db, date))
        assert res["outcome"] == "won", f"HT leg must grade at HT status, got {res}"
        assert res["settled"] is True
        doc = loop.run_until_complete(db.daily_double_slip.find_one({"date": date}))
        assert doc["legs"][0]["outcome"] == "hit"
        # Actual must use HT-only formatting since FT not known.
        assert doc["legs"][0]["actual"] == "HT 1-0"

    def test_ht_leg_settles_during_2H_with_HT_score(self, loop, db_and_cleanup):
        # Match in 2H, HT was 0-0 → HT BTTS No HIT, even though FT not in.
        db, date, fids = db_and_cleanup
        loop.run_until_complete(_seed_match(
            db, fids[0], gh=None, ga=None, hh=0, ha=0, status="2H",
        ))
        loop.run_until_complete(_seed_slip(db, date, [{
            "fixture_id": fids[0], "home_team": {"name": "H"}, "away_team": {"name": "A"},
            "league": {"name": "L"}, "kickoff": "2020-01-01T00:00:00",
            "market": "HT BTTS", "prediction": "No",
            "confidence": 85.0, "odds": 1.4, "bookmaker": "10Bet",
            "outcome": "pending",
        }]))

        from daily_double_compiler import settle_daily_double
        res = loop.run_until_complete(settle_daily_double(db, date))
        assert res["outcome"] == "won"

    def test_ht_leg_stays_pending_during_1H(self, loop, db_and_cleanup):
        # Status '1H' means 1st half STILL in progress — even if ht
        # fields are accidentally populated (stale data), we MUST NOT
        # grade.  Only HT/2H/etc qualify.
        db, date, fids = db_and_cleanup
        loop.run_until_complete(_seed_match(
            db, fids[0], gh=0, ga=1, hh=0, ha=1, status="1H",
        ))
        loop.run_until_complete(_seed_slip(db, date, [{
            "fixture_id": fids[0], "home_team": {"name": "H"}, "away_team": {"name": "A"},
            "league": {"name": "L"}, "kickoff": "2020-01-01T00:00:00",
            "market": "HT BTTS", "prediction": "No",
            "confidence": 85.0, "odds": 1.4, "bookmaker": "10Bet",
            "outcome": "pending",
        }]))

        from daily_double_compiler import settle_daily_double
        res = loop.run_until_complete(settle_daily_double(db, date))
        assert res["outcome"] == "pending"
        assert res["settled"] is False
        doc = loop.run_until_complete(db.daily_double_slip.find_one({"date": date}))
        assert doc["legs"][0]["outcome"] == "pending"

    def test_ft_leg_does_not_settle_at_HT(self, loop, db_and_cleanup):
        # FT-market leg (Match Winner Home Win) must wait for a
        # finalised match — status='HT' is not enough.
        db, date, fids = db_and_cleanup
        loop.run_until_complete(_seed_match(
            db, fids[0], gh=None, ga=None, hh=2, ha=0, status="HT",
        ))
        loop.run_until_complete(_seed_slip(db, date, [{
            "fixture_id": fids[0], "home_team": {"name": "H"}, "away_team": {"name": "A"},
            "league": {"name": "L"}, "kickoff": "2020-01-01T00:00:00",
            "market": "Match Winner", "prediction": "Home Win",
            "confidence": 85.0, "odds": 1.4, "bookmaker": "10Bet",
            "outcome": "pending",
        }]))

        from daily_double_compiler import settle_daily_double
        res = loop.run_until_complete(settle_daily_double(db, date))
        assert res["outcome"] == "pending"

    def test_ht_legs_mixed_with_ft_leg_partial_settle(self, loop, db_and_cleanup):
        # 2-leg slip: HT BTTS No (gradeable at HT) + Match Winner
        # (needs FT).  Slip stays pending until BOTH grade.
        db, date, fids = db_and_cleanup
        # HT leg: match is at HT, 2-0 — HT BTTS No HIT.
        loop.run_until_complete(_seed_match(
            db, fids[0], gh=None, ga=None, hh=2, ha=0, status="HT",
        ))
        # FT leg: match also at HT, FT not in yet.
        loop.run_until_complete(_seed_match(
            db, fids[1], gh=None, ga=None, hh=1, ha=1, status="HT",
        ))
        loop.run_until_complete(_seed_slip(db, date, [
            {"fixture_id": fids[0], "home_team": {"name": "H"}, "away_team": {"name": "A"},
             "league": {"name": "L"}, "kickoff": "2020-01-01T00:00:00",
             "market": "HT BTTS", "prediction": "No",
             "confidence": 85.0, "odds": 1.4, "bookmaker": "10Bet", "outcome": "pending"},
            {"fixture_id": fids[1], "home_team": {"name": "H"}, "away_team": {"name": "A"},
             "league": {"name": "L"}, "kickoff": "2020-01-01T00:00:00",
             "market": "Match Winner", "prediction": "Home Win",
             "confidence": 75.0, "odds": 1.6, "bookmaker": "10Bet", "outcome": "pending"},
        ]))

        from daily_double_compiler import settle_daily_double
        res = loop.run_until_complete(settle_daily_double(db, date))
        # Slip is pending: HT leg HIT but FT leg still unresolved.
        assert res["outcome"] == "pending"
        doc = loop.run_until_complete(db.daily_double_slip.find_one({"date": date}))
        outcomes = sorted([l["outcome"] for l in doc["legs"]])
        assert outcomes == ["hit", "pending"], (
            f"HT leg must HIT immediately even while FT leg pends; got {outcomes}"
        )



class TestProductionFalseMissRecovery:
    """Iter 145ao — A leg falsely-stamped MISS by older buggy code
    must self-heal back to HIT the moment correct data is available.
    This is the exact production scenario from the user's screenshot:
    Angel City W 1-1 Kansas City W at HT (Over 0.5 = HIT) was shown
    as MISS because pre-iter145ak code defaulted ht_* keys to MISS,
    and the post-fix `continue` on already-graded legs locked it.
    """

    def test_false_miss_recovers_to_hit_when_data_arrives(self, loop, db_and_cleanup):
        db, date, fids = db_and_cleanup
        # Match really did 1-1 at HT.  HT O/U 0.5 Over 0.5 must HIT.
        loop.run_until_complete(_seed_match(
            db, fids[0], gh=2, ga=1, hh=1, ha=1, status="FT",
        ))
        # Slip seeded with the prior bug-state: outcome="miss" but
        # the underlying match data clearly shows a HIT.
        loop.run_until_complete(_seed_slip(db, date, [{
            "fixture_id": fids[0], "home_team": {"name": "Angel City W"},
            "away_team": {"name": "Kansas City W"},
            "league": {"name": "NWSL Women"}, "kickoff": "2020-01-01T22:00:00",
            "market": "HT O/U 0.5", "prediction": "Over 0.5",
            "confidence": 94.3, "odds": 1.38, "bookmaker": "10Bet",
            "outcome": "miss",  # <-- stuck false-MISS from older code.
        }]))

        from daily_double_compiler import settle_daily_double
        res = loop.run_until_complete(settle_daily_double(db, date))
        assert res["outcome"] == "won", (
            f"Settle must re-evaluate false-MISS and flip to WON; got {res}"
        )
        doc = loop.run_until_complete(db.daily_double_slip.find_one({"date": date}))
        assert doc["legs"][0]["outcome"] == "hit"

    def test_false_miss_recovers_via_api_backfill(self, loop, db_and_cleanup, monkeypatch):
        db, date, fids = db_and_cleanup
        # Match exists in db but ht_home/away are NULL (the NWSL /
        # Ethiopian Premier case where the bulk feed omits HT).  Old
        # code marked MISS by default.  Backfill must fetch real HT
        # and self-heal the leg to HIT.
        loop.run_until_complete(_seed_match(
            db, fids[0], gh=2, ga=1, hh=None, ha=None, status="FT",
        ))
        loop.run_until_complete(_seed_slip(db, date, [{
            "fixture_id": fids[0], "home_team": {"name": "H"}, "away_team": {"name": "A"},
            "league": {"name": "L"}, "kickoff": "2020-01-01T00:00:00",
            "market": "HT O/U 0.5", "prediction": "Over 0.5",
            "confidence": 94.3, "odds": 1.38, "bookmaker": "10Bet",
            "outcome": "miss",  # <-- false MISS from data gap.
        }]))

        async def fake_fetch(api_key, fid):
            return {
                "fixture": {"status": {"short": "FT"}, "id": fid, "date": "2020-01-01T00:00:00"},
                "score": {"halftime": {"home": 1, "away": 1}},
                "goals": {"home": 2, "away": 1},
                "teams": {"home": {"name": "H"}, "away": {"name": "A"}},
                "league": {"id": 1, "name": "L"},
            }
        import fixtures_sync
        monkeypatch.setattr(fixtures_sync, "_fetch_fixture_by_id", fake_fetch)

        from daily_double_compiler import settle_daily_double
        res = loop.run_until_complete(settle_daily_double(db, date))
        assert res["backfills"]["succeeded"] == 1
        assert res["outcome"] == "won"
        doc = loop.run_until_complete(db.daily_double_slip.find_one({"date": date}))
        assert doc["legs"][0]["outcome"] == "hit"

    def test_genuinely_lost_slip_stays_lost(self, loop, db_and_cleanup):
        """Re-evaluation must NOT incorrectly heal a legit miss.
        If HT was 0-0 and pick was Over 0.5, the leg is truly MISS."""
        db, date, fids = db_and_cleanup
        loop.run_until_complete(_seed_match(
            db, fids[0], gh=0, ga=0, hh=0, ha=0, status="FT",
        ))
        loop.run_until_complete(_seed_slip(db, date, [{
            "fixture_id": fids[0], "home_team": {"name": "H"}, "away_team": {"name": "A"},
            "league": {"name": "L"}, "kickoff": "2020-01-01T00:00:00",
            "market": "HT O/U 0.5", "prediction": "Over 0.5",
            "confidence": 90.0, "odds": 1.4, "bookmaker": "10Bet",
            "outcome": "hit",  # <-- previously wrongly graded HIT.
        }]))

        from daily_double_compiler import settle_daily_double
        res = loop.run_until_complete(settle_daily_double(db, date))
        # Settle must overturn the wrong HIT → MISS.
        assert res["outcome"] == "lost"
        doc = loop.run_until_complete(db.daily_double_slip.find_one({"date": date}))
        assert doc["legs"][0]["outcome"] == "miss"
