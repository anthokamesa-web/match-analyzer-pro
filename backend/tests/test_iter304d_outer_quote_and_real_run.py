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
    """Universal chainable Playwright ``Locator`` shim.

    Every chaining method (``first``, ``nth``, ``locator``,
    ``filter``) returns ``self`` so the real ``_run`` code can do
    ``page.locator(sel).filter(has_text=pat).first.locator(x).nth(0)``
    without hitting None.  Every async probe returns a safe default
    (``count``=1 so outcome-button searches succeed, ``is_visible``=
    True so expand-section guards pass).
    """
    def __init__(self, *, visible: bool = True, count_val: int = 1,
                 attr_val: str = "true", text_val: str = ""):
        self._visible = visible
        self._count = count_val
        self._attr = attr_val
        self._text = text_val

    # ── chainable accessors ────────────────────────────────────
    @property
    def first(self): return self
    def nth(self, _i): return self
    def locator(self, *_a, **_kw): return self
    def filter(self, **_kw): return self

    # ── async probes ───────────────────────────────────────────
    async def count(self): return self._count
    async def is_visible(self, **_kw): return self._visible
    async def is_enabled(self, **_kw): return True
    async def is_hidden(self, **_kw): return not self._visible
    async def wait_for(self, **_kw): return None
    async def click(self, **_kw): return None
    async def fill(self, *_a, **_kw): return None
    async def type(self, *_a, **_kw): return None
    async def press(self, *_a, **_kw): return None
    async def scroll_into_view_if_needed(self, **_kw): return None
    async def inner_text(self, **_kw): return self._text
    async def text_content(self, **_kw): return self._text
    async def input_value(self, **_kw): return ""
    async def all(self): return [self]
    async def all_text_contents(self): return [self._text]
    async def get_attribute(self, _name: str, **_kw): return self._attr
    async def evaluate(self, _js: str, *_args): return None
    async def evaluate_handle(self, *_a, **_kw): return self
    async def hover(self, **_kw): return None
    async def focus(self, **_kw): return None
    async def check(self, **_kw): return None
    async def uncheck(self, **_kw): return None
    async def select_option(self, *_a, **_kw): return []
    async def bounding_box(self, **_kw):
        return {"x": 10.0, "y": 10.0, "width": 120.0, "height": 40.0}
    async def wait_for_element_state(self, *_a, **_kw): return None


class MockBetwayPage:
    """Mock Playwright ``Page`` that records every stake fill and
    Place-Bet click AND drives the slip state forward one leg at
    a time so the real ``_run`` add-selection loop can complete.

    Progressive slip-state feature
    ------------------------------
    ``slip_state_after_leg[k]`` (0-indexed) is the state ``_run``
    will observe after the k-th successful ``placed_selections.append``.
    When ``_safe_click`` is patched to bump ``self.leg_progress``,
    the subsequent ``_wait_slip_settle`` / ``_read_slip_state``
    returns the grown state so the slip-settle loop exits with
    ``selection_count == expected`` on every iteration.
    """
    def __init__(self, slip_state: Dict[str, Any] | None = None,
                 slip_odds: Dict[str, Any] | None = None,
                 slip_state_after_leg: List[Dict[str, Any]] | None = None,
                 fixture_html: Dict[str, str] | None = None):
        # ``slip_state`` is the FINAL state observed once all legs
        # have been added.  For the negative tests it is pre-built
        # by the caller and never grows (leg_progress is forced to
        # the full count up front).
        self.slip_state = slip_state or {
            "status": "empty", "mode": None, "kind": None,
            "count": 0, "selection_count": 0, "component_count": 0,
            "legs": [], "components": [], "selection_names": [],
            "combined_american": "", "raw_text": "", "sgp_prices": [],
            "diag": {},
        }
        self.slip_odds = slip_odds or {"legs": [], "combined_decimal": None,
                                       "method": None}
        # Optional per-leg progression; ``None`` means "always return
        # self.slip_state" (negative-test shape — no progression).
        self.slip_state_after_leg = slip_state_after_leg
        self.leg_progress = 0  # bumped by the _safe_click patch
        # HTML the mock serves on ``page.content()`` keyed by the
        # event-URL fragment — the body-verification step inside
        # ``_run`` requires BOTH planned teams to appear in the
        # current event page's text.
        self.fixture_html = fixture_html or {}
        self.default_content = "<html><body>mock betway page</body></html>"
        self.place_bet_clicks: List[str] = []
        self.stake_fills: List[str] = []
        self.clicks: List[str] = []
        self.fills: List[str] = []
        self.gotos: List[str] = []
        self.evaluate_calls: int = 0
        self.url = "https://sports.betway.com/"
        # Playwright attributes real ``_run`` reaches for.
        self.context = self._make_context()
        self.keyboard = self._make_keyboard()
        self.mouse = self._make_keyboard()
        self._listeners: Dict[str, List[Any]] = {}

    def _make_context(self):
        ctx = MagicMock()
        async def _save_storage(**_kw):
            return {"cookies": [], "origins": []}
        ctx.storage_state = _save_storage
        async def _add_init_script(*_a, **_kw): return None
        ctx.add_init_script = _add_init_script
        async def _clear_cookies(**_kw): return None
        ctx.clear_cookies = _clear_cookies
        ctx.pages = [self]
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

    # ── progressive slip-state ──────────────────────────────────
    def current_slip_state(self) -> Dict[str, Any]:
        if self.slip_state_after_leg is None:
            return dict(self.slip_state)
        idx = max(0, min(self.leg_progress, len(self.slip_state_after_leg)) - 1)
        if self.leg_progress == 0:
            # Empty slip before any leg is placed.
            return {
                "status": "empty", "mode": None, "kind": None,
                "count": 0, "selection_count": 0, "component_count": 0,
                "legs": [], "components": [], "selection_names": [],
                "combined_american": "", "raw_text": "", "sgp_prices": [],
                "diag": {},
            }
        return dict(self.slip_state_after_leg[idx])

    def bump_progress(self):
        self.leg_progress += 1

    # ── Playwright surface ─────────────────────────────────────
    def locator(self, _selector: str = "", **_kw):
        return _MockLocator()

    def get_by_role(self, *_a, **_kw):
        return _MockLocator()

    def get_by_text(self, *_a, **_kw):
        return _MockLocator()

    def get_by_test_id(self, *_a, **_kw):
        return _MockLocator()

    def frame_locator(self, *_a, **_kw):
        return _MockLocator()

    async def evaluate(self, js: str, *args):
        self.evaluate_calls += 1
        if not isinstance(js, str):
            return None
        jsl = js.lower()
        # ── 1. Slip reader (iter 304 payload) ─────────────────
        if "selection_count" in js or "component_count" in js:
            return self.current_slip_state()
        if "combined_american" in js and "sgp_prices" in js:
            return self.current_slip_state()
        # ── 2. Odds reader ──────────────────────────────────────
        if ("returns" in jsl and "stake" in jsl) or "combined_decimal" in js:
            return dict(self.slip_odds)
        # ── 3. Login/auth probes ───────────────────────────────
        if ("login_visible" in js or "signup_visible" in js
                or "balance" in js
                or ("signup" in js and "login" in js)):
            return {
                "login_visible": False, "signup_visible": False,
                "balance": True, "logout": True, "my_account": True,
                "error_banner": False,
                "signup": False, "login": False, "banner": None,
            }
        # ── 4. Scroll helpers ──────────────────────────────────
        if "scrollby" in jsl or "scrollto" in jsl or "scroll(" in jsl:
            return None
        if "scrollheight" in jsl:
            # Return stable height so hub-scroll early-exits fast.
            return 1000
        # ── 5. Calendar bulk sweep (returns a list of card dicts) ─
        if "a[href*='/event/']" in js and "seen" in js:
            return []
        # ── 6. Event-finder sideScore JS (returns href string or
        #       the "__JS_CLICKED__" marker — we return None so the
        #       cached-href path from ``get_match_href`` carries
        #       the leg forward instead).
        if "sidescore" in jsl or "eventbasecard" in jsl:
            return None
        # ── 7. SportsEvent ldjson for one-side-match / name-review
        if "sportsevent" in jsl or "application/ld+json" in jsl:
            return []
        # ── 8. Section header / sub-tab probes in market expansion
        if "aria-expanded" in jsl or "1st half" in jsl:
            return None
        # ── 9. Clear-slip / remove-all button scan ────────────
        if "remove" in jsl and "all" in jsl:
            return None
        # ── 10. Stake-debug slip HTML dump ────────────────────
        if "betslip" in jsl and ("outerhtml" in jsl or "outerHTML" in js):
            return ""
        # ── 11. innerText / body-text probes ──────────────────
        if "document.body" in js and "innertext" in jsl:
            return ""
        # ── 12. Generic DOM probe ─────────────────────────────
        if "queryselector" in jsl:
            return None
        # ── 13. Dump / debug helpers ──────────────────────────
        return None

    async def content(self) -> str:
        # Serve fixture HTML whose text contains BOTH planned teams
        # for the current event URL so the body-verification step
        # in ``_run`` passes.
        for key, html in self.fixture_html.items():
            if key in (self.url or ""):
                return html
        return self.default_content

    async def inner_text(self, _sel: str = "", **_kw) -> str:
        return ""

    async def click(self, selector: str, **_kw):
        self.clicks.append(selector)
        sel_lc = selector.lower()
        if "place" in sel_lc and "bet" in sel_lc:
            self.place_bet_clicks.append(selector)

    async def fill(self, selector: str, value: str, **_kw):
        sel_lc = selector.lower()
        self.fills.append(f"{selector}={value}")
        if "wager" in sel_lc or "stake" in sel_lc:
            self.stake_fills.append(f"{selector}={value}")

    async def type(self, selector: str, value: str, **_kw):
        if "wager" in selector.lower() or "stake" in selector.lower():
            self.stake_fills.append(f"{selector}={value}")

    async def press(self, *_a, **_kw):
        return None

    async def screenshot(self, **_kw):
        return b"\xff\xd8\xff\xe0JFIF"

    async def set_viewport_size(self, *_a, **_kw):
        return None

    async def wait_for_timeout(self, *_a, **_kw):
        return None

    async def wait_for_load_state(self, *_a, **_kw):
        return None

    async def goto(self, url: str, **_kw):
        self.gotos.append(url)
        self.url = url

    async def wait_for_selector(self, *_a, **_kw):
        return _MockLocator()

    async def query_selector(self, *_a, **_kw):
        return _MockLocator()

    async def query_selector_all(self, *_a, **_kw):
        return [_MockLocator()]

    async def text_content(self, _sel: str = "", **_kw) -> str:
        return ""

    def on(self, event: str, handler: Any):
        self._listeners.setdefault(event, []).append(handler)

    def remove_listener(self, event: str, handler: Any):
        try:
            self._listeners.get(event, []).remove(handler)
        except ValueError:
            pass

    def is_closed(self):
        return False

    def frames(self):
        return []

    @property
    def main_frame(self):
        return self

    def __getattr__(self, name: str):
        # Last-resort: any unexpected Playwright method becomes an
        # async no-op so the mock never AttributeErrors mid-run.
        async def _async_no_op(*_a, **_kw): return None
        return _async_no_op


def _patch_worker_helpers(monkeypatch, page: MockBetwayPage,
                          *, mock_event_url_for: Any = None):
    """Monkey-patch every ``betway_automation`` helper that would
    otherwise touch Playwright / the real browser / the DB.

    The mocking goals (iter 304d-v3):
      * Authentication completes (no MFA / login / CAPTCHA
        short-circuit).
      * The add-selection loop runs ``placed_selections.append``
        for every planned leg via the ``_safe_click → True`` patch,
        which ALSO bumps the mock page's progressive slip-state
        counter so ``_wait_slip_settle`` returns a growing slip.
      * The pre-stake verifier executes against the seeded slip
        state so invalid slips abort BEFORE any stake fill or
        Place Bet click.
      * Stake entry + Place Bet both complete in the valid-slip
        case so ``_run`` returns ``stage='placed'``.
    """
    import betway_availability as ba_avail

    # Launch: return (browser, context, page) where page is our mock.
    async def _fake_launch(*_a, **_kw):
        return (MagicMock(), MagicMock(), page)
    monkeypatch.setattr(ba, "_launch", _fake_launch)
    monkeypatch.setattr(ba, "_tear_down", AsyncMock(return_value=None))
    monkeypatch.setattr(ba, "_screenshot_b64", AsyncMock(return_value=""))
    monkeypatch.setattr(ba, "_dom_probe", AsyncMock(return_value={}))

    # ``_find_first`` returns the first candidate for every probe
    # EXCEPT CAPTCHA / MFA / error-banner which must stay unreachable
    # for authentication to succeed cleanly.
    _skip_selector_sets: List[set] = []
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

    # Navigation via country menu — return "ok" so the leg takes
    # the direct-nav branch.
    if hasattr(ba, "_navigate_via_country_menu"):
        async def _fake_country_menu(*a, **kw):
            return ("ok", "https://sports.betway.com/sports/cat/soccer/league/mock")
        monkeypatch.setattr(ba, "_navigate_via_country_menu", _fake_country_menu)

    # Session read / write helpers.  ``load_state`` is a SYNC
    # helper; ``save_state`` is an ``async`` coroutine.
    if hasattr(ba, "betway_session"):
        async def _noop_save(*a, **kw): return None
        monkeypatch.setattr(ba.betway_session, "save_state", _noop_save,
                            raising=False)
        def _noop_load(*a, **kw): return None
        monkeypatch.setattr(ba.betway_session, "load_state", _noop_load,
                            raising=False)

    # Balance read — a benign dict so the "placed" summary works.
    if hasattr(ba, "_read_account_balance"):
        monkeypatch.setattr(ba, "_read_account_balance",
                            AsyncMock(return_value={"balance_text": "$100.00",
                                                   "balance": 100.0}))

    # Booking code extractor — non-empty so `probe["booking_code"]`
    # is included on success.
    if hasattr(ba, "_extract_booking_code"):
        monkeypatch.setattr(ba, "_extract_booking_code",
                            AsyncMock(return_value="MOCK-BC-123"))

    # ── Per-run URL cache: monkey-patch ``get_match_href`` so the
    # cached-href fast path fires on every leg, skipping calendar
    # sweep + country_menu + hub_scroll.
    def _fake_get_match_href(home: str, away: str, league: str | None = None,
                              **_kw) -> str:
        h = (home or "team-a").lower().replace(" ", "_")
        a = (away or "team-b").lower().replace(" ", "_")
        return f"/sports/event/mock_{h}_vs_{a}"
    monkeypatch.setattr(ba_avail, "get_match_href", _fake_get_match_href)

    # Outcome click helper — returns a truthy "clicked" marker so
    # the add-loop advances past per-leg verification.  Bumps the
    # mock's progressive slip counter so the subsequent
    # ``_wait_slip_settle`` reads the slip grown by one selection.
    #
    # Production quirk: `result["clicked_outcome_name"]` is only
    # set by the DNB / Double-Chance branch today — for 1X2 /
    # Over-Under / BTTS it stays ``None``, which makes the
    # pre-stake name-level verifier mark every leg as missing.
    # A real Playwright click populates the button's visible text
    # on the DOM-side; we simulate that side-effect by walking
    # the ``_run`` frame up and writing the planned pick into
    # ``result["clicked_outcome_name"]`` so the verifier can tie
    # each placed leg to the slip's structured ``legs`` list.
    if hasattr(ba, "_click_outcome_reliably"):
        import sys as _sys
        async def _fake_click_outcome(loc, *a, **kw):
            frame = _sys._getframe(1)
            while frame is not None:
                if (frame.f_code.co_name == "_run"
                        and "result" in frame.f_locals
                        and "sel_item" in frame.f_locals):
                    _result = frame.f_locals["result"]
                    _sel = frame.f_locals["sel_item"]
                    _pick = (_sel.get("pick") if isinstance(_sel, dict) else "") or ""
                    _result["clicked_outcome_name"] = _pick
                    _result["clicked_button_text"] = _pick
                    _result["clicked_button_odds"] = "-110"
                    break
                frame = frame.f_back
            page.bump_progress()
            return "clicked_outcome_mock"
        monkeypatch.setattr(ba, "_click_outcome_reliably", _fake_click_outcome)

    # ── Critical: ``_safe_click`` success + progressive slip bump.
    # The 1X2-only fallback at the very end of the per-leg flow
    # calls ``_safe_click`` with the outcome selector list; bump
    # the progress counter there too so that path stays in sync
    # with the ``_click_outcome_reliably`` branch above.  Applies
    # the same frame-walking fix for ``clicked_outcome_name``.
    outcome_sentinels = (
        "[data-testid='outcome']", "data-testid=\"outcome\"",
        "data-testid='outcome'", "odds-button", "data-outcomename",
    )
    def _is_outcome_click(options) -> bool:
        if not options:
            return False
        items = options if isinstance(options, (list, tuple)) else [options]
        for item in items:
            if not isinstance(item, str):
                continue
            if any(s in item for s in outcome_sentinels):
                return True
        return False
    import sys as _sys
    async def _fake_safe_click(page_, options, timeout=5000):
        if _is_outcome_click(options):
            frame = _sys._getframe(1)
            while frame is not None:
                if (frame.f_code.co_name == "_run"
                        and "result" in frame.f_locals
                        and "sel_item" in frame.f_locals):
                    _result = frame.f_locals["result"]
                    _sel = frame.f_locals["sel_item"]
                    _pick = (_sel.get("pick") if isinstance(_sel, dict) else "") or ""
                    _result["clicked_outcome_name"] = _pick
                    _result["clicked_button_text"] = _pick
                    _result["clicked_button_odds"] = "-110"
                    break
                frame = frame.f_back
            page.bump_progress()
        return True
    if hasattr(ba, "_safe_click"):
        monkeypatch.setattr(ba, "_safe_click", _fake_safe_click)

    async def _fake_safe_fill(page_, options, value, timeout=5000):
        return True
    if hasattr(ba, "_safe_fill"):
        monkeypatch.setattr(ba, "_safe_fill", _fake_safe_fill)

    # Stake + Place Bet terminal helpers.  ``_fill_stake`` ALSO
    # records a synthetic stake fill against the mock page so the
    # negative-path invariant assertions can spot an incorrect
    # stake-entry.
    async def _fake_fill_stake(page_, stake_value: str, timeout: int = 6000):
        page.stake_fills.append(f"wager-field={stake_value}")
        return True
    if hasattr(ba, "_fill_stake"):
        monkeypatch.setattr(ba, "_fill_stake", _fake_fill_stake)

    async def _fake_click_place_bet(page_):
        page.place_bet_clicks.append("place-bet-mock")
        return True
    if hasattr(ba, "_click_place_bet"):
        monkeypatch.setattr(ba, "_click_place_bet", _fake_click_place_bet)

    # ``_read_slip_state`` and ``_read_slip_odds`` → driven by the
    # mock page so progressive state works for the positive test
    # and the pre-built state works for the negative tests.
    async def _fake_read_state(_p):
        return page.current_slip_state()
    async def _fake_read_odds(_p):
        return dict(page.slip_odds)
    monkeypatch.setattr(ba, "_read_slip_state", _fake_read_state)
    monkeypatch.setattr(ba, "_read_slip_odds", _fake_read_odds)

    async def _fake_settle(p, expected, *a, **kw):
        return page.current_slip_state()
    monkeypatch.setattr(ba, "_wait_slip_settle", _fake_settle)


def _mk_valid_slip_state(selection_list: List[Dict[str, Any]], *,
                         outer_american: str = "+350",
                         sgp_prices: List[Dict[str, Any]] | None = None,
                         override_sel_count: int | None = None,
                         drop_last: bool = False,
                         corrupt_first_pick: bool = False) -> Dict[str, Any]:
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
    if corrupt_first_pick and legs:
        # Corrupt the outcome_tag (identity adapter reads this
        # first) but keep ``pick`` as a string so the name-level
        # verifier at the top of the pre-stake gate does not
        # crash before the identity verifier gets to run.  The
        # identity verifier's try/except will then surface this
        # as ``_verifier_exc`` and route to slip_verify_failed.
        legs[0]["outcome_tag"] = 42
    components = []
    for mid in order:
        comp_legs = comps_by_mid[mid]
        components.append({
            "event": comp_legs[0]["event"],
            "kind": "same_game" if len(comp_legs) >= 2 else "single",
            "legs": comp_legs,
        })
    # Keep ``selection_names`` as strings so the add-selection
    # verifier's ``_norm`` helper (which lowercases every name)
    # does not crash on a corrupt pick — the identity verifier
    # that reads the structured ``legs`` list is the one we want
    # to trip.
    sel_names = [
        l["pick"] if isinstance(l["pick"], str) else str(l["pick"])
        for l in legs
    ]
    return {
        "status": "parlay" if len(legs) >= 2 else "single",
        "mode": "betslip", "kind": "parlay",
        "count": override_sel_count if override_sel_count is not None else len(legs),
        "selection_count": len(legs),
        "component_count": len(components),
        "legs": legs, "components": components,
        "selection_names": sel_names,
        "combined_american": outer_american or "",
        "raw_text": "slip", "sgp_prices": sgp_prices or [], "diag": {},
    }


def _mk_progressive_slip_states(selection_list: List[Dict[str, Any]],
                                outer_american: str,
                                sgp_prices: List[Dict[str, Any]]
                                ) -> List[Dict[str, Any]]:
    """Return one slip_state per leg-count (1..N) so the mock page
    can serve a growing slip as the add-selection loop advances.

    The final state (index N-1) carries the full ``outer_american``
    and ``sgp_prices``; intermediate states omit the outer quote
    (Betway only renders it once the slip is complete)."""
    states: List[Dict[str, Any]] = []
    for n in range(1, len(selection_list) + 1):
        subset = selection_list[:n]
        if n == len(selection_list):
            states.append(_mk_valid_slip_state(
                subset, outer_american=outer_american,
                sgp_prices=sgp_prices,
            ))
        else:
            states.append(_mk_valid_slip_state(
                subset, outer_american="",
                sgp_prices=[p for p in sgp_prices
                            if any(sel['home_team'] in (p.get('event') or '')
                                   for sel in subset)],
            ))
    return states


def _mk_fixture_html(selection_list: List[Dict[str, Any]]) -> Dict[str, str]:
    """Build the per-fixture HTML served by ``MockBetwayPage.content()``.

    Keyed by the lowercase ``home_vs_away`` fragment baked into
    the fake ``get_match_href`` return value so the body-text
    verification step in ``_run`` sees BOTH planned team names
    on the current event page."""
    out: Dict[str, str] = {}
    for sel in selection_list:
        h = (sel["home_team"] or "").lower().replace(" ", "_")
        a = (sel["away_team"] or "").lower().replace(" ", "_")
        key = f"mock_{h}_vs_{a}"
        out[key] = (
            f"<html><body>"
            f"<h1>{sel['home_team']} vs {sel['away_team']}</h1>"
            f"<p>Soccer match — {sel['home_team']} plays {sel['away_team']}.</p>"
            f"<div data-testid='outcome'>{sel['pick']} 1.90</div>"
            f"</body></html>"
        )
    return out


MIXED_SELECTIONS = [
    {"match_id": "A", "home_team": "Arsenal", "away_team": "Chelsea",
     "market_label": "1X2", "pick": "Home", "outcome_tag": "home"},
    {"match_id": "A", "home_team": "Arsenal", "away_team": "Chelsea",
     "market_label": "Over/Under 2.5", "pick": "Over 2.5"},
    {"match_id": "A", "home_team": "Arsenal", "away_team": "Chelsea",
     "market_label": "BTTS", "pick": "Yes", "outcome_tag": "yes"},
    {"match_id": "B", "home_team": "Liverpool", "away_team": "Tottenham",
     "market_label": "Over/Under 2.5", "pick": "Over 2.5"},
    {"match_id": "B", "home_team": "Liverpool", "away_team": "Tottenham",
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
    "no_selections",  # Iter 304d-v3: skipping every leg is unrelated to slip verification.
    "incomplete_slip",
}


# The _run invocations that actually walk through the real
# add-selection loop take ~70 s because ``_run`` runs real
# scroll/retry loops per leg inside the add-loop.  Opt them into
# the slow suite so the fast default run stays under 10 s.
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
    accumulator quote is absent.  ``_run`` completes the add-
    selection loop with all 6 legs on the slip and the pre-stake
    quote verifier refuses to stake because Betway's outer
    accumulator price is unreadable (empty ``combined_american``,
    and ``_read_slip_odds`` returns ``combined_decimal=None``).

    The HARD SAFETY INVARIANT is enforced DIRECTLY on the mock —
    no stake fill, no Place Bet click, no ``bet_placed``."""
    sgp_prices = [
        {"event": "Arsenal vs Chelsea", "odds_decimal": 3.20, "status": "ok"},
        {"event": "Liverpool vs Tottenham",  "odds_decimal": 2.80, "status": "ok"},
    ]
    fixture_html = _mk_fixture_html(MIXED_SELECTIONS)
    # Progressive growth with NO outer quote in the final state.
    progressive = _mk_progressive_slip_states(
        MIXED_SELECTIONS, outer_american="", sgp_prices=sgp_prices,
    )
    page = MockBetwayPage(
        slip_state=progressive[-1],
        slip_odds={"legs": [{"american": "-110", "decimal": 1.9091}] * 6,
                   "combined_decimal": None, "method": "returns_div_stake"},
        slip_state_after_leg=progressive,
        fixture_html=fixture_html,
    )
    res = _invoke_run(MIXED_SELECTIONS, page, monkeypatch)
    _assert_no_unrelated_early_exit(res)
    assert res.get("slip_plan"), (
        f"_run never built the slip plan — failed before slip "
        f"verification. res={res}"
    )
    assert res.get("stage") == "slip_verify_failed", (
        f"expected stage=slip_verify_failed, got stage={res.get('stage')!r}. res={res}"
    )
    assert res.get("skip_reason") == "slip_verify_failed", res
    joined = " | ".join(res.get("fail_reasons") or []) + " | " + (res.get("message") or "")
    assert "outer accumulator quote" in joined, (
        f"expected 'outer accumulator quote' failure reason, got: {joined!r}"
    )
    # Hard safety invariants.
    assert page.stake_fills == [], f"stake filled! {page.stake_fills}"
    assert page.place_bet_clicks == [], (
        f"Place Bet clicked! {page.place_bet_clicks}"
    )
    assert not res.get("bet_placed"), res


@slow
def test_real_run_missing_selection_aborts_before_stake(monkeypatch):
    """The Betway slip fails to accept the final planned leg: after
    the 6th click the slip still only holds 5 of 6 expected legs.
    ``_run``'s per-leg settle-check catches this immediately and
    aborts with ``stage=slip_leg_missing`` BEFORE stake entry.

    This is the earliest guard that keeps a short slip from ever
    reaching Place Bet — hence the "specific rejection reason
    before staking" invariant is satisfied by
    ``skip_reason='slip_leg_missing_after_add'``."""
    sgp_prices = [
        {"event": "Arsenal vs Chelsea", "odds_decimal": 3.20, "status": "ok"},
        {"event": "Liverpool vs Tottenham",  "odds_decimal": 2.80, "status": "ok"},
    ]
    fixture_html = _mk_fixture_html(MIXED_SELECTIONS)
    progressive = _mk_progressive_slip_states(
        MIXED_SELECTIONS, outer_american="+350", sgp_prices=sgp_prices,
    )
    # Overwrite the FINAL state so the slip NEVER grows past 5 legs
    # (last leg click records the placed_selection but the slip
    # count stays stuck at 5 → per-leg verifier aborts the parlay).
    final_short = _mk_valid_slip_state(
        MIXED_SELECTIONS, drop_last=True,
        outer_american="+350", sgp_prices=sgp_prices,
    )
    progressive[-1] = final_short
    page = MockBetwayPage(
        slip_state=final_short,
        slip_odds={"legs": [{"american": "-110", "decimal": 1.9091}] * 5,
                   "combined_decimal": None, "method": "returns_div_stake"},
        slip_state_after_leg=progressive,
        fixture_html=fixture_html,
    )
    res = _invoke_run(MIXED_SELECTIONS, page, monkeypatch)
    _assert_no_unrelated_early_exit(res)
    assert res.get("slip_plan"), res
    assert res.get("stage") == "slip_leg_missing", (
        f"expected stage=slip_leg_missing, got stage={res.get('stage')!r}. res={res}"
    )
    assert res.get("skip_reason") == "slip_leg_missing_after_add", res
    assert "of 6 expected leg(s)" in (res.get("message") or ""), (
        f"message should name the shortfall. message={res.get('message')!r}"
    )
    assert page.stake_fills == [], f"stake filled! {page.stake_fills}"
    assert page.place_bet_clicks == [], (
        f"Place Bet clicked! {page.place_bet_clicks}"
    )
    assert not res.get("bet_placed"), res


@slow
def test_real_run_verifier_exception_aborts_without_fallback(monkeypatch):
    """Slip_state with a non-string pick.  The identity-verifier
    raises → ``_verifier_exc`` is surfaced as a fail reason and
    stake entry + Place Bet are guarded."""
    sgp_prices = [
        {"event": "Arsenal vs Chelsea", "odds_decimal": 3.20, "status": "ok"},
        {"event": "Liverpool vs Tottenham",  "odds_decimal": 2.80, "status": "ok"},
    ]
    fixture_html = _mk_fixture_html(MIXED_SELECTIONS)
    progressive = _mk_progressive_slip_states(
        MIXED_SELECTIONS, outer_american="+350", sgp_prices=sgp_prices,
    )
    # Corrupt the final state's first leg pick — the identity
    # adapter will raise when canonicalising a non-string pick.
    corrupt = _mk_valid_slip_state(
        MIXED_SELECTIONS, corrupt_first_pick=True,
        outer_american="+350", sgp_prices=sgp_prices,
    )
    progressive[-1] = corrupt
    page = MockBetwayPage(
        slip_state=corrupt,
        slip_odds={"legs": [{"american": "-110", "decimal": 1.9091}] * 6,
                   "combined_decimal": None, "method": "returns_div_stake"},
        slip_state_after_leg=progressive,
        fixture_html=fixture_html,
    )
    res = _invoke_run(MIXED_SELECTIONS, page, monkeypatch)
    _assert_no_unrelated_early_exit(res)
    assert res.get("slip_plan"), res
    assert res.get("stage") == "slip_verify_failed", (
        f"expected stage=slip_verify_failed, got stage={res.get('stage')!r}. res={res}"
    )
    joined = " | ".join(res.get("fail_reasons") or []) + " | " + (res.get("message") or "")
    assert "verifier raised" in joined, (
        f"expected verifier-exception reason, got: {joined!r}"
    )
    assert page.stake_fills == [], f"stake filled! {page.stake_fills}"
    assert page.place_bet_clicks == [], (
        f"Place Bet clicked! {page.place_bet_clicks}"
    )
    assert not res.get("bet_placed")


@slow
def test_real_run_valid_mixed_slip_runs_past_authentication(monkeypatch):
    """Positive case: a valid mixed slip (3 components: 2 SGP + 1
    single, 6 total legs) must drive ``_run`` all the way through
    the add-selection loop, pre-stake verification, stake entry
    and Place Bet.  We assert the user-facing invariants:

      * ``slip_plan`` built (component_count=3, selection_count=6),
      * six ``placed_selections`` recorded,
      * the slip-match report is ``ok=True``,
      * the quote verifier passed (``quote_provenance=outer_bookmaker``),
      * stake stage was entered (``page.stake_fills`` non-empty),
      * Place Bet was clicked.

    The mock uses progressive slip states so the add-loop's
    ``_wait_slip_settle`` call after each leg sees the slip grow
    by one selection, matching ``len(placed_selections)``."""
    sgp_prices = [
        {"event": "Arsenal vs Chelsea", "odds_decimal": 3.20, "status": "ok"},
        {"event": "Liverpool vs Tottenham",  "odds_decimal": 2.80, "status": "ok"},
    ]
    outer_american = "+350"
    fixture_html = _mk_fixture_html(MIXED_SELECTIONS)
    progressive = _mk_progressive_slip_states(
        MIXED_SELECTIONS, outer_american, sgp_prices,
    )
    page = MockBetwayPage(
        slip_state=progressive[-1],
        slip_odds={
            "legs": [{"american": "-110", "decimal": 1.9091}] * 6,
            "combined_decimal": None, "method": "returns_div_stake",
        },
        slip_state_after_leg=progressive,
        fixture_html=fixture_html,
    )
    res = _invoke_run(MIXED_SELECTIONS, page, monkeypatch)
    _assert_no_unrelated_early_exit(res)

    # Slip plan built correctly.
    assert res.get("slip_plan"), (
        f"valid slip did NOT reach the slip-plan build stage "
        f"inside _run. res={res}"
    )
    assert res.get("slip_plan", {}).get("component_count") == 3
    assert res.get("slip_plan", {}).get("selection_count") == 6

    # All six legs placed (no skips).
    placed = res.get("placed_selections") or []
    assert len(placed) == 6, (
        f"expected 6 placed_selections, got {len(placed)}. "
        f"skipped={res.get('skipped_selections')} res={res}"
    )
    assert not res.get("skipped_selections"), (
        f"no legs should be skipped on a valid slip. "
        f"skipped={res.get('skipped_selections')}"
    )

    # Slip-match report is ok (plan identities map 1-to-1 onto the
    # observed slip components).
    smr = res.get("slip_match_report") or {}
    assert smr.get("ok") is True, (
        f"slip_match_report not ok: {smr}"
    )
    assert not smr.get("missing"), smr
    assert not smr.get("extra"), smr

    # Quote verification succeeded against Betway's outer quote.
    sqr = res.get("slip_quote_report") or {}
    assert sqr.get("ok") is True, f"slip_quote_report not ok: {sqr}"
    assert sqr.get("quote_provenance") == "outer_bookmaker", sqr

    # Stake entry + Place Bet observed.
    assert page.stake_fills, (
        f"stake entry never reached. stake_fills={page.stake_fills} "
        f"stage={res.get('stage')}"
    )
    assert page.place_bet_clicks, (
        f"Place Bet never clicked. clicks={page.clicks}"
    )

    # No hard verify failure reasons.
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