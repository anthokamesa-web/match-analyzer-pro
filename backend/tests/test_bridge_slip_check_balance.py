"""Session Bridge: unreadable slip count → open the slip, then confirm every
leg one for one; live balance read through the extension."""
from __future__ import annotations

import asyncio
import pathlib
import sys

import pytest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

import betway_bridge as bb  # noqa: E402
import test_bridge_mock_flow as _mf  # noqa: E402
from betway_bridge import run_bridge_parlay  # noqa: E402

patched_rpc = _mf.patched_rpc

SELS = [
    {"home_team": "Arsenal", "away_team": "Chelsea", "market_label": "Both Teams to Score (BTTS)",
     "pick": "Yes", "odds": 1.9, "selector": '[data-testid="outcome-1"]'},
    {"home_team": "Leeds United", "away_team": "Everton", "market_label": "Double Chance",
     "pick": "Home Win or Draw", "odds": 1.3, "selector": '[data-testid="outcome-2"]'},
    {"home_team": "Wolves", "away_team": "Burnley", "market_label": "Over/Under 2.5",
     "pick": "Over 2.5", "odds": 1.5, "selector": '[data-testid="outcome-3"]'},
]
LEGS = [
    "Arsenal - Chelsea | Both Teams To Score Yes 1.90",
    "Leeds United - Everton | Double Chance Leeds United or Draw 1.30",
    "Wolves - Burnley | Total Goals OverO 2.5 1.50",
]


class _SmartFake(_mf._FakeCompanion):
    """A current extension whose slip count can't be read."""

    def __init__(self, legs, balance="$123.45"):
        super().__init__()
        self.legs = legs
        self.balance = balance
        self.expand_clicks = 0

    async def rpc(self, user_id, frame, timeout=30.0):
        if frame.get("type") != "bridge.exec":
            return await super().rpc(user_id, frame, timeout)
        self.sent.append(frame)
        action, args = frame.get("action"), frame.get("args") or {}
        if action == "slip_state":
            st = {"v": 1, "count": None, "source": None, "roots": 1, "deletes": 0,
                  "text": "Bet Slip Parlay " + " ".join(self.legs)}
            if args.get("expand"):
                self.expand_clicks += 1
                st["expanded"] = "view_all"
            return self._wrap(frame, {"result": st})
        if action == "clear_slip_step":
            return self._wrap(frame, {"result": {"v": 1, "removed": 0, "left": 0}})
        if action == "slip_legs":
            return self._wrap(frame, {"result": {"v": 1, "legs": list(self.legs)}})
        if action == "scroll_page":
            return self._wrap(frame, {"result": 900})
        if action == "read_balance":
            return self._wrap(frame, {"result": {"v": 1, "raw": self.balance}})
        if action == "placement_status":
            return self._wrap(frame, {"result": {"v": 1, "placed": self.slip["placed"],
                                                 "betId": "RCPT-1", "legs": 3, "error": None}})
        return await super().rpc(user_id, {**frame, "_seen": True}, timeout)


def _place(sels=SELS):
    return _mf._run(run_bridge_parlay(None, "u", {
        "betway_url": _mf.MOCK_URL, "stake": "10", "action": "place", "selections": sels}))


def test_null_count_with_three_matching_legs_continues(patched_rpc):
    fake = patched_rpc(_SmartFake(LEGS))
    out = _place()
    assert out["success"] is True, out
    assert out["stage"] == "placed"
    assert fake.place_bet_clicks == 1
    assert fake.expand_clicks >= 1            # the collapsed slip was opened first


@pytest.mark.parametrize("legs,why", [
    (LEGS + ["Spurs - Fulham | Both Teams To Score No 1.80"], "4 leg(s)"),      # extra leg
    (LEGS[:2], "2 leg(s)"),                                                      # missing leg
    ([LEGS[0].replace("Yes", "No")] + LEGS[1:], "Arsenal vs Chelsea"),           # wrong BTTS pick
])
def test_null_count_with_wrong_legs_places_nothing(patched_rpc, legs, why):
    fake = patched_rpc(_SmartFake(legs))
    out = _place()
    assert out["success"] is False
    assert out["stage"] == "slip_mismatch"
    assert why in out["message"]
    assert fake.place_bet_clicks == 0
    # What Betway's slip showed is saved with the slip record.
    assert out["slip_state"] == {"count": None, "source": None, "roots": 1, "deletes": 0}
    assert out["slip_text"].startswith("Bet Slip Parlay")
    assert out["slip_legs"] == legs
    assert out["screenshot_b64"] == "SEEN"     # data URL prefix stripped


@pytest.mark.parametrize("text,sel,ok", [
    ("Leeds United - Everton | Double Chance Draw or Everton 1.30", SELS[1], False),
    ("Leeds United - Everton | Double Chance Home or Draw 1.30", SELS[1], True),
    ("Leeds United - Everton | 1st Half - Double Chance Leeds United or Draw", SELS[1], False),
    ("Arsenal - Chelsea | Win/Draw/Win Arsenal 2.00",
     {"home_team": "Arsenal", "away_team": "Chelsea", "market_label": "1X2", "pick": "Home"}, True),
    ("Arsenal - Chelsea | Win/Draw/Win Draw 3.40",
     {"home_team": "Arsenal", "away_team": "Chelsea", "market_label": "1X2", "pick": "Home"}, False),
    ("Arsenal - Chelsea | Win/Draw/Win Draw 3.40",
     {"home_team": "Arsenal", "away_team": "Chelsea", "market_label": "1X2", "pick": "Draw"}, True),
    ("Arsenal - Chelsea | 1st Half - Both Teams To Score No",
     {"home_team": "Arsenal", "away_team": "Chelsea", "market_label": "HT BTTS", "pick": "No"}, True),
    ("Wolves - Burnley | Total Goals UnderU 2.5 2.40", SELS[2], False),
    ("Wolves - Burnley | Total Goals OverO 3.5 2.40", SELS[2], False),
])
def test_leg_matcher_every_market(text, sel, ok):
    assert bb._slip_leg_is_pick(text, sel) is ok


# ── Live balance ────────────────────────────────────────────────
class _Col:
    def __init__(self, doc=None):
        self.doc = doc

    async def find_one(self, q, proj=None):
        return dict(self.doc) if self.doc else None

    async def update_one(self, q, upd, upsert=False):
        self.doc = {**(self.doc or {}), **upd["$set"]}


class _DB:
    def __init__(self, doc=None):
        self.betway_balance = _Col(doc)


OLD = {"user_id": "u", "balance": 50.0, "currency": "CAD", "raw": "$50.00",
       "updated_at": "2026-12-30T10:00:00+00:00", "source": "auto_parlay_placement"}


def test_companion_bet_updates_the_balance(patched_rpc):
    from balance_capture import capture_balance_from_result
    patched_rpc(_SmartFake(LEGS, balance="$123.45"))
    out = _place()
    assert out["account_balance"] == {"balance": 123.45, "currency": "CAD", "raw": "$123.45"}
    db = _DB(dict(OLD))
    assert _mf._run(capture_balance_from_result(db, "u", out, source="auto_parlay_placement")) is True
    assert db.betway_balance.doc["balance"] == 123.45


@pytest.mark.parametrize("raw", [None, "****", "$0.00"])
def test_unreadable_balance_keeps_the_old_value(patched_rpc, raw):
    from balance_capture import capture_balance_from_result
    patched_rpc(_SmartFake(LEGS, balance=raw))
    out = _place()
    assert "account_balance" not in out
    db = _DB(dict(OLD))
    assert _mf._run(capture_balance_from_result(db, "u", out, source="auto_parlay_placement")) is False
    assert db.betway_balance.doc == OLD


@pytest.mark.parametrize("raw,expected", [("$88.10", 88.1), (None, 50.0)])
def test_balance_refresh_reads_through_the_extension(patched_rpc, monkeypatch, raw, expected):
    import routes.companion_routes as cr
    from routes.autopilot_routes import refresh_balance_via_companion

    async def _local(_uid):
        return "local", None
    monkeypatch.setattr(cr, "companion_route", _local, raising=False)
    monkeypatch.setattr(cr, "user_lock", lambda _uid: asyncio.Lock(), raising=False)
    patched_rpc(_SmartFake([], balance=raw))
    db = _DB(dict(OLD))
    out = _mf._run(refresh_balance_via_companion(db, "u", _mf.MOCK_URL))
    assert out["balance"] == expected
    if raw is None:
        assert out["stale"] is True and out["updated_at"] == OLD["updated_at"]
        assert db.betway_balance.doc == OLD
    else:
        assert out["stale"] is False and out["updated_at"] != OLD["updated_at"]
