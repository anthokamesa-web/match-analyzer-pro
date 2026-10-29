"""Ticket 288530 - rollover safety fixes: T20 reads the saved menu list, the
placing watchdog parks tickets in needs_review, "No bet was placed" is checked
against Betway My Bets, new team aliases, and the B365 token is never logged."""
from __future__ import annotations

import asyncio
import os
import sys
import types
from datetime import datetime, timedelta, timezone

os.environ.setdefault("FERNET_KEY", "x" * 43 + "=")

import pytest
from fastapi import HTTPException
from mongomock_motor import AsyncMongoMockClient

DATE = "2026-10-28"


def _run(coro):
    return asyncio.new_event_loop().run_until_complete(coro)


# ── 2. T20 reads the saved Top 20 Elite menu list ───────────────────

def _menu_pick(mid, league, country, conf):
    return {"match_id": mid, "league_name": league, "league_country": country,
            "home": f"H{mid}", "away": f"A{mid}", "market_type": "Over/Under 2.5",
            "prediction": "Over", "confidence": conf,
            "kickoff_iso": "2026-10-28T18:00:00+00:00"}


def _forbid_live_selection(monkeypatch):
    def boom(*a, **k):
        raise AssertionError("T20 must not run the live selector / schedule")
    sched = types.ModuleType("schedule_routes")
    sched.get_day_schedule = boom
    elite = types.ModuleType("top20_elite")
    elite.select_top20_elite = boom
    monkeypatch.setitem(sys.modules, "schedule_routes", sched)
    monkeypatch.setitem(sys.modules, "top20_elite", elite)


def _whitelist(db, *rows):
    import betway_supported_leagues as bsl
    async def go():
        for name, country in rows:
            await db.betway_supported_leagues.insert_one({
                "betway_name": name, "country": country, "is_international": False,
                "app_aliases": [name], "manually_disabled": False,
                "auto_disabled": False})
        bsl._cache.clear(); bsl._cache["at"] = 0.0
    _run(go())


def test_t20_uses_saved_menu_list_in_saved_order(monkeypatch):
    import t20_list_builder as lb
    _forbid_live_selection(monkeypatch)
    db = AsyncMongoMockClient()["t"]
    _whitelist(db, ("Bundesliga", "Austria"))
    saved = [_menu_pick("m2", "Bundesliga", "Austria", 61.0),
             _menu_pick("ug", "Premier League", "Uganda", 90.0),    # unsupported
             _menu_pick("m1", "Bundesliga", "Austria", 80.0)]
    _run(db.daily_picks_snapshots.insert_one(
        {"date": DATE, "type": "top20elite", "list_key": "default", "picks": saved}))

    info = _run(lb.build_or_load_t20_snapshot(db, DATE))
    assert [p["match_id"] for p in info["picks"]] == ["m2", "m1"]   # saved order
    assert [d["home"] for d in info["dropped_betway_supported"]] == ["Hug"]
    stored = _run(db.daily_picks_snapshots.find_one({"date": DATE, "type": "t20elite"}))
    assert [p["match_id"] for p in stored["picks"]] == ["m2", "m1"]

    # later menu edits do not change a locked day
    _run(db.daily_picks_snapshots.update_one(
        {"type": "top20elite"}, {"$set": {"picks": [_menu_pick("zz", "Bundesliga", "Austria", 99.0)]}}))
    again = _run(lb.build_or_load_t20_snapshot(db, DATE))
    assert [p["match_id"] for p in again["picks"]] == ["m2", "m1"]


def test_t20_without_saved_menu_list_has_no_picks_and_stores_nothing(monkeypatch):
    import t20_list_builder as lb
    _forbid_live_selection(monkeypatch)
    db = AsyncMongoMockClient()["t"]
    info = _run(lb.build_or_load_t20_snapshot(db, DATE))
    assert info["picks"] == [] and info["source"] == "no_menu_list"
    assert _run(db.daily_picks_snapshots.count_documents({"type": "t20elite"})) == 0


def test_t20_module_no_longer_calls_select_top20_elite():
    src = open(os.path.join(os.path.dirname(__file__), "..", "t20_list_builder.py")).read()
    code = "\n".join(l for l in src.splitlines() if not l.strip().startswith(("#", '"')))
    assert "select_top20_elite(" not in code and "get_day_schedule(" not in code


# ── 3. watchdog -> needs_review ─────────────────────────────────────

def test_watchdog_moves_stale_placing_to_needs_review_not_failed():
    from autopilot_scheduler import reap_stale_placing
    db = AsyncMongoMockClient()["t"]
    now = datetime.now(timezone.utc)
    _run(db.auto_bet_tickets.insert_many([
        {"id": "old", "state": "placing", "created_at": (now - timedelta(minutes=10)).isoformat()},
        {"id": "new", "state": "placing", "created_at": (now - timedelta(minutes=1)).isoformat()},
        {"id": "done", "state": "placed", "created_at": (now - timedelta(minutes=30)).isoformat()},
    ]))
    assert _run(reap_stale_placing(db)) == 1
    states = {d["id"]: d["state"] for d in _run(db.auto_bet_tickets.find({}).to_list(10))}
    assert states == {"old": "needs_review", "new": "placing", "done": "placed"}
    old = _run(db.auto_bet_tickets.find_one({"id": "old"}))
    assert old["stage"] == "worker_timeout" and "My Bets" in old["message"]


# ── 4. My Bets check before "No bet was placed" ─────────────────────

LEGS = [{"home_team": "Bregenz", "away_team": "Salzburg U19"},
        {"home_team": "Universidad Catolica", "away_team": "Audax Italiano"}]


def _slip(*pairs):
    return {"legs": [{"home_team": h, "away_team": a} for h, a in pairs]}


def test_find_matching_slips_uses_name_matching():
    from betway_bet_check import find_matching_slips
    assert find_matching_slips(LEGS, [_slip(("U. Catolica", "Audax Italiano"))])
    assert find_matching_slips(LEGS, [_slip(("Bregenz", "Salzburg U19"), ("X", "Y"))])
    assert not find_matching_slips(LEGS, [_slip(("Milan", "Bologna"))])
    # same home team vs a different opponent is a different game
    assert not find_matching_slips(LEGS, [_slip(("Bregenz", "Rapid Wien"))])
    assert not find_matching_slips(LEGS, [])


def _bet_db(monkeypatch):
    db = AsyncMongoMockClient()["t"]
    _run(db.betway_accounts.insert_one(
        {"user_id": "u1", "enc_username": "e", "enc_password": "e"}))
    mod = types.ModuleType("routes.auto_bet_routes")
    mod.decrypt_pair = lambda u, p: ("user", "pw")
    monkeypatch.setitem(sys.modules, "routes.auto_bet_routes", mod)
    return db


def test_verify_not_placed_blocks_when_my_bets_has_the_bet(monkeypatch):
    from betway_bet_check import verify_not_placed
    db = _bet_db(monkeypatch)
    seen = {}

    async def fetch(**kw):
        seen.update(kw)
        return {"ok": True, "slips": [_slip(("Bregenz", "Salzburg U19"))]}
    ok, why = _run(verify_not_placed(db, "u1", {"legs": LEGS}, fetch=fetch))
    assert not ok and "WAS placed" in why
    assert seen == {"username": "user", "password": "pw"}     # the user's own account


def test_verify_not_placed_allows_when_nothing_matches(monkeypatch):
    from betway_bet_check import verify_not_placed
    db = _bet_db(monkeypatch)

    async def fetch(**kw):
        return {"ok": True, "slips": [_slip(("Milan", "Bologna"))]}
    assert _run(verify_not_placed(db, "u1", {"legs": LEGS}, fetch=fetch)) == (True, "")


@pytest.mark.parametrize("res", [{"ok": False, "message": "captcha"}, None])
def test_verify_not_placed_fails_closed_when_my_bets_unreadable(monkeypatch, res):
    from betway_bet_check import verify_not_placed
    db = _bet_db(monkeypatch)

    async def fetch(**kw):
        return res
    ok, why = _run(verify_not_placed(db, "u1", {"legs": LEGS}, fetch=fetch))
    assert not ok and "needs review" in why


def test_verify_not_placed_fails_closed_on_crash_missing_account_and_no_legs(monkeypatch):
    from betway_bet_check import verify_not_placed
    db = _bet_db(monkeypatch)

    async def boom(**kw):
        raise RuntimeError("playwright died")
    assert not _run(verify_not_placed(db, "u1", {"legs": LEGS}, fetch=boom))[0]
    assert not _run(verify_not_placed(db, "nobody", {"legs": LEGS}, fetch=boom))[0]
    assert not _run(verify_not_placed(db, "u1", {"legs": []}, fetch=boom))[0]


@pytest.mark.parametrize("mod,builder,col", [
    ("routes.x5_rollover_routes", "build_x5_rollover_router", "x5_rollover_days"),
    ("routes.t20_rollover_routes", "build_t20_rollover_router", "t20_rollover_days"),
])
def test_resolve_review_not_placed_is_blocked_then_allowed(monkeypatch, mod, builder, col):
    import importlib
    m = importlib.import_module(mod)
    import betway_bet_check as bc
    db = AsyncMongoMockClient()["t"]
    _run(db[col].insert_one({"user_id": "u1", "day_id": "d1", "state": "needs_review",
                             "legs": LEGS}))
    router = getattr(m, builder)(db)
    handler = next(r.endpoint for r in router.routes if r.path.endswith("/resolve-review"))
    verdict = {"v": (False, "WAS placed")}

    async def fake_verify(db_, user_id, doc, fetch=None):
        return verdict["v"]
    monkeypatch.setattr(bc, "verify_not_placed", fake_verify)
    user = {"id": "u1"}

    with pytest.raises(HTTPException) as e:
        _run(handler("d1", {"outcome": "not_placed"}, user))
    assert e.value.status_code == 409
    assert _run(db[col].find_one({"day_id": "d1"}))["state"] == "needs_review"

    verdict["v"] = (True, "")
    out = _run(handler("d1", {"outcome": "not_placed"}, user))
    assert out["state"] == "skipped"


# ── 5. aliases ──────────────────────────────────────────────────────

@pytest.mark.parametrize("ours,betway", [
    ("U. Catolica", "Universidad Catolica"), ("Universidad Catolica", "U. Catolica"),
    ("Kairat U19", "Kairat Almaty U19"), ("Kairat Almaty U19", "Kairat U19"),
    ("Kairat Almaty W", "Kairat Women"), ("Kairat Women", "Kairat Almaty W"),
])
def test_new_aliases_match_betway_names(ours, betway):
    import betway_automation as ba
    assert ba._team_in_text(ours, ba._normalize_team(betway), betway.lower())


def test_kairat_senior_alias_unchanged():
    import team_aliases as ta
    assert ta.canonical_team("Kairat") == "kairat almaty"
    assert ta.canonical_team("Kairat U19") == "kairat almaty u19"


# ── 6. B365 token never logged ──────────────────────────────────────

def test_betsapi_exception_log_has_no_token(monkeypatch, caplog):
    import betsapi_provider as bp
    monkeypatch.setattr(bp, "B365_TOKEN", "SECRET-TOKEN-123")

    def boom(url, params=None, timeout=None):
        raise RuntimeError(f"HTTPSConnectionPool: {url}?sport_id=1&token=SECRET-TOKEN-123&day=2")
    monkeypatch.setattr(bp.requests, "get", boom)
    with caplog.at_level("WARNING"):
        assert bp._get("/events/ended", {"sport_id": 1}) is None
    assert "SECRET-TOKEN-123" not in caplog.text
    assert "token=***" in caplog.text
