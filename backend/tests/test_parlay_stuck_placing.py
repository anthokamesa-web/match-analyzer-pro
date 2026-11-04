"""Parlay slips stuck in `placing` are parked in needs_review, never failed."""
from __future__ import annotations

import asyncio
import os
from datetime import datetime, timedelta, timezone

os.environ.setdefault("FERNET_KEY", "x" * 43 + "=")

from mongomock_motor import AsyncMongoMockClient


def _run(coro):
    return asyncio.new_event_loop().run_until_complete(coro)


def _iso(minutes_ago):
    return (datetime.now(timezone.utc) - timedelta(minutes=minutes_ago)).isoformat()


def test_watchdog_reaps_stale_parlay_slips_only():
    from autopilot_scheduler import reap_stale_placing
    db = AsyncMongoMockClient()["t"]
    _run(db.auto_parlay_slips.insert_many([
        {"id": "stale", "state": "placing", "created_at": _iso(60), "placing_at": _iso(20)},
        {"id": "stale_legacy", "state": "placing", "created_at": _iso(60)},
        {"id": "queued_long_ago_but_just_placing", "state": "placing",
         "created_at": _iso(60), "placing_at": _iso(2)},
        {"id": "fresh", "state": "placing", "created_at": _iso(3), "placing_at": _iso(3)},
        {"id": "done", "state": "placed", "created_at": _iso(90)},
    ]))
    assert _run(reap_stale_placing(db)) == 2
    states = {d["id"]: d["state"] for d in _run(db.auto_parlay_slips.find({}).to_list(10))}
    assert states == {
        "stale": "needs_review", "stale_legacy": "needs_review",
        "queued_long_ago_but_just_placing": "placing",
        "fresh": "placing", "done": "placed",
    }
    d = _run(db.auto_parlay_slips.find_one({"id": "stale"}))
    assert d["stage"] == "worker_timeout" and "My Bets" in d["message"]


def test_park_helper_moves_placing_to_needs_review_not_failed():
    from routes.auto_parlay_routes import _park_stuck_parlay_slip
    db = AsyncMongoMockClient()["t"]
    _run(db.auto_parlay_slips.insert_many([
        {"id": "a", "state": "placing", "timeline": []},
        {"id": "b", "state": "placed", "timeline": []},
    ]))
    _run(_park_stuck_parlay_slip(db, "a", "boom"))
    _run(_park_stuck_parlay_slip(db, "b", "boom"))
    a = _run(db.auto_parlay_slips.find_one({"id": "a"}))
    b = _run(db.auto_parlay_slips.find_one({"id": "b"}))
    assert a["state"] == "needs_review" and a["stage"] == "worker_interrupted"
    assert "My Bets" in a["message"] and len(a["timeline"]) == 1
    assert b["state"] == "placed"  # a finished slip is never touched


def test_worker_parks_slip_when_unexpected_error_after_placing(monkeypatch):
    import routes.auto_parlay_routes as r
    db = AsyncMongoMockClient()["t"]
    _run(db.auto_parlay_slips.insert_one({
        "id": "s1", "user_id": "u1", "state": "queued", "timeline": [],
        "selections": [], "stake": 5, "created_at": _iso(1)}))
    _run(db.betway_accounts.insert_one({"user_id": "u1", "enc_username": "x", "enc_password": "y"}))
    monkeypatch.setattr(r, "decrypt_pair", lambda a, b: ("u", "p"))
    import placement_lock as pl
    class _Boom:
        async def __aenter__(self):
            raise asyncio.CancelledError()
        async def __aexit__(self, *a):
            return False
    monkeypatch.setattr(pl, "placement_lock", lambda **k: _Boom())
    try:
        _run(r._parlay_worker(db, "s1", "u1"))
    except asyncio.CancelledError:
        pass
    s = _run(db.auto_parlay_slips.find_one({"id": "s1"}))
    assert s["state"] == "needs_review" and s["stage"] == "worker_interrupted"
