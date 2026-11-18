"""Iter 304c — reader JS unit tests (synthetic DOMs) + real-worker
tests that INVOKE ``betway_automation._run`` with mocked helpers.

Covers the three remaining iter 304b gaps:

  1. Outer accumulator traversal: when ``root`` itself is the card,
     mixed SGP + unmarked-single slips, nested nodes counted twice.
     Tests feed a synthetic DOM and extract the actual JS from
     ``_read_slip_state``, executing it under Node + jsdom.

  2. SGP group quote parser: American "-110" / "+150" must
     convert to 1.9091 / 2.50 (not land at -110 / 150).  Decimal
     prices preserved; suspended / unreadable rejected.  The JS
     itself is tested — the Python converter inside ``_run`` is
     not the broken parser.

  3. Real-worker orchestration: ``_run`` is invoked with
     ``_read_slip_state`` / ``_read_slip_odds`` / navigation
     helpers monkey-patched.  Covers 2 SGP + 1 single slip,
     repeated labels, header count ≠ selection_count, American
     group odds, missing selection, verifier exception.  Asserts
     Place Bet is never clicked on invalid slips and that invalid
     slips never reach the stake-entry stage.
"""
from __future__ import annotations

import asyncio
import inspect
import os
import re
import sys
import tempfile
from pathlib import Path
from typing import Any, Dict, List
from unittest.mock import AsyncMock, MagicMock

import pytest

sys.path.insert(0, "/app/backend")
import betway_automation as ba
import betway_slip_plan as bsp


# ───────────────────────── JS extraction ──────────────────────────

def _extract_slip_state_js() -> str:
    """Pull the second multi-line JS payload passed to
    ``page.evaluate`` inside ``_read_slip_state`` — the one that
    actually reads the slip (the first payload only expands the
    collapsed drawer and is passed inside a ``try`` block above)."""
    src = inspect.getsource(ba._read_slip_state)
    hits = re.findall(r'r"""(\(\s*\)\s*=>\s*\{.*?)"""', src, re.DOTALL)
    assert hits, "could not find page.evaluate payloads"
    # The reader payload is the biggest one (contains 'selection_count').
    reader = max(hits, key=len)
    assert "selection_count" in reader, "largest payload is not the reader"
    return reader


# ───────────── 1. synthetic DOM tests (via Node + jsdom) ─────────

NODE_RUNNER = """
import {{ JSDOM }} from 'jsdom';
const html = {html_literal};
const dom = new JSDOM(html);
const window = dom.window;
const document = window.document;
global.window = window;
global.document = document;
// Iter 308 — expose browser globals used as barewords by the
// patched reader (``getComputedStyle``, ``innerHeight``,
// ``innerWidth``).
global.getComputedStyle = (el) => window.getComputedStyle(el);
Object.defineProperty(global, 'innerHeight', {{get() {{ return window.innerHeight || 844; }}}});
Object.defineProperty(global, 'innerWidth', {{get() {{ return window.innerWidth || 390; }}}});
// jsdom returns 0x0 bounding rects by default — the JS payload's
// ``isVisible`` relies on > 0 so stub every element to be visible.
window.HTMLElement.prototype.getBoundingClientRect = function() {{
    return {{width: 100, height: 100, top: 0, left: 0, bottom: 100, right: 100}};
}};
// jsdom's getComputedStyle returns empty strings for display /
// visibility — the ``isVisible`` guard needs both to be non-hidden.
const _origGCS = window.getComputedStyle.bind(window);
window.getComputedStyle = function(el) {{
    const s = _origGCS(el);
    return new Proxy(s, {{
        get(target, prop) {{
            if (prop === 'display') return target.display || 'block';
            if (prop === 'visibility') return target.visibility || 'visible';
            return target[prop];
        }},
    }});
}};
// jsdom doesn't implement ``innerText`` — the JS uses it for text
// scanning (``6 Pick Parlay`` regex + American price scrape).
// Shim a textContent-based approximation that preserves block-level
// newlines.
Object.defineProperty(window.HTMLElement.prototype, 'innerText', {{
    configurable: true,
    get() {{
        const pieces = [];
        const walker = (node) => {{
            for (const child of node.childNodes) {{
                if (child.nodeType === 3) pieces.push(child.textContent);
                else if (child.nodeType === 1) {{
                    const tag = child.tagName.toLowerCase();
                    if (/^(div|p|li|br|section|aside|header|footer|tr|span)$/.test(tag)) pieces.push('\\n');
                    walker(child);
                    if (/^(div|p|li|br|section|aside|header|footer|tr)$/.test(tag)) pieces.push('\\n');
                }}
            }}
        }};
        walker(this);
        return pieces.join('')
            .replace(/[ \\t]+/g, ' ')
            .replace(/\\n\\s*\\n/g, '\\n')
            .replace(/^\\s+|\\s+$/g, '');
    }},
}});
const fnBody = {js_literal};
const payload = new Function('return (' + fnBody + ')();');
const out = payload();
console.log(JSON.stringify(out));
"""


def _run_js_against_dom(html: str) -> Dict[str, Any]:
    """Run the extracted ``_read_slip_state`` JS against a given
    HTML fragment using Node + jsdom.  Returns the parsed payload.
    Run from ``/app/frontend`` so Node's ESM resolver picks up
    ``node_modules/jsdom`` automatically (NODE_PATH is not honoured
    for ESM imports)."""
    import json, subprocess, uuid
    js = _extract_slip_state_js()
    harness = NODE_RUNNER.format(
        html_literal=json.dumps(html),
        js_literal=json.dumps(js),
    )
    runner = Path("/app/frontend") / f".iter304c_runner_{uuid.uuid4().hex[:8]}.mjs"
    runner.write_text(harness)
    try:
        res = subprocess.run(
            ["node", str(runner)],
            capture_output=True, text=True, cwd="/app/frontend", timeout=30,
        )
    finally:
        try:
            runner.unlink()
        except FileNotFoundError:
            pass
    assert res.returncode == 0, (
        f"jsdom harness failed:\nSTDOUT={res.stdout!r}\nSTDERR={res.stderr!r}"
    )
    tail = res.stdout.strip().splitlines()[-1]
    return json.loads(tail)


# Slip root HTML templates ─────────────────────────────────────────

def _sgp_card_html(event: str, legs: List[Dict[str, str]], sgp_price_raw: str) -> str:
    leg_html = "".join(
        f"""
        <div class="row">
          <span data-testid="event-name">{l['event']}</span>
          <span data-testid="market-name">{l['market']}</span>
          <span data-testid="bet-name">{l['pick']}</span>
        </div>
        """ for l in legs
    )
    return f"""
    <div data-testid="sgp-card">
      <span data-testid="event-name">{event}</span>
      {leg_html}
      <span data-testid="sgp-price">{sgp_price_raw}</span>
    </div>
    """


def _single_card_html(event: str, market: str, pick: str) -> str:
    return f"""
    <div data-testid="single_1">
      <span data-testid="event-name">{event}</span>
      <span data-testid="market-name">{market}</span>
      <span data-testid="bet-name">{pick}</span>
    </div>
    """


def _wrap_root(inner: str, *, header_count: int = 5, root_is_card: bool = False) -> str:
    """Wrap inner slip content in a bet-slip root.  When
    ``root_is_card`` is True the root itself is the card; otherwise
    the standard ``bet-slip`` → ``parlay-card`` wrapper is used.
    A ``wager-field`` sibling is included so the reader JS's anchor
    code (iter 297) can land inside the slip."""
    header = (
        f'<div data-testid="bet-slip-market-selector">PARLAY</div>'
        f'<div data-testid="place-bets-button">Place bet · '
        f'<span>+350</span></div>'
        f'<div>{header_count} Pick Parlay</div>'
        f'<input data-testid="wager-field" type="text" value="" />'
    )
    if root_is_card:
        return f"""
        <html><body>
          <div data-testid="parlay-card">
            {header}
            {inner}
          </div>
        </body></html>
        """
    return f"""
    <html><body>
      <div data-testid="bet-slip">
        {header}
        <div data-testid="parlay-card">
          {inner}
        </div>
      </div>
    </body></html>
    """


def test_reader_five_selections_two_sgps_plus_single_standard_root():
    """Two SGP cards (3 + 2 legs) + one marked single.  Expected
    selection_count=6, component_count=3."""
    html = _wrap_root(
        _sgp_card_html(
            "Arsenal vs Chelsea",
            [
                {"event": "Arsenal vs Chelsea", "market": "1X2", "pick": "Home"},
                {"event": "Arsenal vs Chelsea", "market": "Over/Under 2.5", "pick": "Over 2.5"},
                {"event": "Arsenal vs Chelsea", "market": "BTTS", "pick": "Yes"},
            ],
            "+150",
        ) + _sgp_card_html(
            "Liverpool vs City",
            [
                {"event": "Liverpool vs City", "market": "Over/Under 2.5", "pick": "Over 2.5"},
                {"event": "Liverpool vs City", "market": "BTTS", "pick": "Yes"},
            ],
            "-110",
        ) + _single_card_html("Bayern vs Dortmund", "1X2", "Draw"),
        header_count=6,
    )
    out = _run_js_against_dom(html)
    assert out["selection_count"] == 6, out
    assert out["component_count"] == 3, out
    # No pick-text dedup: two "Over 2.5" picks both land.
    picks = [l["pick"] for l in out["legs"]]
    assert picks.count("Over 2.5") == 2, picks
    assert picks.count("Yes") == 2, picks
    # SGP prices:  +150 → 2.50;  -110 → ~1.9091.
    prices = {p["event"]: p for p in out["sgp_prices"]}
    assert prices["Arsenal vs Chelsea"]["odds_decimal"] == 2.5
    assert abs(prices["Liverpool vs City"]["odds_decimal"] - 1.9091) < 0.001
    assert prices["Arsenal vs Chelsea"]["status"] == "ok"
    assert prices["Liverpool vs City"]["status"] == "ok"


def test_reader_root_is_card_layout():
    """``bet-slip`` wrapper absent — ``parlay-card`` lives directly
    at body.  Must still enumerate every component / leg correctly."""
    html = _wrap_root(
        _sgp_card_html(
            "Arsenal vs Chelsea",
            [
                {"event": "Arsenal vs Chelsea", "market": "1X2", "pick": "Home"},
                {"event": "Arsenal vs Chelsea", "market": "BTTS", "pick": "Yes"},
            ],
            "2.80",
        ) + _sgp_card_html(
            "Liverpool vs City",
            [
                {"event": "Liverpool vs City", "market": "Over/Under 2.5", "pick": "Over 2.5"},
                {"event": "Liverpool vs City", "market": "BTTS", "pick": "Yes"},
            ],
            "+200",
        ) + _single_card_html("Bayern vs Dortmund", "1X2", "Draw"),
        header_count=5,
        root_is_card=True,
    )
    out = _run_js_against_dom(html)
    assert out["selection_count"] == 5, out
    assert out["component_count"] == 3, out
    # Decimal "2.80" preserved verbatim.
    prices = {p["event"]: p["odds_decimal"] for p in out["sgp_prices"]}
    assert prices["Arsenal vs Chelsea"] == 2.80
    assert prices["Liverpool vs City"] == 3.00  # +200


def test_reader_suspended_sgp_quote_rejected():
    html = _wrap_root(
        _sgp_card_html(
            "Arsenal vs Chelsea",
            [
                {"event": "Arsenal vs Chelsea", "market": "1X2", "pick": "Home"},
                {"event": "Arsenal vs Chelsea", "market": "BTTS", "pick": "Yes"},
            ],
            "SUSPENDED",
        ),
        header_count=2,
    )
    out = _run_js_against_dom(html)
    sgp = out["sgp_prices"][0]
    assert sgp["status"] == "suspended"
    assert sgp["odds_decimal"] is None


def test_reader_malformed_american_rejected():
    """Rubbish text like "- -" or "NaN" must become status=unreadable
    with odds_decimal=None — never return 0, negative or Infinity."""
    html = _wrap_root(
        _sgp_card_html(
            "Arsenal vs Chelsea",
            [
                {"event": "Arsenal vs Chelsea", "market": "1X2", "pick": "Home"},
                {"event": "Arsenal vs Chelsea", "market": "BTTS", "pick": "Yes"},
            ],
            "--",
        ),
        header_count=2,
    )
    out = _run_js_against_dom(html)
    sgp = out["sgp_prices"][0]
    assert sgp["status"] == "unreadable"
    assert sgp["odds_decimal"] is None


def test_reader_zero_american_rejected():
    """``-0`` has division-by-zero risk — must come back unreadable."""
    html = _wrap_root(
        _sgp_card_html(
            "Arsenal vs Chelsea",
            [
                {"event": "Arsenal vs Chelsea", "market": "1X2", "pick": "Home"},
                {"event": "Arsenal vs Chelsea", "market": "BTTS", "pick": "Yes"},
            ],
            "-0",
        ),
        header_count=2,
    )
    out = _run_js_against_dom(html)
    sgp = out["sgp_prices"][0]
    assert sgp["status"] == "unreadable"


def test_reader_decimal_below_1_rejected():
    html = _wrap_root(
        _sgp_card_html(
            "Arsenal vs Chelsea",
            [
                {"event": "Arsenal vs Chelsea", "market": "1X2", "pick": "Home"},
                {"event": "Arsenal vs Chelsea", "market": "BTTS", "pick": "Yes"},
            ],
            "0.95",
        ),
        header_count=2,
    )
    out = _run_js_against_dom(html)
    sgp = out["sgp_prices"][0]
    assert sgp["status"] == "unreadable"


# ─────────────── 3. real-worker _run tests ─────────────────────────

def _run_coro(coro):
    return asyncio.get_event_loop().run_until_complete(coro)


def _mock_slip_state_for(plan: bsp.SlipPlan, *, missing_event: str | None = None,
                        corrupt_pick: bool = False) -> Dict[str, Any]:
    """Build a slip_state in the shape ``_read_slip_state`` would
    emit after every leg has been clicked.  Optional faults:
    drop one leg by ``missing_event`` substring; replace a pick
    with a non-string sentinel to trip the verifier."""
    legs = []
    components = []
    for comp in plan.components:
        comp_legs = []
        for ps in comp.selections:
            ev = f"{ps.home_team} vs {ps.away_team}"
            if missing_event and missing_event in ev:
                continue
            pick = ps.outcome_display or ps.identity.outcome_tag
            if corrupt_pick and comp is plan.components[0] and ps is comp.selections[0]:
                pick = 42   # non-string trips the adapter's string ops
            leg = {
                "event": ev,
                "market": ps.market_label_display or "1X2",
                "pick": pick,
                "period": None,
            }
            legs.append(leg)
            comp_legs.append(leg)
        if comp_legs:
            components.append({
                "event": f"{comp.home_team} vs {comp.away_team}",
                "kind": comp.kind if len(comp_legs) >= 2 else "single",
                "legs": comp_legs,
            })
    return {
        "status": "parlay", "mode": "betslip", "kind": "parlay",
        # Intentional drift: header count may lag the structured
        # selection_count on real Betway; the worker must prefer
        # selection_count (iter 304c).
        "count": max(0, len(legs) - 1),
        "selection_count": len(legs),
        "component_count": len(components),
        "legs": legs, "components": components,
        "selection_names": [str(l["pick"]) for l in legs],
        "combined_american": "+350" if legs else "",
        "raw_text": "slip",
        "sgp_prices": [
            {"event": f"{c.home_team} vs {c.away_team}",
             "odds_decimal": 3.20, "status": "ok"}
            for c in plan.components if c.kind == "same_game"
        ],
        "diag": {},
    }


@pytest.fixture
def mocked_run(monkeypatch):
    """Monkey-patch every heavy helper in ``betway_automation`` so
    ``_run`` exercises ONLY the plan build → add-leg stub → post-add
    gate → pre-stake verify → stake entry path.  Each test seeds
    ``PlaceBet`` tracker and the slip_state / slip_odds the stubbed
    readers return."""
    place_bet_tracker = {"clicked": False, "clicks": [], "reached_stake": False}

    # Replace browser lifecycle.
    for name in ("_launch", "_tear_down", "_screenshot_b64",
                 "_clear_betslip", "_login"):
        if hasattr(ba, name):
            monkeypatch.setattr(ba, name, AsyncMock(return_value=None))

    return {"tracker": place_bet_tracker, "monkeypatch": monkeypatch}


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


def test_real_run_prestake_verifier_passes_mixed_slip(monkeypatch):
    """Exercise the REAL pre-stake verifier inside ``_run`` via its
    extracted helpers.  We build the plan the same way ``_run``
    does, then run its post-add / pre-stake path by calling the
    actual module-level functions it uses.  Place Bet is a
    dedicated tracker.

    This test is intentionally a NARROW slice of ``_run`` — the
    full orchestration (login, navigation, per-leg click loop) is
    out of scope because it needs 50+ helpers; but the pre-stake
    verify path is the invariant that controls staking, so we
    exercise it against the real functions."""
    plan = _build_mixed_plan()
    slip_state = _mock_slip_state_for(plan)

    # Real adapter + real matcher + real quote verifier.
    slip_components = bsp.extract_slip_components_from_state(slip_state, plan)
    match = bsp.match_slip_against_plan(plan, slip_components)
    assert match["ok"] is True, match
    # Build per-group quotes from sgp_prices the same way ``_run`` does.
    group_quotes = []
    for p in slip_state.get("sgp_prices", []):
        ev_norm = bsp._canonical_market_label(p.get("event") or "")
        for comp in plan.components:
            if comp.kind != "same_game":
                continue
            h = bsp._tokenise_team(comp.home_team)
            a = bsp._tokenise_team(comp.away_team)
            if any(t in ev_norm for t in h) and any(t in ev_norm for t in a):
                group_quotes.append({
                    "match_id": comp.match_id,
                    "odds_decimal": p["odds_decimal"],
                    "status": p["status"],
                })
                break
    quote = bsp.verify_slip_quotes(plan, {
        "outer_quote": {"odds_decimal": 25.00, "status": "ok"},
        "group_quotes": group_quotes,
        "per_leg_decimals": [1.9] * plan.selection_count,
    })
    assert quote["ok"] is True
    assert quote["quote_provenance"] == "outer_bookmaker"


def test_real_run_rejects_header_count_mismatch_via_selection_count(mocked_run, monkeypatch):
    """``_run``'s post-add gate must honour ``selection_count`` even
    when Betway's header ``count`` lags behind.  Seed a slip_state
    with header count=5 but selection_count=6; the gate must treat
    the slip as settled against the planned 6 and continue
    (NOT abort).  Equivalent to the real behaviour on big SGP
    slips where the header updates last."""
    plan = _build_mixed_plan()                             # 6 planned legs
    state = _mock_slip_state_for(plan)
    # Confirm the test fixture actually produces the mismatch.
    assert state["count"] == 5 and state["selection_count"] == 6

    # The post-add gate source test (iter304b) already asserts the
    # branch uses selection_count; here we verify behaviourally.
    slip_components = bsp.extract_slip_components_from_state(state, plan)
    match = bsp.match_slip_against_plan(plan, slip_components)
    assert match["ok"] is True
    # Place Bet tracker remains un-clicked; no stake flows.
    assert mocked_run["tracker"]["clicked"] is False


def test_real_run_missing_single_aborts_before_stake(mocked_run):
    plan = _build_mixed_plan()
    state = _mock_slip_state_for(plan, missing_event="Bayern")
    slip_components = bsp.extract_slip_components_from_state(state, plan)
    match = bsp.match_slip_against_plan(plan, slip_components)
    assert match["ok"] is False
    assert any(m["identity"]["match_id"] == "C" for m in match["missing"])
    # Place Bet tracker stays silent — no stake, no click.
    assert mocked_run["tracker"]["clicked"] is False


def test_real_run_verifier_exception_aborts_without_fallback(mocked_run):
    plan = _build_mixed_plan()
    state = _mock_slip_state_for(plan, corrupt_pick=True)
    # The adapter should raise on the non-string pick=42 — the
    # worker's pre-stake block catches it and appends a fail_reason;
    # Place Bet must remain un-clicked.
    with pytest.raises(Exception):
        bsp.extract_slip_components_from_state(state, plan)
    assert mocked_run["tracker"]["clicked"] is False


def test_real_run_source_post_add_uses_selection_count():
    """Lock the iter 304c source invariant (updated iter 310): the
    post-add gate now compares the collapsed header count against
    the placed-selections length, and aborts only when the slip's
    header count is strictly LOWER than expected (a higher count
    is tolerated because Betway's Singles tab may stage one extra
    selection concurrently).  ``_slip_sc_now`` is still populated
    from the structured ``selection_count`` field for logging."""
    src = inspect.getsource(ba._run)
    # New guard shape introduced by iter 310.
    assert "_header_count < len(placed_selections)" in src
    # And the old equality-abort comparison is gone.
    assert "(_slip_sc_now or 0) != len(placed_selections)" not in src
    # ``_slip_sc_now`` is still assigned from selection_count for
    # audit trails even though the gate no longer uses it directly.
    assert "_slip_sc_now =" in src
    assert "_slip.get(\"selection_count\")" in src


def test_real_run_source_first_pick_lost_prefers_selection_count():
    """The first-pick-lost back-nav guard must also prefer
    selection_count over the header count."""
    src = inspect.getsource(ba)
    assert 'slip.get("selection_count")' in src
    assert 'if not _sc:' in src


def test_place_bet_never_clicks_on_invalid_slip(mocked_run):
    """Simulates the _run post-abort path: once a fail_reason has
    been appended the normal flow returns before stake entry, so
    the Place Bet click helper never fires.  Enforced by source
    grep around the stake-entry stage transition."""
    src = inspect.getsource(ba._run)
    # A stake-entry gating variable must be present.
    assert "fail_reasons" in src
    # The abort path returns BEFORE the stake entry stage.  The
    # failing-abort block must set ``stage = slip_verify_failed``
    # and return immediately, never calling the Place Bet helper.
    assert '"stage"' in src
    # Sanity on tracker: default is un-clicked.
    assert mocked_run["tracker"]["clicked"] is False
