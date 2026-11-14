"""Iter 285 — T20 settlement in its own collections.

Mirrors the iter-284 X5 cycle-isolation guarantees, but against the
T20 collections (``t20_rollover_days`` / ``t20_rollover_cycles`` /
``t20_rollover_config``).

Scenarios:
  1. Active cycle WIN rolls `current_stake` forward on config; cycle's
     `net_pnl` increases.
  2. Active cycle LOSS flips cycle to `ended/leg_lost` and disables
     config.
  3. Repeated settlement is a no-op (idempotent): day stays `settled`,
     config stake not re-applied, cycle `net_pnl` not re-incremented.
  4. Late WIN from an ENDED cycle A does NOT touch a newer active
     cycle B's stake; A's cycle `net_pnl` is still booked, A's day
     becomes `settled`.
  5. Late LOSS from an ENDED cycle A (user_stop) preserves A's
     `ended_reason`, leaves B active and config enabled.
  6. Pending day (undecided legs) stays `placed` and does NOT touch
     any cycle/config.
  7. X5 and T20 collections are isolated: settling T20 does not read
     or write `x5_rollover_*`.
"""
from __future__ import annotations

import asyncio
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


USER = "u-t20-iso"
CYCLE_A = "t20c_A"
CYCLE_B = "t20c_B"


async def _seed_result(db, match_id: str, fixture_id: int,
                       market: str, pick: str, outcome: bool) -> None:
    await db.matches.insert_one({"id": match_id, "fixture_id": fixture_id})
    await db.prediction_results.insert_one({
        "fixture_id": fixture_id,
        "results": [{"market_type": market, "prediction": pick, "outcome": outcome}],
    })


def _leg(match_id: str, market: str = "DC", pick: str = "1X") -> Dict[str, Any]:
    return {"match_id": match_id, "market_label": market, "pick": pick}


def _day(cycle_id: str, date: str, legs: List[Dict[str, Any]],
         *, stake: float = 10.0, combined: float = 2.0,
         state: str = "placed") -> Dict[str, Any]:
    return {
        "user_id": USER,
        "cycle_id": cycle_id,
        "date": date,
        "day_id": f"t20day-{cycle_id}-{date}",
        "state": state,
        "stake": float(stake),
        "combined_live_odds": float(combined),
        "legs": legs,
    }


# ── 1) Active cycle WIN rolls stake ────────────────────────────────

async def _case_active_win_rolls_stake():
    from t20_rollover_settler import settle_t20_days

    db = AsyncMongoMockClient()["iter285_active_win"]
    await _seed_result(db, "m1", 6001, "DC", "1X", True)
    await _seed_result(db, "m2", 6002, "DC", "1X", True)

    await db.t20_rollover_cycles.insert_one({
        "cycle_id": CYCLE_B, "user_id": USER, "status": "active",
        "starting_stake": 10.0, "net_pnl": 0.0,
        "ended_at": None, "ended_reason": None,
    })
    await db.t20_rollover_config.insert_one({
        "user_id": USER, "enabled": True,
        "current_cycle_id": CYCLE_B, "current_stake": 10.0,
    })
    await db.t20_rollover_days.insert_one(
        _day(CYCLE_B, "2026-02-03", [_leg("m1"), _leg("m2")],
             stake=10.0, combined=2.5)
    )

    summary = await settle_t20_days(db)
    assert summary["settled_won"] == 1
    assert summary["settled_lost"] == 0

    day = await db.t20_rollover_days.find_one({"cycle_id": CYCLE_B})
    assert day["state"] == "settled"
    assert day["outcome"] == "all_win"
    assert abs(day["actual_return"] - 25.0) < 1e-6

    cyc = await db.t20_rollover_cycles.find_one({"cycle_id": CYCLE_B})
    assert cyc["status"] == "active"
    assert abs(cyc["net_pnl"] - 15.0) < 1e-6

    cfg = await db.t20_rollover_config.find_one({"user_id": USER})
    assert cfg["current_stake"] == 25.0
    assert cfg["enabled"] is True


@_skip_no_mock
def test_active_win_rolls_stake():
    _run(_case_active_win_rolls_stake())


# ── 2) Active cycle LOSS ends cycle + disables config ──────────────

async def _case_active_loss_ends_and_disables():
    from t20_rollover_settler import settle_t20_days

    db = AsyncMongoMockClient()["iter285_active_loss"]
    await _seed_result(db, "m1", 7001, "DC", "1X", True)
    await _seed_result(db, "m2", 7002, "DC", "1X", False)

    await db.t20_rollover_cycles.insert_one({
        "cycle_id": CYCLE_B, "user_id": USER, "status": "active",
        "starting_stake": 10.0, "net_pnl": 0.0,
        "ended_at": None, "ended_reason": None,
    })
    await db.t20_rollover_config.insert_one({
        "user_id": USER, "enabled": True,
        "current_cycle_id": CYCLE_B, "current_stake": 10.0,
    })
    await db.t20_rollover_days.insert_one(
        _day(CYCLE_B, "2026-02-03", [_leg("m1"), _leg("m2")],
             stake=10.0, combined=2.5)
    )

    summary = await settle_t20_days(db)
    assert summary["settled_lost"] == 1

    cyc = await db.t20_rollover_cycles.find_one({"cycle_id": CYCLE_B})
    assert cyc["status"] == "ended"
    assert cyc["ended_reason"] == "leg_lost"

    cfg = await db.t20_rollover_config.find_one({"user_id": USER})
    assert cfg["enabled"] is False
    assert cfg["current_cycle_id"] is None


@_skip_no_mock
def test_active_loss_ends_and_disables():
    _run(_case_active_loss_ends_and_disables())


# ── 3) Repeated settlement is idempotent ───────────────────────────

async def _case_repeated_settlement_is_idempotent():
    from t20_rollover_settler import settle_t20_days

    db = AsyncMongoMockClient()["iter285_idempotent"]
    await _seed_result(db, "m1", 8001, "DC", "1X", True)
    await _seed_result(db, "m2", 8002, "DC", "1X", True)

    await db.t20_rollover_cycles.insert_one({
        "cycle_id": CYCLE_B, "user_id": USER, "status": "active",
        "starting_stake": 10.0, "net_pnl": 0.0,
        "ended_at": None, "ended_reason": None,
    })
    await db.t20_rollover_config.insert_one({
        "user_id": USER, "enabled": True,
        "current_cycle_id": CYCLE_B, "current_stake": 10.0,
    })
    await db.t20_rollover_days.insert_one(
        _day(CYCLE_B, "2026-02-03", [_leg("m1"), _leg("m2")],
             stake=10.0, combined=2.5)
    )

    # First sweep settles.
    s1 = await settle_t20_days(db)
    # Second sweep: nothing is in `placed` anymore, so it's a no-op.
    s2 = await settle_t20_days(db)
    # Third sweep: still no-op.
    s3 = await settle_t20_days(db)

    assert s1["settled_won"] == 1
    assert s2 == {"scanned": 0, "settled_won": 0, "settled_lost": 0, "pending": 0}
    assert s3 == {"scanned": 0, "settled_won": 0, "settled_lost": 0, "pending": 0}

    # Stake was rolled ONCE (not 25 → 62.5 → 156.25).
    cfg = await db.t20_rollover_config.find_one({"user_id": USER})
    assert cfg["current_stake"] == 25.0

    # net_pnl was incremented ONCE.
    cyc = await db.t20_rollover_cycles.find_one({"cycle_id": CYCLE_B})
    assert abs(cyc["net_pnl"] - 15.0) < 1e-6


@_skip_no_mock
def test_repeated_settlement_is_idempotent():
    _run(_case_repeated_settlement_is_idempotent())


# ── 4) Late WIN from ended cycle A does NOT touch new cycle B ──────

async def _case_late_win_from_ended_cycle():
    from t20_rollover_settler import settle_t20_days

    db = AsyncMongoMockClient()["iter285_late_win"]
    await _seed_result(db, "m1", 9001, "DC", "1X", True)
    await _seed_result(db, "m2", 9002, "DC", "1X", True)

    # Cycle A: user stopped it.
    await db.t20_rollover_cycles.insert_one({
        "cycle_id": CYCLE_A, "user_id": USER, "status": "ended",
        "starting_stake": 10.0, "net_pnl": 0.0,
        "ended_at": "2026-02-02T00:00:00+00:00",
        "ended_reason": "user_stop",
    })
    # Cycle B: new active cycle at $10.
    await db.t20_rollover_cycles.insert_one({
        "cycle_id": CYCLE_B, "user_id": USER, "status": "active",
        "starting_stake": 10.0, "net_pnl": 0.0,
        "ended_at": None, "ended_reason": None,
    })
    await db.t20_rollover_config.insert_one({
        "user_id": USER, "enabled": True,
        "current_cycle_id": CYCLE_B, "current_stake": 10.0,
    })
    # A's pending slip from the day the user stopped.
    await db.t20_rollover_days.insert_one(
        _day(CYCLE_A, "2026-02-01", [_leg("m1"), _leg("m2")],
             stake=10.0, combined=2.5)
    )

    await settle_t20_days(db)

    # A's day settled.
    a_day = await db.t20_rollover_days.find_one({"cycle_id": CYCLE_A})
    assert a_day["state"] == "settled"
    assert a_day["outcome"] == "all_win"

    # A's cycle still ended/user_stop, but got the pnl.
    a_cyc = await db.t20_rollover_cycles.find_one({"cycle_id": CYCLE_A})
    assert a_cyc["status"] == "ended"
    assert a_cyc["ended_reason"] == "user_stop"
    assert abs(a_cyc["net_pnl"] - 15.0) < 1e-6

    # B UNTOUCHED.
    b_cyc = await db.t20_rollover_cycles.find_one({"cycle_id": CYCLE_B})
    assert b_cyc["status"] == "active"
    assert b_cyc["net_pnl"] == 0.0

    cfg = await db.t20_rollover_config.find_one({"user_id": USER})
    assert cfg["current_cycle_id"] == CYCLE_B
    assert cfg["current_stake"] == 10.0
    assert cfg["enabled"] is True


@_skip_no_mock
def test_late_win_from_ended_cycle():
    _run(_case_late_win_from_ended_cycle())


# ── 5) Late LOSS from ended cycle A preserves history + protects B ─

async def _case_late_loss_from_ended_cycle():
    from t20_rollover_settler import settle_t20_days

    db = AsyncMongoMockClient()["iter285_late_loss"]
    await _seed_result(db, "m1", 9101, "DC", "1X", True)
    await _seed_result(db, "m2", 9102, "DC", "1X", False)

    await db.t20_rollover_cycles.insert_one({
        "cycle_id": CYCLE_A, "user_id": USER, "status": "ended",
        "starting_stake": 10.0, "net_pnl": 0.0,
        "ended_at": "2026-02-02T00:00:00+00:00",
        "ended_reason": "user_stop",
    })
    await db.t20_rollover_cycles.insert_one({
        "cycle_id": CYCLE_B, "user_id": USER, "status": "active",
        "starting_stake": 10.0, "net_pnl": 0.0,
        "ended_at": None, "ended_reason": None,
    })
    await db.t20_rollover_config.insert_one({
        "user_id": USER, "enabled": True,
        "current_cycle_id": CYCLE_B, "current_stake": 10.0,
    })
    await db.t20_rollover_days.insert_one(
        _day(CYCLE_A, "2026-02-01", [_leg("m1"), _leg("m2")],
             stake=10.0, combined=2.5)
    )

    await settle_t20_days(db)

    # A's ended_reason preserved.
    a_cyc = await db.t20_rollover_cycles.find_one({"cycle_id": CYCLE_A})
    assert a_cyc["status"] == "ended"
    assert a_cyc["ended_reason"] == "user_stop"
    assert abs(a_cyc["net_pnl"] + 10.0) < 1e-6

    # B still active, config intact.
    b_cyc = await db.t20_rollover_cycles.find_one({"cycle_id": CYCLE_B})
    assert b_cyc["status"] == "active"

    cfg = await db.t20_rollover_config.find_one({"user_id": USER})
    assert cfg["enabled"] is True
    assert cfg["current_cycle_id"] == CYCLE_B
    assert cfg["current_stake"] == 10.0


@_skip_no_mock
def test_late_loss_from_ended_cycle():
    _run(_case_late_loss_from_ended_cycle())


# ── 6) Pending day stays placed, nothing side-effected ─────────────

async def _case_pending_day_stays_placed():
    from t20_rollover_settler import settle_t20_days

    db = AsyncMongoMockClient()["iter285_pending"]
    # m1 has an outcome, m2 does NOT → not fully decided.
    await _seed_result(db, "m1", 9201, "DC", "1X", True)
    # Note: m2 has no matches/prediction_results entry at all.

    await db.t20_rollover_cycles.insert_one({
        "cycle_id": CYCLE_B, "user_id": USER, "status": "active",
        "starting_stake": 10.0, "net_pnl": 0.0,
        "ended_at": None, "ended_reason": None,
    })
    await db.t20_rollover_config.insert_one({
        "user_id": USER, "enabled": True,
        "current_cycle_id": CYCLE_B, "current_stake": 10.0,
    })
    await db.t20_rollover_days.insert_one(
        _day(CYCLE_B, "2026-02-03", [_leg("m1"), _leg("m2")],
             stake=10.0, combined=2.5)
    )

    summary = await settle_t20_days(db)
    assert summary["pending"] == 1
    assert summary["settled_won"] == 0
    assert summary["settled_lost"] == 0

    day = await db.t20_rollover_days.find_one({"cycle_id": CYCLE_B})
    assert day["state"] == "placed"
    assert "outcome" not in day

    cfg = await db.t20_rollover_config.find_one({"user_id": USER})
    assert cfg["current_stake"] == 10.0
    assert cfg["enabled"] is True


@_skip_no_mock
def test_pending_day_stays_placed():
    _run(_case_pending_day_stays_placed())


# ── 7) T20 settler does NOT touch X5 collections ───────────────────

async def _case_t20_settler_isolated_from_x5():
    from t20_rollover_settler import settle_t20_days

    db = AsyncMongoMockClient()["iter285_isolation"]
    await _seed_result(db, "m1", 9301, "DC", "1X", True)
    await _seed_result(db, "m2", 9302, "DC", "1X", True)

    # X5 artefacts for the SAME user.
    await db.x5_rollover_cycles.insert_one({
        "cycle_id": "x5c_IGNORED", "user_id": USER, "status": "active",
        "starting_stake": 50.0, "net_pnl": 0.0,
    })
    await db.x5_rollover_config.insert_one({
        "user_id": USER, "enabled": True,
        "current_cycle_id": "x5c_IGNORED", "current_stake": 50.0,
    })

    # T20 artefacts.
    await db.t20_rollover_cycles.insert_one({
        "cycle_id": CYCLE_B, "user_id": USER, "status": "active",
        "starting_stake": 10.0, "net_pnl": 0.0,
    })
    await db.t20_rollover_config.insert_one({
        "user_id": USER, "enabled": True,
        "current_cycle_id": CYCLE_B, "current_stake": 10.0,
    })
    await db.t20_rollover_days.insert_one(
        _day(CYCLE_B, "2026-02-03", [_leg("m1"), _leg("m2")],
             stake=10.0, combined=2.5)
    )

    await settle_t20_days(db)

    # X5 side is UNTOUCHED.
    x5_cfg = await db.x5_rollover_config.find_one({"user_id": USER})
    assert x5_cfg["current_stake"] == 50.0
    assert x5_cfg["enabled"] is True
    assert x5_cfg["current_cycle_id"] == "x5c_IGNORED"

    x5_cyc = await db.x5_rollover_cycles.find_one({"cycle_id": "x5c_IGNORED"})
    assert x5_cyc["status"] == "active"
    assert x5_cyc["net_pnl"] == 0.0

    # T20 side DID settle.
    t20_cfg = await db.t20_rollover_config.find_one({"user_id": USER})
    assert t20_cfg["current_stake"] == 25.0


@_skip_no_mock
def test_t20_settler_isolated_from_x5():
    _run(_case_t20_settler_isolated_from_x5())
