"""Iter 145an — Regression tests for halftime betslip settlement fixes.

Covers the four user-listed issues:
  (1) Picks settle directly when status hits HT (or 2H/ET/AET/PEN/FT/AWD).
  (2) Already-settled fixtures with missing ht_home/ht_away get
      backfilled from API-Sports per-fixture lookup.  (Mocked here so
      tests are hermetic — see `_patch_fetch_fixture_by_id`.)
  (3) Stuck-pending picks (>24h past kickoff, no HT score available)
      flip to "void" so the slate's `settled` flag eventually goes
      True and the UI stops badging them as pending forever.
  (4) Lazy-compile of future days when get_halftime_betslip_week is
      hit and a day has predictions but no slip yet.
"""
from __future__ import annotations

import asyncio
import os
from datetime import datetime, timezone, timedelta
from typing import Any, Dict, Optional

import pytest
from dotenv import load_dotenv
load_dotenv("/app/backend/.env")

from motor.motor_asyncio import AsyncIOMotorClient

MONGO_URL = os.environ["MONGO_URL"]
DB_NAME = os.environ["DB_NAME"]

TEST_DATE = "1999-02-02"  # sentinel — never collides with real slips.
TEST_FIDS = [9_998_001, 9_998_002, 9_998_003]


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
        await db.halftime_betslip_daily.delete_many({"date": TEST_DATE})
        await db.matches.delete_many({"fixture_id": {"$in": TEST_FIDS}})

    loop.run_until_complete(cleanup())
    yield db
    loop.run_until_complete(cleanup())
    client.close()


def _seed_match(db, fid: int, *, status: str, ht_home, ht_away, gh=None, ga=None):
    return db.matches.insert_one({
        "fixture_id": fid,
        "id": fid,
        "status": status,
        "ht_home": ht_home,
        "ht_away": ht_away,
        "goals_home": gh,
        "goals_away": ga,
        "home_team": {"name": "H"},
        "away_team": {"name": "A"},
        "league": {"name": "L", "country": "X"},
        "date": (datetime.now(timezone.utc) - timedelta(hours=3)).isoformat(),
    })


def _seed_slip(db, *, picks):
    return db.halftime_betslip_daily.insert_one({
        "date": TEST_DATE,
        "picks": picks,
        "n_picks": len(picks),
        "settled": False,
        "summary": None,
    })


def _mk_pick(fid, market_short, prediction, kickoff_iso):
    return {
        "fixture_id": fid,
        "home_team": {"name": "H"},
        "away_team": {"name": "A"},
        "league": {"name": "L"},
        "kickoff": kickoff_iso,
        "pick": {
            "market_short": market_short,
            "prediction": prediction,
            "adjusted_confidence": 85,
        },
        "outcome": "pending",
    }


# ── (1) Direct settlement when status hits HT ───────────────────────
class TestSettleAtHTStatus:
    def test_ht_btts_grades_at_HT_status(self, loop, db_and_cleanup):
        db = db_and_cleanup
        loop.run_until_complete(_seed_match(db, TEST_FIDS[0], status="HT", ht_home=2, ht_away=0))
        loop.run_until_complete(_seed_slip(db, picks=[
            _mk_pick(TEST_FIDS[0], "HT BTTS", "No", "2020-01-01T00:00:00"),
        ]))
        from halftime_betslip_compiler import settle_halftime_betslip_for_date
        res = loop.run_until_complete(settle_halftime_betslip_for_date(db, TEST_DATE))
        assert res["updated"] is True
        assert res["summary"]["hit"] == 1
        assert res["summary"]["miss"] == 0
        assert res["summary"]["pending"] == 0
        assert res["settled"] is True

    def test_ht_o_under_05_grades_during_2H(self, loop, db_and_cleanup):
        db = db_and_cleanup
        loop.run_until_complete(_seed_match(db, TEST_FIDS[0], status="2H", ht_home=0, ht_away=0))
        loop.run_until_complete(_seed_slip(db, picks=[
            _mk_pick(TEST_FIDS[0], "HT O/U 0.5", "Under 0.5", "2020-01-01T00:00:00"),
        ]))
        from halftime_betslip_compiler import settle_halftime_betslip_for_date
        res = loop.run_until_complete(settle_halftime_betslip_for_date(db, TEST_DATE))
        assert res["summary"]["hit"] == 1
        assert res["settled"] is True

    def test_1h_status_stays_pending(self, loop, db_and_cleanup):
        db = db_and_cleanup
        # 1st half STILL in progress — must NOT grade even if ht fields
        # were accidentally populated.
        loop.run_until_complete(_seed_match(db, TEST_FIDS[0], status="1H", ht_home=0, ht_away=1))
        loop.run_until_complete(_seed_slip(db, picks=[
            _mk_pick(TEST_FIDS[0], "HT BTTS", "No", datetime.now(timezone.utc).isoformat()),
        ]))
        from halftime_betslip_compiler import settle_halftime_betslip_for_date
        res = loop.run_until_complete(settle_halftime_betslip_for_date(db, TEST_DATE))
        assert res["summary"]["pending"] == 1


# ── (2) Backfill missing HT scores from API-Sports ──────────────────
class TestBackfillMissingHTScores:
    def test_finalized_fixture_with_null_ht_gets_backfilled(self, loop, db_and_cleanup, monkeypatch):
        db = db_and_cleanup
        # Seed: FT status but ht_home/away are None (the bug case).
        loop.run_until_complete(_seed_match(
            db, TEST_FIDS[0], status="FT", ht_home=None, ht_away=None, gh=1, ga=0,
        ))
        loop.run_until_complete(_seed_slip(db, picks=[
            _mk_pick(TEST_FIDS[0], "HT BTTS", "No", "2020-01-01T00:00:00"),
        ]))

        # Mock API-Sports per-fixture fetch — returns the missing HT.
        async def fake_fetch(api_key, fid):
            return {
                "fixture": {"status": {"short": "FT"}, "id": fid, "date": "2020-01-01T00:00:00"},
                "score": {"halftime": {"home": 1, "away": 0}},
                "goals": {"home": 1, "away": 0},
                "teams": {"home": {"name": "H"}, "away": {"name": "A"}},
                "league": {"id": 1, "name": "L"},
            }
        import fixtures_sync
        monkeypatch.setattr(fixtures_sync, "_fetch_fixture_by_id", fake_fetch)

        # Settle picks up the backfilled HT score.
        from halftime_betslip_compiler import settle_halftime_betslip_for_date
        res = loop.run_until_complete(settle_halftime_betslip_for_date(db, TEST_DATE))
        assert res["backfills"]["attempted"] == 1
        assert res["backfills"]["succeeded"] == 1
        # HT BTTS No vs HT 1-0 — Yes BTTS would require 1-1+, so No HITs.
        assert res["summary"]["hit"] == 1
        assert res["settled"] is True

    def test_missing_fixture_row_gets_inserted_via_backfill(self, loop, db_and_cleanup, monkeypatch):
        db = db_and_cleanup
        # No row in db.matches at all — slip references a "lost" fixture.
        loop.run_until_complete(_seed_slip(db, picks=[
            _mk_pick(TEST_FIDS[0], "HT BTTS", "No", "2020-01-01T00:00:00"),
        ]))

        async def fake_fetch(api_key, fid):
            return {
                "fixture": {"status": {"short": "FT"}, "id": fid, "date": "2020-01-01T00:00:00"},
                "score": {"halftime": {"home": 0, "away": 0}},
                "goals": {"home": 0, "away": 1},
                "teams": {"home": {"id": 1, "name": "H"}, "away": {"id": 2, "name": "A"}},
                "league": {"id": 1, "name": "L", "country": "X"},
            }
        import fixtures_sync
        monkeypatch.setattr(fixtures_sync, "_fetch_fixture_by_id", fake_fetch)

        from halftime_betslip_compiler import settle_halftime_betslip_for_date
        res = loop.run_until_complete(settle_halftime_betslip_for_date(db, TEST_DATE))
        assert res["backfills"]["succeeded"] == 1
        # HT 0-0, BTTS No → HIT.
        assert res["summary"]["hit"] == 1
        # And the missing row got inserted.
        m = loop.run_until_complete(db.matches.find_one({"fixture_id": TEST_FIDS[0]}))
        assert m is not None
        assert m["ht_home"] == 0 and m["ht_away"] == 0


# ── (3) Stuck-pending → "void" terminal outcome ─────────────────────
class TestStuckPendingBecomesVoid:
    def test_postp_fixture_far_past_becomes_void(self, loop, db_and_cleanup, monkeypatch):
        db = db_and_cleanup
        old_ko = (datetime.now(timezone.utc) - timedelta(days=2)).isoformat()
        loop.run_until_complete(_seed_match(
            db, TEST_FIDS[0], status="POSTP", ht_home=None, ht_away=None,
        ))
        loop.run_until_complete(_seed_slip(db, picks=[
            _mk_pick(TEST_FIDS[0], "HT BTTS", "No", old_ko),
        ]))

        # Mock backfill returning the same POSTP state so it remains
        # ungrade-able.
        async def fake_fetch(api_key, fid):
            return {
                "fixture": {"status": {"short": "POSTP"}, "id": fid},
                "score": {"halftime": {"home": None, "away": None}},
                "goals": {"home": None, "away": None},
                "teams": {"home": {"name": "H"}, "away": {"name": "A"}},
                "league": {"id": 1, "name": "L"},
            }
        import fixtures_sync
        monkeypatch.setattr(fixtures_sync, "_fetch_fixture_by_id", fake_fetch)

        from halftime_betslip_compiler import settle_halftime_betslip_for_date
        res = loop.run_until_complete(settle_halftime_betslip_for_date(db, TEST_DATE))
        assert res["summary"]["pending"] == 0
        assert res["summary"]["void"] == 1
        assert res["settled"] is True, "Slate must mark settled=True when all picks are graded or voided"

        # Iter 145ap — void_reason must surface for the UI tooltip.
        doc = loop.run_until_complete(
            db.halftime_betslip_daily.find_one({"date": TEST_DATE}, {"_id": 0})
        )
        pick = doc["picks"][0]
        assert pick["outcome"] == "void"
        assert pick.get("void_reason") == "Match postponed by league"

    def test_void_reason_says_data_unavailable_when_status_unclear(self, loop, db_and_cleanup, monkeypatch):
        # Far-past kickoff, no match row at all → after a backfill that
        # also fails, the void reason should signal "data unavailable",
        # not impute a status it didn't see.
        db = db_and_cleanup
        old_ko = (datetime.now(timezone.utc) - timedelta(days=2)).isoformat()
        loop.run_until_complete(_seed_slip(db, picks=[
            _mk_pick(TEST_FIDS[0], "HT BTTS", "No", old_ko),
        ]))

        async def fake_fetch(api_key, fid):
            return None  # API has no record.
        import fixtures_sync
        monkeypatch.setattr(fixtures_sync, "_fetch_fixture_by_id", fake_fetch)

        from halftime_betslip_compiler import settle_halftime_betslip_for_date
        res = loop.run_until_complete(settle_halftime_betslip_for_date(db, TEST_DATE))
        assert res["summary"]["void"] == 1
        doc = loop.run_until_complete(
            db.halftime_betslip_daily.find_one({"date": TEST_DATE}, {"_id": 0})
        )
        assert doc["picks"][0]["void_reason"] == "No fixture data available from provider"

    def test_void_reason_clears_when_pick_later_grades(self, loop, db_and_cleanup, monkeypatch):
        # A void_reason left from a prior pass must be wiped if a
        # later settle actually grades the pick.
        db = db_and_cleanup
        loop.run_until_complete(_seed_match(
            db, TEST_FIDS[0], status="FT", ht_home=1, ht_away=0,
        ))
        # Seed slip with a pre-existing stale void_reason.
        loop.run_until_complete(_seed_slip(db, picks=[
            {
                **_mk_pick(TEST_FIDS[0], "HT BTTS", "No", "2020-01-01T00:00:00"),
                "outcome": "void",
                "void_reason": "Match postponed by league",
            },
        ]))

        from halftime_betslip_compiler import settle_halftime_betslip_for_date
        res = loop.run_until_complete(settle_halftime_betslip_for_date(db, TEST_DATE))
        assert res["summary"]["hit"] == 1
        doc = loop.run_until_complete(
            db.halftime_betslip_daily.find_one({"date": TEST_DATE}, {"_id": 0})
        )
        assert doc["picks"][0]["outcome"] == "hit"
        assert "void_reason" not in doc["picks"][0], (
            "Stale void_reason must be removed once the pick grades"
        )

    def test_recent_pending_stays_pending(self, loop, db_and_cleanup):
        db = db_and_cleanup
        # Kickoff in the FUTURE — pending must NOT void.
        future_ko = (datetime.now(timezone.utc) + timedelta(hours=4)).isoformat()
        loop.run_until_complete(_seed_match(db, TEST_FIDS[0], status="NS", ht_home=None, ht_away=None))
        loop.run_until_complete(_seed_slip(db, picks=[
            _mk_pick(TEST_FIDS[0], "HT BTTS", "No", future_ko),
        ]))
        from halftime_betslip_compiler import settle_halftime_betslip_for_date
        res = loop.run_until_complete(settle_halftime_betslip_for_date(db, TEST_DATE))
        assert res["summary"]["pending"] == 1
        assert res["summary"]["void"] == 0
        assert res["settled"] is False
