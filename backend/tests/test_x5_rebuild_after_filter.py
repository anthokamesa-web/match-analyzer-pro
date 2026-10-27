"""Ticket 288530 follow-up - fix 2: a stored X5 snapshot that loses legs to the
Betway-supported filter is topped up from supported games, and
``not_enough_supported_games`` no longer ends the day."""
from __future__ import annotations

import asyncio
import os
import sys
import types
from datetime import datetime, timezone, timedelta

os.environ.setdefault("FERNET_KEY", "x" * 43 + "=")

import pytest
from mongomock_motor import AsyncMongoMockClient

import betway_supported_leagues as bsl
import x5_list_builder as lb
import x5_rollover_scheduler as sched

DATE = "2026-10-27"


def _run(coro):
    return asyncio.new_event_loop().run_until_complete(coro)


def _pick(mid, league, country, conf=60.0, mt="Double Chance"):
    return {"match_id": mid, "league_name": league, "league_country": country,
            "home": f"H{mid}", "away": f"A{mid}", "kickoff_iso": "2026-10-27T23:00:00+00:00",
            "market_type": mt, "prediction": "1X", "confidence": conf}


def _market(mid, league, country, conf, mt="Double Chance"):
    m = _pick(mid, league, country, conf, mt)
    m.update({"betway_eligible": True, "outcome": None})
    return m


def _seed_history(db):
    """England proven on Betway (a bet reached it); Uganda not."""
    async def go():
        await db.auto_bet_tickets.insert_one({
            "state": "placed", "timeline": [],
            "request": {"league": "League Two", "country": "England"},
        })
        bsl._cache.clear(); bsl._cache["at"] = 0.0
    _run(go())


def _install_schedule(monkeypatch, markets):
    async def fake_day(db, date_iso, engine="standard"):
        return {"leagues": [{
            "league_id": 1, "league_name": m["league_name"],
            "league_country": m["league_country"], "betway_eligible": True,
            "fixtures": [{
                "match_id": m["match_id"], "fixture_id": None, "has_prediction": True,
                "home_team": {"name": m["home"]}, "away_team": {"name": m["away"]},
                "kickoff_iso": m["kickoff_iso"],
                "markets": [{"market_type": m["market_type"], "prediction": m["prediction"],
                             "confidence": m["confidence"], "risk_level": None,
                             "outcome": None, "rationale": None}],
            }]} for m in markets]}
    mod = types.ModuleType("schedule_routes")
    mod.get_day_schedule = fake_day
    monkeypatch.setitem(sys.modules, "schedule_routes", mod)


# ── pure top-up ─────────────────────────────────────────────────────

def test_extend_to_target_adds_best_supported_legs_without_duplicates():
    kept = [_pick("a", "League Two", "England", 50.0)]           # odds 2.0
    pool = [_market("a", "League Two", "England", 99.0),          # already on list
            _market("b", "League Two", "England", 70.0),
            _market("c", "League Two", "England", 50.0),
            _market("d", "League Two", "England", 40.0)]
    out = lb.extend_to_target(kept, pool)
    ids = [p["match_id"] for p in out["picks"]]
    assert ids[0] == "a" and len(ids) == len(set(ids))
    assert out["product"] >= lb.TARGET_PARLAY_ODDS
    assert [p["match_id"] for p in out["added"]][0] == "b"        # best confidence first


def test_extend_to_target_noop_when_target_already_met():
    kept = [_pick("a", "x", "England", 20.0)]                     # odds 5.0
    out = lb.extend_to_target(kept, [_market("b", "x", "England", 90.0)])
    assert out["added"] == [] and out["picks"] == kept


def test_extend_ignores_markets_outside_x5_set():
    out = lb.extend_to_target([_pick("a", "x", "England", 50.0)],
                              [_market("b", "x", "England", 90.0, mt="Over/Under 2.5")])
    assert out["added"] == []


# ── stored snapshot gets rebuilt ────────────────────────────────────

def _store(db, picks):
    _run(db.daily_picks_snapshots.insert_one(
        {"date": DATE, "type": "x5", "list_key": "default", "picks": picks}))


def test_stored_snapshot_below_target_after_filter_is_rebuilt(monkeypatch):
    db = AsyncMongoMockClient()["t"]
    _seed_history(db)
    stored = [_pick("ug", "Premier League", "Uganda", 90.0),      # unsupported
              _pick("e1", "League Two", "England", 50.0)]         # kept, odds 2.0
    _store(db, stored)
    _install_schedule(monkeypatch, [
        _market("e1", "League Two", "England", 50.0),
        _market("e2", "League Two", "England", 55.0),
        _market("e3", "League Two", "England", 50.0),
        _market("ug", "Premier League", "Uganda", 95.0)])

    info = _run(lb.build_or_load_x5_snapshot(db, DATE))
    ids = [p["match_id"] for p in info["picks"]]
    assert "ug" not in ids and "e1" in ids and len(ids) >= 3
    assert info["rebuilt"] is True and info["rebuilt_added"] >= 1
    assert info["product"] >= lb.TARGET_PARLAY_ODDS
    assert info["betway_filter_removed"]

    doc = _run(db.daily_picks_snapshots.find_one({"date": DATE}))
    assert [p["match_id"] for p in doc["picks"]] == ids           # persisted
    assert [p["match_id"] for p in doc["previous_picks"]] == ["ug", "e1"]
    assert doc["rebuilt_reason"] == "betway_filter_removed_legs"

    # idempotent: a second read changes nothing
    again = _run(lb.build_or_load_x5_snapshot(db, DATE))
    assert [p["match_id"] for p in again["picks"]] == ids
    assert again["rebuilt"] is False


def test_stored_snapshot_still_at_target_after_filter_is_not_rebuilt(monkeypatch):
    db = AsyncMongoMockClient()["t"]
    _seed_history(db)
    _store(db, [_pick("ug", "Premier League", "Uganda", 90.0),
                _pick("e1", "League Two", "England", 20.0)])      # 5.0 on its own
    _install_schedule(monkeypatch, [_market("e2", "League Two", "England", 60.0)])
    info = _run(lb.build_or_load_x5_snapshot(db, DATE))
    assert [p["match_id"] for p in info["picks"]] == ["e1"]
    assert info["rebuilt"] is False
    assert "previous_picks" not in _run(db.daily_picks_snapshots.find_one({"date": DATE}))


def test_rebuild_failure_falls_back_to_plain_filtered_list(monkeypatch):
    db = AsyncMongoMockClient()["t"]
    _seed_history(db)
    _store(db, [_pick("ug", "Premier League", "Uganda", 90.0),
                _pick("e1", "League Two", "England", 50.0)])
    mod = types.ModuleType("schedule_routes")

    async def boom(*a, **k):
        raise RuntimeError("schedule down")
    mod.get_day_schedule = boom
    monkeypatch.setitem(sys.modules, "schedule_routes", mod)
    info = _run(lb.build_or_load_x5_snapshot(db, DATE))
    assert [p["match_id"] for p in info["picks"]] == ["e1"]
    assert info["rebuilt"] is False


def test_filter_off_leaves_stored_snapshot_untouched(monkeypatch):
    db = AsyncMongoMockClient()["t"]
    _seed_history(db)
    stored = [_pick("ug", "Premier League", "Uganda", 90.0)]
    _store(db, stored)
    info = _run(lb.build_or_load_x5_snapshot(db, DATE, only_betway_supported=False))
    assert [p["match_id"] for p in info["picks"]] == ["ug"]


# ── not_enough_supported_games is retryable ─────────────────────────

def _tick(monkeypatch, stage):
    sched._DAY_DONE.clear(); sched._LAST_ATTEMPT_AT.clear()
    if hasattr(sched, "_LAST_TICK_DAY"):
        sched._LAST_TICK_DAY.clear()
    calls = []

    async def fake_run(db, user_id, trigger=None, date_str=None, **k):
        calls.append(date_str)
        return {"stage": stage}

    async def no_picks(db, d, *a, **k):
        return []
    monkeypatch.setattr(sched, "run_x5_day", fake_run)
    monkeypatch.setattr(sched, "load_x5_snapshot_picks", no_picks)
    cfg = {"user_id": "u1", "daily_run_time": "00:00",
           "daily_run_timezone": "America/Toronto", "retry_interval_min": 1}
    env = _run(sched._tick_user(None, cfg))
    return env, calls


def test_not_enough_supported_games_is_not_cached_as_done_for_the_day(monkeypatch):
    env, calls = _tick(monkeypatch, "not_enough_supported_games")
    assert env["stage"] == "not_enough_supported_games" and len(calls) == 1
    assert "u1" not in sched._DAY_DONE
    # past the retry interval the next tick runs again
    sched._LAST_ATTEMPT_AT["u1"] -= timedelta(minutes=5)
    _run(sched._tick_user(None, {"user_id": "u1", "daily_run_time": "00:00",
                                 "daily_run_timezone": "America/Toronto",
                                 "retry_interval_min": 1}))
    assert len(calls) == 2


@pytest.mark.parametrize("stage", ["placed", "needs_review"])
def test_placed_and_needs_review_stay_terminal(monkeypatch, stage):
    _tick(monkeypatch, stage)
    assert sched._DAY_DONE["u1"][1] == stage
