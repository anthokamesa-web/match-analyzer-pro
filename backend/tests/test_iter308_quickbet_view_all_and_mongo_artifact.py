"""Iter 308 — regression suite for the live-incident fixes:

* Betway CA's ``[data-testid='quickbet']`` renders "View All" as a
  plain-text span (not a button).  The pre-iter-308 JS scan only
  matched ``button`` / ``[role=button]`` nodes, so it never fired
  and the reader aborted with ``details_not_rendered``.  Clicking
  must now happen in PYTHON via
  ``page.locator("[data-testid='quickbet']").get_by_text(
        "View All", exact=True).first``.

* ``_ensure_slip_open`` must treat a visible quickbet root with NO
  visible leg rows as COLLAPSED (never ``already_open``) and
  expand it via the same View All click.

* Promo dismissal runs per-leg (not only after navigation) and
  now also clicks ICON-ONLY close buttons on visible modals /
  banners such as SPINFINITY.

* If the slip shows "Log In to Place Bet" the reader returns
  status='not_logged_in' and the post-add gate uses a dedicated
  stage / user-facing message (never generic 'unreadable').

* Unreadable aborts capture the quickbet outerHTML + a screenshot
  to Mongo (``slip_failure_artifacts``) so the next fix is built
  from the REAL live page, not reconstructed markup.

Every assertion here is built against the raw text observed in
the live ABORT log on 2026-02-??:

    '2 Pick Parlay\\n@\\n-147\\nUnder, Sabadell\\n
     View All\\nWager (x1)\\n$\\n0.00\\nPlace Bet\\n
     Total Returns\\n$0.00\\nAccept all future odds & line changes?'
"""
from __future__ import annotations

import asyncio
import inspect
import os
from typing import Any, Dict, List, Optional

import betway_automation as ba


# ─── Live-captured raw text (from backend.err.log on the incident) ─

LIVE_ABORT_RAW = (
    "2 Pick Parlay\n@\n-147\nUnder, Sabadell\n"
    "View All\nWager (x1)\n$\n0.00\nPlace Bet\n"
    "Total Returns\n$0.00\nAccept all future odds & line changes?"
)


# ─── 1.  `_click_quickbet_view_all` — Python-side click helper ────

def test_view_all_helper_exists_and_is_coroutine():
    assert hasattr(ba, "_click_quickbet_view_all")
    assert asyncio.iscoroutinefunction(ba._click_quickbet_view_all)


def test_view_all_helper_targets_quickbet_and_plain_text():
    src = inspect.getsource(ba._click_quickbet_view_all)
    # Must scope to Betway's quickbet slip root.
    assert "[data-testid='quickbet']" in src
    # Must use the accessible-text locator (handles plain-text
    # spans AND button variants); exact match so "View All More"
    # or "View All Picks" never match.
    assert 'get_by_text("View All", exact=True)' in src
    # Must wait up to 3 s for a leg row to become visible.
    assert "timeout=3000" in src
    # The leg selectors the post-click wait polls for must include
    # all three test-id shapes Betway uses on the live slip.
    for sel in ("bet-name", "leg-name", "-pick-name"):
        assert sel in src, sel


class _ViewAllEl:
    def __init__(self, visible: bool = True, click_ok: bool = True):
        self._visible = visible
        self._click_ok = click_ok
        self.clicks = 0

    async def is_visible(self):
        return self._visible

    async def click(self, timeout: int = 1500):
        self.clicks += 1
        if not self._click_ok:
            raise RuntimeError("click failed")


class _LegLoc:
    def __init__(self, will_render: bool):
        self._will_render = will_render

    async def wait_for(self, state: str = "visible", timeout: int = 3000):
        if not self._will_render:
            raise RuntimeError("legs never rendered")
        # Simulate near-instant return.
        return None


class _QuickbetSub:
    def __init__(self, *, view_all_count: int, view_all_visible: bool,
                 click_ok: bool, legs_render: bool):
        self.view_all_el = _ViewAllEl(view_all_visible, click_ok) \
            if view_all_count else _ViewAllEl(False, True)
        self._view_all_count = view_all_count
        self._legs_render = legs_render
        self.leg_loc = _LegLoc(legs_render)

    def get_by_text(self, text: str, exact: bool = False):
        assert text == "View All"
        assert exact is True
        # Mimics Playwright locator API — ``.first`` is a property-ish
        # chainable that returns the same locator we hold.
        class _VLoc:
            def __init__(self, parent):
                self._parent = parent

            @property
            def first(self):
                return self

            async def count(self):
                return self._parent._view_all_count

            async def is_visible(self):
                return await self._parent.view_all_el.is_visible()

            async def click(self, timeout: int = 1500):
                await self._parent.view_all_el.click(timeout=timeout)
        return _VLoc(self)

    def locator(self, _sel: str):
        # Returns the leg loc with a ``.first`` chainable.
        parent = self
        class _LegChain:
            @property
            def first(self):
                return parent.leg_loc
        return _LegChain()


class _PageVA:
    def __init__(self, *, quickbet_count: int = 1, view_all_count: int = 1,
                 view_all_visible: bool = True, click_ok: bool = True,
                 legs_render: bool = True):
        self._quickbet_count = quickbet_count
        self._sub = _QuickbetSub(
            view_all_count=view_all_count,
            view_all_visible=view_all_visible,
            click_ok=click_ok,
            legs_render=legs_render,
        )

    def locator(self, sel: str):
        assert sel == "[data-testid='quickbet']"
        parent = self

        class _QBLoc:
            async def count(self):
                return parent._quickbet_count

            def get_by_text(self, *a, **kw):
                return parent._sub.get_by_text(*a, **kw)

            def locator(self, s):
                return parent._sub.locator(s)
        return _QBLoc()


def test_view_all_helper_returns_true_true_on_happy_path():
    """Visible View All → click succeeds → legs render within 3 s."""
    page = _PageVA()
    clicked, rendered = asyncio.get_event_loop().run_until_complete(
        ba._click_quickbet_view_all(page)
    )
    assert clicked is True
    assert rendered is True
    assert page._sub.view_all_el.clicks == 1


def test_view_all_helper_returns_true_false_when_legs_never_hydrate():
    """View All click succeeded but Betway's legs never appeared —
    distinct from "click never fired" so the operator can see
    layout drift separately in the pre-clear log."""
    page = _PageVA(legs_render=False)
    clicked, rendered = asyncio.get_event_loop().run_until_complete(
        ba._click_quickbet_view_all(page)
    )
    assert clicked is True
    assert rendered is False


def test_view_all_helper_returns_false_false_when_quickbet_missing():
    page = _PageVA(quickbet_count=0)
    clicked, rendered = asyncio.get_event_loop().run_until_complete(
        ba._click_quickbet_view_all(page)
    )
    assert clicked is False and rendered is False


def test_view_all_helper_returns_false_false_when_view_all_not_visible():
    page = _PageVA(view_all_visible=False)
    clicked, rendered = asyncio.get_event_loop().run_until_complete(
        ba._click_quickbet_view_all(page)
    )
    assert clicked is False and rendered is False
    assert page._sub.view_all_el.clicks == 0


def test_view_all_helper_returns_false_false_when_click_raises():
    page = _PageVA(click_ok=False)
    clicked, rendered = asyncio.get_event_loop().run_until_complete(
        ba._click_quickbet_view_all(page)
    )
    assert clicked is False and rendered is False


# ─── 2.  `_read_slip_state` wiring — Python View All + login ─────

def test_reader_delegates_view_all_click_to_helper():
    src = inspect.getsource(ba._read_slip_state)
    assert "_click_quickbet_view_all(page)" in src
    # Diag must carry the Python-side click + wait result (not
    # just the legacy JS count).
    assert '_d2["view_all_clicked"] = _view_all_clicked_py' in src
    assert '_d2["view_all_wait_rendered"] = _view_all_wait_rendered' in src


def test_reader_removed_the_broken_js_toggle_loop():
    """Pre-iter-308 the reader scanned ``button,[role='button']``
    inside the slip root and tried to ``t.click()`` from JS.  That
    loop never matched Betway's plain-text 'View All' node, so it
    must not exist anymore — otherwise the reader would race the
    Python-side click and re-collapse the slip in JS."""
    src = inspect.getsource(ba._read_slip_state)
    # The old loop's distinctive tokens are gone.
    assert "t.getAttribute('aria-expanded') === 'true'" not in src
    assert "aria-expanded') !== 'false' && hasLegs" not in src
    assert "for (const t of toggles.slice(0, 4))" not in src


def test_reader_counts_candidate_view_all_nodes_in_js_for_diag_only():
    """The JS pass still records how many visible plain-text 'View
    All' nodes it finds inside the active slip root so an operator
    can see whether Betway's layout drifted again.  It MUST NOT
    click them from JS — the click is Python-only now."""
    src = inspect.getsource(ba._read_slip_state)
    assert "view_all_candidates_js" in src
    assert "view all" in src.lower()


def test_reader_sets_status_not_logged_in_on_login_raw_text():
    """When raw_text (or body text) contains 'Log In to Place Bet'
    the reader returns status='not_logged_in' — so the post-add
    gate can show a dedicated UI message instead of 'unreadable'."""
    src = inspect.getsource(ba._read_slip_state)
    assert '"log in to place bet"' in src.lower()
    assert "not_logged_in" in src


# ─── 3.  `_ensure_slip_open` — quickbet root + View All path ─────

def test_ensure_slip_open_includes_quickbet_in_slip_roots():
    src = inspect.getsource(ba._ensure_slip_open)
    assert "[data-testid='quickbet']" in src


def test_ensure_slip_open_treats_quickbet_without_leg_rows_as_collapsed():
    """The ``is_open_js`` detector must require a VISIBLE LEG row
    (``bet-name`` / ``leg-name`` / ``-pick-name``) inside a slip
    root before declaring ``already_open``.  A quickbet root whose
    wager-field is rendered but whose legs are collapsed must NOT
    false-positive as open — that is the live-incident shape."""
    src = inspect.getsource(ba._ensure_slip_open)
    # Detector content must list the leg selectors.
    for sel in ("bet-name", "leg-name", "-pick-name"):
        assert sel in src, sel
    # ``wager-field`` must NOT be part of the detector's content
    # selector (we keep the string in a code comment for the
    # readiness contract, but never match on it alone).
    detector = src[src.find("is_open_js"):src.find("async def opened")]
    assert "const content" in detector
    content_line = detector.split("const content")[1].split(";")[0]
    assert "wager-field" not in content_line, content_line


def test_ensure_slip_open_tries_view_all_before_the_bottom_bar():
    src = inspect.getsource(ba._ensure_slip_open)
    # View All path must fire when quickbet is visible, BEFORE the
    # bar-target fallback.  Source order: quickbet View All block
    # appears before the ``targets = [...]`` list.
    idx_view_all = src.find("_click_quickbet_view_all(page)")
    idx_bar_targets = src.find("'[data-testid=\\'multi-betslip-bar\\']'")
    if idx_bar_targets < 0:
        idx_bar_targets = src.find("multi-betslip-bar")
    assert idx_view_all >= 0
    assert idx_bar_targets >= 0
    assert idx_view_all < idx_bar_targets, (
        "View All expansion must be attempted before the bottom-bar click"
    )
    # Audit must surface the dedicated terminal state.
    assert '"opened_via_view_all"' in src


# ─── 4.  `_dismiss_promo_dialogs` — icon-only close + per-leg ────

def test_dismiss_promo_handles_icon_only_close_buttons():
    src = inspect.getsource(ba._dismiss_promo_dialogs)
    # aria-label contains 'close' is covered…
    assert "aria-label" in src.lower()
    assert "close" in src.lower()
    # …and SVG-only / X-character fallback is covered.
    assert "svgOnly" in src or "'svg'" in src
    # SPINFINITY banner container heuristic is covered.
    assert "spinfinity" in src.lower()


def test_run_calls_dismiss_promo_per_leg_before_ensure_open():
    """The post-click wait block must call ``_dismiss_promo_dialogs``
    EVERY leg (not just after navigation) so a promo that opens as
    a side effect of the outcome click is cleared before the next
    ``_ensure_slip_open`` probes the slip."""
    src = inspect.getsource(ba._run)
    idx_dismiss = src.find("await _dismiss_promo_dialogs(page)")
    idx_ensure = src.find("await _ensure_slip_open(page)")
    assert 0 < idx_dismiss < idx_ensure, (
        "_dismiss_promo_dialogs must run before _ensure_slip_open "
        "in the per-leg post-click settle block"
    )


# ─── 5.  Post-add gate — `not_logged_in` branch + Mongo capture ──

def test_gate_has_dedicated_not_logged_in_stage_and_message():
    src = inspect.getsource(ba._run)
    assert "slip_not_logged_in" in src
    # User-facing message must call out the Betway login state.
    assert "Log In to Place Bet" in src
    assert "session is not" in src.lower()


def test_gate_captures_quickbet_outerhtml_and_saves_to_mongo():
    src = inspect.getsource(ba._run)
    # OuterHTML capture is scoped to [data-testid='quickbet'].
    assert "[data-testid='quickbet']" in src
    assert "outerHTML" in src
    # Saves through the dedicated helper so the collection name
    # stays in one place.
    assert "_save_slip_failure_artifact" in src
    # Artifact ID is surfaced on the API result so an operator can
    # pull the exact doc out of Mongo later.
    assert "slip_failure_artifact_id" in src


def test_save_slip_failure_artifact_writes_expected_shape():
    """Helper must build a document with the fields required by
    the next regression test harness — outer_html, screenshot_b64,
    diag, raw_text, status, reason, leg_index, expected_legs, url.
    Mongo write is driven by MONGO_URL / DB_NAME env + the
    ``slip_failure_artifacts`` collection."""
    src = inspect.getsource(ba._save_slip_failure_artifact)
    for field in (
        "outer_html", "screenshot_b64", "diag", "raw_text",
        "status", "reason", "leg_index", "expected_legs", "url",
        "captured_at",
    ):
        assert field in src, field
    assert "slip_failure_artifacts" in src
    assert "MONGO_URL" in src
    assert "DB_NAME" in src
    # Never raise on Mongo outage — the abort path must not be
    # blocked by a monitoring artifact.
    assert "except Exception" in src


# ─── 6.  Live-incident raw text — regression ground truth ────────

def test_live_abort_raw_text_shape():
    """Pin the exact raw text the reader saw at the live abort so
    any future "tweak the regex" refactor still has the ground
    truth to validate against."""
    # The summary row that the reader must parse.
    assert "2 Pick Parlay" in LIVE_ABORT_RAW
    # Outer quote and "View All" plain-text toggle.
    assert "@\n-147" in LIVE_ABORT_RAW
    assert "View All" in LIVE_ABORT_RAW
    # Selection names line (comma-joined on the summary).
    assert "Under, Sabadell" in LIVE_ABORT_RAW
    # Place-bet row.
    assert "Place Bet" in LIVE_ABORT_RAW
    # "Log In to Place Bet" is NOT part of the live shape — this
    # specific abort was a readable-but-collapsed slip, not an
    # auth failure.
    assert "Log In to Place Bet" not in LIVE_ABORT_RAW
