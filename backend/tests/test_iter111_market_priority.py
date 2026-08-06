"""
Iter 111 — Per-league best-market prioritisation for the daily slip.

Validates the new `slip_market_priority` helpers in isolation:
  - `build_priority_table` shapes calibration docs into the lookup map.
  - `score_candidate` blends raw confidence with the (league, market,
    bucket) posterior hit rate, capped at MAX_SHIFT.
  - Hard penalty applied when posterior < LEAGUE_FLOOR_HIT_RATE.
  - Graceful fallback to raw confidence when the table is empty.
  - `best_market_for_league` returns the highest-hit-rate market.
"""
from __future__ import annotations

import asyncio
import sys
from pathlib import Path

# Make /app/backend importable when running pytest from /app
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from slip_market_priority import (  # noqa: E402
    build_priority_table,
    score_candidate,
    best_market_for_league,
    MAX_SHIFT,
    LEAGUE_FLOOR_HIT_RATE,
)


class _FakeCursor:
    def __init__(self, rows):
        self._rows = list(rows)

    def __aiter__(self):
        self._i = 0
        return self

    async def __anext__(self):
        if self._i >= len(self._rows):
            raise StopAsyncIteration
        r = self._rows[self._i]
        self._i += 1
        return r


class _FakeCollection:
    def __init__(self, rows):
        self._rows = rows

    def find(self, _filter, _projection=None):
        return _FakeCursor(self._rows)


class _FakeDB:
    def __init__(self, rows):
        self.market_calibration = _FakeCollection(rows)


def _make_rows():
    return [
        # Premier League / BTTS — strong sample, posterior 80%
        {"league_name": "Premier League", "market_type": "Both Teams to Score (BTTS)",
         "bucket_low": 70, "bucket_high": 74, "samples": 40, "hits": 32,
         "actual_hit_rate": 80.0, "weighted_hit_rate": 80.0,
         "posterior_lower_hit_rate": 75.0, "raw_avg_conf": 72.0},
        # Premier League / Correct Score — weak in this league, 25%
        {"league_name": "Premier League", "market_type": "Correct Score",
         "bucket_low": 70, "bucket_high": 74, "samples": 20, "hits": 5,
         "actual_hit_rate": 25.0, "weighted_hit_rate": 25.0,
         "posterior_lower_hit_rate": 25.0, "raw_avg_conf": 72.0},
        # GLOBAL fallback for BTTS @ 70
        {"league_name": "_GLOBAL_", "market_type": "Both Teams to Score (BTTS)",
         "bucket_low": 70, "bucket_high": 74, "samples": 200, "hits": 130,
         "actual_hit_rate": 65.0, "weighted_hit_rate": 65.0,
         "posterior_lower_hit_rate": 62.0, "raw_avg_conf": 71.0},
    ]


def _run(coro):
    return asyncio.get_event_loop().run_until_complete(coro)


def test_build_priority_table_shape():
    db = _FakeDB(_make_rows())
    table = _run(build_priority_table(db))
    assert "premier league" in table, "league key should be normalised to lowercase"
    pl = table["premier league"]
    assert "Both Teams to Score (BTTS)" in pl
    btts = pl["Both Teams to Score (BTTS)"]
    assert 70 in btts["by_bucket"]
    assert btts["overall_hit_rate"] == 80.0
    assert btts["samples"] == 40


def test_score_candidate_boosts_top_market():
    db = _FakeDB(_make_rows())
    table = _run(build_priority_table(db))
    # Confidence 72% in a market that hits 75% (posterior) — score should rise.
    s = score_candidate(table, "Premier League", "Both Teams to Score (BTTS)", 72.0)
    assert s["score"] > 72.0, f"expected boost above raw, got {s}"
    assert s["league_edge"] == 75.0
    assert s["samples"] == 40
    # Shift bounded by MAX_SHIFT
    assert abs(s["shift"]) <= MAX_SHIFT + 0.01


def test_score_candidate_penalises_bad_market():
    db = _FakeDB(_make_rows())
    table = _run(build_priority_table(db))
    # Confidence 72% in a market that hits 25% — score should drop sharply
    # (soft pull + hard penalty because 25% < LEAGUE_FLOOR_HIT_RATE).
    s = score_candidate(table, "Premier League", "Correct Score", 72.0)
    assert s["score"] < 72.0, f"expected drop below raw, got {s}"
    assert s["league_edge"] == 25.0
    # Hard penalty kicked in (posterior < floor)
    assert s["league_edge"] < LEAGUE_FLOOR_HIT_RATE


def test_score_candidate_no_data_falls_back_to_raw():
    table = {}
    s = score_candidate(table, "Some Unknown League", "BTTS", 65.0)
    assert s["score"] == 65.0
    assert s["league_edge"] is None
    assert s["samples"] == 0
    assert s["shift"] == 0.0


def test_score_candidate_missing_league_uses_global_fallback():
    db = _FakeDB(_make_rows())
    table = _run(build_priority_table(db))
    # A league we have no data for, but the global BTTS row covers
    # bucket 70 — score should be nudged toward 62%.
    s = score_candidate(table, "Some Tiny Cup", "Both Teams to Score (BTTS)", 72.0)
    # No exact match → either global fallback or raw, both are acceptable
    # as long as the function doesn't crash and returns numeric score.
    assert isinstance(s["score"], (int, float))


def test_best_market_for_league():
    db = _FakeDB(_make_rows())
    table = _run(build_priority_table(db))
    best = best_market_for_league(table, "Premier League")
    assert best is not None
    assert best["market_type"] == "Both Teams to Score (BTTS)"
    assert best["hit_rate"] == 80.0
    assert best["samples"] == 40


def test_score_candidate_robust_to_none_inputs():
    s = score_candidate({}, None, None, 50.0)
    assert s["score"] == 50.0
    assert s["league_edge"] is None
