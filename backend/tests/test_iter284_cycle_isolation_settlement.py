"""Iter 284 — Protect newer cycles from late settlement of ended cycles.

Background
----------
Previously, ``x5_rollover_settler.settle_x5_days`` scoped its
``x5_rollover_config`` updates only by ``user_id``.  So a late result
from an already-ended cycle (user stopped, user restarted, or a prior
loss already closed the cycle) could still:

  * overwrite the NEWER active cycle's ``current_stake`` (on a late
    win settlement), and
  * flip ``enabled=False`` + wipe ``current_cycle_id`` on the NEWER
    active cycle (on a late loss settlement).

Iter 284 scopes config writes by ``(user_id, current_cycle_id)`` and
preserves an already-ended cycle's ``ended_reason`` instead of
rewriting it to ``leg_lost``.

The scenarios below cover:
  1. Stop cycle A with a pending slip → start cycle B → settle A's
     slip late as WIN.  Assert B.stake unchanged, B.active, A's day
     booked.
  2. Same setup, but A's late slip settles as LOSS.  Assert B.stake
     unchanged, B still active, config.enabled still True, and A's
     ``ended_reason`` stays ``user_stop`` (not rewritten).
  3. No current cycle at all (user stopped, hasn't restarted): a
     late WIN or LOSS from the old cycle still resolves the day doc
     but leaves the config untouched.
  4. Normal case (cycle still active, not stopped): WIN rolls stake,
     LOSS ends cycle and disables config — unchanged behavior.
"""
from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from typing import Any, Dict, List

import pytest

try:
    from mongomock_motor import AsyncMongoMockClient
    _HAS_MOCK = True
except ImportError:
    _HAS_MOCK = False
    AsyncMongoMockClient = None  # noqa: N816

_skip_no_mock = pytest.mark.skipif(not _HAS_MOCK, reason="mongomock_motor not installed")


def _run(coro):
    return asyncio.new_event_loop().run_until_complete(coro)


# ── test fixture builders ───────────────────────────────────────────

USER = "u-cycle-isolation"
CYCLE_A = "x5c_A"
CYCLE_B = "x5c_B"


async def _seed_match_and_result(db, match_id: str, fixture_id: int,
                                 market: str, pick: str, outcome: bool) -> None:
    await db.matches.insert_one({"id": match_id, "fixture_id": fixture_id})
    await db.prediction_results.insert_one({
        "fixture_id": fixture_id,
        "results": [{"market_type": market, "prediction": pick, "outcome": outcome}],
    })


def _leg(match_id: str, market: str = "DC", pick: str = "1X") -> Dict[str, Any]:
    return {
        "match_id": match_id,
        "market_label": market,
        "pick": pick,
    }


def _day(cycle_id: str, date: str, legs: List[Dict[str, Any]],
         *, stake: float = 10.0, combined: float = 2.0,
         state: str = "placed") -> Dict[str, Any]:
    return {
        "user_id": USER,
        "cycle_id": cycle_id,
        "date": date,
        "day_id": f"day-{cycle_id}-{date}",
        "state": state,
        "stake": float(stake),
        "combined_live_odds": float(combined),
        "legs": legs,
    }


# ── 1) Late WIN from ended cycle must NOT touch newer cycle's stake ─

async def _case_late_win_does_not_leak_to_new_cycle():
    from x5_rollover_settler import settle_x5_days

    db = AsyncMongoMockClient()["iter284_late_win"]
    # Seed outcomes: all legs WIN.
    await _seed_match_and_result(db, "m1", 1001, "DC", "1X", True)
    await _seed_match_and_result(db, "m2", 1002, "DC", "1X", True)

    # Cycle A is ENDED (user pressed Stop).
    await db.x5_rollover_cycles.insert_one({
        "cycle_id": CYCLE_A, "user_id": USER, "status": "ended",
        "starting_stake": 10.0, "net_pnl": 0.0,
        "started_at": "2026-02-01T00:00:00+00:00",
        "ended_at": "2026-02-02T00:00:00+00:00",
        "ended_reason": "user_stop",
    })
    # Cycle B is the NEW active cycle at $10.
    await db.x5_rollover_cycles.insert_one({
        "cycle_id": CYCLE_B, "user_id": USER, "status": "active",
        "starting_stake": 10.0, "net_pnl": 0.0,
        "started_at": "2026-02-03T00:00:00+00:00",
        "ended_at": None, "ended_reason": None,
    })
    # Config points at B.
    await db.x5_rollover_config.insert_one({
        "user_id": USER, "enabled": True,
        "current_cycle_id": CYCLE_B, "current_stake": 10.0,
    })
    # Day doc belongs to A and is still ``placed`` (not yet settled).
    await db.x5_rollover_days.insert_one(
        _day(CYCLE_A, "2026-02-01", [_leg("m1"), _leg("m2")],
             stake=10.0, combined=2.5)
    )

    summary = await settle_x5_days(db)

    assert summary["settled_won"] == 1

    # A's day doc is now settled.
    a_day = await db.x5_rollover_days.find_one({"cycle_id": CYCLE_A})
    assert a_day["state"] == "settled"
    assert a_day["outcome"] == "all_win"
    assert abs(a_day["actual_return"] - 25.0) < 1e-6  # 10 * 2.5

    # A's cycle recorded the pnl (still ended, reason preserved).
    a_cycle = await db.x5_rollover_cycles.find_one({"cycle_id": CYCLE_A})
    assert a_cycle["status"] == "ended"
    assert a_cycle["ended_reason"] == "user_stop"
    assert abs(a_cycle["net_pnl"] - 15.0) < 1e-6  # 25 - 10

    # B's cycle is UNTOUCHED.
    b_cycle = await db.x5_rollover_cycles.find_one({"cycle_id": CYCLE_B})
    assert b_cycle["status"] == "active"
    assert b_cycle["net_pnl"] == 0.0

    # Config stake stays on B's $10 — NOT overwritten to A's $25.
    cfg = await db.x5_rollover_config.find_one({"user_id": USER})
    assert cfg["enabled"] is True
    assert cfg["current_cycle_id"] == CYCLE_B
    assert cfg["current_stake"] == 10.0


@_skip_no_mock
def test_late_win_does_not_leak_to_new_cycle():
    _run(_case_late_win_does_not_leak_to_new_cycle())


# ── 2) Late LOSS from ended cycle must NOT disable newer cycle ──────

async def _case_late_loss_does_not_disable_new_cycle():
    from x5_rollover_settler import settle_x5_days

    db = AsyncMongoMockClient()["iter284_late_loss"]
    # One WIN leg and one LOSS leg → classify as "lost".
    await _seed_match_and_result(db, "m1", 2001, "DC", "1X", True)
    await _seed_match_and_result(db, "m2", 2002, "DC", "1X", False)

    await db.x5_rollover_cycles.insert_one({
        "cycle_id": CYCLE_A, "user_id": USER, "status": "ended",
        "starting_stake": 10.0, "net_pnl": 0.0,
        "started_at": "2026-02-01T00:00:00+00:00",
        "ended_at": "2026-02-02T00:00:00+00:00",
        "ended_reason": "user_stop",
    })
    await db.x5_rollover_cycles.insert_one({
        "cycle_id": CYCLE_B, "user_id": USER, "status": "active",
        "starting_stake": 10.0, "net_pnl": 0.0,
        "started_at": "2026-02-03T00:00:00+00:00",
        "ended_at": None, "ended_reason": None,
    })
    await db.x5_rollover_config.insert_one({
        "user_id": USER, "enabled": True,
        "current_cycle_id": CYCLE_B, "current_stake": 10.0,
    })
    await db.x5_rollover_days.insert_one(
        _day(CYCLE_A, "2026-02-01", [_leg("m1"), _leg("m2")],
             stake=10.0, combined=2.5)
    )

    summary = await settle_x5_days(db)
    assert summary["settled_lost"] == 1

    # A is settled as "lost".
    a_day = await db.x5_rollover_days.find_one({"cycle_id": CYCLE_A})
    assert a_day["state"] == "settled"
    assert a_day["outcome"] == "lost"

    # A's cycle ended_reason is NOT rewritten to "leg_lost".
    a_cycle = await db.x5_rollover_cycles.find_one({"cycle_id": CYCLE_A})
    assert a_cycle["status"] == "ended"
    assert a_cycle["ended_reason"] == "user_stop"
    assert abs(a_cycle["net_pnl"] + 10.0) < 1e-6  # 0 - 10

    # B is STILL active, untouched.
    b_cycle = await db.x5_rollover_cycles.find_one({"cycle_id": CYCLE_B})
    assert b_cycle["status"] == "active"

    # Config must stay pointing at B / enabled.
    cfg = await db.x5_rollover_config.find_one({"user_id": USER})
    assert cfg["enabled"] is True
    assert cfg["current_cycle_id"] == CYCLE_B


@_skip_no_mock
def test_late_loss_does_not_disable_new_cycle():
    _run(_case_late_loss_does_not_disable_new_cycle())


# ── 3) No current cycle: late settlement writes nothing to config ───

async def _case_no_current_cycle_leaves_config_alone():
    from x5_rollover_settler import settle_x5_days

    db = AsyncMongoMockClient()["iter284_no_current"]
    await _seed_match_and_result(db, "m1", 3001, "DC", "1X", True)
    await _seed_match_and_result(db, "m2", 3002, "DC", "1X", True)

    await db.x5_rollover_cycles.insert_one({
        "cycle_id": CYCLE_A, "user_id": USER, "status": "ended",
        "starting_stake": 10.0, "net_pnl": 0.0,
        "started_at": "2026-02-01T00:00:00+00:00",
        "ended_at": "2026-02-02T00:00:00+00:00",
        "ended_reason": "user_stop",
    })
    # Config: user stopped, no current cycle.
    await db.x5_rollover_config.insert_one({
        "user_id": USER, "enabled": False,
        "current_cycle_id": None, "current_stake": 10.0,
    })
    await db.x5_rollover_days.insert_one(
        _day(CYCLE_A, "2026-02-01", [_leg("m1"), _leg("m2")],
             stake=10.0, combined=3.0)
    )

    await settle_x5_days(db)

    # Config untouched: current_stake stays at 10.0, enabled False.
    cfg = await db.x5_rollover_config.find_one({"user_id": USER})
    assert cfg["enabled"] is False
    assert cfg["current_cycle_id"] is None
    assert cfg["current_stake"] == 10.0

    # But A's day doc + cycle net_pnl DID update.
    a_day = await db.x5_rollover_days.find_one({"cycle_id": CYCLE_A})
    assert a_day["state"] == "settled"
    a_cycle = await db.x5_rollover_cycles.find_one({"cycle_id": CYCLE_A})
    assert a_cycle["ended_reason"] == "user_stop"


@_skip_no_mock
def test_no_current_cycle_leaves_config_alone():
    _run(_case_no_current_cycle_leaves_config_alone())


# ── 4) Normal happy-path still works: active cycle WIN rolls stake ──

async def _case_active_cycle_win_rolls_stake():
    from x5_rollover_settler import settle_x5_days

    db = AsyncMongoMockClient()["iter284_active_win"]
    await _seed_match_and_result(db, "m1", 4001, "DC", "1X", True)
    await _seed_match_and_result(db, "m2", 4002, "DC", "1X", True)

    await db.x5_rollover_cycles.insert_one({
        "cycle_id": CYCLE_B, "user_id": USER, "status": "active",
        "starting_stake": 10.0, "net_pnl": 0.0,
        "started_at": "2026-02-03T00:00:00+00:00",
        "ended_at": None, "ended_reason": None,
    })
    await db.x5_rollover_config.insert_one({
        "user_id": USER, "enabled": True,
        "current_cycle_id": CYCLE_B, "current_stake": 10.0,
    })
    await db.x5_rollover_days.insert_one(
        _day(CYCLE_B, "2026-02-03", [_leg("m1"), _leg("m2")],
             stake=10.0, combined=2.5)
    )

    await settle_x5_days(db)

    cfg = await db.x5_rollover_config.find_one({"user_id": USER})
    # Stake rolled forward to 25.0 as expected.
    assert cfg["current_stake"] == 25.0
    assert cfg["enabled"] is True


@_skip_no_mock
def test_active_cycle_win_rolls_stake():
    _run(_case_active_cycle_win_rolls_stake())


# ── 5) Normal happy-path: active cycle LOSS ends cycle + disables ───

async def _case_active_cycle_loss_ends_and_disables():
    from x5_rollover_settler import settle_x5_days

    db = AsyncMongoMockClient()["iter284_active_loss"]
    await _seed_match_and_result(db, "m1", 5001, "DC", "1X", True)
    await _seed_match_and_result(db, "m2", 5002, "DC", "1X", False)

    await db.x5_rollover_cycles.insert_one({
        "cycle_id": CYCLE_B, "user_id": USER, "status": "active",
        "starting_stake": 10.0, "net_pnl": 0.0,
        "started_at": "2026-02-03T00:00:00+00:00",
        "ended_at": None, "ended_reason": None,
    })
    await db.x5_rollover_config.insert_one({
        "user_id": USER, "enabled": True,
        "current_cycle_id": CYCLE_B, "current_stake": 10.0,
    })
    await db.x5_rollover_days.insert_one(
        _day(CYCLE_B, "2026-02-03", [_leg("m1"), _leg("m2")],
             stake=10.0, combined=2.5)
    )

    await settle_x5_days(db)

    b_cycle = await db.x5_rollover_cycles.find_one({"cycle_id": CYCLE_B})
    assert b_cycle["status"] == "ended"
    assert b_cycle["ended_reason"] == "leg_lost"

    cfg = await db.x5_rollover_config.find_one({"user_id": USER})
    assert cfg["enabled"] is False
    assert cfg["current_cycle_id"] is None


@_skip_no_mock
def test_active_cycle_loss_ends_and_disables():
    _run(_case_active_cycle_loss_ends_and_disables())
