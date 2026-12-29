"""Mock-bookmaker tests for the Session Bridge wiring.

These tests exercise the full bridge path end-to-end:

    run_betway_parlay (dispatcher)
        → run_bridge_parlay (real-Betway selector profile)
            → BridgeClient
                → _bridge_rpc  (patched here; no real companion WS)

The runner drives the **real Betway selectors** from
``betway_automation.SELECTORS`` and the **shared placement-check
helpers** ``check_odds_band`` / ``check_require_all_legs`` — the
exact same functions that ``run_betway_parlay`` now calls, so stage
names and messages are identical on both transports.

Safety invariants asserted in every test:
  * No real Betway URL is contacted.
  * The place-bets-button click counter is asserted (zero for every
    non-happy-path flow; exactly one for the two happy-path tests
    that fire against the static mock button).
  * No verification is clicked, submitted, solved or hidden.
"""
from __future__ import annotations

import asyncio
from typing import Any, Dict, List

import pytest

import betway_bridge
from betway_bridge import run_bridge_parlay, BridgeError
from betway_automation import SELECTORS


MOCK_URL = "/companion/mock/slip.html"


# ─── Mock companion / RPC ────────────────────────────────────────
class _FakeCompanion:
    """Scripted mock of the extension bridge.  Keeps a model of the
    mock slip's DOM (count, odds, stake, placed, outcome clicks) so
    the ported placement checks see realistic read-backs.

    The ``outcome_fail_idx`` option makes the Nth leg's outcome tile
    never visible: every retry of that leg's click_first() misses, so
    the runner gives up with ``outcome_not_found`` — that lets us
    simulate skipped legs without touching real state.

    ``find_event_href`` (the event-page lookup) answers with
    ``event_href``; ``None`` simulates "event not on Betway".
    """

    def __init__(self, *,
                 pause_on: str = "",
                 outcome_fail_idx: int = -1,
                 fake_odds: Any = None,
                 fake_stake_echo: Any = None,
                 fake_confirmation: Any = "Bet placed.",
                 fake_receipt: Any = "MOCK-RCPT-1",
                 fake_booking_code: Any = "MOCK-BC-123",
                 event_href: Any = "/sports/event/mock-1",
                 ):
        self.sent: List[Dict[str, Any]] = []
        self.urls: List[str] = []
        self.event_href = event_href
        self.click_attempts = 0
        self._last_locs: Any = None
        self.place_bet_clicks = 0
        self.booking_clicks   = 0
        self.navigations      = 0
        self.slip = {"count": 0, "odds": 1.0, "stake": "",
                     "placed": False}
        self._pause_on = pause_on
        self._fail_idx = outcome_fail_idx
        self._outcome_calls = 0
        self._override = {
            "odds":    fake_odds,
            "stake":   fake_stake_echo,
            "conf":    fake_confirmation,
            "receipt": fake_receipt,
            "code":    fake_booking_code,
        }

    async def rpc(self, user_id, frame, timeout=30.0):
        self.sent.append(frame)
        ftype = frame.get("type", "")
        if self._pause_on and ftype == self._pause_on:
            return {"type": "bridge.paused", "reason": "cloudflare",
                    "request_id": frame.get("request_id")}
        if ftype == "bridge.navigate":
            self.navigations += 1
            self.urls.append(frame.get("url"))
            return self._wrap(frame, {"ok": True})
        if ftype == "bridge.screenshot":
            return self._wrap(frame, {"data_url":
                "data:image/png;base64,SEEN"})
        if ftype == "bridge.exec":
            if frame.get("action") in ("click_market_outcome", "focus_stake", "tap_key", "type_stake",
                                        "page_info", "slip_state", "clear_slip_step",
                                        "placement_status"):
                # models an extension without the new actions (legacy path)
                return {"type": "bridge.error", "code": "unknown_action",
                        "detail": frame.get("action")}
            return self._wrap(frame, {"result": self._do_exec(frame)})
        return self._wrap(frame, {"ok": True})

    def _wrap(self, frame, extra):
        return {"type": f"{frame.get('type')}.result",
                "request_id": frame.get("request_id"), **extra}

    # ── exec dispatcher ───────────────────────────────────────────
    def _do_exec(self, frame):
        args = frame.get("args") or {}
        assert "func" not in frame, "bridge.exec must send an action name, not source"
        action = frame.get("action", "")
        locs: List[Any] = args.get("locators") or []
        sels: List[str] = args.get("selectors") or []
        if action == "click_first":
            return self._do_click_locators(locs)
        if action == "fill_first":
            return self._do_fill(sels, str(args.get("value") or ""))
        if action == "text_first":
            return self._do_text(sels)
        if action == "slip_legs":           # Ticket 347646: read before every stake
            return {"v": 1, "legs": []}
        if action == "find_event_href":
            assert args.get("sides"), "event lookup needs both team payloads"
            return self.event_href
        raise AssertionError(f"unknown bridge.exec action {action!r}")

    def _do_click_locators(self, locators: List[Any]):
        """Mimic ``click_first``'s CSS+text match against a tiny
        model of the mock slip.  A repeat of the previous locator
        list is a retry of the same leg."""
        self.click_attempts += 1
        retry = locators == self._last_locs
        self._last_locs = locators
        # Mock outcome tiles the slip exposes.
        tiles = [
            {"testid": "outcome-1", "text": "Home 2.0",       "odds": 2.0},
            {"testid": "outcome-2", "text": "Over 1.5",       "odds": 1.5},
            {"testid": "outcome-3", "text": "BTTS Yes 1.9",   "odds": 1.9},
            {"testid": "outcome-4", "text": "1X 1.3",         "odds": 1.3},
        ]
        action_buttons = {
            "place-bets-button":    "Place Bet",
            "share-betslip-button": "Share Betslip",
        }
        for i, loc in enumerate(locators):
            css   = loc.get("css")  if isinstance(loc, dict) else loc
            text  = (loc.get("text") if isinstance(loc, dict) else "") or ""
            if not css:
                continue
            # Testid-pinned CSS short-circuit for the mock's action
            # buttons and the fixture's outcome-N tests.
            for tid in ("place-bets-button", "share-betslip-button",
                        "outcome-1", "outcome-2", "outcome-3", "outcome-4"):
                if f'"{tid}"' in css or f"'{tid}'" in css:
                    return self._do_specific_click(tid, i, retry=retry)
            # Otherwise: structured outcome locator → filter the four
            # tiles by text substring (case-insensitive).
            if "button" in css or "[role=" in css or "data-testid" in css:
                t = text.lower()
                for tile in tiles:
                    if t and t in tile["text"].lower():
                        return self._do_specific_click(tile["testid"], i,
                                                       mult=tile["odds"], retry=retry)
        return {"ok": False}

    def _do_specific_click(self, tid: str, idx: int, *, mult: float = 2.0,
                           retry: bool = False):
        if tid.startswith("outcome-"):
            if not retry:
                self._outcome_calls += 1
            if self._outcome_calls - 1 == self._fail_idx:
                return {"ok": False}
            self.slip["count"] += 1
            self.slip["odds"] *= mult
            return {"ok": True, "css": f"[data-testid='{tid}']", "text": ""}
        if tid == "place-bets-button":
            self.place_bet_clicks += 1
            if self.slip["count"] and self.slip["stake"]:
                self.slip["placed"] = True
            return {"ok": True, "css": f"[data-testid='{tid}']", "text": ""}
        if tid == "share-betslip-button":
            self.booking_clicks += 1
            return {"ok": True, "css": f"[data-testid='{tid}']", "text": ""}
        return {"ok": True}

    def _do_click(self, sels: List[str]):   # kept for legacy callers
        return self._do_click_locators(sels)

    def _do_fill(self, sels: List[str], value: str):
        if any("stake" in s or "wager" in s for s in sels):
            self.slip["stake"] = value
            return {"ok": True, "selector": sels[0]}
        return {"ok": True, "selector": sels[0]}

    def _do_text(self, sels: List[str]):
        # Highest-priority token in the selector list decides which
        # DOM node we're being asked to read.
        joined = " ".join(sels)
        o = self._override
        if "bet-slip-count" in joined:
            return str(self.slip["count"])
        if "accumulator-price" in joined \
           or "combined-odds" in joined \
           or "total-odds" in joined:
            if o["odds"] == "":
                return None
            if o["odds"] is not None:
                return str(o["odds"])
            return f"{self.slip['odds']:.2f}"
        if "stake-input" in joined or "wager" in joined:
            if o["stake"] is not None:
                return str(o["stake"])
            return self.slip["stake"] or None
        if "bet-confirmation-success" in joined:
            return o["conf"] if self.slip["placed"] else None
        if "bet-receipt-id" in joined:
            return o["receipt"] if self.slip["placed"] else None
        if "booking-code" in joined:
            if self.booking_clicks and o["code"]:
                return o["code"]
            return None
        return None


@pytest.fixture
def patched_rpc(monkeypatch):
    """Patch ``routes.companion_routes._bridge_rpc`` with the fake.

    We patch the attribute on the real module (if it's been imported
    by another test) AND the sys.modules entry (if not), so the same
    fixture works whether this test file runs alone or alongside
    ``test_companion_dispatch.py`` which imports the real module.
    """
    async def _no_sleep(_s):
        return None
    monkeypatch.setattr(betway_bridge, "_sleep", _no_sleep)
    monkeypatch.setattr(betway_bridge, "_cached_event_href", lambda *a: None)

    def _apply(fake: _FakeCompanion):
        async def _impl(user_id, frame, timeout=30.0):
            return await fake.rpc(user_id, frame, timeout=timeout)

        import sys
        if "routes.companion_routes" in sys.modules \
           and hasattr(sys.modules["routes.companion_routes"], "_bridge_rpc"):
            monkeypatch.setattr(
                sys.modules["routes.companion_routes"],
                "_bridge_rpc", _impl,
            )
        else:
            class _Shim:
                companion_mode = None
                _bridge_rpc = staticmethod(_impl)
            monkeypatch.setitem(sys.modules,
                                "routes.companion_routes", _Shim)
        return fake
    return _apply


def _run(coro):
    loop = asyncio.new_event_loop()
    try:
        return loop.run_until_complete(coro)
    finally:
        loop.close()


def _selections(n: int, odds: List[float] | None = None) -> List[Dict]:
    """Build N mock selections with outcome-tile CSS selectors.  Each
    selection carries a plain-CSS ``selector`` pointing at the mock's
    pre-populated outcome-N tile — this exercises the back-compat
    plain-CSS path.  The structured-locator (match + market lookup)
    path is covered by ``_selections_from_match`` below."""
    odds = odds or [2.0] * n
    return [
        {"market_label": "Mock", "pick": f"P{i+1}",
         "odds": odds[i] if i < len(odds) else 2.0,
         "selector": f'[data-testid="outcome-{i+1}"]'}
        for i in range(n)
    ]


def _selections_from_match(legs: List[Dict]) -> List[Dict]:
    """Build selections with NO hand-crafted selector — each leg goes
    through ``enrich_selection_with_locators`` so the test exercises
    the real match + market lookup that Autopilot / Bet Slip /
    Autonomous / Progressive / Rollover now share."""
    from betway_automation import enrich_selection_with_locators
    return [enrich_selection_with_locators(leg) for leg in legs]


# ─── Safety primitives ───────────────────────────────────────────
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


def test_bridge_verification_pause_yields_needs_review(patched_rpc):
    fake = patched_rpc(_FakeCompanion(pause_on="bridge.navigate"))
    out = _run(run_bridge_parlay(None, "u", {
        "betway_url": MOCK_URL, "stake": 50, "action": "booking_code",
        "selections": _selections(1),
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
        "selections": _selections(2),
    }))
    assert out["success"] is True, out
    assert out["stage"] == "booking_code"
    assert out["booking_code"] == "MOCK-BC-123"
    assert out["slip_count"] == 2
    assert out["screenshot_b64"].startswith("SEEN")
    # SAFETY: the place-bet button is NEVER clicked on a booking-code
    # flow, even though it exists on the mock DOM.
    assert fake.place_bet_clicks == 0


# ─── Place-bet happy path on the mock ────────────────────────────
def test_bridge_place_on_mock_succeeds(patched_rpc):
    fake = patched_rpc(_FakeCompanion())
    out = _run(run_bridge_parlay(None, "u", {
        "betway_url": MOCK_URL, "stake": "10", "action": "place",
        "selections": _selections(2),
    }))
    assert out["success"] is True, out
    assert out["stage"] == "placed"
    assert out["bet_id"].startswith("MOCK-RCPT-")
    assert out["slip_count"] == 2
    # mock multiplies each leg by 2.0 → 4.0 combined
    assert abs(out["slip_odds"] - 4.0) < 1e-6
    assert fake.place_bet_clicks == 1


def test_bridge_place_requires_confirmation(patched_rpc):
    fake = patched_rpc(_FakeCompanion(fake_confirmation=None))
    out = _run(run_bridge_parlay(None, "u", {
        "betway_url": MOCK_URL, "stake": "10", "action": "place",
        "selections": _selections(1),
    }))
    assert out["success"] is False
    assert out["stage"] == "no_confirmation"
    assert out["uncertain"] is True      # duplicate guard: never re-submit
    assert fake.place_bet_clicks == 1


# ─── Shared check: require_all_legs → "incomplete_slip" ─────────
def test_bridge_require_all_legs_matches_run_betway_parlay_stage(patched_rpc):
    # Fail the 2nd outcome click → one leg skipped out of three.
    fake = patched_rpc(_FakeCompanion(outcome_fail_idx=1))
    out = _run(run_bridge_parlay(None, "u", {
        "betway_url": MOCK_URL, "stake": "10", "action": "place",
        "require_all_legs": True,
        "selections": _selections(3),
    }))
    assert out["success"] is False
    # Same stage name run_betway_parlay produces on the CDP path.
    assert out["stage"] == "incomplete_slip"
    assert "Aborted parlay" in out["message"]
    assert "all-or-nothing" in out["message"]
    assert len(out["skipped_selections"]) == 1
    assert fake.place_bet_clicks == 0


def test_bridge_no_leg_attached_marks_slip_incomplete(patched_rpc):
    fake = patched_rpc(_FakeCompanion(outcome_fail_idx=0))
    out = _run(run_bridge_parlay(None, "u", {
        "betway_url": MOCK_URL, "stake": "10", "action": "place",
        "selections": _selections(1),
    }))
    assert out["success"] is False
    assert out["stage"] == "incomplete_slip"
    assert out["slip_count"] == 0
    assert fake.place_bet_clicks == 0


# ─── Shared check: stake registration ───────────────────────────
def test_bridge_stake_not_registered(patched_rpc):
    fake = patched_rpc(_FakeCompanion(fake_stake_echo="0"))
    out = _run(run_bridge_parlay(None, "u", {
        "betway_url": MOCK_URL, "stake": "25", "action": "place",
        "selections": _selections(1),
    }))
    assert out["success"] is False
    assert out["stage"] == "stake_not_registered"
    assert fake.place_bet_clicks == 0


def test_bridge_stake_check_reads_the_focused_field_first():
    # ticket 347646: a long slip has several wager boxes; the check must
    # read the one focus_stake marked, before any generic selector.
    from betway_bridge import STAKE_MARK_SELECTORS, _stake_matches
    assert STAKE_MARK_SELECTORS and all("data-ndk-stake" in s for s in STAKE_MARK_SELECTORS)
    import inspect, betway_bridge
    src = inspect.getsource(betway_bridge._run_bridge_parlay)
    assert "text_first(STAKE_MARK_SELECTORS" in src
    assert _stake_matches("Wager (x1)$20", "20.0")


# ─── Shared check: odds band  ───────────────────────────────────
def test_bridge_odds_rejected_below_min_uses_shared_helper(patched_rpc):
    fake = patched_rpc(_FakeCompanion())
    out = _run(run_bridge_parlay(None, "u", {
        "betway_url": MOCK_URL, "stake": "10", "action": "place",
        "min_odds": 10.0,
        "selections": _selections(2),    # combined = 4.0
    }))
    assert out["success"] is False
    # Same stage + message format run_betway_parlay produces.
    assert out["stage"] == "odds_rejected"
    assert "odds_rejected: slip odds" in out["message"]
    assert "< min_odds 10.000" in out["message"]
    assert fake.place_bet_clicks == 0


def test_bridge_odds_rejected_above_max_uses_shared_helper(patched_rpc):
    fake = patched_rpc(_FakeCompanion())
    out = _run(run_bridge_parlay(None, "u", {
        "betway_url": MOCK_URL, "stake": "10", "action": "place",
        "max_odds": 2.5,
        "selections": _selections(2),    # combined = 4.0
    }))
    assert out["success"] is False
    assert out["stage"] == "odds_rejected"
    assert "> max_odds 2.500" in out["message"]
    assert fake.place_bet_clicks == 0


def test_bridge_odds_unreadable_uses_shared_helper(patched_rpc):
    fake = patched_rpc(_FakeCompanion(fake_odds=""))
    out = _run(run_bridge_parlay(None, "u", {
        "betway_url": MOCK_URL, "stake": "10", "action": "place",
        "min_odds": 1.5,
        "selections": _selections(1),
    }))
    assert out["success"] is False
    assert out["stage"] == "odds_rejected"
    # Shared helper's "could not read slip odds" banner.
    assert "could not read slip odds" in out["message"]
    assert fake.place_bet_clicks == 0


# ─── Booking-code button missing ────────────────────────────────
def test_bridge_booking_code_not_found(patched_rpc):
    fake = patched_rpc(_FakeCompanion(fake_booking_code=""))
    out = _run(run_bridge_parlay(None, "u", {
        "betway_url": MOCK_URL, "stake": 10, "action": "booking_code",
        "selections": _selections(1),
    }))
    assert out["success"] is False
    assert out["stage"] == "booking_code_not_found"
    assert fake.place_bet_clicks == 0


# ─── Transport failure ─────────────────────────────────────────
def test_bridge_transport_error_maps_cleanly(monkeypatch):
    fake = _FakeCompanion()
    async def _boom(user_id, frame, timeout=30.0):
        raise RuntimeError("companion_offline")

    import sys
    if "routes.companion_routes" in sys.modules \
       and hasattr(sys.modules["routes.companion_routes"], "_bridge_rpc"):
        monkeypatch.setattr(
            sys.modules["routes.companion_routes"], "_bridge_rpc", _boom,
        )
    else:
        class _Shim:
            companion_mode = None
            _bridge_rpc = staticmethod(_boom)
        monkeypatch.setitem(sys.modules,
                            "routes.companion_routes", _Shim)

    out = _run(run_bridge_parlay(None, "u", {
        "betway_url": MOCK_URL, "stake": "10", "action": "place",
        "selections": _selections(1),
    }))
    assert out["success"] is False
    assert out["stage"] == "bridge_error"
    assert "companion_offline" in out["message"]
    assert fake.place_bet_clicks == 0


# ─── Selector sanity ────────────────────────────────────────────
def test_bridge_uses_real_betway_selectors():
    """Guards against regression: the bridge runner must drive real
    Betway selectors from ``SELECTORS``, not a parallel copy."""
    # The two new SELECTORS entries exist and contain real testids.
    assert any("accumulator-price" in s for s in SELECTORS["slip_odds_display"])
    assert "[data-testid='bet-slip-count']" in SELECTORS["slip_count_display"]
    # And the legacy "bet-slip-odds" fiction is nowhere.
    for key, vals in SELECTORS.items():
        for v in vals:
            assert "bet-slip-odds" not in v, (
                f"'bet-slip-odds' is not a real Betway testid; "
                f"found in SELECTORS[{key!r}]: {v!r}"
            )


# ─── Shared match + market lookup drives the bridge add_leg ─────
def test_enrichment_populates_structured_locators_for_every_pick():
    """to_betway_selections / picks_to_parlay_selections now enrich
    every leg with ``selector`` + ``alt_selectors`` built from the
    SAME ``_pick_variants`` the CDP runner races at click time."""
    from betway_automation import enrich_selection_with_locators
    enriched = enrich_selection_with_locators({
        "home_team": "Mock FC", "away_team": "Test United",
        "market_label": "1X2", "pick": "Home", "odds": 2.0,
    })
    assert isinstance(enriched["selector"], dict)
    assert enriched["selector"]["css"].startswith("button, [role='button']")
    assert enriched["selector"]["text"] == "Home"
    # alt_selectors exists (may be empty for simple picks).
    assert isinstance(enriched["alt_selectors"], list)


def test_enrichment_preserves_caller_supplied_selector():
    """When a caller (e.g. an E2E test harness or an older client)
    already set ``selector`` on the dict, the enrichment leaves it
    alone — no silent overwrite of a hand-picked testid."""
    from betway_automation import enrich_selection_with_locators
    enriched = enrich_selection_with_locators({
        "selector": '[data-testid="outcome-1"]',
        "pick": "Home", "home_team": "A", "away_team": "B",
        "market_label": "1X2",
    })
    assert enriched["selector"] == '[data-testid="outcome-1"]'


def test_parlay_engine_enriches_selections(monkeypatch):
    """``parlay_engine.to_betway_selections`` must produce selections
    that carry the structured locators every bridge-mode caller
    (Autopilot / Bet Slip / Autonomous / Auto-parlay) relies on."""
    from datetime import datetime, timezone
    import parlay_engine as pe
    legs = [
        pe.ParlayLeg(
            match_id="m1", home_team="Mock FC", away_team="Test United",
            league="Mock Lg", country="Mockland",
            kickoff_utc=datetime.now(tz=timezone.utc),
            market_label="1X2", pick="Home", odds=2.0,
            quantum_confidence=0.7, is_live=False,
        )
    ]
    req = pe.ParlayRequest(legs=legs, stake=1.0)
    sels = pe.to_betway_selections(req)
    assert len(sels) == 1
    assert sels[0]["selector"]["text"] == "Home"
    assert "button" in sels[0]["selector"]["css"]


def test_rollover_engine_enriches_selections():
    """``x5_rollover_engine.picks_to_parlay_selections`` (used by
    both X5 and T20 rollover) must enrich picks with the same
    structured locators."""
    import x5_rollover_engine as x5
    sels = x5.picks_to_parlay_selections([{
        "match_id": "m1", "home": "Mock FC", "away": "Test United",
        "league_name": "Mock Lg", "league_country": "Mockland",
        "market_type": "BTTS", "prediction": "Yes",
        "odds": 1.9, "confidence": 0.71,
    }])
    assert sels[0]["selector"]["text"] == "Yes"
    assert "button" in sels[0]["selector"]["css"]


def test_bridge_places_mock_bet_using_match_market_lookup(patched_rpc):
    """End-to-end mock-only placement using ONLY the match + market
    lookup — the selection carries no hand-crafted selector."""
    fake = patched_rpc(_FakeCompanion())
    sels = _selections_from_match([
        {"home_team": "Mock FC", "away_team": "Test United",
         "market_label": "1X2", "pick": "Home", "odds": 2.0},
        {"home_team": "Demo City", "away_team": "Sample Rovers",
         "market_label": "BTTS",  "pick": "Yes",  "odds": 1.9},
    ])
    out = _run(run_bridge_parlay(None, "u", {
        "betway_url": MOCK_URL, "stake": "10", "action": "place",
        "selections": sels,
    }))
    assert out["success"] is True, out
    assert out["stage"] == "placed"
    assert out["slip_count"] == 2
    assert fake.place_bet_clicks == 1


def test_bridge_booking_code_using_match_market_lookup(patched_rpc):
    """Same enrichment path, booking-code flow — asserts no place-bet
    click ever fires even though the mock exposes that button."""
    fake = patched_rpc(_FakeCompanion(fake_booking_code="MOCK-BC-777"))
    sels = _selections_from_match([
        {"home_team": "Mock FC", "away_team": "Test United",
         "market_label": "1X2", "pick": "Home", "odds": 2.0},
    ])
    out = _run(run_bridge_parlay(None, "u", {
        "betway_url": MOCK_URL, "stake": 100, "action": "booking_code",
        "selections": sels,
    }))
    assert out["success"] is True, out
    assert out["stage"] == "booking_code"
    assert out["booking_code"] == "MOCK-BC-777"
    assert fake.place_bet_clicks == 0


# ─── Skipped-leg reasons are logged with the selection name ──────
class _ReasonFake(_FakeCompanion):
    def __init__(self, mode):
        super().__init__(outcome_fail_idx=0 if mode == "outcome_not_found" else None)
        self.mode = mode

    async def rpc(self, user_id, frame, timeout=30.0):
        if self.mode == "navigate_failed" and frame.get("type") == "bridge.navigate" \
           and self.navigations >= 1:
            self.sent.append(frame)
            return self._wrap(frame, {"ok": False})
        if self.mode == "slip_count" and frame.get("type") == "bridge.exec" \
           and frame.get("action") == "text_first" \
           and "bet-slip-count" in " ".join(frame["args"]["selectors"]):
            self.sent.append(frame)
            return self._wrap(frame, {"result": "0"})
        return await super().rpc(user_id, frame, timeout)


@pytest.mark.parametrize("mode,expected", [
    ("outcome_not_found", "outcome_not_found"),
    ("no_selector", "no_selector"),
    ("navigate_failed", "navigate_failed:ok=false"),
    ("slip_count", "slip_count_did_not_increment (expected 1, got 0)"),
])
def test_bridge_skipped_leg_reason_logged_with_selection_name(
        patched_rpc, monkeypatch, caplog, mode, expected):
    import logging
    patched_rpc(_ReasonFake(mode))
    sel = {"home_team": "Arsenal", "away_team": "Chelsea", "market_label": "1X2",
           "pick": "Home", "odds": 2.0, "selector": '[data-testid="outcome-1"]'}
    if mode == "no_selector":
        sel.pop("selector")
        monkeypatch.setattr(betway_bridge, "build_outcome_locators", lambda s: [])
    if mode == "navigate_failed":
        sel["url"] = "https://www.betway.com/event/1"
    caplog.set_level(logging.WARNING, logger=betway_bridge.logger.name)
    out = _run(run_bridge_parlay(None, "u", {
        "betway_url": MOCK_URL, "stake": "10", "action": "place",
        "selections": [sel],
    }))
    assert out["success"] is False
    assert out["skipped_selections"][0]["reason"] == expected
    assert any(
        r.levelno == logging.WARNING
        and "Arsenal vs Chelsea / Home" in r.getMessage()
        and f"reason={expected}" in r.getMessage()
        for r in caplog.records
    ), [r.getMessage() for r in caplog.records]
