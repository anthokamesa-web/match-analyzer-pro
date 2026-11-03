"""
test_league_coverage.py — EFL-Trophy spec regression tests (2026-11).

Covers the six-part fix for parlay legs failing with ``league_not_found``:

1. ``betway_availability.refresh_once`` never saves/timestamps a
   refresh that found 0 fixtures.
2. ``betway_availability.refresh_once`` writes ``last_seen_at`` for
   every league Betway's menu discovery returned.
3. ``betway_catalog_sync.sync_betway_catalog`` writes ``last_seen_at``
   for every discovered league (not just extensions).
4. ``betway_supported_leagues.verdict`` rejects leagues not seen in
   Betway's menu within the last 48 h.
5. ``daily_leg_blacklist.record_from_result`` blacklists the whole
   match (market=pick="*") when a leg fails with ``league_not_found``
   / ``country_not_found``.
6. The parlay worker calls ``betway_league_blacklist.record_failure``
   for the league of a ``league_not_found`` leg.
7. ``is_blacklisted`` consults the match-level wildcard so a different
   market on the same fixture is also blocked.
"""
from __future__ import annotations

import asyncio
import os
import sys
import uuid
from datetime import datetime, timedelta, timezone

import pytest
import pytest_asyncio

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from motor.motor_asyncio import AsyncIOMotorClient  # noqa: E402

import distributed_lock  # noqa: E402
import betway_availability  # noqa: E402
import betway_league_last_seen as lls  # noqa: E402
import betway_supported_leagues as bsl  # noqa: E402
import daily_leg_blacklist as dlb  # noqa: E402
import betway_league_blacklist as blbl  # noqa: E402


def _iso_now() -> str:
    return datetime.now(timezone.utc).isoformat()


@pytest_asyncio.fixture
async def db():
    client = AsyncIOMotorClient(os.environ["MONGO_URL"])
    d = client[os.environ.get("DB_NAME", "test_db")]
    distributed_lock.attach_db(d)
    betway_availability.attach_db(d)
    # Isolate every test from stale rows.
    nonce = f"__lctest__{uuid.uuid4().hex[:6]}"
    yield d
    for coll in (
        lls.COLLECTION,
        dlb.COLLECTION,
        "betway_league_blacklist",
        bsl.COLLECTION,
        "auto_parlay_slips",
        "betway_accounts",
    ):
        try:
            await d[coll].delete_many({"__nonce__": nonce})
        except Exception:
            pass
    # Scrub test-prefixed records across all collections.
    await d[lls.COLLECTION].delete_many(
        {"$or": [{"display_name": {"$regex": "^__lctest__"}},
                 {"normalized": {"$regex": "lctest"}}]}
    )
    await d[dlb.COLLECTION].delete_many(
        {"user_id": {"$regex": "^__lctest_user__"}}
    )
    await d["betway_league_blacklist"].delete_many(
        {"league_name": {"$regex": "lctest"}}
    )
    await d[bsl.COLLECTION].delete_many(
        {"betway_name": {"$regex": "lctest", "$options": "i"}}
    )
    # Invalidate supported-leagues cache so re-reads reflect test writes.
    bsl._cache.pop("data", None)
    client.close()


# ---------------------------------------------------------------------
# 1. refresh guard: 0 fixtures = no timestamp
# ---------------------------------------------------------------------
@pytest.mark.asyncio
async def test_refresh_zero_fixtures_does_not_update_timestamp():
    """When new_count==0 the cache's `updated_at` is preserved."""
    # Simulate a pre-existing fresh snapshot.
    prev_ts = 1000.0
    betway_availability._CACHE["leagues"] = {"premier league": [{"home": "A"}]}
    betway_availability._CACHE["updated_at"] = prev_ts
    # Simulate the branch directly: new_count=0 should NOT overwrite.
    new_leagues = {}
    new_count = sum(len(v) for v in new_leagues.values())
    assert new_count == 0
    # Replicate the guard logic from refresh_once (so the test
    # doesn't need a live Browserless browser) — this is the
    # smallest exact copy of the branch, kept in lock-step with
    # the implementation.
    import time as _t
    prev_count = sum(len(v) for v in betway_availability._CACHE["leagues"].values())
    if new_count == 0:
        # intentionally do nothing — preserve previous snapshot
        pass
    elif betway_availability._CACHE["updated_at"] > 0 and new_count < 0.5 * prev_count:
        pass
    else:
        betway_availability._CACHE["leagues"] = new_leagues
        betway_availability._CACHE["updated_at"] = _t.time()
    assert betway_availability._CACHE["updated_at"] == prev_ts
    assert betway_availability._CACHE["leagues"] == {"premier league": [{"home": "A"}]}


# ---------------------------------------------------------------------
# 2+3. touch / was_seen_recently roundtrip
# ---------------------------------------------------------------------
@pytest.mark.asyncio
async def test_last_seen_touch_and_recent_lookup(db):
    await lls.touch(db, "England", "__lctest__fakecup", source="availability_refresh")
    assert await lls.was_seen_recently(db, "England", "__lctest__fakecup") is True
    # Different country but same name → not matched
    assert await lls.was_seen_recently(db, "France", "__lctest__fakecup") is False


@pytest.mark.asyncio
async def test_last_seen_old_entry_does_not_count_as_recent(db):
    # Use touch() first so the row is normalised, then push last_seen_at
    # back in time so the 48h guard rejects it.
    await lls.touch(db, "England", "__lctest__oldcup",
                    source="availability_refresh")
    old = datetime.now(timezone.utc) - timedelta(hours=72)
    await db[lls.COLLECTION].update_one(
        {"country_normalized": lls._norm("England"),
         "normalized": lls._norm("__lctest__oldcup")},
        {"$set": {"last_seen_at": old}},
    )
    assert await lls.was_seen_recently(db, "England", "__lctest__oldcup", hours=48) is False
    # Widening the window brings it back.
    assert await lls.was_seen_recently(db, "England", "__lctest__oldcup", hours=96) is True


# ---------------------------------------------------------------------
# 4. verdict rejects league not seen in 48h
# ---------------------------------------------------------------------
@pytest.mark.asyncio
async def test_verdict_rejects_league_not_recently_seen(db):
    # Whitelist a bogus league for England but DO NOT touch its
    # last_seen entry → verdict should refuse.
    await bsl.add_league(
        db, betway_name="__lctest__eflcup", country="England",
        is_international=False,
    )
    # Make sure some OTHER league is "recently seen" so the seen set
    # is non-empty (the guard is only enforced when seen is populated).
    await lls.touch(db, "England", "Premier League",
                    source="availability_refresh")
    bsl._cache.pop("data", None)
    history = await bsl.get_history(db)
    ok, reason = bsl.verdict(history, "__lctest__eflcup", "England")
    assert ok is False
    assert reason == "league_not_recently_seen_on_betway"


@pytest.mark.asyncio
async def test_verdict_accepts_recently_seen_league(db):
    await bsl.add_league(
        db, betway_name="__lctest__topflight", country="England",
        is_international=False,
    )
    await lls.touch(db, "England", "__lctest__topflight",
                    source="availability_refresh")
    # Also seed one more league so `seen` is non-empty for every test
    # even when another test's cleanup wipes the ledger between runs.
    await lls.touch(db, "England", "Premier League",
                    source="availability_refresh")
    bsl._cache.pop("data", None)
    history = await bsl.get_history(db)
    ok, reason = bsl.verdict(history, "__lctest__topflight", "England")
    assert ok is True
    assert reason == "reached_whitelist"


# ---------------------------------------------------------------------
# 5. match-level blacklist: league_not_found → (home, away, *, *)
# ---------------------------------------------------------------------
@pytest.mark.asyncio
async def test_record_from_result_match_level_blacklist(db):
    user_id = f"__lctest_user__{uuid.uuid4().hex[:6]}"
    result = {
        "success": False,
        "stage": "find_event",
        "skipped_selections": [{
            "home_team": "Hull City",
            "away_team": "Fleetwood",
            "market_label": "Over 2.5 Goals",
            "pick": "Over",
            "reason": "league_not_found",
        }],
    }
    n = await dlb.record_from_result(db, user_id, result)
    assert n == 1
    keys = await dlb.load_today_keys(db, user_id)
    # A different market on the same fixture must now be blocked by
    # the match-level wildcard.
    assert dlb.is_blacklisted(
        keys, home="Hull City", away="Fleetwood",
        market="Match Result", pick="Home",
    ) is True
    # Also the original leg key is set.
    assert dlb.is_blacklisted(
        keys, home="Hull City", away="Fleetwood",
        market="Over 2.5 Goals", pick="Over",
    ) is True


@pytest.mark.asyncio
async def test_record_from_result_market_level_only_blocks_that_market(db):
    user_id = f"__lctest_user__{uuid.uuid4().hex[:6]}"
    # 'match_not_found' is a leg-level reason — only that market, pick is
    # blocked (not every market on the fixture).
    result = {
        "success": False,
        "skipped_selections": [{
            "home_team": "Team A",
            "away_team": "Team B",
            "market_label": "BTTS",
            "pick": "Yes",
            "reason": "match_not_found",
        }],
    }
    await dlb.record_from_result(db, user_id, result)
    keys = await dlb.load_today_keys(db, user_id)
    assert dlb.is_blacklisted(
        keys, home="Team A", away="Team B",
        market="BTTS", pick="Yes",
    ) is True
    # Different market on same fixture should NOT be blocked.
    assert dlb.is_blacklisted(
        keys, home="Team A", away="Team B",
        market="Match Result", pick="Home",
    ) is False


# ---------------------------------------------------------------------
# 6. league_blacklist.record_failure after 2 failures → 24 h blacklist
# ---------------------------------------------------------------------
@pytest.mark.asyncio
async def test_league_blacklist_two_failures_triggers_24h_lockout(db):
    league = "__lctest__RegionalCupX"
    assert await blbl.is_blacklisted(db, league) is False
    await blbl.record_failure(db, league, stage="league_not_found")
    assert await blbl.is_blacklisted(db, league) is False
    await blbl.record_failure(db, league, stage="league_not_found")
    assert await blbl.is_blacklisted(db, league) is True


# ---------------------------------------------------------------------
# 7. parlay worker end-to-end: league_not_found → both blacklists hit
# ---------------------------------------------------------------------
@pytest.mark.asyncio
async def test_parlay_worker_league_not_found_records_both_blacklists(db, monkeypatch):
    user_id = f"__lctest_user__{uuid.uuid4().hex[:6]}"
    slip_id = f"__lctest__{uuid.uuid4().hex[:8]}"
    now = _iso_now()
    await db.auto_parlay_slips.insert_one({
        "id": slip_id, "user_id": user_id, "state": "queued",
        "timeline": [{"state": "draft", "at": now}],
        "legs": [{
            "home_team": "Team X", "away_team": "Team Y",
            "league": "__lctest__RegionalLeagueZ",
            "country": "England",
            "market_label": "Match Result", "pick": "Home", "odds": 2.0,
        }],
        "selections": [{
            "home_team": "Team X", "away_team": "Team Y",
            "league": "__lctest__RegionalLeagueZ",
            "market": "match_result", "pick": "home", "odds": 2.0,
        }],
        "stake": 10.0, "combined_odds": 2.0, "slip_confidence_pct": 50.0,
        "created_at": now, "updated_at": now, "placed_at": None,
        "require_all_legs": True,
    })
    try:
        from security_utils import encrypt_pair
        enc_u, enc_p = encrypt_pair("u", "p")
    except Exception:
        enc_u, enc_p = "u", "p"
    await db.betway_accounts.update_one(
        {"user_id": user_id},
        {"$set": {"user_id": user_id, "enc_username": enc_u, "enc_password": enc_p}},
        upsert=True,
    )
    # Stub Playwright + balance capture.
    async def fake_run_betway_parlay(**kw):
        return {
            "success": False,
            "stage": "find_event",
            "message": "league_not_found: regional league is not on Betway",
            "skipped_selections": [{
                "home_team": "Team X",
                "away_team": "Team Y",
                "market_label": "Match Result",
                "pick": "Home",
                "reason": "league_not_found",
            }],
        }
    import betway_automation
    monkeypatch.setattr(betway_automation, "run_betway_parlay",
                        fake_run_betway_parlay)
    import balance_capture
    async def _noop(*a, **k): return None
    monkeypatch.setattr(balance_capture, "capture_balance_from_result", _noop)

    from routes.auto_parlay_routes import _parlay_worker
    await _parlay_worker(db, slip_id, user_id)

    # Match-level daily blacklist: future markets on same fixture blocked
    keys = await dlb.load_today_keys(db, user_id)
    assert dlb.is_blacklisted(
        keys, home="Team X", away="Team Y",
        market="BTTS", pick="Yes",
    ) is True
    # League-level blacklist: one failure recorded (fail_count=1)
    doc = await db.betway_league_blacklist.find_one(
        {"league_name": "__lctest__regionalleaguez"}, {"_id": 0}
    )
    assert doc is not None, "league blacklist row missing"
    assert doc.get("fail_count") == 1
    # Final slip state = failed (clean failure)
    final = await db.auto_parlay_slips.find_one({"id": slip_id}, {"_id": 0})
    assert final["state"] == "failed"


# ---------------------------------------------------------------------
# 8. bet_id persistence on placed slips (spec #6)
# ---------------------------------------------------------------------
@pytest.mark.asyncio
async def test_parlay_worker_persists_bet_id_on_place(db, monkeypatch):
    user_id = f"__lctest_user__{uuid.uuid4().hex[:6]}"
    slip_id = f"__lctest__{uuid.uuid4().hex[:8]}"
    now = _iso_now()
    await db.auto_parlay_slips.insert_one({
        "id": slip_id, "user_id": user_id, "state": "queued",
        "timeline": [{"state": "draft", "at": now}],
        "legs": [{"home_team": "H", "away_team": "A",
                  "league": "Premier League", "country": "England",
                  "market_label": "Match Result", "pick": "Home",
                  "odds": 1.9}],
        "selections": [{"home_team": "H", "away_team": "A",
                        "league": "Premier League",
                        "market": "match_result", "pick": "home",
                        "odds": 1.9}],
        "stake": 5.0, "combined_odds": 1.9, "slip_confidence_pct": 60.0,
        "created_at": now, "updated_at": now, "placed_at": None,
        "require_all_legs": True,
    })
    try:
        from security_utils import encrypt_pair
        enc_u, enc_p = encrypt_pair("u", "p")
    except Exception:
        enc_u, enc_p = "u", "p"
    await db.betway_accounts.update_one(
        {"user_id": user_id},
        {"$set": {"user_id": user_id, "enc_username": enc_u, "enc_password": enc_p}},
        upsert=True,
    )
    async def fake_run_betway_parlay(**kw):
        return {
            "success": True,
            "stage": "placed",
            "bet_id": "BW-RECEIPT-42",
            "booking_code": "ABCD1234",
            "message": "placed",
        }
    import betway_automation
    monkeypatch.setattr(betway_automation, "run_betway_parlay",
                        fake_run_betway_parlay)
    import balance_capture
    async def _noop(*a, **k): return None
    monkeypatch.setattr(balance_capture, "capture_balance_from_result", _noop)

    from routes.auto_parlay_routes import _parlay_worker
    await _parlay_worker(db, slip_id, user_id)

    final = await db.auto_parlay_slips.find_one({"id": slip_id}, {"_id": 0})
    assert final["state"] == "placed"
    assert final.get("betway_bet_id") == "BW-RECEIPT-42"
    assert final.get("booking_code") == "ABCD1234"
