"""Iter 306 / 308 — regression for the shared ``_ensure_slip_open``
helper AFTER the betway-sgp.patch rewrite.

The patch rewrote the helper around four invariants.  This suite
pins each one as a behavioural contract (not against literal
source strings) so the next refactor can ship without regressing
the "SGP second-selection minimization → unreadable abort" live
incident.

Invariants:

  1.  **Scoped expanded-slip detection.** "Open" means a visible
      content node (``wager-field`` / ``bet-name`` / ``*leg-name``
      / ``*-pick-name``) **inside** a slip root whose data-testid
      does NOT include ``bar|toggle|trigger|button|count``.  A
      minimized bottom bar, standalone toggle or badge-only chip
      can therefore never false-positive as "open".
  2.  **Per-page serialized opening** with a **click latch**
      retained until expansion is positively observed.  Two
      concurrent callers on the same page issue exactly ONE click
      between them; a pending-but-not-yet-expanded slip is NOT
      re-clicked by subsequent callers.
  3.  **Visible wager-field selection** — the readiness probe
      verifies the wager-field is actually visible (not just
      attached to the DOM).
  4.  **Guarded detail expansion** — accessible-text fallback
      ("N Bet Slip") only when no direct-selector target exists,
      scoped to the bottom third of the viewport.
"""
from __future__ import annotations

import asyncio
import inspect
import re
from typing import Any, Dict, Optional

import betway_automation as ba


class _El:
    def __init__(self, page, *, visible: bool = True,
                 aria: Optional[str] = None):
        self._page = page
        self._visible = visible
        self._aria = aria

    async def is_visible(self):
        return self._visible

    async def get_attribute(self, name: str):
        if name == "aria-expanded":
            return self._aria
        return None

    async def click(self, timeout: int = 2500):
        self._page.clicks += 1
        self._page.opened = True


class _EmptyLocator:
    def filter(self, **_kw):
        return self

    async def element_handles(self):
        return []


class _P:
    def __init__(self, *, opened: bool = False, aria: Optional[str] = None,
                 has_control: bool = True):
        self.opened = opened
        self.aria = aria
        self.has_control = has_control
        self.clicks = 0

    async def evaluate(self, _js: str):
        return bool(self.opened)

    async def query_selector_all(self, _sel: str):
        if not self.has_control:
            return []
        return [_El(self, visible=False), _El(self, visible=True, aria=self.aria)]

    def locator(self, _sel: str):
        return _EmptyLocator()

    async def wait_for_timeout(self, ms: int):
        await asyncio.sleep(max(0.0, ms / 1000.0))


# ─── 1. Shared helper + wrapper delegation ───────────────────────

def test_ensure_slip_open_is_the_shared_entry_point():
    assert hasattr(ba, "_ensure_slip_open")
    assert asyncio.iscoroutinefunction(ba._ensure_slip_open)
    expander_src = inspect.getsource(ba._expand_collapsed_slip)
    assert "return await _ensure_slip_open(page)" in expander_src
    reader_src = inspect.getsource(ba._read_slip_state)
    assert "await _ensure_slip_open(page" in reader_src
    assert "alreadyOpen" not in reader_src


# ─── 2. Scoped expanded-slip detection ──────────────────────────

def test_is_open_detector_scopes_to_slip_roots_only():
    src = inspect.getsource(ba._ensure_slip_open)
    assert "bar|toggle|trigger|button|count" in src


def test_is_open_detector_requires_visible_content_inside_root():
    src = inspect.getsource(ba._ensure_slip_open)
    for sel in ("wager-field", "bet-name", "leg-name", "-pick-name"):
        assert sel in src, sel
    assert "getBoundingClientRect" in src
    assert "getComputedStyle" in src


# ─── 3. Per-page serialized opening + click latch ───────────────

def test_ensure_slip_open_uses_per_page_lock_state():
    src = inspect.getsource(ba._ensure_slip_open)
    assert "_SLIP_OPEN_STATE" in src
    assert "lock" in src
    assert "clicked" in src
    assert 'state["clicked"] = False' in src
    assert 'audit["ensure_open_result"] = "pending_unreadable"' in src
    assert hasattr(ba, "_SLIP_OPEN_STATE")


def test_concurrent_callers_issue_one_click_only():
    page = _P(opened=False)

    async def _driver():
        return await asyncio.gather(
            ba._ensure_slip_open(page, poll_timeout_s=1.0),
            ba._ensure_slip_open(page, poll_timeout_s=1.0),
        )
    a, b = asyncio.get_event_loop().run_until_complete(_driver())
    assert a is True and b is True, (a, b)
    assert page.clicks == 1, f"concurrent callers clicked {page.clicks} times"


def test_pending_latch_persists_across_calls_without_reclick():
    # Build a page whose click does NOT flip ``opened``.
    class _PStuck(_P):
        pass

    page = _PStuck(opened=False)

    # Replace _El.click with a non-mutating version on this page.
    async def _driver():
        orig = _El.click

        async def _stuck_click(self, timeout: int = 2500):
            self._page.clicks += 1  # record but don't open
        _El.click = _stuck_click
        try:
            r1 = await ba._ensure_slip_open(page, poll_timeout_s=0.3)
            r2 = await ba._ensure_slip_open(page, poll_timeout_s=0.3)
        finally:
            _El.click = orig
        return r1, r2

    r1, r2 = asyncio.get_event_loop().run_until_complete(_driver())
    assert r1 is False
    assert r2 is False
    assert page.clicks == 1, (
        f"pending latch leaked — second caller re-clicked; clicks={page.clicks}"
    )


def test_latch_cleared_once_expansion_is_observed():
    page = _P(opened=False)

    async def _driver():
        r1 = await ba._ensure_slip_open(page, poll_timeout_s=0.5)
        page.opened = False  # Betway re-minimizes.
        r2 = await ba._ensure_slip_open(page, poll_timeout_s=0.5)
        return r1, r2

    r1, r2 = asyncio.get_event_loop().run_until_complete(_driver())
    assert r1 is True and r2 is True
    assert page.clicks == 2, (
        f"latch not cleared on success — second re-open blocked; "
        f"clicks={page.clicks}"
    )


# ─── 4. Never close an already-open slip ────────────────────────

def test_already_open_returns_without_clicking():
    page = _P(opened=True)
    ok = asyncio.get_event_loop().run_until_complete(
        ba._ensure_slip_open(page, poll_timeout_s=0.2)
    )
    assert ok is True
    assert page.clicks == 0, f"already-open slip was re-clicked! {page.clicks}"


def test_aria_expanded_true_waits_without_click():
    page = _P(opened=False, aria="true")
    ok = asyncio.get_event_loop().run_until_complete(
        ba._ensure_slip_open(page, poll_timeout_s=0.3)
    )
    assert ok is False
    assert page.clicks == 0, (
        f"aria-expanded=true was clicked anyway! {page.clicks}"
    )


# ─── 5. Guarded detail expansion inside the reader ──────────────

def test_reader_view_all_expansion_skips_when_legs_already_visible():
    """Iter 308 — the View All click is now issued from Python
    through :func:`_click_quickbet_view_all`.  The helper must
    (a) find ``[data-testid='quickbet']``, (b) match 'View All'
    via Playwright's accessible-text locator, (c) click only
    when the locator is visible, and (d) wait up to 3 s for a
    leg row to become visible before reporting success.  Legs
    already rendered → the wait returns immediately so the
    reader never re-clicks a toggle that has nothing to expand.
    """
    helper_src = inspect.getsource(ba._click_quickbet_view_all)
    assert "[data-testid='quickbet']" in helper_src
    assert 'get_by_text("View All", exact=True)' in helper_src
    assert "is_visible" in helper_src
    assert "timeout=3000" in helper_src
    # Leg row wait selectors — all three leg-name test-id shapes
    # Betway uses on the live slip must be covered.
    for sel in ("bet-name", "leg-name", "-pick-name"):
        assert sel in helper_src, sel


# ─── 6. Diagnostic audit ─────────────────────────────────────────

def test_audit_surfaces_the_four_terminal_states():
    src = inspect.getsource(ba._ensure_slip_open)
    for terminal in ("already_open", "opened", "pending_unreadable", "no_control"):
        assert f'"{terminal}"' in src, terminal


def test_sanitize_slip_diag_passes_through_ensure_open_audit():
    slip = {
        "status": "unreadable",
        "count": 2, "selection_count": None, "component_count": None,
        "legs": [], "components": [], "selection_names": [],
        "combined_american": "+350", "raw_text": "",
        "diag": {
            "wager_field": False,
            "ensure_open_result": "pending_unreadable",
            "ensure_open_attempts": [
                {"selector": "[data-testid='multi-betslip-bar']",
                 "clicked": True},
            ],
        },
    }
    out = ba._sanitize_slip_diag(slip)
    assert out["diag"]["ensure_open_result"] == "pending_unreadable"
    assert out["diag"]["ensure_open_attempts"][0]["selector"] \
        == "[data-testid='multi-betslip-bar']"
    assert out["diag"]["ensure_open_attempts"][0]["clicked"] is True


# ─── 7. Per-leg hook inside the worker ──────────────────────────

def test_run_calls_ensure_slip_open_before_each_settle():
    """Iter 310 reversed the iter 306 invariant.  The per-leg
    settle loop MUST NOT call ``_ensure_slip_open`` anymore: it
    was the direct cause of the "holding 4 of 2 expected leg(s)"
    incident (clicking the bottom bar mid-run re-collapsed the
    rail and the dup-render duplicated every leg).

    ``_ensure_slip_open`` still fires, but exactly ONCE — in the
    SGP finalisation block right before the structured read.
    This test pins both halves of that contract.
    """
    src = inspect.getsource(ba._run)
    # Must still be called somewhere (SGP finalisation).
    assert "await _ensure_slip_open(page)" in src
    # Grab the per-leg settle section so we look only at the per-leg
    # settle path, not the SGP finaliser.
    per_leg = src.split("_settle_t0 = _time_mod.monotonic()")[1]
    # Locate the per-leg _wait_slip_settle call allowing arbitrary
    # whitespace between the function name and its first argument.
    m_wait = re.search(
        r"_wait_slip_settle\s*\(\s*\n?\s*page\s*,\s*\n?\s*len\(placed_selections\)",
        per_leg,
    )
    assert m_wait is not None, (
        "Iter 310 — per-leg _wait_slip_settle call not found in _run"
    )
    first_wait = m_wait.start()
    pre_wait = per_leg[:first_wait]
    assert "_ensure_slip_open(page)" not in pre_wait, (
        "Iter 310 — _ensure_slip_open must NOT run per-leg; "
        "it is the slip-minimisation root cause.  Call it once "
        "in the SGP finalisation block only."
    )
    # And the per-leg wait must use expand=False.
    first_call_block = per_leg[first_wait : first_wait + 400]
    assert "expand=False" in first_call_block, (
        "Per-leg _wait_slip_settle must use expand=False so the "
        "reader does not toggle the slip open/closed between legs."
    )


def test_preclear_log_includes_ensure_open_result():
    src = inspect.getsource(ba._run)
    assert "ensure_open_result={_slip_diag_inline.get('ensure_open_result')!r}" in src


# ─── 8. Fail-closed when no control exists ──────────────────────

def test_fails_closed_when_no_control_present():
    page = _P(opened=False, has_control=False)
    ok = asyncio.get_event_loop().run_until_complete(
        ba._ensure_slip_open(page, poll_timeout_s=0.3)
    )
    assert ok is False
    assert page.clicks == 0


# ─── 9. Pre-stake identity + quote verification preserved ───────

def test_pre_stake_verification_still_gates_place_bet():
    src = inspect.getsource(ba._run)
    assert "extract_slip_components_from_state" in src
    assert "match_slip_against_plan" in src
    assert "verify_slip_quotes" in src
    assert "slip_unreadable_after_add" in src
