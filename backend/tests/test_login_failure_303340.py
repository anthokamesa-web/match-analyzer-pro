"""Ticket 303340 — regression tests for the Betway login failure fix.

Covers four paths:
1. ``_safe_click`` picks the visible desktop button when both a hidden
   mobile and a visible desktop login button match the same selector.
2. Diagnostic message clearly states it checks the login FORM only
   (not saved sessions, credentials, CAPTCHA, or bet placement).
3. After a failed submit, a CAPTCHA iframe is reported as a CAPTCHA
   rather than a regional redirect.
4. Clean-browser-after-stale-session helper close + relaunch is
   wired into the login flow.

NO real bets, NO real Betway/Browserless calls.
"""
import asyncio
import re
from typing import Any, Dict, List, Optional
from unittest.mock import AsyncMock, MagicMock

import pytest


# ─── Test 1: _safe_click picks the visible match ──────────────────────
@pytest.mark.asyncio
async def test_safe_click_picks_visible_match_when_multiple_exist():
    """Both a hidden mobile login button and a visible desktop login
    button match ``button:has-text('Login')`` — _safe_click must click
    the VISIBLE one."""
    import betway_automation as ba

    # Build a minimal fake page where the second locator.nth() is the
    # one that's actually visible (mobile first in DOM, desktop second).
    clicks: List[int] = []

    class FakeLocator:
        def __init__(self, visible: bool, idx: int):
            self._visible = visible
            self._idx = idx

        async def is_visible(self):
            return self._visible

        async def click(self, timeout=None):
            clicks.append(self._idx)

    class FakeParentLocator:
        def __init__(self, children):
            self._children = children

        async def count(self):
            return len(self._children)

        def nth(self, i: int):
            return self._children[i]

    class FakePage:
        def __init__(self):
            self._children = [FakeLocator(False, 0), FakeLocator(True, 1)]

        async def wait_for_selector(self, sel, timeout=None, state=None):
            # Return a non-None for the first option
            return MagicMock()

        def locator(self, sel):
            return FakeParentLocator(self._children)

        async def click(self, sel, timeout=None):
            clicks.append(-1)  # should NOT be reached when a visible nth exists

    page = FakePage()
    ok = await ba._safe_click(page, ["button:has-text('Login')"], timeout=1000)
    assert ok is True, "safe_click should report success"
    assert clicks == [1], (
        "safe_click must click the VISIBLE button (idx=1), not the "
        "hidden mobile one (idx=0), and MUST NOT fall back to page.click"
    )


@pytest.mark.asyncio
async def test_safe_click_single_match_still_clicks():
    """When count == 1, _safe_click falls through to the regular click
    (no visibility iteration needed)."""
    import betway_automation as ba

    class SingleLoc:
        async def count(self):
            return 1

        def nth(self, i):
            return self

        async def is_visible(self):
            return True

        async def click(self, timeout=None):
            pass

    clicks = []

    class FakePage:
        async def wait_for_selector(self, sel, timeout=None, state=None):
            return MagicMock()

        def locator(self, sel):
            return SingleLoc()

        async def click(self, sel, timeout=None):
            clicks.append(sel)

    page = FakePage()
    ok = await ba._safe_click(page, ["#login"], timeout=1000)
    assert ok is True
    assert clicks == ["#login"], "single-match path should use page.click"


# ─── Test 2: diagnostic message is explicit about what it checks ──────
def test_diagnostic_success_message_discloses_scope():
    """The diagnostic's success message must explicitly state it
    checks the login FORM and does not exercise sessions / credentials
    / CAPTCHA / bet placement."""
    import betway_automation as ba
    # Call the helper that builds the message — we can't easily run
    # the whole Playwright-backed diagnostic in a unit test, but we
    # can assert the message literal exists in the module source so
    # future edits can't silently remove the disclosure.
    src = open(ba.__file__).read()
    # Positive wording we expect
    for needle in (
        "login FORM",
        "does NOT",
        "saved sessions",
        "CAPTCHA",
        "place a bet",
    ):
        assert needle in src, f"diagnostic message must mention {needle!r}"
    # Negative wording we no longer want
    assert "Betway automation should work from this network" not in src, (
        "stale over-promising diagnostic text must be gone"
    )


def test_diagnostic_missing_selectors_message_mentions_form_only():
    """The 'missing selectors' branch must also disclose that it tests
    the login form only."""
    import betway_automation as ba
    src = open(ba.__file__).read()
    # The failure-message string should contain the clarifying note.
    pat = re.compile(
        r"Use the dom_probe payload below to pick new selectors\.\s*\"?\s*\"?\s*Note:\s*this diagnostic checks the login FORM only",
        re.DOTALL,
    )
    assert pat.search(src), (
        "missing-selectors diagnostic message must include the "
        "'form only' disclaimer"
    )


# ─── Test 3: CAPTCHA branch surfaces before regional-redirect hint ────
def test_login_fail_branch_checks_captcha_before_regional_hint():
    """When login_state shows signup+login still visible AFTER submit,
    the code must first probe for a CAPTCHA iframe and report
    'captcha_after_submit' with a clear message.  The regional-redirect
    language must only appear for non-CAPTCHA failures."""
    import betway_automation as ba
    src = open(ba.__file__).read()

    # The CAPTCHA branch must come BEFORE the "invalid_credentials"
    # stage inside the same login_state["signup"] && login_state["login"]
    # block.
    idx_captcha = src.find("stage\"] = \"captcha_after_submit\"")
    idx_invalid = src.find("Betway still shows Sign Up / Log In in the header after")
    assert idx_captcha >= 0, "captcha_after_submit stage must exist"
    assert idx_invalid >= 0, "post-submit invalid_credentials branch must exist"
    assert idx_captcha < idx_invalid, (
        "CAPTCHA detection must run BEFORE the invalid_credentials "
        "branch so a throttled/challenged login is reported correctly"
    )

    # The invalid_credentials message must NOT blame "regional products"
    # anymore (that was the pre-fix wording).
    regional_old = (
        "Betway may be silently blocking this IP (common for "
        "regional products like Betway.ca when accessed from"
    )
    assert regional_old not in src, (
        "Pre-fix regional-redirect over-assumption must be gone"
    )
    # And the new wording must explicitly rule out CAPTCHA as the cause.
    assert "No CAPTCHA was detected" in src, (
        "invalid_credentials message must distinguish itself from CAPTCHA"
    )


# ─── Test 4: clean-browser handoff after stale session ────────────────
def test_stale_session_path_tears_down_and_relaunches():
    """When ``session_reused`` is False after loading a saved state,
    the login flow must (a) call clear_state, (b) tear_down the
    contaminated browser, (c) relaunch WITHOUT storage_state before
    the fresh login attempt."""
    import betway_automation as ba
    src = open(ba.__file__).read()

    # The three steps in order within a single block.
    block = src[src.find("saved session stale"):]
    assert block, "stale-session branch must exist"
    first_300_lines = block[:3000]

    i_clear = first_300_lines.find("betway_session.clear_state(username)")
    i_td = first_300_lines.find("_tear_down(pw, browser)")
    i_launch = first_300_lines.find("_launch(\n")
    # ``_launch(`` has either newline or arg list following; accept both.
    if i_launch < 0:
        i_launch = first_300_lines.find("_launch(")
    i_storage_state_none = first_300_lines.find("storage_state=None")

    assert i_clear >= 0, "clear_state must still be called on stale session"
    assert i_td >= 0, "contaminated browser must be torn down"
    assert i_launch >= 0, "fresh browser must be launched"
    assert i_storage_state_none >= 0, (
        "fresh browser must be launched WITHOUT storage_state"
    )
    # Order: clear → teardown → launch(storage_state=None)
    assert i_clear < i_td < i_launch, (
        "Order must be clear_state → tear_down → _launch(fresh)"
    )
    assert i_launch < i_storage_state_none + 200, (
        "storage_state=None must be in the _launch call for the stale "
        "fallback"
    )


def test_stale_session_relaunch_uses_fresh_navigate_stage():
    """After the clean relaunch the code must navigate the fresh browser
    to the target URL and mark result['stage']='navigate_clean' so the
    caller can tell this from the first navigate stage."""
    import betway_automation as ba
    src = open(ba.__file__).read()
    assert 'result["stage"] = "navigate_clean"' in src, (
        "fresh-browser relaunch must stamp a distinct stage"
    )
    # The fresh navigate must follow the stale-session branch.
    stale_idx = src.find("saved session stale")
    nav_idx = src.find('"navigate_clean"', stale_idx)
    assert nav_idx > stale_idx, (
        "navigate_clean stage must appear inside the stale-session branch"
    )


# ─── Test 5: safety sanity — no real bet placement in these fixes ─────
def test_no_real_bet_calls_in_new_paths():
    """Guard: the files touched by this ticket must NOT contain
    ``place_bet()`` / ``submit_wager`` / etc. at module top level.
    Betting safety checks are centralised in betway_automation and
    live INSIDE the wager functions, which we never call from the
    diagnostic / fresh-login paths added here."""
    import betway_automation as ba
    src = open(ba.__file__).read()
    # The regressed areas (stale-session branch, captcha branch,
    # diagnostic message) must contain no direct call to the known
    # bet placement helpers.
    forbidden = ("place_bet(", "submit_wager(", "confirm_bet_placement(")
    for stage in (
        "saved session stale",
        "captcha_after_submit",
        "Betway login form reachable",
    ):
        start = src.find(stage)
        if start < 0:
            continue
        window = src[start:start + 1200]
        for f in forbidden:
            assert f not in window, (
                f"regressed path near {stage!r} must not call {f}"
            )
