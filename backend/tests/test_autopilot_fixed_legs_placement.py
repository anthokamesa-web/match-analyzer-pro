"""Autopilot fixed-leg slips: Betway combined-odds band comes from Autopilot settings.

Placement-level: drives the real Session Bridge runner against the mock slip
(no real Betway, no verification touched) plus the shared band helper used by
the CDP runner.
"""
from __future__ import annotations

import asyncio
import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

import test_bridge_mock_flow as _mf  # noqa: E402
from betway_automation import check_odds_band, stored_leg_product  # noqa: E402
from betway_bridge import run_bridge_parlay  # noqa: E402
from routes.auto_parlay_routes import placement_odds_band  # noqa: E402

patched_rpc = _mf.patched_rpc


def _sels(odds):
    return [{"market_label": "Mock", "pick": f"P{i+1}", "odds": o,
             "selector": f'[data-testid="outcome-{i+1}"]'} for i, o in enumerate(odds)]


class _Col:
    def __init__(self, doc):
        self.doc = doc

    async def find_one(self, *_a, **_k):
        return self.doc


class _DB:
    def __init__(self, autopilot=None, parlay=None):
        self.autopilot_config = _Col(autopilot)
        self.auto_parlay_config = _Col(parlay)


def _band(db, source):
    return asyncio.new_event_loop().run_until_complete(
        placement_odds_band(db, "u1", {"source": source}))


# ── Which band is enforced ───────────────────────────────────────
def test_autopilot_fixed_legs_has_no_minimum_but_keeps_ceiling():
    db = _DB(autopilot={"parlay_fixed_legs": True, "parlay_target_odds": 2.0, "parlay_max_odds": 25.0},
             parlay={"min_combined_odds": 1.8, "max_combined_odds": 25.0})
    assert _band(db, "autopilot") == (None, 25.0)


def test_autopilot_grow_mode_uses_target_or_none():
    assert _band(_DB(autopilot={"parlay_target_odds": 3.0, "parlay_max_odds": 40.0}), "autopilot") == (3.0, 40.0)
    assert _band(_DB(autopilot={"parlay_target_odds": None, "parlay_max_odds": 40.0}), "autopilot") == (None, 40.0)


def test_standalone_parlay_keeps_its_own_band():
    assert _band(_DB(autopilot={"parlay_fixed_legs": True}, parlay=None), "manual") == (1.8, 25.0)


# ── Placement: Session Bridge runner on the mock slip ─────────────
def test_fixed_three_leg_slip_unreadable_odds_passes_max_by_leg_product(patched_rpc):
    fake = patched_rpc(_mf._FakeCompanion(fake_odds=""))   # slip odds unreadable
    out = _mf._run(run_bridge_parlay(None, "u", {
        "betway_url": _mf.MOCK_URL, "stake": "10", "action": "place",
        "min_odds": None, "max_odds": 25.0,
        "selections": _sels([1.2, 1.2, 1.2]),                # product 1.728
    }))
    assert out["success"] is True, out
    assert out["stage"] == "placed"
    assert fake.place_bet_clicks == 1


def test_slip_over_max_still_rejected_when_odds_unreadable(patched_rpc):
    fake = patched_rpc(_mf._FakeCompanion(fake_odds=""))
    out = _mf._run(run_bridge_parlay(None, "u", {
        "betway_url": _mf.MOCK_URL, "stake": "10", "action": "place",
        "min_odds": None, "max_odds": 25.0,
        "selections": _sels([3.0, 2.5, 4.0]),                # product 30.0
    }))
    assert out["success"] is False
    assert out["stage"] == "odds_rejected"
    assert "30.000 > max_odds 25.000" in out["message"]
    assert fake.place_bet_clicks == 0


def test_slip_over_max_rejected_when_odds_readable(patched_rpc):
    fake = patched_rpc(_mf._FakeCompanion(fake_odds="30.0"))
    out = _mf._run(run_bridge_parlay(None, "u", {
        "betway_url": _mf.MOCK_URL, "stake": "10", "action": "place",
        "min_odds": None, "max_odds": 25.0, "selections": _sels([3.0, 2.5, 4.0]),
    }))
    assert out["stage"] == "odds_rejected" and fake.place_bet_clicks == 0


def test_minimum_set_and_unreadable_still_refuses(patched_rpc):
    fake = patched_rpc(_mf._FakeCompanion(fake_odds=""))
    out = _mf._run(run_bridge_parlay(None, "u", {
        "betway_url": _mf.MOCK_URL, "stake": "10", "action": "place",
        "min_odds": 1.5, "max_odds": 25.0, "selections": _sels([1.2, 1.2, 1.2]),
    }))
    assert out["stage"] == "odds_rejected"
    assert "could not read slip odds" in out["message"]
    assert fake.place_bet_clicks == 0


# ── Shared helper used by the CDP runner ─────────────────────────
def test_cdp_helper_uses_only_placed_legs():
    sels = _sels([1.2, 9.0, 1.2, 1.2])
    prod = stored_leg_product(sels, [0, 2, 3])
    assert abs(prod - 1.728) < 1e-9
    assert check_odds_band(None, None, 25.0, prod) is None
    assert check_odds_band(None, None, 25.0, stored_leg_product(_sels([3.0, 2.5, 4.0])))[0] == "odds_rejected"
    assert check_odds_band(None, None, 25.0, None)[0] == "odds_rejected"   # no stored odds: refuse
    assert stored_leg_product([{"odds": None}]) is None
