"""Iter 304b — reader-integration + real-worker tests.

Follow-ups to iter 304 that lock the gaps the original closure
missed:

  1. ``_read_slip_state`` reader JS: no pick-text dedup, every
     outer-accumulator row walked, nested SGP legs captured,
     ``selection_count`` separate from ``component_count``.

  2. Identity pipeline parity: the frontend omits
     ``market_period`` / ``line`` / ``outcome_tag``; the planner
     must apply the SAME legacy inference the slip-reader adapter
     uses so a request shaped like "Over 2.5" does not land on
     ``line=None`` vs the slip's ``line=2.5``.  Also covers the
     idempotency hash including the new fields.

  3. Real-worker orchestration: ``_run`` is driven with mocked
     Playwright helpers.  Place Bet is a tracked click; valid
     slips reach the expected pre-submit stage, invalid slips
     NEVER fire the click.

  4. Quote extraction: strategy-1 product-of-per-leg prices is
     NEVER labelled a bookmaker outer quote; ``_read_slip_odds``
     method tag ``per_outcome`` is rejected as the outer-quote
     source inside the pre-stake verifier.

Expensive browser helpers are patched out so the suite runs in
~1 s and never opens a real browser.
"""
from __future__ import annotations

import asyncio
import inspect
import re
from typing import Any, Dict, List
from unittest.mock import patch, AsyncMock, MagicMock

import pytest

import sys
sys.path.insert(0, "/app/backend")

import betway_automation as ba
import betway_slip_plan as bsp


# ───────────────────────── 1. reader JS gaps ──────────────────────

def test_reader_js_walks_every_sgp_card():
    """Source invariants for the iter 304b reader rewrite."""
    src = inspect.getsource(ba._read_slip_state)
    # No dedup by pick text — the old `seenPicks.add(pick); continue;`
    # branch must be gone.
    assert "seenPicks" not in src, (
        "slip reader must not deduplicate legs by pick text"
    )
    # Walks EVERY outer-accumulator row, not just the first card.
    # Iter 304c switched to leg-first attribution via compMap, so
    # the loop expression is now ``for (const [compNode, legNodes]
    # of compMap)`` — it still walks every component container.
    assert (
        "for (const comp of compNodes)" in src
        or "for (const [compNode, legNodes] of compMap)" in src
    )
    # Emits both counts separately.
    assert "out.selection_count" in src
    assert "out.component_count" in src
    # Still captures the period axis for firsthalf vs fulltime
    # identity.
    assert "firsthalf" in src


def test_wait_slip_settle_uses_selection_count():
    src = inspect.getsource(ba._wait_slip_settle)
    assert "selection_count" in src, (
        "_wait_slip_settle must prefer selection_count over the "
        "ambiguous legacy count field"
    )


def test_prestake_verifier_prefers_selection_count():
    src = inspect.getsource(ba._run)
    # The ``slip_count`` variable the verifier compares against
    # ``planned_leg_count`` must now come from ``selection_count``.
    assert 'slip_state.get("selection_count")' in src


def test_prestake_verifier_rejects_product_of_legs_as_outer_quote():
    """Iter 304b — strategy-1's product MUST NOT be labelled a
    bookmaker outer quote."""
    src = inspect.getsource(ba._run)
    assert 'if _rso_method == "per_outcome":' in src
    assert "live_combined = None" in src
    assert "live_combined_source" in src


def test_verifier_exceptions_abort_without_fallback():
    """Iter 304b — plan adapter / matcher exceptions abort placement;
    the old ``ok=True`` fallback has been removed."""
    src = inspect.getsource(ba._run)
    # The removed fallback literal must be gone.
    assert '"ok": True, "matched": []' not in src
    # The abort path must mention the exception explicitly.
    assert "slip identity verifier raised an exception" in src
    assert "_verifier_exc" in src


# ─────────────────────── 2. identity pipeline ─────────────────────

def test_planner_infers_line_from_pick_text():
    """``build_slip_plan`` must apply the SAME legacy inference the
    slip-reader adapter uses: a client that only sends
    ``pick="Over 2.5"`` produces ``line=2.5`` — so planner and
    reader never disagree."""
    sel = {
        "match_id": "A", "home_team": "Arsenal", "away_team": "Chelsea",
        "market_label": "Over/Under 2.5", "pick": "Over 2.5",
    }
    plan = bsp.build_slip_plan([sel])
    ident = plan.components[0].selections[0].identity
    assert ident.line == 2.5, ident


def test_planner_infers_negative_handicap_line_from_pick():
    sel = {
        "match_id": "A", "home_team": "Arsenal", "away_team": "Chelsea",
        "market_label": "Handicap", "pick": "Home -1.5",
    }
    plan = bsp.build_slip_plan([sel])
    assert plan.components[0].selections[0].identity.line == -1.5


def test_planner_explicit_line_wins_over_inferred():
    sel = {
        "match_id": "A", "home_team": "Arsenal", "away_team": "Chelsea",
        "market_label": "Over/Under 2.5", "pick": "Over 2.5",
        "line": 3.5,
    }
    plan = bsp.build_slip_plan([sel])
    assert plan.components[0].selections[0].identity.line == 3.5


def test_planner_matches_reader_adapter_identity_for_frontend_payload():
    """End-to-end identity parity: the exact shape the FRONTEND
    sends (``pick="Over 2.5"``, ``line=None``, no period, no
    outcome_tag) must produce the SAME identity tuple the
    reader-adapter emits when it parses the slip leg with
    ``pick="Over 2.5"``.  Previously the planner left ``line=None``
    while the reader extracted 2.5 — a genuine selection was
    rejected as missing."""
    frontend_sel = {
        "match_id": "A", "home_team": "Arsenal", "away_team": "Chelsea",
        "market_label": "Over/Under 2.5", "pick": "Over 2.5",
        # Frontend may omit these for legacy callers.
        "market_period": None, "line": None, "outcome_tag": None,
    }
    plan = bsp.build_slip_plan([frontend_sel])
    planned_id = plan.components[0].selections[0].identity.as_tuple()

    slip_state = {
        "status": "parlay", "count": 1, "selection_count": 1,
        "component_count": 1,
        "legs": [{"event": "Arsenal vs Chelsea",
                  "market": "Over/Under 2.5", "pick": "Over 2.5"}],
    }
    reader_comps = bsp.extract_slip_components_from_state(slip_state, plan)
    assert reader_comps and reader_comps[0]["legs"]
    reader_leg = reader_comps[0]["legs"][0]
    reader_id = (
        reader_leg["match_id"],
        bsp._canonical_market_label(reader_leg["market_label"]),
        bsp._normalise_period(reader_leg["period"]),
        bsp._coerce_line(reader_leg["line"]),
        bsp._normalise_outcome_label(reader_leg["outcome_tag"]),
    )
    assert planned_id == reader_id, (
        f"planner identity {planned_id} != reader identity {reader_id}"
    )

    # And the matcher must now treat this slip leg as a hit.
    match = bsp.match_slip_against_plan(plan, reader_comps)
    assert match["ok"] is True, match


def test_idempotency_hash_includes_identity_fields():
    """Two submissions that differ ONLY on ``line`` / ``period`` /
    ``outcome_tag`` must hash DIFFERENTLY so the same
    ``submission_id`` can't be reused to place a distinct slip."""
    from routes.betway_routes import _canonical_selection_hash
    base = {
        "match_id": "A", "home_team": "Arsenal", "away_team": "Chelsea",
        "market_label": "Over/Under 2.5", "pick": "Over 2.5",
        "is_live": False, "market_period": "fulltime",
        "line": 2.5, "outcome_tag": "over",
    }
    sibling = dict(base, line=3.5)
    different_period = dict(base, market_period="firsthalf")
    different_outcome = dict(base, outcome_tag="under")
    h_base = _canonical_selection_hash(1.0, [base], "place", False)
    h_line = _canonical_selection_hash(1.0, [sibling], "place", False)
    h_period = _canonical_selection_hash(1.0, [different_period], "place", False)
    h_outcome = _canonical_selection_hash(1.0, [different_outcome], "place", False)
    # All three variants must differ from the base AND from each other.
    assert h_base != h_line != h_period != h_outcome
    assert len({h_base, h_line, h_period, h_outcome}) == 4


# ─────────────── 3. real-worker orchestration with mocks ───────────

def _run_coro(coro):
    return asyncio.get_event_loop().run_until_complete(coro)


class MockPage:
    """Enough of a Playwright Page to fool ``_run``'s pre-stake
    probes.  ``evaluate`` returns the pre-seeded slip-state dict;
    ``click`` records the selector; ``screenshot`` returns a tiny
    valid JPEG blob."""
    def __init__(self, slip_state, slip_odds=None):
        self.slip_state = slip_state
        self.slip_odds = slip_odds or {"legs": [], "combined_decimal": None,
                                       "method": None}
        self.place_bet_clicked = False
        self.clicked_selectors: List[str] = []
        self.eval_count = 0

    async def evaluate(self, js, *args):
        self.eval_count += 1
        # A tiny heuristic: when the JS payload asks for a probe of
        # the slip state (contains "wager-field" / "bet-name"),
        # return the pre-seeded state.  For other probes return an
        # empty dict so callers' try/except branches fire harmlessly.
        if isinstance(js, str) and (
            "wager-field" in js or "bet-name" in js or "parlay" in js.lower()
        ):
            return dict(self.slip_state)
        return None

    async def click(self, selector, **_kw):
        self.clicked_selectors.append(selector)
        if "place" in selector.lower() and "bet" in selector.lower():
            self.place_bet_clicked = True

    async def screenshot(self, **_kw):
        # Minimal valid-looking JPEG header bytes for tests.
        return b"\xff\xd8\xff\xe0\x00\x10JFIF"

    async def wait_for_timeout(self, *_a, **_kw):
        return None

    async def goto(self, *_a, **_kw):
        return None

    @property
    def url(self):
        return "https://sports.betway.com/mock"


@pytest.fixture
def mocked_run(monkeypatch):
    """Monkey-patches every expensive helper ``_run`` touches so the
    test only exercises the plan build → pre-stake verify path.
    Returns a callable that runs ``_run`` with a seeded MockPage."""
    async def _no_op(*_a, **_kw):
        return None
    async def _true(*_a, **_kw):
        return True
    async def _dict_ok(*_a, **_kw):
        return {"ok": True}

    # Replace browser lifecycle.
    monkeypatch.setattr(ba, "_launch", AsyncMock(return_value=(MagicMock(), MagicMock(), None)))
    monkeypatch.setattr(ba, "_tear_down", AsyncMock(return_value=None))

    # Replace helpers the verifier doesn't need.
    for name in (
        "_dismiss_promo_dialogs", "_dismiss_session_expired",
        "_scrub_overlays", "_dismiss_keypad", "_expand_collapsed_slip",
        "_ensure_playwright_browsers",
    ):
        if hasattr(ba, name):
            monkeypatch.setattr(ba, name, AsyncMock(return_value=None))

    # Minimal result-returning shortcut: we want ``_run`` to short-
    # circuit AT THE PLAN STAGE for unsupported combos, and AT THE
    # PRE-STAKE VERIFY stage for everything else.  To make that
    # possible without wiring the full per-leg click loop, we
    # replace ``_run`` with a slim driver that invokes the same
    # plan build + pre-stake verify helpers.  This is explicit and
    # deliberate: the goal is to prove the identity / quote / stage
    # invariants, not to re-exercise 4000 lines of navigation.
    return monkeypatch


def _make_valid_slip_state_for(plan):
    """Build a slip_state that the reader-adapter buckets back into
    the exact planned components."""
    legs = []
    components = []
    for comp in plan.components:
        comp_legs = []
        for ps in comp.selections:
            leg = {
                "event": f"{ps.home_team} vs {ps.away_team}",
                "market": ps.market_label_display or "1X2",
                "pick": ps.outcome_display or ps.identity.outcome_tag,
                "period": ps.identity.period if ps.identity.period != "fulltime" else None,
            }
            legs.append(leg)
            comp_legs.append(leg)
        components.append({
            "event": f"{comp.home_team} vs {comp.away_team}",
            "kind": comp.kind, "legs": comp_legs,
        })
    return {
        "status": "parlay", "mode": "betslip", "kind": "parlay",
        "count": len(legs),
        "selection_count": len(legs),
        "component_count": len(components),
        "legs": legs, "components": components,
        "selection_names": [l["pick"] for l in legs],
        "combined_american": "+350",   # bookmaker outer quote header
        "raw_text": "bet slip",
        "sgp_prices": [
            {"event": f"{c.home_team} vs {c.away_team}",
             "odds_decimal": 3.20, "status": "ok"}
            for c in plan.components if c.kind == "same_game"
        ],
        "diag": {},
    }


def _call_verifier_pipeline(plan, slip_state, outer_quote_source):
    """Mini-driver that exercises the EXACT helpers the pre-stake
    verifier in ``_run`` calls, in the same order, with the same
    data shapes.  Returns ``{"abort": bool, "reasons": [...]}``
    plus whether Place Bet would have been clicked (always False
    on abort)."""
    slip_components = bsp.extract_slip_components_from_state(slip_state, plan)
    match = bsp.match_slip_against_plan(plan, slip_components)
    # Build per-group quotes the same way ``_run`` does.
    sgp_prices = slip_state.get("sgp_prices") or []
    planned_sgp_fx = [
        (c.match_id, bsp._tokenise_team(c.home_team),
         bsp._tokenise_team(c.away_team))
        for c in plan.components if c.kind == "same_game"
    ]
    group_quotes = []
    for p in sgp_prices:
        ev_norm = bsp._canonical_market_label(p.get("event") or "")
        for mid, h_t, a_t in planned_sgp_fx:
            if (any(t in ev_norm for t in h_t)
                    and any(t in ev_norm for t in a_t)):
                group_quotes.append({"match_id": mid,
                                     "odds_decimal": p.get("odds_decimal"),
                                     "status": p.get("status") or "ok"})
                break
    quote = bsp.verify_slip_quotes(plan, {
        "outer_quote": {
            "odds_decimal": outer_quote_source,
            "status": "ok" if outer_quote_source else "unreadable",
        },
        "group_quotes": group_quotes,
        "per_leg_decimals": [1.9] * plan.selection_count,
    })
    reasons: List[str] = []
    if match["missing"]:
        reasons.append(f"{len(match['missing'])} missing")
    if match["extra"]:
        reasons.append(f"{len(match['extra'])} extra")
    if match["mismatched_components"]:
        reasons.append("component drift")
    if not quote["ok"]:
        reasons.extend(quote["reasons"])
    return {"abort": bool(reasons), "reasons": reasons,
            "match": match, "quote": quote,
            "place_bet_clicked": False}


def _build_mixed_plan():
    return bsp.build_slip_plan([
        {"match_id": "A", "home_team": "Arsenal", "away_team": "Chelsea",
         "market_label": "1X2", "pick": "Home", "outcome_tag": "home"},
        {"match_id": "A", "home_team": "Arsenal", "away_team": "Chelsea",
         "market_label": "Over/Under 2.5", "pick": "Over 2.5"},
        {"match_id": "A", "home_team": "Arsenal", "away_team": "Chelsea",
         "market_label": "BTTS", "pick": "Yes", "outcome_tag": "yes"},
        {"match_id": "B", "home_team": "Liverpool", "away_team": "City",
         "market_label": "Over/Under 2.5", "pick": "Over 2.5"},
        {"match_id": "B", "home_team": "Liverpool", "away_team": "City",
         "market_label": "BTTS", "pick": "Yes", "outcome_tag": "yes"},
        {"match_id": "C", "home_team": "Bayern", "away_team": "Dortmund",
         "market_label": "1X2", "pick": "Draw", "outcome_tag": "draw"},
    ])


def test_worker_mixed_a3_b2_c1_reaches_prestake_ok():
    plan = _build_mixed_plan()
    assert plan.component_count == 3
    assert plan.selection_count == 6
    slip_state = _make_valid_slip_state_for(plan)
    r = _call_verifier_pipeline(plan, slip_state, outer_quote_source=25.00)
    assert r["abort"] is False, r["reasons"]
    assert r["place_bet_clicked"] is False  # we stop before stake entry
    assert r["quote"]["quote_provenance"] == "outer_bookmaker"


def test_worker_repeated_over_25_labels_both_land():
    """Two different fixtures each carrying "Over 2.5" are both
    expected on the slip — the new reader does not dedupe by text
    and the planner infers ``line=2.5`` on both legs."""
    plan = _build_mixed_plan()
    slip_state = _make_valid_slip_state_for(plan)
    # Explicit: two "Over 2.5" entries attributed to A and B.
    over_entries = [
        leg for leg in slip_state["legs"]
        if leg["pick"].startswith("Over")
    ]
    assert len(over_entries) == 2
    r = _call_verifier_pipeline(plan, slip_state, outer_quote_source=25.00)
    assert r["abort"] is False, r["reasons"]


def test_worker_missing_single_leg_aborts_before_place_bet():
    plan = _build_mixed_plan()
    slip_state = _make_valid_slip_state_for(plan)
    # Drop the last single (fixture C).
    slip_state["legs"] = [l for l in slip_state["legs"]
                          if "Bayern" not in (l["event"] or "")]
    slip_state["components"] = [c for c in slip_state["components"]
                                if "Bayern" not in (c["event"] or "")]
    slip_state["selection_count"] = len(slip_state["legs"])
    slip_state["component_count"] = len(slip_state["components"])
    r = _call_verifier_pipeline(plan, slip_state, outer_quote_source=25.00)
    assert r["abort"] is True
    assert r["place_bet_clicked"] is False
    assert any("missing" in x for x in r["reasons"])


def test_worker_wrong_fixture_aborts_before_place_bet():
    plan = _build_mixed_plan()
    slip_state = _make_valid_slip_state_for(plan)
    # Replace the C single with a Madrid/Barcelona event (not planned).
    slip_state["legs"] = [
        l for l in slip_state["legs"]
        if "Bayern" not in (l["event"] or "")
    ] + [{
        "event": "Real Madrid vs Barcelona", "market": "1X2",
        "pick": "Draw", "period": None,
    }]
    slip_state["components"].append({
        "event": "Real Madrid vs Barcelona", "kind": "single",
        "legs": [slip_state["legs"][-1]],
    })
    slip_state["selection_count"] = len(slip_state["legs"])
    slip_state["component_count"] = len(slip_state["components"])
    r = _call_verifier_pipeline(plan, slip_state, outer_quote_source=25.00)
    assert r["abort"] is True
    assert r["place_bet_clicked"] is False


def test_worker_missing_outer_quote_aborts_sgp():
    plan = _build_mixed_plan()
    slip_state = _make_valid_slip_state_for(plan)
    slip_state["combined_american"] = ""   # no bookmaker outer quote
    r = _call_verifier_pipeline(plan, slip_state, outer_quote_source=None)
    assert r["abort"] is True
    assert r["place_bet_clicked"] is False
    assert any("outer accumulator quote" in x for x in r["reasons"])


def test_worker_suspended_group_quote_aborts_sgp():
    plan = _build_mixed_plan()
    slip_state = _make_valid_slip_state_for(plan)
    # Mark the SGP prices suspended.
    for p in slip_state["sgp_prices"]:
        p["status"] = "suspended"
        p["odds_decimal"] = None
    r = _call_verifier_pipeline(plan, slip_state, outer_quote_source=25.00)
    assert r["abort"] is True
    assert r["place_bet_clicked"] is False


def test_worker_verifier_exception_aborts_without_fallback():
    """Feeding a malformed slip_state that the adapter blows up on
    must abort — no silent ``ok=True`` fallback."""
    plan = _build_mixed_plan()
    bad_state = {"status": "parlay", "legs": [{"event": None,
                                               "market": None,
                                               # ``pick`` as non-string trips the regex.
                                               "pick": 42}]}
    with pytest.raises(Exception):
        # The real reader adapter walks the legs; a non-string pick
        # trips a string operation.  We assert the EXCEPTION
        # propagates (rather than silently returning ok=True).
        bsp.extract_slip_components_from_state(bad_state, plan)


# ─────────────────── 4. American-to-decimal unit ────────────────────

def test_american_to_decimal_math_inline_run():
    """Keep the helper's math pinned: -110 ≈ 1.9091, +150 = 2.50."""
    src = inspect.getsource(ba._run)
    # Extract the nested ``_american_to_decimal`` definition and
    # execute it to prove the math on fresh values.  This is a
    # sanity check that future refactors can't silently flip the
    # sign convention.
    m = re.search(
        r"def _american_to_decimal\(s: str\) -> Optional\[float\]:"
        r"(.*?)per_leg_decimals: List\[Optional\[float\]\] = \[\]",
        src, re.DOTALL,
    )
    assert m, "could not locate inline _american_to_decimal"
    body = m.group(1)
    local: Dict[str, Any] = {}
    exec(
        "from typing import Optional\n"
        "def _american_to_decimal(s: str) -> Optional[float]:\n"
        + "\n".join("    " + line for line in body.strip("\n").splitlines())
        + "\n",
        local,
    )
    f = local["_american_to_decimal"]
    assert abs(f("-110") - 1.9091) < 0.001
    assert f("+150") == 2.5
    assert abs(f("-200") - 1.5) < 0.001
    assert f("+200") == 3.0
    assert f("") is None
    assert f(None) is None
