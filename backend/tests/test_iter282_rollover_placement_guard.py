"""Iter 282 — Atomic per-day placement claim for X5 / T20.

Verifies that two parallel workers cannot both place a bet for the
same (user, cycle, date), and that a worker that dies mid-placement
leaves the day in a state that refuses auto-retry until an operator
reviews it.

Scenarios (per the task):
  1. Concurrent workers — exactly one claim wins; the other refuses
     with ``already_placing``.
  2. Interrupted worker (stale ``placing``) is reaped to
     ``needs_review`` and subsequent claims refuse.
  3. A ``needs_review`` day never re-opens for placement automatically.
  4. A clean ``skipped`` day CAN be re-claimed (same tick retry).
  5. ``finalize_placement`` CAS-protects against a reaper race:
     if the reaper flips the doc while the worker is still clicking,
     ``finalize_placement`` returns False and the worker must bail.
  6. Unique index enforces (user, cycle, date) uniqueness at the
     Mongo layer (defence-in-depth against the compound-CAS logic).
  7. ``heartbeat_placement`` keeps a long-running healthy placement
     alive past the staleness window.
"""
from __future__ import annotations

import asyncio
from datetime import datetime, timezone, timedelta
from typing import List

import pytest

try:
    from mongomock_motor import AsyncMongoMockClient
    _HAS_MOCK = True
except ImportError:
    _HAS_MOCK = False


def _run(coro):
    return asyncio.new_event_loop().run_until_complete(coro)


DAYS_COL = "x5_rollover_days"  # schema is the same for t20 collection

PLAN_BASE = {
    "day_id": "day-xxx",
    "legs": [], "stake": 10.0,
    "min_odds": 1.5, "max_odds": 10.0,
}


async def _fresh_db(name: str):
    db = AsyncMongoMockClient()[name]
    from rollover_placement_guard import ensure_day_unique_index
    await ensure_day_unique_index(db, DAYS_COL)
    return db


# ─── 1. Concurrent workers ──────────────────────────────────────────

async def _concurrent_scenario():
    from rollover_placement_guard import claim_day_for_placement

    db = await _fresh_db("iter282_concurrent")
    # Two coroutines racing for the same (user, cycle, date).
    claims = await asyncio.gather(
        claim_day_for_placement(
            db, days_col=DAYS_COL,
            user_id="u1", cycle_id="c1", date_str="2026-11-20",
            planning_doc=PLAN_BASE,
        ),
        claim_day_for_placement(
            db, days_col=DAYS_COL,
            user_id="u1", cycle_id="c1", date_str="2026-11-20",
            planning_doc=PLAN_BASE,
        ),
        return_exceptions=False,
    )
    oks = [c for c in claims if c["ok"]]
    fails = [c for c in claims if not c["ok"]]
    assert len(oks) == 1, f"expected 1 winner, got {len(oks)}"
    assert len(fails) == 1
    assert fails[0]["reason"] == "already_placing"
    # And the DB has exactly one row.
    n = await db[DAYS_COL].count_documents({"user_id": "u1"})
    assert n == 1


def test_concurrent_workers_only_one_claims():
    if not _HAS_MOCK: pytest.skip("mongomock_motor not installed")
    _run(_concurrent_scenario())


# ─── 2. Interrupted worker → reaped → needs_review ─────────────────

async def _interrupted_scenario():
    from rollover_placement_guard import (
        claim_day_for_placement, reap_stale_placings, DEFAULT_PLACING_STALENESS_S,
    )

    db = await _fresh_db("iter282_interrupted")
    # Worker A claims at T=0.
    now = datetime(2026, 11, 20, 12, 0, tzinfo=timezone.utc)
    r_a = await claim_day_for_placement(
        db, days_col=DAYS_COL,
        user_id="u1", cycle_id="c1", date_str="2026-11-20",
        planning_doc=PLAN_BASE, now=now,
    )
    assert r_a["ok"] is True

    # Worker A "dies" — we never call finalize_placement.

    # Next tick, 10 s later → reaper runs → nothing yet (not stale).
    tick1 = now + timedelta(seconds=10)
    flipped = await reap_stale_placings(db, DAYS_COL, now=tick1)
    assert flipped == 0, "healthy placement must not be reaped"

    # Fast-forward past the staleness window.
    tick2 = now + timedelta(seconds=DEFAULT_PLACING_STALENESS_S + 30)
    flipped = await reap_stale_placings(db, DAYS_COL, now=tick2)
    assert flipped == 1, "stuck placing must flip to needs_review"

    doc = await db[DAYS_COL].find_one({"user_id": "u1"})
    assert doc["state"] == "needs_review"
    assert doc["needs_review_reason"] == "interrupted_worker"

    # Worker B tries to claim on the next tick — must refuse.
    r_b = await claim_day_for_placement(
        db, days_col=DAYS_COL,
        user_id="u1", cycle_id="c1", date_str="2026-11-20",
        planning_doc=PLAN_BASE, now=tick2 + timedelta(seconds=1),
    )
    assert r_b["ok"] is False
    assert r_b["reason"] == "needs_review"

    # And the DB STILL has only one row — no duplicate attempt.
    n = await db[DAYS_COL].count_documents({"user_id": "u1"})
    assert n == 1


def test_interrupted_worker_reaped_and_refuses_retry():
    if not _HAS_MOCK: pytest.skip("mongomock_motor not installed")
    _run(_interrupted_scenario())


# ─── 3. needs_review never auto-opens ──────────────────────────────

async def _needs_review_sticky_scenario():
    from rollover_placement_guard import claim_day_for_placement

    db = await _fresh_db("iter282_review_sticky")
    # Seed a needs_review doc directly.
    await db[DAYS_COL].insert_one({
        "user_id": "u1", "cycle_id": "c1", "date": "2026-11-20",
        "state": "needs_review",
        "needs_review_at": "2026-11-20T10:00:00+00:00",
        "needs_review_reason": "interrupted_worker",
    })
    for _ in range(3):  # three re-attempts
        r = await claim_day_for_placement(
            db, days_col=DAYS_COL,
            user_id="u1", cycle_id="c1", date_str="2026-11-20",
            planning_doc=PLAN_BASE,
        )
        assert r["ok"] is False
        assert r["reason"] == "needs_review"
    # Still exactly one row; still needs_review.
    n = await db[DAYS_COL].count_documents({"user_id": "u1"})
    assert n == 1


def test_needs_review_blocks_auto_retry():
    if not _HAS_MOCK: pytest.skip("mongomock_motor not installed")
    _run(_needs_review_sticky_scenario())


# ─── 4. skipped is re-entrant ──────────────────────────────────────

async def _skipped_reclaim_scenario():
    from rollover_placement_guard import claim_day_for_placement, finalize_placement

    db = await _fresh_db("iter282_skipped")
    # Fresh claim.
    r_a = await claim_day_for_placement(
        db, days_col=DAYS_COL,
        user_id="u1", cycle_id="c1", date_str="2026-11-20",
        planning_doc=PLAN_BASE,
    )
    assert r_a["ok"] is True
    # Finalize as skipped.
    ok = await finalize_placement(
        db, days_col=DAYS_COL, token=r_a["token"],
        new_state="skipped",
        set_fields={"skip_reason": "no_candidates", "message": "no legs today"},
    )
    assert ok is True
    # Second claim on the same day — allowed (skipped is re-entrant).
    r_b = await claim_day_for_placement(
        db, days_col=DAYS_COL,
        user_id="u1", cycle_id="c1", date_str="2026-11-20",
        planning_doc=PLAN_BASE,
    )
    assert r_b["ok"] is True
    assert r_b["token"] != r_a["token"]


def test_skipped_day_is_re_claimable():
    if not _HAS_MOCK: pytest.skip("mongomock_motor not installed")
    _run(_skipped_reclaim_scenario())


# ─── 5. Reaper race protection on finalize_placement ────────────────

async def _finalize_race_scenario():
    from rollover_placement_guard import (
        claim_day_for_placement, reap_stale_placings,
        finalize_placement, DEFAULT_PLACING_STALENESS_S,
    )

    db = await _fresh_db("iter282_finalize_race")
    now = datetime(2026, 11, 20, 12, 0, tzinfo=timezone.utc)
    r_a = await claim_day_for_placement(
        db, days_col=DAYS_COL,
        user_id="u1", cycle_id="c1", date_str="2026-11-20",
        planning_doc=PLAN_BASE, now=now,
    )
    assert r_a["ok"] is True
    # Simulate: reaper fires while the worker is still clicking because
    # the Betway session hung and the staleness window elapsed.
    stale_t = now + timedelta(seconds=DEFAULT_PLACING_STALENESS_S + 1)
    flipped = await reap_stale_placings(db, DAYS_COL, now=stale_t)
    assert flipped == 1
    # Worker finally comes back to record a "placed" — must FAIL the CAS.
    ok = await finalize_placement(
        db, days_col=DAYS_COL, token=r_a["token"],
        new_state="placed",
        set_fields={"bet_id": "BW-123", "message": "placed late"},
    )
    assert ok is False, "finalize must not clobber a reviewed doc"
    # Doc is still needs_review.
    doc = await db[DAYS_COL].find_one({"user_id": "u1"})
    assert doc["state"] == "needs_review"
    assert doc.get("bet_id") is None


def test_finalize_cas_protects_against_reaper_race():
    if not _HAS_MOCK: pytest.skip("mongomock_motor not installed")
    _run(_finalize_race_scenario())


# ─── 6. Defence-in-depth: unique index enforced ─────────────────────

async def _unique_index_scenario():
    from rollover_placement_guard import ensure_day_unique_index

    db = AsyncMongoMockClient()["iter282_unique_idx"]
    await ensure_day_unique_index(db, DAYS_COL)
    await db[DAYS_COL].insert_one({
        "user_id": "u1", "cycle_id": "c1", "date": "2026-11-20",
        "state": "placed",
    })
    with pytest.raises(Exception) as exc:
        await db[DAYS_COL].insert_one({
            "user_id": "u1", "cycle_id": "c1", "date": "2026-11-20",
            "state": "placing",
        })
    assert "duplicate" in str(exc.value).lower() or "E11000" in str(exc.value)


def test_unique_day_index_enforced_at_db_layer():
    if not _HAS_MOCK: pytest.skip("mongomock_motor not installed")
    _run(_unique_index_scenario())


# ─── 7. Heartbeat prevents reap of a healthy long run ───────────────

async def _heartbeat_scenario():
    from rollover_placement_guard import (
        claim_day_for_placement, heartbeat_placement, reap_stale_placings,
        DEFAULT_PLACING_STALENESS_S,
    )

    db = await _fresh_db("iter282_heartbeat")
    now = datetime(2026, 11, 20, 12, 0, tzinfo=timezone.utc)
    r_a = await claim_day_for_placement(
        db, days_col=DAYS_COL,
        user_id="u1", cycle_id="c1", date_str="2026-11-20",
        planning_doc=PLAN_BASE, now=now,
    )
    assert r_a["ok"] is True
    # Healthy worker heartbeats periodically.
    half = DEFAULT_PLACING_STALENESS_S // 2
    for i in range(1, 5):
        t_hb = now + timedelta(seconds=half * i)
        assert await heartbeat_placement(
            db, days_col=DAYS_COL, token=r_a["token"], now=t_hb,
        )
        # Reaper runs right after; the last heartbeat is fresh, so no flip.
        flipped = await reap_stale_placings(
            db, DAYS_COL, now=t_hb + timedelta(seconds=10),
        )
        assert flipped == 0, f"reaped a healthy heartbeating worker at i={i}"

    doc = await db[DAYS_COL].find_one({"user_id": "u1"})
    assert doc["state"] == "placing"


def test_heartbeat_prevents_reap_of_healthy_long_placement():
    if not _HAS_MOCK: pytest.skip("mongomock_motor not installed")
    _run(_heartbeat_scenario())
