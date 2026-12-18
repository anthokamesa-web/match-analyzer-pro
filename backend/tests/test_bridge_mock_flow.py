"""Mock-bookmaker tests for the Session Bridge wiring.

These tests exercise the full bridge path end-to-end:

    run_betway_parlay (dispatcher)
        → run_bridge_parlay (ported placement checks)
            → BridgeClient
                → _bridge_rpc  (patched here; no real companion WS)

Every placement check that ``betway_automation.run_betway_parlay``
enforces on the CDP path is enforced here too: slip-count verification,
``require_all_legs``, stake registration, min/max odds band,
confirmation element on ``place``.  No bet is placed — the only clicks
that fire land on a static mock HTML button that writes to a receipt
<span> in the same document.

Safety invariant: every test asserts the ``place-bet-btn`` click count,
and real-Betway URLs are refused outright.
"""
from __future__ import annotations

import asyncio
from typing import Any, Dict, List

import pytest

import betway_bridge
from betway_bridge import run_bridge_parlay, BridgeError, _is_mock


# ─── Fake companion / RPC ────────────────────────────────────────
class _FakeCompanion:
    """Scripted mock of the extension bridge.

    Keeps a model of the "mock slip" in ``self.slip`` so the
    ported placement checks can read a believable DOM state back.
    """

    def __init__(self, *,
                 pause_on: str = "",
                 add_leg_fail_idx: int = -1,
                 fake_slip_count: Any = None,
                 fake_stake_reg: Any = None,
                 fake_odds: Any = None,
                 fake_confirmation: Any = "Bet placed.",
                 fake_receipt: Any = "MOCK-RCPT-1",
                 fake_booking_code: Any = "MOCK-BC-123",
                 ):
        self.sent: List[Dict[str, Any]] = []
        self.place_bet_clicks = 0
        self.booking_clicks   = 0
        # DOM state as the mock bookmaker would hold it.
        self.slip = {
            "count": 0,
            "odds":  1.0,
            "stake": "",
            "placed": False,
        }
        self._pause_on = pause_on
        self._fail_idx = add_leg_fail_idx
        self._add_calls = 0
        self._override = {
            "slip_count": fake_slip_count,
            "stake_reg":  fake_stake_reg,
            "odds":       fake_odds,
            "conf":       fake_confirmation,
            "receipt":    fake_receipt,
            "code":       fake_booking_code,
        }

    async def rpc(self, user_id, frame, timeout=30.0):
        self.sent.append(frame)
        ftype = frame.get("type", "")
        # Simulate a verification pause on the configured frame type.
        if self._pause_on and ftype == self._pause_on:
            return {"type": "bridge.paused", "reason": "cloudflare",
                    "request_id": frame.get("request_id")}
        if ftype == "bridge.navigate":
            return self._wrap(frame, {"ok": True})
        if ftype == "bridge.screenshot":
            return self._wrap(frame, {"data_url":
                "data:image/png;base64,SEEN"})
        if ftype == "bridge.exec":
            return self._wrap(frame, {"result": self._do_exec(frame)})
        return self._wrap(frame, {"ok": True})

    def _wrap(self, frame, extra):
        out = {"type": f"{frame.get('type')}.result",
               "request_id": frame.get("request_id"), **extra}
        return out

    def _do_exec(self, frame):
        args = frame.get("args") or {}
        func = frame.get("func", "")
        sel  = args.get("selector", "")
        if "window.addLeg" in func:
            self._add_calls += 1
            if self._add_calls - 1 == self._fail_idx:
                return {"ok": False, "code": "not_found"}
            leg = args.get("leg") or {}
            self.slip["count"] += 1
            try:
                self.slip["odds"] *= float(leg.get("odds") or 1.0)
            except Exception:
                pass
            return {"ok": True, "slip_count": self.slip["count"]}
        if "el.focus" in func:                       # BridgeClient.fill
            val = str(args.get("value") or "")
            if sel.endswith('stake-input"]') or "stake-input" in sel:
                self.slip["stake"] = val
            return {"ok": True}
        if "el.click" in func:                       # BridgeClient.click
            if "place-bet" in sel:
                self.place_bet_clicks += 1
                if self.slip["count"] and self.slip["stake"]:
                    self.slip["placed"] = True
            if "booking-code-btn" in sel:
                self.booking_clicks += 1
            return {"ok": True}
        if "textContent" in func:                    # text/value read
            return self._read_text(sel)
        if "el.value" in func or "value != null" in func:
            return self._read_text(sel)
        return None

    def _read_text(self, sel):
        o = self._override
        if "slip-count" in sel:
            return str(o["slip_count"]) if o["slip_count"] is not None \
                else str(self.slip["count"])
        if "slip-odds" in sel:
            return str(o["odds"]) if o["odds"] is not None \
                else f"{self.slip['odds']:.2f}"
        if "stake-registered" in sel or "stake-input" in sel:
            return str(o["stake_reg"]) if o["stake_reg"] is not None \
                else self.slip["stake"]
        if "bet-confirmation" in sel:
            return (o["conf"] if self.slip["placed"] else None)
        if "bet-receipt-id" in sel:
            return (o["receipt"] if self.slip["placed"] else None)
        if '"booking-code"' in sel or sel.endswith("booking-code']"):
            if self.booking_clicks and o["code"]:
                return o["code"]
            return None
        return None


@pytest.fixture
def patched_rpc(monkeypatch):
    def _apply(fake: _FakeCompanion):
        async def _impl(user_id, frame, timeout=30.0):
            return await fake.rpc(user_id, frame, timeout=timeout)

        class _Shim:
            companion_mode = None
            _bridge_rpc = staticmethod(_impl)
        monkeypatch.setitem(__import__("sys").modules,
                            "routes.companion_routes", _Shim)
        return fake
    return _apply


def _run(coro):
    return asyncio.get_event_loop().run_until_complete(coro)


MOCK_URL = "/companion/mock/slip.html"


# ─── Safety primitives ───────────────────────────────────────────
def test_is_mock_accepts_companion_mock_paths():
    assert _is_mock("/companion/mock/slip.html")
    assert _is_mock("http://localhost:7777/mock/slip")
    assert not _is_mock("https://www.betway.com/sports")
    assert not _is_mock("https://www.betway.co.za/soccer")


def test_bridge_refuses_real_placement(patched_rpc):
    fake = patched_rpc(_FakeCompanion())
    out = _run(run_bridge_parlay(None, "u", {
        "betway_url": "https://www.betway.com/sports",
        "stake": 100, "action": "place",
        "selections": [{"market_label": "1X2", "pick": "Home", "odds": 1.8}],
    }))
    assert out["success"] is False
    assert out["stage"] == "needs_review"
    assert fake.sent == []
    assert fake.place_bet_clicks == 0


def test_bridge_empty_selections_rejected(patched_rpc):
    fake = patched_rpc(_FakeCompanion())
    out = _run(run_bridge_parlay(None, "u", {
        "betway_url": MOCK_URL, "stake": 10,
        "action": "booking_code", "selections": [],
    }))
    assert out["success"] is False
    assert out["stage"] == "no_selections"
    assert fake.sent == []
    assert fake.place_bet_clicks == 0


# ─── Verification pause ──────────────────────────────────────────
def test_bridge_verification_pause_yields_needs_review(patched_rpc):
    fake = patched_rpc(_FakeCompanion(pause_on="bridge.navigate"))
    out = _run(run_bridge_parlay(None, "u", {
        "betway_url": MOCK_URL, "stake": 50, "action": "booking_code",
        "selections": [{"market_label": "1X2", "pick": "Home", "odds": 1.8}],
    }))
    assert out["success"] is False
    assert out["stage"] == "needs_review"
    assert "paused" in out["message"].lower() or "verif" in out["message"].lower()
    assert fake.place_bet_clicks == 0


# ─── Booking-code happy path ─────────────────────────────────────
def test_bridge_booking_code_flow_against_mock(patched_rpc):
    fake = patched_rpc(_FakeCompanion(fake_booking_code="MOCK-BC-123"))
    out = _run(run_bridge_parlay(None, "u", {
        "betway_url": MOCK_URL, "stake": 100, "action": "booking_code",
        "selections": [
            {"market_label": "1X2",  "pick": "Home", "odds": 1.8},
            {"market_label": "BTTS", "pick": "Yes",  "odds": 1.9},
        ],
    }))
    assert out["success"] is True
    assert out["stage"] == "booking_code"
    assert out["booking_code"] == "MOCK-BC-123"
    assert out["slip_count"] == 2
    assert out["screenshot_b64"].startswith("SEEN")
    # SAFETY: no place-bet click ever fired for the booking-code flow.
    assert fake.place_bet_clicks == 0


# ─── Place-bet happy path on the mock ────────────────────────────
def test_bridge_place_on_mock_succeeds(patched_rpc):
    fake = patched_rpc(_FakeCompanion())
    out = _run(run_bridge_parlay(None, "u", {
        "betway_url": MOCK_URL, "stake": "10", "action": "place",
        "selections": [
            {"market_label": "1X2", "pick": "Home", "odds": 2.0},
            {"market_label": "O/U", "pick": "Over", "odds": 1.5},
        ],
    }))
    assert out["success"] is True, out
    assert out["stage"] == "placed"
    assert out["bet_id"].startswith("MOCK-RCPT-")
    assert out["slip_count"] == 2
    assert abs(out["slip_odds"] - 3.0) < 1e-6
    assert fake.place_bet_clicks == 1   # mock button only


# ─── Place-bet refuses when confirmation is missing ──────────────
def test_bridge_place_on_mock_requires_confirmation(patched_rpc):
    fake = patched_rpc(_FakeCompanion(fake_confirmation=None))
    out = _run(run_bridge_parlay(None, "u", {
        "betway_url": MOCK_URL, "stake": "10", "action": "place",
        "selections": [{"market_label": "1X2", "pick": "Home", "odds": 1.8}],
    }))
    assert out["success"] is False
    assert out["stage"] == "placement_not_confirmed"
    # Click dispatched against the mock, but no confirmation surfaced
    # so the runner refuses to claim success.
    assert fake.place_bet_clicks == 1


# ─── Ported check: require_all_legs ──────────────────────────────
def test_bridge_require_all_legs_aborts_when_a_leg_is_skipped(patched_rpc):
    fake = patched_rpc(_FakeCompanion(add_leg_fail_idx=1))
    out = _run(run_bridge_parlay(None, "u", {
        "betway_url": MOCK_URL, "stake": "10", "action": "place",
        "require_all_legs": True,
        "selections": [
            {"market_label": "1X2", "pick": "Home", "odds": 2.0},
            {"market_label": "O/U", "pick": "Over", "odds": 1.5},
            {"market_label": "BTTS","pick": "Yes",  "odds": 1.9},
        ],
    }))
    assert out["success"] is False
    assert out["stage"] == "legs_missing"
    assert len(out["skipped_selections"]) == 1
    # No placement ever dispatched because we aborted before stake.
    assert fake.place_bet_clicks == 0


# ─── Ported check: slip_count_mismatch when nothing attached ────
def test_bridge_slip_count_mismatch_when_no_leg_attaches(patched_rpc):
    fake = patched_rpc(_FakeCompanion(add_leg_fail_idx=0))
    out = _run(run_bridge_parlay(None, "u", {
        "betway_url": MOCK_URL, "stake": "10", "action": "place",
        # Single leg that fails to add → nothing on slip
        "selections": [{"market_label": "1X2", "pick": "Home", "odds": 1.8}],
    }))
    assert out["success"] is False
    assert out["stage"] == "slip_count_mismatch"
    assert out["slip_count"] == 0
    assert fake.place_bet_clicks == 0


# ─── Ported check: stake_not_registered ─────────────────────────
def test_bridge_stake_not_registered(patched_rpc):
    fake = patched_rpc(_FakeCompanion(fake_stake_reg="0"))
    out = _run(run_bridge_parlay(None, "u", {
        "betway_url": MOCK_URL, "stake": "25", "action": "place",
        "selections": [{"market_label": "1X2", "pick": "Home", "odds": 2.0}],
    }))
    assert out["success"] is False
    assert out["stage"] == "stake_not_registered"
    assert fake.place_bet_clicks == 0


# ─── Ported check: odds band rejection (min) ────────────────────
def test_bridge_odds_rejected_below_min(patched_rpc):
    fake = patched_rpc(_FakeCompanion())
    out = _run(run_bridge_parlay(None, "u", {
        "betway_url": MOCK_URL, "stake": "10", "action": "place",
        "min_odds": 5.0,
        "selections": [
            {"market_label": "1X2", "pick": "Home", "odds": 1.8},
            {"market_label": "O/U", "pick": "Over", "odds": 1.5},
        ],
    }))
    assert out["success"] is False
    assert out["stage"] == "odds_rejected"
    assert "min_odds" in out["message"]
    assert fake.place_bet_clicks == 0


# ─── Ported check: odds band rejection (max) ────────────────────
def test_bridge_odds_rejected_above_max(patched_rpc):
    fake = patched_rpc(_FakeCompanion())
    out = _run(run_bridge_parlay(None, "u", {
        "betway_url": MOCK_URL, "stake": "10", "action": "place",
        "max_odds": 2.0,
        "selections": [
            {"market_label": "1X2", "pick": "Home", "odds": 2.0},
            {"market_label": "O/U", "pick": "Over", "odds": 1.5},
        ],
    }))
    assert out["success"] is False
    assert out["stage"] == "odds_rejected"
    assert "max_odds" in out["message"]
    assert fake.place_bet_clicks == 0


# ─── Ported check: odds_unreadable ──────────────────────────────
def test_bridge_odds_unreadable(patched_rpc):
    fake = patched_rpc(_FakeCompanion(fake_odds=""))
    out = _run(run_bridge_parlay(None, "u", {
        "betway_url": MOCK_URL, "stake": "10", "action": "place",
        "min_odds": 1.5,
        "selections": [
            {"market_label": "1X2", "pick": "Home", "odds": 2.0},
        ],
    }))
    assert out["success"] is False
    assert out["stage"] == "odds_unreadable"
    assert fake.place_bet_clicks == 0


# ─── Ported check: booking_code_not_found ───────────────────────
def test_bridge_booking_code_not_found(patched_rpc):
    fake = patched_rpc(_FakeCompanion(fake_booking_code=""))
    out = _run(run_bridge_parlay(None, "u", {
        "betway_url": MOCK_URL, "stake": 10, "action": "booking_code",
        "selections": [{"market_label": "1X2", "pick": "Home", "odds": 1.8}],
    }))
    assert out["success"] is False
    assert out["stage"] == "booking_code_not_found"
    assert fake.place_bet_clicks == 0


# ─── Ported check: transport failure maps to bridge_error ────────
def test_bridge_transport_error_maps_cleanly(patched_rpc, monkeypatch):
    fake = patched_rpc(_FakeCompanion())
    # Patch _bridge_rpc on the shim to always raise.
    import sys
    shim = sys.modules["routes.companion_routes"]
    async def _boom(user_id, frame, timeout=30.0):
        raise RuntimeError("companion_offline")
    shim._bridge_rpc = staticmethod(_boom)
    out = _run(run_bridge_parlay(None, "u", {
        "betway_url": MOCK_URL, "stake": "10", "action": "place",
        "selections": [{"market_label": "1X2", "pick": "Home", "odds": 1.8}],
    }))
    assert out["success"] is False
    assert out["stage"] == "bridge_error"
    assert "companion_offline" in out["message"]
    assert fake.place_bet_clicks == 0
