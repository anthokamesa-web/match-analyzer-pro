"""
test_rerun_needs_review.py — "a re-run that may have placed a bet
ends in needs_review, never FAILED".

Guards the single most important safety rail in the 2026-11 reliability
spec: when the Playwright worker times out or crashes AFTER the Place
Bet click, the autopilot MUST stop the user's loop (NEEDS_REVIEW)
rather than silently retry (FAILED) which would double-stake.

The test spins up a stub Mongo-backed slip in draft state, monkey-
patches ``betway_automation.run_betway_parlay`` to return a
``no_confirmation`` result (which ``bet_may_have_been_placed()``
interprets as "possibly placed"), and invokes the shared worker.

Expected post-conditions
------------------------
* slip.state == 'needs_review'
* slip.timeline ends with a needs_review entry
* slip.message mentions Betway + "check My Bets"
* slip was NOT marked PLACED (no false success)
"""
from __future__ import annotations

import asyncio
import os
import sys
import uuid
from datetime import datetime, timezone

import pytest
import pytest_asyncio

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from motor.motor_asyncio import AsyncIOMotorClient  # noqa: E402

import distributed_lock  # noqa: E402
import placement_lock  # noqa: E402


def _iso_now() -> str:
    return datetime.now(timezone.utc).isoformat()


async def _seed_slip(db, user_id: str) -> str:
    """Insert a minimal auto_parlay_slips doc + stub betway_accounts so
    the worker reaches the Playwright call we are intercepting."""
    slip_id = f"__nrtest__{uuid.uuid4().hex[:8]}"
    now = _iso_now()
    await db.auto_parlay_slips.insert_one({
        "id": slip_id,
        "user_id": user_id,
        "state": "queued",
        "timeline": [{"state": "draft", "at": now, "note": "test seed"}],
        "legs": [{
            "match_id": "stub-match-1",
            "home_team": "Home FC",
            "away_team": "Away FC",
            "league": "Stub League",
            "country": "Stubland",
            "market_label": "Match Result",
            "pick": "Home",
            "odds": 2.0,
        }],
        "selections": [{
            "home_team": "Home FC",
            "away_team": "Away FC",
            "league": "Stub League",
            "market": "match_result",
            "pick": "home",
            "odds": 2.0,
        }],
        "stake": 10.0,
        "combined_odds": 2.0,
        "slip_confidence_pct": 50.0,
        "guard_reasons": [],
        "betway_bet_id": None,
        "settlement": None,
        "created_at": now,
        "updated_at": now,
        "placed_at": None,
        "note": "rerun needs_review test",
        "require_all_legs": True,
    })
    # Minimal encrypted account — the test stub never actually logs in.
    try:
        from security_utils import encrypt_pair
        enc_u, enc_p = encrypt_pair("stub-user", "stub-pass")
    except Exception:
        enc_u, enc_p = "stub-user", "stub-pass"
    await db.betway_accounts.update_one(
        {"user_id": user_id},
        {"$set": {
            "user_id": user_id,
            "enc_username": enc_u,
            "enc_password": enc_p,
            "betway_url": "https://betway.example/test",
        }},
        upsert=True,
    )
    return slip_id


@pytest_asyncio.fixture
async def db():
    client = AsyncIOMotorClient(os.environ["MONGO_URL"])
    d = client[os.environ.get("DB_NAME", "test_db")]
    distributed_lock.attach_db(d)
    yield d
    # Scrub
    await d.auto_parlay_slips.delete_many({"id": {"$regex": "^__nrtest__"}})
    await d.betway_accounts.delete_many({"user_id": {"$regex": "^__nrtest_user__"}})
    await d.locks.delete_many({"_id": {"$regex": "^__dltest__"}})
    client.close()


@pytest.mark.asyncio
async def test_rerun_timeout_after_click_sets_needs_review(db, monkeypatch):
    """Timeout result where stage=no_confirmation triggers NEEDS_REVIEW."""
    user_id = f"__nrtest_user__{uuid.uuid4().hex[:6]}"
    slip_id = await _seed_slip(db, user_id)

    # Monkeypatch the Playwright entry point so no real browser runs.
    async def fake_run_betway_parlay(**kw):  # noqa: D401
        return {
            "success": False,
            "stage": "no_confirmation",
            "message": "clicked Place Bet but no confirmation panel appeared",
            "skipped_selections": [],
        }

    import betway_automation
    monkeypatch.setattr(
        betway_automation, "run_betway_parlay", fake_run_betway_parlay,
    )

    # Also neuter the balance capture — it would try to talk to Betway.
    import balance_capture
    async def _noop(*a, **k):  # noqa: D401
        return None
    monkeypatch.setattr(balance_capture, "capture_balance_from_result", _noop)

    from routes.auto_parlay_routes import _parlay_worker
    await _parlay_worker(db, slip_id, user_id)

    final = await db.auto_parlay_slips.find_one({"id": slip_id}, {"_id": 0})
    assert final is not None
    assert final["state"] == "needs_review", (
        f"expected needs_review, got {final['state']} "
        f"(timeline: {final.get('timeline')!r})"
    )
    last_tl = final["timeline"][-1]
    assert last_tl["state"] == "needs_review"
    assert "may have" in (final.get("message") or "").lower()
    # Still has the betway stage recorded so operators can diagnose.
    assert final.get("stage") == "no_confirmation"


@pytest.mark.asyncio
async def test_rerun_clean_crash_still_marks_failed(db, monkeypatch):
    """A clean crash with stage=place_bet + 'could not click' message
    is NOT may_have_placed → ordinary FAILED path."""
    user_id = f"__nrtest_user__{uuid.uuid4().hex[:6]}"
    slip_id = await _seed_slip(db, user_id)

    async def fake_run_betway_parlay(**kw):
        return {
            "success": False,
            "stage": "place_bet",
            "message": "could not click the place bet button",
            "skipped_selections": [],
        }

    import betway_automation
    monkeypatch.setattr(
        betway_automation, "run_betway_parlay", fake_run_betway_parlay,
    )
    import balance_capture
    async def _noop(*a, **k): return None
    monkeypatch.setattr(balance_capture, "capture_balance_from_result", _noop)

    from routes.auto_parlay_routes import _parlay_worker
    await _parlay_worker(db, slip_id, user_id)

    final = await db.auto_parlay_slips.find_one({"id": slip_id}, {"_id": 0})
    assert final["state"] == "failed"


@pytest.mark.asyncio
async def test_rerun_blacklists_failed_leg(db, monkeypatch):
    """When Betway rejects a leg with 'match_not_found' the
    daily_leg_blacklist records the (game, market, pick) tuple so the
    next tick skips it."""
    user_id = f"__nrtest_user__{uuid.uuid4().hex[:6]}"
    slip_id = await _seed_slip(db, user_id)

    async def fake_run_betway_parlay(**kw):
        return {
            "success": False,
            "stage": "find_event",
            "message": "match_not_found: Home FC vs Away FC not on Betway",
            "skipped_selections": [{
                "home_team": "Home FC",
                "away_team": "Away FC",
                "market_label": "Match Result",
                "pick": "Home",
                "reason": "match_not_found",
            }],
        }

    import betway_automation
    monkeypatch.setattr(
        betway_automation, "run_betway_parlay", fake_run_betway_parlay,
    )
    import balance_capture
    async def _noop(*a, **k): return None
    monkeypatch.setattr(balance_capture, "capture_balance_from_result", _noop)

    from routes.auto_parlay_routes import _parlay_worker
    await _parlay_worker(db, slip_id, user_id)

    from daily_leg_blacklist import load_today_keys, _key
    keys = await load_today_keys(db, user_id)
    expected = _key("Home FC", "Away FC", "Match Result", "Home", None)
    assert expected in keys, (
        f"expected blacklist key {expected!r} in {sorted(keys)!r}"
    )
    # Clean up blacklist rows this test created.
    await db["autopilot_daily_leg_blacklist"].delete_many({"user_id": user_id})
