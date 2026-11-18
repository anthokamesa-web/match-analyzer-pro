"""Iter 307 — Python regression for the "2 Bet Slip" green bottom
bar (screenshot-provided layout) and the shared helper's
concurrent-call guard.

The helper must:
  * detect the collapsed bar via direct testid OR scoped
    accessible-text probe (``"2 Bet Slip"`` near the bottom of
    the viewport),
  * tag the bar + click it exactly once,
  * never re-click the same toggle while expansion is pending,
  * record the fallback attempt (``fallback='accessible_text'``)
    in the per-attempt audit so operators can see the fallback
    path was taken,
  * route the resolved selector through Playwright's
    ``query_selector`` so the click uses a stable in-DOM anchor
    (not a flaky text-match).
"""
from __future__ import annotations

import asyncio
import inspect
from typing import Any, Dict, List, Optional
from unittest.mock import MagicMock

import pytest

import betway_automation as ba


# ─── 1. Helper surface for the new bar ──────────────────────────

def test_ensure_slip_open_declares_accessible_text_probe():
    """The helper must carry an explicit accessible-text JS probe
    that returns a tagged selector for a visible 'Bet Slip'
    control near the bottom of the viewport.  The probe's label
    regex must accept the badge-count prefix shown in the
    screenshot (e.g. '(2) Bet Slip' or '2 Bet Slip')."""
    src = inspect.getsource(ba._ensure_slip_open)
    assert "accessible_text_probe_js" in src
    # Label regex covers the screenshotted shape.
    assert r"\d*\s*\)?\s*Bet\s*Slip" in src
    # Navigation entries ('My Bets', 'Casino', 'Live', ...) must
    # be excluded so we never mis-tag an adjacent nav link.
    assert "My\\s*Bets" in src or "My\\\\s*Bets" in src
    # Tag the element on-DOM so Python can click via
    # Playwright's locator after the probe.
    assert "data-betway-bar-tag" in src
    # The caller consults the probe only AFTER every direct
    # selector failed — the fallback never pre-empts an exact
    # testid match.
    direct_loop_idx = src.find("for sel in open_targets:")
    fallback_idx = src.find("accessible_text_probe_js")
    # The probe JS *constant* can appear anywhere; what matters
    # is that the call-site is below the direct loop.
    probe_call_idx = src.find("await page.evaluate(accessible_text_probe_js)")
    assert 0 < direct_loop_idx < probe_call_idx, (
        "accessible-text fallback must run AFTER direct selectors"
    )


def test_ensure_slip_open_fallback_records_resolved_testid():
    """The audit entry for the accessible-text fallback must
    carry ``fallback='accessible_text'``, the ``resolved_testid``
    actually matched on the DOM (or ``None`` when the bar used no
    testid), and the Python-side ``tag_selector`` used to click.
    """
    src = inspect.getsource(ba._ensure_slip_open)
    assert "\"fallback\": \"accessible_text\"" in src
    assert "\"resolved_testid\": probe.get(\"testid\")" in src
    assert "\"selector\": tag_sel" in src


# ─── 2. Open-detector never counts the bar as expanded content ──

def test_is_open_detector_rejects_minimized_bar_substring():
    """The helper's ``is_open_js`` detector must EXCLUDE testids
    containing ``betslip-bar`` / ``bet-slip-bar`` /
    ``bet-slip-count`` from the per-leg-card scan, so the green
    bar itself can never short-circuit the helper as 'open'."""
    src = inspect.getsource(ba._ensure_slip_open)
    assert "tid.includes('betslip-bar')" in src
    assert "tid.includes('bet-slip-bar')" in src
    assert "tid.includes('bet-slip-count')" in src


# ─── 3. Pending-click guard (never double-click a pending open) ─

def test_pending_click_guard_dict_exists_and_is_dict():
    assert isinstance(ba._PENDING_OPEN_CLICKS, dict)


class _NarrowPage:
    """Playwright-surface mock for the pending-click guard test.
    ``evaluate`` returns ``False`` for ``is_open_js`` and the
    given ``probe_result`` for ``accessible_text_probe_js``.
    Every ``query_selector`` returns a fake element whose click
    bumps a counter so we can tell click-storms apart from the
    single-click + poll pattern."""

    def __init__(self, probe_result: Optional[Dict[str, Any]] = None,
                 open_after_click: bool = False):
        self.probe_result = probe_result
        self.open_after_click = open_after_click
        self._is_open = False
        self.clicks: int = 0
        self._eval_calls: int = 0
        # Only the TAGGED selector returns a clickable element so
        # the loop reaches the accessible-text fallback.
        self._tag_sel = "[data-betway-bar-tag='1']"

    async def evaluate(self, js: str, *args):
        self._eval_calls += 1
        if "innerWidth" in js and "Bet" in js:
            return self.probe_result
        # is_open probe.
        return self._is_open

    async def query_selector(self, sel: str):
        if sel != self._tag_sel:
            return None
        owner = self
        class _El:
            async def is_visible(self):
                return True
            async def get_attribute(self, _n):
                return None
            async def click(self, *, timeout: int = 2500):
                owner.clicks += 1
                if owner.open_after_click:
                    owner._is_open = True
        return _El()

    async def wait_for_timeout(self, ms):
        # Actually yield so concurrent asyncio tasks can run — the
        # pending-click test relies on a sibling coroutine flipping
        # ``_is_open`` while this helper polls.
        await asyncio.sleep(max(0.0, ms / 1000.0))


def test_pending_click_guard_blocks_second_click_within_window():
    """A concurrent ``_ensure_slip_open`` call on the SAME page
    while a prior click is still pending expansion MUST NOT
    issue its own click.  We simulate the prior caller's success
    by flipping ``is_open`` to True mid-pending-window; the second
    caller observes the expansion, returns True with
    ``ensure_open_result='opened_pending'``, and never clicks."""
    import time as _tm
    page = _NarrowPage(
        probe_result={
            "testid": None,
            "aria_expanded": None,
            "tag_selector": "[data-betway-bar-tag='1']",
            "score": 150,
        },
        open_after_click=False,
    )

    # The prior caller's click is pending — register it with a
    # future deadline.  Simulate the prior caller's success by
    # flipping ``_is_open`` after 150 ms (inside the window).
    ba._PENDING_OPEN_CLICKS[id(page)] = {
        "selector": "[data-testid='multi-betslip-bar']",
        "deadline": _tm.monotonic() + 1.0,
    }

    async def _flip_after_delay():
        await asyncio.sleep(0.15)
        page._is_open = True

    async def _driver():
        diag: Dict[str, Any] = {}
        t = asyncio.create_task(_flip_after_delay())
        await ba._ensure_slip_open(page, diag=diag, poll_timeout_s=1.0)
        await t
        return diag

    try:
        diag = asyncio.get_event_loop().run_until_complete(_driver())
    finally:
        ba._PENDING_OPEN_CLICKS.pop(id(page), None)

    # The pending-click branch must have been entered AND
    # returned the ``opened_pending`` result.
    assert "pending_from_prior_call_until_s" in diag, (
        "pending-click branch did not fire — second caller ignored "
        "the in-flight expansion"
    )
    assert diag.get("ensure_open_result") == "opened_pending", diag
    # No new click was issued — the pending-prior click was honoured.
    assert page.clicks == 0, (
        f"second caller re-clicked despite pending guard; clicks={page.clicks}"
    )


def test_pending_click_guard_expires_after_deadline():
    """When the pending deadline has already passed, a new call
    must be allowed to issue its own click."""
    page = _NarrowPage(
        probe_result={
            "testid": None,
            "aria_expanded": None,
            "tag_selector": "[data-betway-bar-tag='1']",
            "score": 150,
        },
        open_after_click=True,
    )
    import time as _tm
    ba._PENDING_OPEN_CLICKS[id(page)] = {
        "selector": "x", "deadline": _tm.monotonic() - 1.0,
    }
    diag: Dict[str, Any] = {}
    ok = asyncio.get_event_loop().run_until_complete(
        ba._ensure_slip_open(page, diag=diag, poll_timeout_s=0.6)
    )
    assert ok is True
    assert page.clicks == 1, (
        f"expired-guard call must re-issue a click; clicks={page.clicks}"
    )


# ─── 4. Badge count alone does NOT authorize staking ────────────

def test_is_open_requires_wager_field_or_per_leg_card():
    """The helper's open-detector returns true ONLY when the
    wager-field is visible OR a NON-bar per-leg card is visible.
    A bare 'bar+badge' DOM must never report open."""
    src = inspect.getsource(ba._ensure_slip_open)
    # Primary open signal is the wager-field.
    assert "[data-testid='wager-field']" in src
    # Per-leg card scan is explicit AND filters minimized bars.
    assert "data-testid*='same-game'" in src
    # The badge count alone (``bet-slip-count``) is on the
    # EXCLUSION list, not the OPEN list.
    exclude_block = src.split("const cards = Array.from", 1)[1]
    assert "bet-slip-count" in exclude_block


# ─── 5. Full-chain assertion: post-expansion leg read ───────────

def test_run_requires_slip_selection_count_before_staking():
    """Even after a successful re-open, ``_run`` must verify the
    exact two SGP selections via ``slip_match_report`` /
    ``slip_quote_report`` before any stake fill or Place Bet
    click.  The badge count alone (``_slip.get('count')``) must
    never be the sole gate for staking."""
    src = inspect.getsource(ba._run)
    # Pre-stake verifier must still consult the structured
    # selection count when present (set by the DOM reader).
    assert "_slip.get(\"selection_count\")" in src
    # And the identity verifier must run against the structured
    # legs list — NOT against the bar's badge.
    assert "extract_slip_components_from_state" in src
    assert "match_slip_against_plan" in src
    # The place-bet gate retains the "no staking on unreadable"
    # invariant from iter 305/306.
    assert "slip_unreadable_after_add" in src
