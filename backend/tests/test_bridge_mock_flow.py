"""Mock-bookmaker tests for the Session Bridge wiring.

These tests exercise the full bridge path:

    run_betway_parlay (dispatcher)
        → run_bridge_parlay
            → BridgeClient
                → _bridge_rpc  (patched here; no real companion WS)

No bet is placed.  No real Betway URL is contacted.  The ``betway_url``
is always a ``/companion/mock/...`` path so the bridge runner is allowed
to complete the mock flow; a non-mock URL under bridge mode should
return a ``needs_review`` result instead, which we also assert.
"""
from __future__ import annotations

import asyncio
import pytest

import betway_bridge
from betway_bridge import run_bridge_parlay, BridgeError, _is_mock


# ─── Helpers — fake out the companion RPC layer ───────────────────
class _FakeCompanion:
    """Collects every frame the runner sends and replies per a scripted
    dict keyed by frame ``type``.  Exposes a ``place_bet_clicks`` counter
    so the "no bets placed" invariant can be asserted precisely."""

    def __init__(self, scripted):
        self.scripted = scripted
        self.sent = []
        self.place_bet_clicks = 0

    async def rpc(self, user_id, frame, timeout=30.0):   # matches _bridge_rpc
        self.sent.append(frame)
        # Safety invariant: refuse any real placement under test.
        if frame.get("type") == "bridge.exec":
            args = frame.get("args") or {}
            sel = args.get("selector", "")
            if sel == '[data-testid="slip-place-bet"]':
                self.place_bet_clicks += 1
        ftype = frame.get("type")
        reply = self.scripted.get(ftype)
        if callable(reply):
            reply = reply(frame)
        if reply is None:
            reply = {"type": f"{ftype}.result", "ok": True}
        reply = dict(reply)
        reply.setdefault("request_id", frame.get("request_id"))
        reply.setdefault("type", f"{ftype}.result")
        return reply


@pytest.fixture
def patched_rpc(monkeypatch):
    def _apply(fake):
        async def _impl(user_id, frame, timeout=30.0):
            return await fake.rpc(user_id, frame, timeout=timeout)

        # Patch the symbol inside betway_bridge.BridgeClient._rpc's
        # late-import path.  Easier: inject a shim module.
        class _Shim:
            companion_mode = None
            _bridge_rpc = staticmethod(_impl)
        monkeypatch.setitem(__import__("sys").modules, "routes.companion_routes", _Shim)
        return fake
    return _apply


# ─── Tests ───────────────────────────────────────────────────────
def _run(coro):
    return asyncio.get_event_loop().run_until_complete(coro)


def test_is_mock_accepts_companion_mock_paths():
    assert _is_mock("/companion/mock/slip.html")
    assert _is_mock("http://localhost:7777/mock/slip")
    assert not _is_mock("https://www.betway.com/sports")
    assert not _is_mock("https://www.betway.co.za/soccer")


def test_bridge_booking_code_flow_against_mock(patched_rpc):
    fake = patched_rpc(_FakeCompanion({
        "bridge.navigate": {"type": "bridge.navigate.result", "ok": True},
        "bridge.exec": lambda f: _mock_exec(f),
        "bridge.screenshot": {"type": "bridge.screenshot.result",
                               "data_url": "data:image/png;base64,SEENA"},
    }))
    out = _run(run_bridge_parlay(
        None, "user-1",
        {
            "betway_url": "/companion/mock/slip.html",
            "stake": 100,
            "action": "booking_code",
            "selections": [
                {"market_label": "1X2", "pick": "Home", "odds": 1.8},
                {"market_label": "BTTS", "pick": "Yes",  "odds": 1.9},
            ],
        }))
    assert out["success"] is True
    assert out["stage"] == "booking_code"
    assert out["booking_code"] == "MOCK-BC-123"
    assert out["screenshot_b64"].startswith("SEEN")
    # SAFETY: no "place bet" click was ever dispatched for the
    # booking-code flow.
    assert fake.place_bet_clicks == 0


def test_bridge_refuses_real_placement(patched_rpc):
    fake = patched_rpc(_FakeCompanion({}))
    out = _run(run_bridge_parlay(
        None, "user-1",
        {
            "betway_url": "https://www.betway.com/sports",
            "stake": 100,
            "action": "place",
            "selections": [{"market_label": "1X2", "pick": "Home", "odds": 1.8}],
        }))
    assert out["success"] is False
    assert out["stage"] == "needs_review"
    # Nothing is navigated or clicked when the bridge refuses.
    assert fake.sent == []
    assert fake.place_bet_clicks == 0


def test_bridge_verification_pause_yields_needs_review(patched_rpc):
    fake = patched_rpc(_FakeCompanion({
        "bridge.navigate": {"type": "bridge.paused", "reason": "cloudflare"},
    }))
    out = _run(run_bridge_parlay(
        None, "user-1",
        {
            "betway_url": "/companion/mock/slip.html",
            "stake": 50,
            "action": "booking_code",
            "selections": [{"market_label": "1X2", "pick": "Home", "odds": 1.8}],
        }))
    assert out["success"] is False
    assert out["stage"] == "needs_review"
    assert "paused" in out["message"].lower() or "verif" in out["message"].lower()
    assert fake.place_bet_clicks == 0


def test_bridge_empty_selections_rejected(patched_rpc):
    fake = patched_rpc(_FakeCompanion({}))
    out = _run(run_bridge_parlay(None, "user-1", {
        "betway_url": "/companion/mock/slip.html",
        "stake": 10, "action": "booking_code", "selections": [],
    }))
    assert out["success"] is False
    assert out["stage"] == "no_selections"
    assert fake.sent == []


def test_bridge_place_on_mock_requires_confirmation(patched_rpc):
    """A mock-URL ``place`` flow still reads the mock's confirmation
    text before claiming success.  If the confirmation is missing the
    bridge returns a ``placement_not_confirmed`` stage — never success."""
    fake = patched_rpc(_FakeCompanion({
        "bridge.navigate": {"type": "bridge.navigate.result", "ok": True},
        "bridge.exec": lambda f: _mock_exec(f, confirmation=None),
        "bridge.screenshot": {"type": "bridge.screenshot.result",
                               "data_url": "data:image/png;base64,X"},
    }))
    out = _run(run_bridge_parlay(None, "user-1", {
        "betway_url": "/companion/mock/slip.html",
        "stake": 10, "action": "place",
        "selections": [{"market_label": "1X2", "pick": "Home", "odds": 1.8}],
    }))
    assert out["success"] is False
    assert out["stage"] == "placement_not_confirmed"
    # The mock placement click was dispatched (we're on a mock URL, so
    # it's permitted), but no real money moved — this is a static HTML
    # click only.
    assert fake.place_bet_clicks == 1


# ─── Mock extension behaviour for exec frames ─────────────────────
def _mock_exec(frame, confirmation="Placed OK on mock"):
    """Fake out the extension's isolated-world executeScript.

    Fills + clicks + text reads driven by BridgeClient all land in
    ``bridge.exec`` frames.  We pattern-match on the function source
    the runner sent and craft a believable mock reply."""
    args = frame.get("args") or {}
    func = frame.get("func", "")
    if "el.focus" in func:          # BridgeClient.fill
        return {"type": "bridge.exec.result", "result": {"ok": True}}
    if "el.click" in func:          # BridgeClient.click
        return {"type": "bridge.exec.result", "result": {"ok": True}}
    if "textContent" in func:       # BridgeClient.text
        sel = args.get("selector", "")
        if sel == '[data-testid="slip-booking-code"]':
            return {"type": "bridge.exec.result", "result": "MOCK-BC-123"}
        if sel == '[data-testid="slip-placement-confirmation"]':
            return {"type": "bridge.exec.result", "result": confirmation}
        return {"type": "bridge.exec.result", "result": None}
    return {"type": "bridge.exec.result", "result": None}
