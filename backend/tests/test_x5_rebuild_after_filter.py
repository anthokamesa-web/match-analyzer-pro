"""Ticket 288530 - a stored X5 snapshot that loses legs to the Betway-supported
filter is NEVER topped up or rewritten (the rollover only bets games from the
saved list), and ``not_enough_supported_games`` no longer ends the day."""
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
    """England (League Two) is on the DB-backed whitelist; Uganda is not."""
    async def go():
        await db.betway_supported_leagues.insert_one({
            "betway_name": "League Two", "country": "England",
            "is_international": False, "app_aliases": ["League Two"],
            "manually_disabled": False, "auto_disabled": False,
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


# ── stored snapshot is never extended or rewritten ──────────────────

def _store(db, picks):
    _run(db.daily_picks_snapshots.insert_one(
        {"date": DATE, "type": "x5", "list_key": "default", "picks": picks}))


def test_no_top_up_helpers_left():
    assert not hasattr(lb, "top_up_supported")
    assert not hasattr(lb, "_rebuild_after_filter")
    assert not hasattr(lb, "extend_to_target")


def test_filtered_stored_snapshot_is_not_topped_up_or_rewritten(monkeypatch):
    db = AsyncMongoMockClient()["t"]
    _seed_history(db)
    stored = [_pick("ug", "Premier League", "Uganda", 90.0),      # unsupported
              _pick("e1", "League Two", "England", 50.0)]         # kept, odds 2.0
    _store(db, stored)
    # A live schedule with plenty of supported games must not be consulted.
    _install_schedule(monkeypatch, [
        _market("e2", "League Two", "England", 55.0),
        _market("e3", "League Two", "England", 50.0)])

    info = _run(lb.build_or_load_x5_snapshot(db, DATE))
    assert [p["match_id"] for p in info["picks"]] == ["e1"]       # only a drop
    assert info["betway_filter_removed"]
    assert "rebuilt" not in info

    doc = _run(db.daily_picks_snapshots.find_one({"date": DATE}))
    assert [p["match_id"] for p in doc["picks"]] == ["ug", "e1"]  # untouched
    assert "previous_picks" not in doc and "rebuilt_reason" not in doc


def test_snapshot_post_filters_but_never_adds_games(monkeypatch):
    from routes.picks_snapshot_routes import build_picks_router, SnapshotIn
    db = AsyncMongoMockClient()["t"]
    _seed_history(db)
    _install_schedule(monkeypatch, [_market("e9", "League Two", "England", 60.0)])
    router = build_picks_router(db)
    post = next(r.endpoint for r in router.routes if r.path.endswith("/snapshot")
                and "POST" in r.methods)
    body = SnapshotIn(date=DATE, type="x5", picks=[
        _pick("ug", "Premier League", "Uganda", 90.0),
        _pick("e1", "League Two", "England", 50.0)])
    out = _run(post(body))
    assert [p["match_id"] for p in out["snapshot"]["picks"]] == ["e1"]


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
