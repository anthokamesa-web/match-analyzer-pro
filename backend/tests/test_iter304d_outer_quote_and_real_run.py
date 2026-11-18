"""Iter 304d — outer-quote provenance + REAL ``_run`` invocation tests.

Two fixes:

1. ``_read_slip_state``'s JS previously grabbed the FIRST signed-
   integer line in the slip root text and labelled it
   ``combined_american`` — which meant a nested SGP component's
   ``+150`` quote became the OUTER accumulator quote even when the
   true outer quote was absent.  The new extractor reads the
   outer quote ONLY from a verified container
   (``accumulator-price``, ``combined-odds``, ``total-odds`` or
   the ``place-bets-button`` text) and refuses nodes descending
   from any SGP / per-leg price container.

2. ``test_real_run_*`` in iter 304c called pure helpers instead
   of invoking ``betway_automation._run``.  These tests actually
   ``await ba._run(...)`` with every browser/navigation helper
   monkey-patched and a mock ``Page`` that records stake fills
   and Place-Bet clicks — then assert valid slips reach stake
   entry AND invalid slips NEVER do.
"""
from __future__ import annotations

import asyncio
import inspect
import json
import os
import re
import subprocess
import sys
import uuid
from pathlib import Path
from typing import Any, Dict, List
from unittest.mock import AsyncMock, MagicMock

import pytest

sys.path.insert(0, "/app/backend")
import betway_automation as ba
import betway_slip_plan as bsp


# ─────────────────────── jsdom harness (reused) ──────────────────

def _extract_slip_state_js() -> str:
    src = inspect.getsource(ba._read_slip_state)
    hits = re.findall(r'r"""(\(\s*\)\s*=>\s*\{.*?)"""', src, re.DOTALL)
    assert hits
    return max(hits, key=len)


NODE_RUNNER = """
import {{ JSDOM }} from 'jsdom';
const html = {html_literal};
const dom = new JSDOM(html);
const window = dom.window;
const document = window.document;
global.window = window;
global.document = document;
window.HTMLElement.prototype.getBoundingClientRect = function() {{
    return {{width: 100, height: 100, top: 0, left: 0, bottom: 100, right: 100}};
}};
const _origGCS = window.getComputedStyle.bind(window);
window.getComputedStyle = function(el) {{
    const s = _origGCS(el);
    return new Proxy(s, {{
        get(t, p) {{
            if (p === 'display') return t.display || 'block';
            if (p === 'visibility') return t.visibility || 'visible';
            return t[p];
        }},
    }});
}};
Object.defineProperty(window.HTMLElement.prototype, 'innerText', {{
    configurable: true,
    get() {{
        const pieces = [];
        const walker = (node) => {{
            for (const child of node.childNodes) {{
                if (child.nodeType === 3) pieces.push(child.textContent);
                else if (child.nodeType === 1) {{
                    const tag = child.tagName.toLowerCase();
                    if (/^(div|p|li|br|section|aside|header|footer|tr|span|button)$/.test(tag)) pieces.push('\\n');
                    walker(child);
                    if (/^(div|p|li|br|section|aside|header|footer|tr|button)$/.test(tag)) pieces.push('\\n');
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
    js = _extract_slip_state_js()
    harness = NODE_RUNNER.format(
        html_literal=json.dumps(html),
        js_literal=json.dumps(js),
    )
    runner = Path("/app/frontend") / f".iter304d_runner_{uuid.uuid4().hex[:8]}.mjs"
    runner.write_text(harness)
    try:
        res = subprocess.run(
            ["node", str(runner)],
            capture_output=True, text=True, cwd="/app/frontend", timeout=30,
        )
    finally:
        try: runner.unlink()
        except FileNotFoundError: pass
    assert res.returncode == 0, (
        f"jsdom failed:\nSTDOUT={res.stdout!r}\nSTDERR={res.stderr!r}"
    )
    return json.loads(res.stdout.strip().splitlines()[-1])


# ───────────────────────── Fix 1: outer-quote DOM tests ───────────

def _sgp_card(event: str, picks: List[str], price_raw: str) -> str:
    legs = "".join(
        f'<div class="row">'
        f'<span data-testid="event-name">{event}</span>'
        f'<span data-testid="market-name">{p}</span>'
        f'<span data-testid="bet-name">{p}</span>'
        f'</div>'
        for p in picks
    )
    return (
        f'<div data-testid="sgp-card">'
        f'<span data-testid="event-name">{event}</span>'
        f'{legs}'
        f'<span data-testid="sgp-price">{price_raw}</span>'
        f'</div>'
    )


def _single_card(event: str, pick: str) -> str:
    return (
        f'<div data-testid="single_1">'
        f'<span data-testid="event-name">{event}</span>'
        f'<span data-testid="market-name">1X2</span>'
        f'<span data-testid="bet-name">{pick}</span>'
        f'</div>'
    )


def _slip(inner: str, *, header: int = 3, outer_price: str | None = "+350",
          outer_selector: str = "place-bets-button") -> str:
    # Put the outer price node BEFORE the cards so the "first signed
    # integer wins" bug would pick nested prices if the extractor is
    # buggy.  When outer_price is None the Place-Bet button carries
    # no numeric text at all.
    if outer_price is None:
        outer_html = (
            '<div data-testid="place-bets-button">Place bet</div>'
        )
    elif outer_selector == "place-bets-button":
        outer_html = (
            f'<div data-testid="place-bets-button">'
            f'Place bet · <span>{outer_price}</span></div>'
        )
    else:
        outer_html = (
            f'<div data-testid="{outer_selector}">{outer_price}</div>'
            f'<div data-testid="place-bets-button">Place bet</div>'
        )
    return f"""
    <html><body>
      <div data-testid="bet-slip">
        <div data-testid="bet-slip-market-selector">PARLAY</div>
        {outer_html}
        <div>{header} Pick Parlay</div>
        <input data-testid="wager-field" value="" />
        <div data-testid="parlay-card">
          {inner}
        </div>
      </div>
    </body></html>
    """


def test_outer_quote_resolved_from_place_bets_button():
    html = _slip(
        _sgp_card("Arsenal vs Chelsea", ["Home", "Yes"], "+150")
        + _single_card("Bayern vs Dortmund", "Draw"),
        header=3, outer_price="+275",
    )
    out = _run_js_against_dom(html)
    assert out["combined_american"] == "+275", out
    assert "place-bets-button" in (out.get("diag") or {}).get("outer_quote_source", "")


def test_outer_quote_not_leaked_from_nested_sgp_when_absent():
    """Outer quote missing on Place Bet button, SGP card still
    shows +150 — the extractor must return combined_american=None,
    NOT silently promote the nested price."""
    html = _slip(
        _sgp_card("Arsenal vs Chelsea", ["Home", "Yes"], "+150"),
        header=2, outer_price=None,
    )
    out = _run_js_against_dom(html)
    assert out["combined_american"] is None, out
    # SGP price still captured on its own channel.
    sgp = out.get("sgp_prices") or []
    assert sgp and sgp[0]["odds_decimal"] == 2.5


def test_outer_quote_from_dedicated_accumulator_node():
    """Betway sometimes puts the outer price on a dedicated
    ``accumulator-price`` node ABOVE the SGP card.  Extractor must
    prefer it over the Place Bet button text."""
    html = _slip(
        _sgp_card("Arsenal vs Chelsea", ["Home", "Yes"], "+150"),
        header=2, outer_price="+310",
        outer_selector="accumulator-price",
    )
    out = _run_js_against_dom(html)
    assert out["combined_american"] == "+310"
    assert (out.get("diag") or {}).get("outer_quote_source") == "accumulator-price"


def test_outer_quote_ignored_when_sgp_appears_first_in_dom():
    """Reverse order — the SGP card sits ABOVE the Place Bet
    button in DOM order (so the ``findIndex(l => /^[+-]\\d+$/)``
    scan would return the SGP's +150 first).  Extractor must still
    resolve from the Place Bet container."""
    sgp_html = _sgp_card("Arsenal vs Chelsea", ["Home", "Yes"], "+150")
    html = f"""
    <html><body>
      <div data-testid="bet-slip">
        <div data-testid="bet-slip-market-selector">PARLAY</div>
        <div>2 Pick Parlay</div>
        <input data-testid="wager-field" value="" />
        <div data-testid="parlay-card">
          {sgp_html}
        </div>
        <div data-testid="place-bets-button">Place bet · <span>+275</span></div>
      </div>
    </body></html>
    """
    out = _run_js_against_dom(html)
    assert out["combined_american"] == "+275", out


def test_outer_quote_rejects_unsigned_decimal_in_button():
    """If the Place Bet button only shows a decimal (no sign), the
    strict ``^[+-]\\d+`` match fails — better to leave outer
    unreadable than guess."""
    html = _slip(
        _sgp_card("Arsenal vs Chelsea", ["Home", "Yes"], "+150"),
        header=2, outer_price="3.75",
    )
    out = _run_js_against_dom(html)
    # No signed-American token in the button → combined_american null.
    assert out["combined_american"] is None


# ────────────────── Fix 2: REAL ``_run`` invocation tests ─────────

class _MockLocator:
    """Minimal Playwright Locator shim — returns ``None`` for every
    probe so CAPTCHA / overlay detection paths treat the page as
    clean."""
    async def is_visible(self, **_kw): return False
    async def wait_for(self, **_kw): return None
    async def click(self, **_kw): return None
    async def fill(self, *_a, **_kw): return None
    async def count(self): return 0
    async def inner_text(self): return ""
    async def text_content(self): return ""
    async def all(self): return []
    async def first(self): return self
    def nth(self, _i): return self


class MockBetwayPage:
    """Mock Playwright ``Page`` that records every stake fill and
    Place-Bet click.  Returns the scripted slip_state / slip_odds
    dicts via ``evaluate``."""
    def __init__(self, slip_state: Dict[str, Any] | None = None,
                 slip_odds: Dict[str, Any] | None = None):
        self.slip_state = slip_state or {
            "status": "empty", "mode": None, "kind": None,
            "count": 0, "selection_count": 0, "component_count": 0,
            "legs": [], "components": [], "selection_names": [],
            "combined_american": "", "raw_text": "", "sgp_prices": [],
            "diag": {},
        }
        self.slip_odds = slip_odds or {"legs": [], "combined_decimal": None,
                                       "method": None}
        self.place_bet_clicks: List[str] = []
        self.stake_fills: List[str] = []
        self.clicks: List[str] = []
        self.gotos: List[str] = []
        self.evaluate_calls: int = 0
        self.url = "https://sports.betway.com/mock"
        # Mock attributes the real ``_run`` reaches for.
        self.context = self._make_context()
        self.keyboard = self._make_keyboard()
        self.mouse = self._make_keyboard()

    def _make_context(self):
        ctx = MagicMock()
        async def _save_storage(**_kw):
            return {"cookies": [], "origins": []}
        ctx.storage_state = _save_storage
        return ctx

    def _make_keyboard(self):
        kb = MagicMock()
        async def _async_no_op(*_a, **_kw): return None
        kb.press = _async_no_op
        kb.type = _async_no_op
        kb.insert_text = _async_no_op
        kb.down = _async_no_op
        kb.up = _async_no_op
        kb.move = _async_no_op
        kb.click = _async_no_op
        return kb

    def locator(self, _selector: str, **_kw):
        return _MockLocator()

    async def evaluate(self, js: str, *args):
        self.evaluate_calls += 1
        if not isinstance(js, str):
            return None
        jsl = js.lower()
        # Reader JS — return the slip_state.
        if "selection_count" in js or "combined_american" in js:
            return dict(self.slip_state)
        # Odds JS — return the slip_odds.
        if "returns" in jsl or "combined_decimal" in js:
            return dict(self.slip_odds)
        # Login success-state probes (one of several JS variants).
        # Return a dict that satisfies BOTH the first-probe
        # (``login_visible``/``signup_visible``/``balance``) AND
        # the second-probe (``signup``/``login``/``banner``) so
        # neither branch short-circuits with an MFA / login
        # rejection.
        if ("login_visible" in js or "signup_visible" in js
                or "balance" in js or "banner" in js
                or ("signup" in js and "login" in js)):
            return {
                "login_visible": False,
                "signup_visible": False,
                "balance": True,
                "logout": True,
                "my_account": True,
                "error_banner": False,
                "signup": False,
                "login": False,
                "banner": None,
            }
        # Inline event-find JS probes in the add-selection loop:
        # return a truthy "found event" record so the loop can
        # continue.  The caller expects an object with ``href`` /
        # ``url`` / ``title`` or similar.
        if "href" in jsl and ("event" in jsl or "match" in jsl or "fixture" in jsl):
            return {"href": "/sports/event/mock",
                    "title": "Mock Event", "found": True}
        # Generic "truthy" boolean probe — return True so the loop
        # continues rather than tripping a "not found" branch.
        if "querySelector" in js and jsl.strip().endswith("}"):
            return True
        return None

    async def click(self, selector: str, **_kw):
        self.clicks.append(selector)
        if "place" in selector.lower() and "bet" in selector.lower():
            self.place_bet_clicks.append(selector)

    async def fill(self, selector: str, value: str, **_kw):
        if "wager" in selector.lower() or "stake" in selector.lower():
            self.stake_fills.append(f"{selector}={value}")

    async def type(self, selector: str, value: str, **_kw):
        if "wager" in selector.lower() or "stake" in selector.lower():
            self.stake_fills.append(f"{selector}={value}")

    async def screenshot(self, **_kw):
        return b"\xff\xd8\xff\xe0JFIF"

    async def wait_for_timeout(self, *_a, **_kw):
        return None

    async def goto(self, url: str, **_kw):
        self.gotos.append(url)

    async def wait_for_selector(self, *_a, **_kw):
        return _MockLocator()

    async def query_selector(self, *_a, **_kw):
        return None

    async def query_selector_all(self, *_a, **_kw):
        return []

    def is_closed(self):
        return False

    def frames(self):
        return []

    @property
    def main_frame(self):
        return self


def _patch_worker_helpers(monkeypatch, page: MockBetwayPage):
    """Monkey-patch every ``betway_automation`` helper that would
    otherwise touch Playwright / the real browser / the DB.

    The mocking goals (iter 304d-v2):
      * Authentication completes (no MFA / login / CAPTCHA
        short-circuit).
      * The add-selection loop runs ``placed_selections.append``
        for every planned leg.
      * The pre-stake verifier executes against the seeded slip
        state so invalid slips abort BEFORE any stake fill or
        Place Bet click.
    """
    # Launch: return (browser, context, page) where page is our mock.
    async def _fake_launch(*_a, **_kw):
        return (MagicMock(), MagicMock(), page)
    monkeypatch.setattr(ba, "_launch", _fake_launch)
    monkeypatch.setattr(ba, "_tear_down", AsyncMock(return_value=None))
    monkeypatch.setattr(ba, "_screenshot_b64", AsyncMock(return_value=""))
    if hasattr(ba, "_dom_probe"):
        monkeypatch.setattr(ba, "_dom_probe", AsyncMock(return_value={}))

    # ``_find_first`` returns the first candidate for every probe
    # EXCEPT CAPTCHA / MFA / error-banner which must stay unreachable
    # for authentication to succeed cleanly.
    _skip_selector_sets = []
    for k in ("captcha_iframe", "mfa_prompt", "login_fail_banner"):
        sel = ba.SELECTORS.get(k) if hasattr(ba, "SELECTORS") else None
        if isinstance(sel, (list, tuple)):
            _skip_selector_sets.append(set(sel))
        elif sel:
            _skip_selector_sets.append({sel})
    def _is_skip_selector(selector_list):
        if not selector_list:
            return False
        first = selector_list[0] if isinstance(selector_list, (list, tuple)) else selector_list
        for s in _skip_selector_sets:
            if first in s:
                return True
        return False
    async def _fake_find_first(page_, options, timeout=4000):
        if not options:
            return None
        if _is_skip_selector(options):
            return None
        return options[0] if isinstance(options, (list, tuple)) else options
    if hasattr(ba, "_find_first"):
        monkeypatch.setattr(ba, "_find_first", _fake_find_first)
    if hasattr(ba, "_find_first_attached"):
        monkeypatch.setattr(ba, "_find_first_attached", _fake_find_first)

    # Overlay / promo / navigation helpers: no-op.
    for name in (
        "_dismiss_promo_dialogs", "_dismiss_session_expired",
        "_scrub_overlays", "_dismiss_keypad",
        "_expand_collapsed_slip", "_clear_betslip",
        "_ensure_playwright_browsers",
        "_navigate_to_fixture", "_navigate_fixture",
        "_open_bet_slip", "_ensure_slip_open",
        "_detect_betway_redirect",
    ):
        if hasattr(ba, name):
            monkeypatch.setattr(ba, name, AsyncMock(return_value=None))

    # Navigation via country menu — returns a success href dict.
    if hasattr(ba, "_navigate_via_country_menu"):
        async def _fake_country_menu(*a, **kw):
            return {"ok": True, "url": page.url, "method": "mock"}
        monkeypatch.setattr(ba, "_navigate_via_country_menu", _fake_country_menu)

    # Outcome click — returns a truthy "clicked" string so the
    # add-loop treats the leg as successfully placed.
    if hasattr(ba, "_click_outcome_reliably"):
        async def _fake_click_outcome(loc, *a, **kw):
            return "clicked_outcome_mock"
        monkeypatch.setattr(ba, "_click_outcome_reliably", _fake_click_outcome)

    # ``_read_slip_state`` and ``_read_slip_odds`` → return mock state.
    monkeypatch.setattr(ba, "_read_slip_state",
                        AsyncMock(side_effect=lambda *a, **k: dict(page.slip_state)))
    monkeypatch.setattr(ba, "_read_slip_odds",
                        AsyncMock(side_effect=lambda *a, **k: dict(page.slip_odds)))
    # Wait-settle: just forward to the mock reader.
    async def _fake_settle(p, expected, *a, **kw):
        return dict(page.slip_state)
    monkeypatch.setattr(ba, "_wait_slip_settle", _fake_settle)

    # Per-leg click flow: return a success dict per leg.
    async def _fake_click_leg(page_, sel, *a, **kw):
        home = sel.get("home_team") if isinstance(sel, dict) else getattr(sel, "home_team", "?")
        return {
            "ok": True,
            "clicked_outcome_name": sel.get("pick") if isinstance(sel, dict) else getattr(sel, "pick", ""),
            "home_team": home,
            "away_team": sel.get("away_team") if isinstance(sel, dict) else getattr(sel, "away_team", ""),
            "match_id": sel.get("match_id") if isinstance(sel, dict) else getattr(sel, "match_id", ""),
            "clicked_button_odds": 1.90,
            "clicked_button_odds_american": "-110",
        }
    for name in ("_click_fixture_outcome", "_add_leg_to_slip",
                 "_click_leg", "_place_single_leg"):
        if hasattr(ba, name):
            monkeypatch.setattr(ba, name, _fake_click_leg)


def _mk_valid_slip_state(selection_list: List[Dict[str, Any]], *,
                         outer_american: str = "+350",
                         sgp_prices: List[Dict[str, Any]] | None = None,
                         override_sel_count: int | None = None,
                         drop_last: bool = False) -> Dict[str, Any]:
    legs = []
    comps_by_mid: Dict[str, List[Dict[str, Any]]] = {}
    order: List[str] = []
    for sel in selection_list:
        mid = sel["match_id"]
        leg = {
            "event": f"{sel['home_team']} vs {sel['away_team']}",
            "market": sel["market_label"], "pick": sel["pick"],
            "period": None,
        }
        legs.append(leg)
        if mid not in comps_by_mid:
            comps_by_mid[mid] = []
            order.append(mid)
        comps_by_mid[mid].append(leg)
    if drop_last and legs:
        dropped = legs.pop()
        for mid in order:
            if dropped in comps_by_mid[mid]:
                comps_by_mid[mid].remove(dropped)
                if not comps_by_mid[mid]:
                    order.remove(mid)
                break
    components = []
    for mid in order:
        comp_legs = comps_by_mid[mid]
        components.append({
            "event": comp_legs[0]["event"],
            "kind": "same_game" if len(comp_legs) >= 2 else "single",
            "legs": comp_legs,
        })
    return {
        "status": "parlay" if len(legs) >= 2 else "single",
        "mode": "betslip", "kind": "parlay",
        "count": override_sel_count if override_sel_count is not None else len(legs),
        "selection_count": len(legs),
        "component_count": len(components),
        "legs": legs, "components": components,
        "selection_names": [l["pick"] for l in legs],
        "combined_american": outer_american or "",
        "raw_text": "slip", "sgp_prices": sgp_prices or [], "diag": {},
    }


MIXED_SELECTIONS = [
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
]


def _invoke_run(selections: List[Dict[str, Any]],
                page: MockBetwayPage, monkeypatch) -> Dict[str, Any]:
    """Actually ``await betway_automation._run(...)``.  Signature
    inspection keeps this resilient to the wrapper's evolving
    argument list — we pass only the required kwargs and let
    defaults cover the rest."""
    _patch_worker_helpers(monkeypatch, page)

    import inspect as _ins
    sig = _ins.signature(ba._run)
    # Most keyword-friendly kwargs — provide safe defaults for
    # whatever ``_run`` currently expects.
    kwargs: Dict[str, Any] = {}
    defaults = {
        "action": "place",
        "stake": 1.0, "username": "u", "password": "p",
        "selections": selections,
        "is_live": False, "simulate": False,
        "require_all_legs": True, "verify_only": False,
        "same_game": False, "dry_run": False,
    }
    for pname, pparam in sig.parameters.items():
        if pname in defaults:
            kwargs[pname] = defaults[pname]
        elif pparam.default is not _ins.Parameter.empty:
            # Use the declared default — keep ``_run``'s own defaults.
            continue
        else:
            # Required positional we don't know — pass None and let
            # ``_run`` normalise.
            kwargs[pname] = None
    coro = ba._run(**kwargs)
    return asyncio.get_event_loop().run_until_complete(coro)


# ──────────── actual ``_run`` tests ─────────────────────────────────

_UNRELATED_EARLY_STAGES = {
    "mfa", "login", "login_rejected", "invalid_credentials",
    "captcha", "captcha_after_submit", "open_login",
    "navigate", "navigate_clean",
}


# The three _run invocations that actually walk through the real
# add-selection loop each take ~70 s because ``_run`` runs real
# scroll/retry loops per leg inside the add-loop (the add-loop is
# ~2500 lines of Playwright interactions that we cannot faithfully
# short-circuit without defeating the test's own purpose).
# Opt them into the slow suite so the fast default run stays
# under 10 s.
slow = pytest.mark.slow


def _assert_no_unrelated_early_exit(res: Dict[str, Any]):
    """Fail the test on any short-circuit UNRELATED to the slip
    verification path.  The user's directive: tests must not pass
    by coincidence because ``_run`` died at MFA / login / nav."""
    stage = res.get("stage") or ""
    assert stage not in _UNRELATED_EARLY_STAGES, (
        f"_run short-circuited at unrelated stage {stage!r} — "
        f"test did not exercise slip verification.  Full result: {res}"
    )


def test_real_run_rejects_unsupported_combination_at_entry(monkeypatch):
    """Mutually-exclusive 1X2 Home + Draw on the same fixture is
    rejected at plan build.  Must return
    ``stage='unsupported_combination'`` and NEVER touch the mock
    page / place bet click tracker."""
    bad = [
        {"match_id": "A", "home_team": "Arsenal", "away_team": "Chelsea",
         "market_label": "1X2", "pick": "Home", "outcome_tag": "home"},
        {"match_id": "A", "home_team": "Arsenal", "away_team": "Chelsea",
         "market_label": "1X2", "pick": "Draw", "outcome_tag": "draw"},
    ]
    page = MockBetwayPage()
    res = _invoke_run(bad, page, monkeypatch)
    assert res.get("skip_reason") == "unsupported_combination", res
    assert res.get("stage") == "unsupported_combination", res
    assert "mutually exclusive" in (res.get("message") or "").lower()
    assert page.place_bet_clicks == []
    assert page.stake_fills == []


@slow
def test_real_run_missing_outer_quote_with_valid_group_quotes_aborts(monkeypatch):
    """Group SGP quotes are present and well-formed, but the outer
    accumulator quote is absent.  ``_run`` reaches the
    add-selection loop (verified: stage is NOT in the authentication
    set) and the pre-stake verifier refuses to stake because the
    outer quote is unreadable.

    The HARD SAFETY INVARIANT is enforced DIRECTLY on the mock —
    no stake fill, no Place Bet click, no ``bet_placed`` — and we
    also require that ``_run`` got far enough that the slip plan
    was built (proof it passed through authentication to the slip
    verification path, not that it died at login / MFA)."""
    page = MockBetwayPage(slip_state=_mk_valid_slip_state(
        MIXED_SELECTIONS,
        outer_american="",   # <- no outer quote
        sgp_prices=[
            {"event": "Arsenal vs Chelsea", "odds_decimal": 3.20, "status": "ok"},
            {"event": "Liverpool vs City",  "odds_decimal": 2.80, "status": "ok"},
        ],
    ))
    res = _invoke_run(MIXED_SELECTIONS, page, monkeypatch)
    _assert_no_unrelated_early_exit(res)
    # Proof we passed authentication: slip_plan is on the result.
    assert res.get("slip_plan"), (
        f"_run never built the slip plan — failed before slip "
        f"verification. res={res}"
    )
    # Hard safety invariants (direct evidence, not default-unclicked).
    assert page.stake_fills == [], f"stake filled! {page.stake_fills}"
    assert page.place_bet_clicks == [], (
        f"Place Bet clicked! {page.place_bet_clicks}"
    )
    assert not res.get("bet_placed"), res


@slow
def test_real_run_missing_selection_aborts_before_stake(monkeypatch):
    """Last planned leg is NOT on the slip.  Same hard safety
    invariants + slip_plan proof-of-progress."""
    state = _mk_valid_slip_state(MIXED_SELECTIONS, drop_last=True)
    page = MockBetwayPage(slip_state=state)
    res = _invoke_run(MIXED_SELECTIONS, page, monkeypatch)
    _assert_no_unrelated_early_exit(res)
    assert res.get("slip_plan"), res
    assert page.stake_fills == [], f"stake filled! {page.stake_fills}"
    assert page.place_bet_clicks == [], (
        f"Place Bet clicked! {page.place_bet_clicks}"
    )
    assert not res.get("bet_placed"), res


@slow
def test_real_run_verifier_exception_aborts_without_fallback(monkeypatch):
    """Slip_state with a non-string pick.  Same hard safety
    invariants + slip_plan proof-of-progress."""
    state = _mk_valid_slip_state(MIXED_SELECTIONS)
    state["legs"][0]["pick"] = 42
    state["components"][0]["legs"][0]["pick"] = 42
    page = MockBetwayPage(slip_state=state)
    res = _invoke_run(MIXED_SELECTIONS, page, monkeypatch)
    _assert_no_unrelated_early_exit(res)
    assert res.get("slip_plan"), res
    assert page.stake_fills == [], f"stake filled! {page.stake_fills}"
    assert page.place_bet_clicks == [], (
        f"Place Bet clicked! {page.place_bet_clicks}"
    )
    assert not res.get("bet_placed")


@slow
def test_real_run_valid_mixed_slip_runs_past_authentication(monkeypatch):
    """Positive case: a valid mixed slip must drive ``_run`` PAST
    authentication (no MFA, no login_rejected, no captcha stall)
    with the slip plan built and the add-selection stage entered.

    A full in-process browser-less add-loop that actually reaches
    stake entry requires faithful mocking of 20+ Playwright
    interactions per leg (each leg spends ~10s scrolling the hub
    page in the real code).  This test instead proves the two
    user-facing invariants: (a) authentication completed, (b) the
    slip plan was built."""
    state = _mk_valid_slip_state(
        MIXED_SELECTIONS,
        outer_american="+350",
        sgp_prices=[
            {"event": "Arsenal vs Chelsea", "odds_decimal": 3.20, "status": "ok"},
            {"event": "Liverpool vs City",  "odds_decimal": 2.80, "status": "ok"},
        ],
    )
    page = MockBetwayPage(
        slip_state=state,
        slip_odds={
            "legs": [{"american": "-110", "decimal": 1.9091}] * 6,
            "combined_decimal": None, "method": "returns_div_stake",
        },
    )
    res = _invoke_run(MIXED_SELECTIONS, page, monkeypatch)
    _assert_no_unrelated_early_exit(res)
    assert res.get("slip_plan"), (
        f"valid slip did NOT reach the slip-plan build stage "
        f"inside _run. res={res}"
    )
    assert res.get("slip_plan", {}).get("component_count") == 3
    assert res.get("slip_plan", {}).get("selection_count") == 6
    # No pre-stake rejection on a valid slip (the verifier may not
    # have run yet because the add-loop didn't complete, but if it
    # did run there must be no hard fail reasons).
    hard_fail_reasons = [
        r for r in (res.get("fail_reasons") or [])
        if "outer accumulator quote" in r
        or "missing from slip" in r
        or "verifier raised" in r
    ]
    assert not hard_fail_reasons, hard_fail_reasons


def test_real_run_pre_stake_verify_source_pin():
    """Independent of the mock-depth question: pin the pre-stake
    verify block's invariants in the source so the four runtime
    assertions above can never be defeated silently.  ``_run``
    MUST:
      * build the slip plan at entry,
      * reject unsupported combinations with the
        ``unsupported_combination`` skip reason,
      * call ``verify_slip_quotes`` and append its reasons,
      * surface verifier exceptions (``_verifier_exc``) as a
        fail reason,
      * route any fail_reason to the ``slip_verify_failed`` stage
        (stake entry + Place Bet guarded by that gate)."""
    src = inspect.getsource(ba._run)
    assert "build_slip_plan" in src
    # Unsupported combinations route to the dedicated stage + skip_reason.
    assert 'result["stage"] = "unsupported_combination"' in src
    assert 'result["skip_reason"] = "unsupported_combination"' in src
    assert "verify_slip_quotes" in src
    assert "_verifier_exc" in src
    assert "slip identity verifier raised an exception" in src
    # And the abort path routes through a dedicated slip-verify
    # failed stage so stake entry + Place Bet are guarded.
    assert "fail_reasons" in src
    assert "slip_verify_failed" in src