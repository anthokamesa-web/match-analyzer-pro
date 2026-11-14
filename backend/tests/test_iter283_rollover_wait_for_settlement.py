"""Iter 283 — "Wait for settlement" rollover gate.

X5 and T20 must refuse to place today's slip while any prior day in
the same cycle is still unresolved (``placed`` with legs not yet
all-decided, or ``needs_review``).  Prior days that are
``settled``, ``skipped`` or ``expired`` do NOT block.

Scenarios covered:
  1. No prior slip at all — gate passes (OK to place).
  2. Prior slip PENDING (``placed``, not yet settled) — gate blocks.
  3. Prior slip WON (``settled`` / ``outcome=all_win``) — gate passes.
  4. Prior slip LOST (``settled`` / ``outcome=lost``) — gate passes.
  5. Prior slip NEEDS_REVIEW — gate blocks, reason surfaced.
  6. Prior slip SKIPPED — gate passes.
  7. Gate is cycle-scoped — a pending slip in a DIFFERENT cycle for
     the same user does NOT block today's cycle.
  8. Gate is date-scoped — TODAY's own ``placed`` doc does NOT block
     itself (we're asking "has any PRIOR day resolved yet?").
"""
from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from typing import Any, Dict

import pytest

try:
    from mongomock_motor import AsyncMongoMockClient
    _HAS_MOCK = True
except ImportError:
    _HAS_MOCK = False


def _run(coro):
    return asyncio.new_event_loop().run_until_complete(coro)


DAYS_COL = "x5_rollover_days"


async def _fresh_db(name: str):
    db = AsyncMongoMockClient()[name]
    from rollover_placement_guard import ensure_day_unique_index
    await ensure_day_unique_index(db, DAYS_COL)
    return db


def _day(date: str, state: str, extras: Dict[str, Any] = None) -> Dict[str, Any]:
    return {
        "user_id": "u1", "cycle_id": "c1", "date": date,
        "state": state, "day_id": f"day-{date}", **(extras or {}),
    }


# ── 1. No prior slip — passes ───────────────────────────────────────

async def _case_no_prior():
    from rollover_placement_guard import find_unsettled_prior_slip
    db = await _fresh_db("iter283_no_prior")
    blocker = await find_unsettled_prior_slip(
        db, days_col=DAYS_COL, user_id="u1", cycle_id="c1",
        date_str="2026-11-20",
    )
    assert blocker is None


def test_no_prior_slip_does_not_block():
    if not _HAS_MOCK: pytest.skip("mongomock_motor not installed")
    _run(_case_no_prior())


# ── 2. Prior PENDING (placed, not settled) — blocks ─────────────────

async def _case_prior_pending():
    from rollover_placement_guard import find_unsettled_prior_slip
    db = await _fresh_db("iter283_pending")
    await db[DAYS_COL].insert_one(_day("2026-11-19", "placed",
                                        {"bet_id": "BW-19", "stake": 10.0}))
    blocker = await find_unsettled_prior_slip(
        db, days_col=DAYS_COL, user_id="u1", cycle_id="c1",
        date_str="2026-11-20",
    )
    assert blocker is not None
    assert blocker["date"] == "2026-11-19"
    assert blocker["state"] == "placed"


def test_prior_pending_slip_blocks_next_day():
    if not _HAS_MOCK: pytest.skip("mongomock_motor not installed")
    _run(_case_prior_pending())


# ── 3. Prior WON (settled / all_win) — passes ──────────────────────

async def _case_prior_won():
    from rollover_placement_guard import find_unsettled_prior_slip
    db = await _fresh_db("iter283_won")
    await db[DAYS_COL].insert_one(_day("2026-11-19", "settled",
                                        {"outcome": "all_win",
                                         "actual_return": 45.5}))
    blocker = await find_unsettled_prior_slip(
        db, days_col=DAYS_COL, user_id="u1", cycle_id="c1",
        date_str="2026-11-20",
    )
    assert blocker is None


def test_prior_won_slip_does_not_block():
    if not _HAS_MOCK: pytest.skip("mongomock_motor not installed")
    _run(_case_prior_won())


# ── 4. Prior LOST (settled / lost) — passes ────────────────────────

async def _case_prior_lost():
    from rollover_placement_guard import find_unsettled_prior_slip
    db = await _fresh_db("iter283_lost")
    await db[DAYS_COL].insert_one(_day("2026-11-19", "settled",
                                        {"outcome": "lost",
                                         "actual_return": 0.0}))
    blocker = await find_unsettled_prior_slip(
        db, days_col=DAYS_COL, user_id="u1", cycle_id="c1",
        date_str="2026-11-20",
    )
    assert blocker is None


def test_prior_lost_slip_does_not_block():
    if not _HAS_MOCK: pytest.skip("mongomock_motor not installed")
    _run(_case_prior_lost())


# ── 5. Prior NEEDS_REVIEW — blocks and surfaces the reason ─────────

async def _case_prior_needs_review():
    from rollover_placement_guard import find_unsettled_prior_slip
    db = await _fresh_db("iter283_review")
    await db[DAYS_COL].insert_one(_day("2026-11-19", "needs_review",
                                        {"needs_review_reason": "interrupted_worker",
                                         "needs_review_at": "2026-11-19T20:00:00+00:00"}))
    blocker = await find_unsettled_prior_slip(
        db, days_col=DAYS_COL, user_id="u1", cycle_id="c1",
        date_str="2026-11-20",
    )
    assert blocker is not None
    assert blocker["date"] == "2026-11-19"
    assert blocker["state"] == "needs_review"
    assert blocker.get("needs_review_reason") == "interrupted_worker"


def test_prior_needs_review_blocks_next_day():
    if not _HAS_MOCK: pytest.skip("mongomock_motor not installed")
    _run(_case_prior_needs_review())


# ── 6. Prior SKIPPED — passes ───────────────────────────────────────

async def _case_prior_skipped():
    from rollover_placement_guard import find_unsettled_prior_slip
    db = await _fresh_db("iter283_skipped")
    await db[DAYS_COL].insert_one(_day("2026-11-19", "skipped",
                                        {"skip_reason": "odds_below_band"}))
    blocker = await find_unsettled_prior_slip(
        db, days_col=DAYS_COL, user_id="u1", cycle_id="c1",
        date_str="2026-11-20",
    )
    assert blocker is None


def test_prior_skipped_slip_does_not_block():
    if not _HAS_MOCK: pytest.skip("mongomock_motor not installed")
    _run(_case_prior_skipped())


# ── 7. Cycle-scoped — other cycles don't matter ────────────────────

async def _case_other_cycle_pending():
    from rollover_placement_guard import find_unsettled_prior_slip
    db = await _fresh_db("iter283_other_cycle")
    # Pending slip in a DIFFERENT cycle for the same user.
    await db[DAYS_COL].insert_one({
        "user_id": "u1", "cycle_id": "c-OTHER", "date": "2026-11-19",
        "state": "placed", "day_id": "day-other",
    })
    blocker = await find_unsettled_prior_slip(
        db, days_col=DAYS_COL, user_id="u1", cycle_id="c1",
        date_str="2026-11-20",
    )
    assert blocker is None, "a pending slip in a DIFFERENT cycle must not block"


def test_other_cycle_pending_slip_does_not_block():
    if not _HAS_MOCK: pytest.skip("mongomock_motor not installed")
    _run(_case_other_cycle_pending())


# ── 8. Date-scoped — today's own placed doc doesn't block itself ───

async def _case_today_self_placed():
    from rollover_placement_guard import find_unsettled_prior_slip
    db = await _fresh_db("iter283_today_self")
    await db[DAYS_COL].insert_one(_day("2026-11-20", "placed",
                                        {"bet_id": "BW-today"}))
    blocker = await find_unsettled_prior_slip(
        db, days_col=DAYS_COL, user_id="u1", cycle_id="c1",
        date_str="2026-11-20",
    )
    assert blocker is None, "today's own placed doc must not count as a prior"


def test_today_self_placed_does_not_block():
    if not _HAS_MOCK: pytest.skip("mongomock_motor not installed")
    _run(_case_today_self_placed())


# ── 9. Earliest pending wins (deterministic ordering) ──────────────

async def _case_earliest_blocker():
    from rollover_placement_guard import find_unsettled_prior_slip
    db = await _fresh_db("iter283_earliest")
    await db[DAYS_COL].insert_one(_day("2026-11-18", "placed",
                                        {"bet_id": "BW-18"}))
    await db[DAYS_COL].insert_one(_day("2026-11-19", "needs_review"))
    blocker = await find_unsettled_prior_slip(
        db, days_col=DAYS_COL, user_id="u1", cycle_id="c1",
        date_str="2026-11-20",
    )
    assert blocker is not None
    # Oldest unresolved slip should be surfaced first so the operator
    # resolves them in order.
    assert blocker["date"] == "2026-11-18"


def test_earliest_unresolved_blocker_surfaced_first():
    if not _HAS_MOCK: pytest.skip("mongomock_motor not installed")
    _run(_case_earliest_blocker())
