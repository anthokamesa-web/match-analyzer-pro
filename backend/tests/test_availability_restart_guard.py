"""Ticket 298874 regression tests — false 'pool shrank' autopilot pause.

Two defects made the availability guard fire without any Betway change:
  1. ``load_persisted_cache`` restored ``leagues`` but never the per-league
     scrape times, so the first refresh after a restart/deploy dropped every
     restored league (timestamp 0 > 2 h stale) and looked like a 75% shrink.
  2. The %-drop compared the whole pre-merge cache with the post-stale-drop
     cache, so leagues that merely aged out (or returned 0 cards) together
     looked like a collapse.

A REAL collapse (leagues that had fresh fixtures now return nothing) must
still pause, and a later healthy pass must clear the flag.

No database is touched: ``_db`` is faked and ``_run_pass`` is replaced.
"""
from __future__ import annotations

import asyncio
import copy
import os
import pathlib
import sys
import time

import pytest

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

if not os.environ.get("FERNET_KEY"):  # import-time requirement of betway_session
    from cryptography.fernet import Fernet
    os.environ["FERNET_KEY"] = Fernet.generate_key().decode()

import betway_availability as ba  # noqa: E402


def _card(i):
    return {"home": f"H{i}", "away": f"A{i}"}


def _snapshot():
    """61 leagues / 187 fixtures, as restored from Mongo."""
    leagues = {f"L{n}": [_card(n * 10 + j) for j in range(3)] for n in range(60)}
    leagues["L60"] = [_card(9000 + j) for j in range(7)]
    return leagues


def _fake_pass(counts):
    async def _p():
        new_leagues, summary = {}, {}
        for n, c in counts:
            summary[f"L{n}"] = c
            if c:
                new_leagues[f"L{n}"] = [_card(n * 10 + j) for j in range(c)]
        return summary, new_leagues, {}
    return _p


def _total():
    return sum(len(v) for v in ba._CACHE["leagues"].values())


def _state(leagues, ts):
    ba._CACHE.update({
        "leagues": copy.deepcopy(leagues), "league_updated_at": dict(ts),
        "updated_at": time.time() - 60, "refreshing": False, "last_error": None,
        "degraded": False, "degraded_reason": None, "degraded_at": None,
        "rotation_offset": 0, "pass_dead": False,
    })


@pytest.fixture(autouse=True)
def _isolate(monkeypatch):
    saved_cache = copy.deepcopy(ba._CACHE)
    saved_db = ba._db
    monkeypatch.setattr(ba, "_db", None)
    monkeypatch.delenv("MONGO_URL", raising=False)
    monkeypatch.delenv("DB_NAME", raising=False)
    yield
    ba._CACHE.clear()
    ba._CACHE.update(saved_cache)
    ba._db = saved_db


def _refresh(monkeypatch, counts):
    monkeypatch.setattr(ba, "_run_pass", _fake_pass(counts))
    asyncio.run(ba.refresh_once())


# first pass after restart: 16 leagues -> 46 fixtures
FIRST_PASS = [(n, 3) for n in range(15)] + [(15, 1)]


def test_restart_with_old_snapshot_does_not_pause(monkeypatch):
    """Snapshot persisted BEFORE the fix (no league_updated_at) is restored,
    then the first refresh scrapes one slice.  Must NOT pause and must keep
    the restored leagues."""
    snap = _snapshot()

    class _Coll:
        async def find_one(self, _q):
            return {"_id": "latest", "leagues": copy.deepcopy(snap),
                    "updated_at": time.time() - 120}

    class _Db:
        def __getitem__(self, _name):
            return _Coll()

    _state({}, {})
    ba._CACHE["updated_at"] = 0.0
    monkeypatch.setattr(ba, "_db", _Db())
    asyncio.run(ba.load_persisted_cache())
    assert set(ba._CACHE["league_updated_at"]) == set(snap)
    monkeypatch.setattr(ba, "_db", None)

    _refresh(monkeypatch, FIRST_PASS)
    assert ba.is_availability_degraded() == (False, None)
    assert len(ba._CACHE["leagues"]) == 61  # nothing thrown away
    assert _total() >= 180


def test_load_restores_persisted_league_timestamps(monkeypatch):
    snap = _snapshot()
    ts = {k: time.time() - 600 for k in snap}

    class _Coll:
        async def find_one(self, _q):
            return {"_id": "latest", "leagues": copy.deepcopy(snap),
                    "league_updated_at": dict(ts), "updated_at": time.time() - 120}

    class _Db:
        def __getitem__(self, _name):
            return _Coll()

    _state({}, {})
    ba._CACHE["updated_at"] = 0.0
    monkeypatch.setattr(ba, "_db", _Db())
    asyncio.run(ba.load_persisted_cache())
    assert ba._CACHE["league_updated_at"] == ts


def test_persist_writes_league_timestamps(monkeypatch):
    captured = {}

    class _Coll:
        def update_one(self, flt, upd, upsert=False):
            captured["update"] = upd

    class _Client:
        def __init__(self, *a, **k):
            pass

        def __getitem__(self, _n):
            return {ba._PERSIST_COLLECTION: _Coll()}

        def close(self):
            pass

    import pymongo
    monkeypatch.setattr(pymongo, "MongoClient", _Client)
    monkeypatch.setenv("MONGO_URL", "mongodb://unused")
    monkeypatch.setenv("DB_NAME", "unused")
    monkeypatch.setattr(ba, "_db", object())
    ts = {"L1": 123.0}
    _state({"L1": [_card(1)]}, ts)
    asyncio.run(ba._persist_cache())
    assert captured["update"]["$set"]["league_updated_at"] == ts


def test_stale_aged_leagues_do_not_pause(monkeypatch):
    """No restart.  40 leagues last had fixtures >2 h ago and have returned 0
    since (timestamps never refreshed); they age out together.  Not a real
    scrape collapse -> no pause."""
    snap = _snapshot()
    now = time.time()
    ts = {f"L{n}": now - (3 * 3600 if n < 40 else 600) for n in range(61)}
    _state(snap, ts)
    _refresh(monkeypatch, [(n, 3) for n in range(40, 46)])
    assert ba.is_availability_degraded() == (False, None)
    assert _total() >= ba._MIN_HEALTHY_FIXTURES


def test_real_collapse_still_pauses(monkeypatch):
    """30 leagues with FRESH fixtures; this pass 25 of them return 0 (e.g.
    layout broke / timeouts) and only 5 parse.  Must pause."""
    now = time.time()
    leagues = {f"L{n}": [_card(n * 10 + j) for j in range(3)] for n in range(30)}
    ts = {k: now - 300 for k in leagues}
    _state(leagues, ts)
    _refresh(monkeypatch, [(n, 3) for n in range(5)] + [(n, 0) for n in range(5, 30)])
    degraded, reason = ba.is_availability_degraded()
    assert degraded is True
    assert "pool shrank" in reason


def test_flag_clears_after_healthy_pass(monkeypatch):
    now = time.time()
    leagues = {f"L{n}": [_card(n * 10 + j) for j in range(3)] for n in range(30)}
    _state(leagues, {k: now - 300 for k in leagues})
    _refresh(monkeypatch, [(n, 3) for n in range(5)] + [(n, 0) for n in range(5, 30)])
    assert ba.is_availability_degraded()[0] is True
    _refresh(monkeypatch, [(n, 3) for n in range(30)])
    assert ba.is_availability_degraded() == (False, None)


def test_absolute_floor_still_pauses(monkeypatch):
    _state({}, {})
    ba._CACHE["leagues"] = {"L0": [_card(0)]}
    ba._CACHE["league_updated_at"] = {"L0": time.time() - 300}
    _refresh(monkeypatch, [(0, 2), (1, 3)])  # 5 fixtures total, < 40
    degraded, reason = ba.is_availability_degraded()
    assert degraded is True
    assert "minimum healthy" in reason
