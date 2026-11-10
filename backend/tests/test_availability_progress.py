"""
2026-11 (resume fix) — per-league progress save + restore.

(1) ``_save_league_progress`` merges a league's fixtures into the live
    cache immediately and records name / time / fixtures / status.
(2) Empty results are NOT merged and do not mark the league checked.
(3) ``load_persisted_cache`` restores cycle progress even when the
    whole-pass snapshot is older than the 2 h window, and keeps only the
    leagues an interrupted pass saved recently.
(4) The refresh summary line carries start league / succeeded /
    timed out / failed / fixtures.
"""
from __future__ import annotations

import asyncio
import copy
import logging
import os
import sys
import time

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import betway_availability as ba  # noqa: E402


@pytest.fixture(autouse=True)
def _reset_cache():
    original = copy.deepcopy(ba._CACHE)
    saved_db = ba._db
    ba._CACHE.clear()
    ba._CACHE.update({
        "leagues": {}, "updated_at": 0.0, "league_updated_at": {},
        "league_checked_at": {}, "league_retry_count": {},
        "cycle_started_at": 0.0, "pass_failed_leagues": set(),
        "pass_timeout_leagues": set(),
    })
    ba._db = None  # no Mongo writes from unit tests
    yield
    ba._db = saved_db
    ba._CACHE.clear()
    ba._CACHE.update(original)


def test_save_progress_merges_fixtures_immediately():
    cards = [{"home": "A", "away": "B"}, {"home": "C", "away": "D"}]
    st = ba._save_league_progress(
        "premier league", "/sports/grp/soccer/england/premier-league",
        ["premier league", "epl"], cards, pass_no=7,
    )
    assert st == "ok"
    assert ba._CACHE["leagues"]["premier league"] == cards
    assert ba._CACHE["leagues"]["epl"] == cards
    assert "premier league" in ba._CACHE["league_checked_at"]
    prog = ba._CACHE["league_progress"]["premier league"]
    assert prog["fixtures"] == 2 and prog["status"] == "ok" and prog["pass_no"] == 7
    assert prog["url"].endswith("/england/premier-league")
    assert prog["at"] > 0


def test_save_progress_timeout_not_merged_not_checked():
    ba._CACHE["leagues"] = {"serie b": [{"home": "X", "away": "Y"}]}
    st = ba._save_league_progress(
        "serie b", "/sports/grp/soccer/italy/serie-b", ["serie b"], [],
        status="timeout",
    )
    assert st == "timeout"
    # previous fixtures kept, league not checked, retry counted
    assert ba._CACHE["leagues"]["serie b"] == [{"home": "X", "away": "Y"}]
    assert "serie b" not in ba._CACHE["league_checked_at"]
    assert ba._CACHE["league_retry_count"]["serie b"] == 1
    assert ba._CACHE["league_progress"]["serie b"]["fixtures"] == 0


class _FakeColl:
    def __init__(self, doc):
        self.doc = doc

    async def find_one(self, q):
        return self.doc


class _FakeDB(dict):
    pass


def test_load_old_snapshot_keeps_progress_and_fresh_leagues():
    now = time.time()
    doc = {
        "_id": "latest",
        "updated_at": now - 5 * 3600,  # whole-pass snapshot too old
        "leagues": {"old league": [{"x": 1}], "fresh league": [{"y": 2}]},
        "league_updated_at": {"old league": now - 5 * 3600, "fresh league": now - 60},
        "league_checked_at": {"fresh league": now - 60},
        "cycle_started_at": now - 3600,
        "league_retry_count": {"serie b": 2},
        "league_progress": {"fresh league": {"fixtures": 1}},
    }
    db = _FakeDB()
    db[ba._PERSIST_COLLECTION] = _FakeColl(doc)
    ba._db = db
    asyncio.run(ba.load_persisted_cache())
    assert ba._CACHE["leagues"] == {"fresh league": [{"y": 2}]}
    assert ba._CACHE["updated_at"] == 0.0  # still treated as stale overall
    assert ba._CACHE["cycle_started_at"] == pytest.approx(now - 3600)
    assert ba._CACHE["league_retry_count"] == {"serie b": 2}
    assert "fresh league" in ba._CACHE["league_checked_at"]


def test_refresh_summary_line(caplog):
    ba._CACHE["pass_start_league"] = "liga mx"
    ba._CACHE["pass_timeout_leagues"] = {"mls"}
    ba._CACHE["pass_failed_leagues"] = {"mls", "k league"}
    ba._CACHE["pass_progress"] = {"pass_no": 3, "not_reached": {"x", "y"}}
    with caplog.at_level(logging.INFO, logger="betway_availability"):
        ba._log_refresh_summary(
            {"liga mx": 4, "premier league": 10, "mls": 0, "k league": 0, "serie b": 0},
            outcome="session timed out",
        )
    msg = caplog.records[-1].getMessage()
    for part in ("start='liga mx'", "succeeded=2", "empty=1", "timed_out=1",
                 "failed=1", "not_reached=2", "fixtures=14", "outcome=session timed out"):
        assert part in msg, (part, msg)
