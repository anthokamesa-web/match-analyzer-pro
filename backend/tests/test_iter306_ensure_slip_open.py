"""Iter 306 — Python regression for the ``_ensure_slip_open``
helper and its integration into the worker loop.

Live incident (2026-02): Betway minimized the slip to
``multi-betslip-bar`` after the second same-game selection.  The
old reader's broad ``[data-testid*='betslip']`` already-open
heuristic matched that minimized bar, so it believed the slip was
open, skipped the toggle click, failed to find the wager-field or
any per-leg row, and aborted the parlay with ``slip_unreadable``.

The tests here assert:

1. ``_ensure_slip_open`` exists as a single public helper that both
   ``_read_slip_state`` and ``_expand_collapsed_slip`` delegate to
   — so the reader and the stake-entry expander share identical
   open/close semantics.

2. The helper's click-target list starts with
   ``multi-betslip-bar`` (the control Betway shows after the
   second SGP selection) and still carries every
   ``betslip-toggle`` / ``open-betslip`` / mobile opener that was
   present in the prior expander.

3. The helper's open-detector is scoped to visible EXPANDED
   content — wager-field or an expanded per-leg card — and
   explicitly EXCLUDES the minimized bars (``multi-betslip-bar``,
   ``betslip-bar``, ``bet-slip-count``) by filtering their
   testids before accepting a card as a "slip open" signal.

4. The helper's never-close-already-open guard rejects a click
   when the control's ``aria-expanded`` is literally ``'true'``.

5. Idempotency — calling ``_ensure_slip_open`` on an already-open
   DOM returns ``True`` without triggering any click and records
   ``ensure_open_result='already_open'`` into the diag.

6. Per-leg hook — ``_run`` calls ``_ensure_slip_open`` BEFORE
   ``_wait_slip_settle`` so SGP re-grouping cannot leave the
   worker reading a minimized bar.

7. ``_sanitize_slip_diag`` surfaces ``ensure_open_result`` and the
   per-attempt audit so pre-clear logs explain WHY a failed
   re-open led to ``slip_unreadable_after_add``.
"""
from __future__ import annotations

import asyncio
import inspect
from typing import Any, Dict, List, Optional
from unittest.mock import AsyncMock, MagicMock

import pytest

import betway_automation as ba


# ─── 1. Shared helper exists; wrappers delegate to it ───────────

def test_ensure_slip_open_is_the_shared_entry_point():
    assert hasattr(ba, "_ensure_slip_open")
    assert asyncio.iscoroutinefunction(ba._ensure_slip_open)
    # The old inline expander now delegates.
    expander_src = inspect.getsource(ba._expand_collapsed_slip)
    assert "return await _ensure_slip_open(page)" in expander_src
    # The reader delegates too — no more inline alreadyOpen JS.
    reader_src = inspect.getsource(ba._read_slip_state)
    assert "await _ensure_slip_open(page" in reader_src
    assert "alreadyOpen" not in reader_src


# ─── 2. Click-target list ───────────────────────────────────────

def test_ensure_slip_open_includes_multi_betslip_bar_first():
    src = inspect.getsource(ba._ensure_slip_open)
    # Extract just the Python list literal so inner ``]`` characters
    # inside the selector strings don't prematurely terminate it.
    import re as _re
    m = _re.search(r"open_targets = \[(.*?)\n    \]", src, _re.DOTALL)
    assert m is not None, "open_targets list literal not found"
    first_block = m.group(1)
    # First target must be the one Betway reveals after the
    # second SGP selection re-groups the slip.
    first_line = first_block.strip().splitlines()[0]
    assert "'multi-betslip-bar'" in first_line, first_line
    # All historical openers still present.
    for sel_fragment in (
        "multi-betslip-bar", "betslip-bar", "bet-slip-count",
        "betslip-toggle", "open-betslip", "mobile-betslip-toggle",
    ):
        assert sel_fragment in first_block, sel_fragment


# ─── 3. "Open" is scoped to expanded content only ───────────────

def test_ensure_slip_open_detector_excludes_minimized_bars():
    """The open-signal JS inside ``_ensure_slip_open`` accepts a
    per-leg card as an "open" marker ONLY when the card's own
    testid is NOT one of the minimized-bar substrings (so the
    minimized bar itself can never false-positive as open).
    """
    src = inspect.getsource(ba._ensure_slip_open)
    # Wager-field is the primary strong signal.
    assert '"[data-testid=\'wager-field\']"' in src
    # Per-leg card selectors are enumerated.
    assert "data-testid^='single_'" in src
    assert "data-testid^='double_'" in src
    assert "data-testid*='same-game'" in src
    # Minimized-bar / count-chip filters appear in the detector.
    assert "betslip-bar" in src
    assert "bet-slip-bar" in src
    assert "bet-slip-count" in src
    # The reader should NOT fall back to the old
    # ``[data-testid*='betslip']`` open-heuristic any more.
    reader_src = inspect.getsource(ba._read_slip_state)
    assert "[data-testid*='betslip']" not in reader_src.replace(
        "[data-testid*='bet-slip']", ""
    ) or "alreadyOpen" not in reader_src


# ─── 4. Never close an already-open slip ────────────────────────

def test_ensure_slip_open_never_clicks_aria_expanded_true():
    src = inspect.getsource(ba._ensure_slip_open)
    assert "aria == \"true\"" in src
    assert "aria_expanded_true" in src


# ─── 5. Idempotency on an already-open DOM ──────────────────────

class _FakePage:
    """Minimal Playwright surface for ``_ensure_slip_open``.
    Returns a configurable ``is_open_js`` verdict and records any
    click attempts via ``query_selector`` + the fake element.
    """
    def __init__(self, *, open_verdicts: List[bool],
                 targets: Optional[Dict[str, Dict[str, Any]]] = None):
        self._verdicts = list(open_verdicts)
        self._targets = targets or {}
        self.evaluate_calls: int = 0
        self.timeouts: List[int] = []

    async def evaluate(self, js: str, *args):
        self.evaluate_calls += 1
        # Only the is_open probe matters here.
        if self._verdicts:
            return self._verdicts.pop(0)
        return False

    async def query_selector(self, sel: str):
        cfg = self._targets.get(sel)
        if not cfg:
            return None
        return _FakeEl(sel, cfg, owner=self)

    async def wait_for_timeout(self, ms: int):
        self.timeouts.append(ms)


class _FakeEl:
    def __init__(self, sel: str, cfg: Dict[str, Any], owner: _FakePage):
        self._sel = sel
        self._cfg = cfg
        self._owner = owner
        self.clicked: bool = False

    async def is_visible(self):
        return bool(self._cfg.get("visible", True))

    async def get_attribute(self, name: str):
        if name == "aria-expanded":
            return self._cfg.get("aria")
        return None

    async def click(self, *, timeout: int = 2500):
        self.clicked = True
        side_effect = self._cfg.get("click_side_effect")
        if callable(side_effect):
            side_effect(self._owner)


def test_ensure_slip_open_already_open_short_circuits():
    page = _FakePage(open_verdicts=[True])
    diag: Dict[str, Any] = {}
    ok = asyncio.get_event_loop().run_until_complete(
        ba._ensure_slip_open(page, diag=diag)
    )
    assert ok is True
    assert diag["ensure_open_result"] == "already_open"
    assert diag["ensure_open_attempts"] == []
    # The idempotent path performs exactly ONE evaluate (the
    # is-open probe) — no selector queries, no clicks.
    assert page.evaluate_calls == 1


def test_ensure_slip_open_clicks_multi_betslip_bar_and_polls():
    """Minimized → click multi-betslip-bar → open after one poll."""
    def _open_after_click(owner):
        owner._verdicts.append(True)
    page = _FakePage(
        open_verdicts=[False],          # initial is-open probe
        targets={
            "[data-testid='multi-betslip-bar']": {
                "visible": True, "aria": None,
                "click_side_effect": _open_after_click,
            },
        },
    )
    diag: Dict[str, Any] = {}
    ok = asyncio.get_event_loop().run_until_complete(
        ba._ensure_slip_open(page, diag=diag, poll_timeout_s=0.6)
    )
    assert ok is True
    assert diag["ensure_open_result"] == "opened"
    attempts = diag["ensure_open_attempts"]
    assert len(attempts) == 1
    assert attempts[0]["selector"] == "[data-testid='multi-betslip-bar']"
    assert attempts[0]["clicked"] is True
    assert attempts[0]["opened"] is True


def test_ensure_slip_open_refuses_aria_expanded_true():
    """A toggle that ANNOUNCES itself as expanded is skipped even
    if it is the only visible target — never close an already-
    open slip."""
    page = _FakePage(
        open_verdicts=[False],
        targets={
            "[data-testid='multi-betslip-bar']": {
                "visible": True, "aria": "true",
            },
        },
    )
    diag: Dict[str, Any] = {}
    ok = asyncio.get_event_loop().run_until_complete(
        ba._ensure_slip_open(page, diag=diag, poll_timeout_s=0.1)
    )
    assert ok is False
    attempt = diag["ensure_open_attempts"][0]
    # The aria-expanded=true branch returns early BEFORE recording
    # a ``clicked`` key — the only invariants are that the reason
    # explains WHY no click fired and the aria value is pinned.
    assert attempt.get("clicked") is not True
    assert attempt["reason"] == "aria_expanded_true"
    assert diag["ensure_open_result"] == "failed"


def test_ensure_slip_open_reports_failed_reopen():
    """Click target is visible but has no effect — helper returns
    False and records ``ensure_open_result='failed'`` so the
    caller retains ``slip_unreadable``."""
    page = _FakePage(
        open_verdicts=[False, False, False, False, False],  # stays closed
        targets={
            "[data-testid='multi-betslip-bar']": {
                "visible": True, "aria": None,
            },
        },
    )
    diag: Dict[str, Any] = {}
    ok = asyncio.get_event_loop().run_until_complete(
        ba._ensure_slip_open(page, diag=diag, poll_timeout_s=0.5)
    )
    assert ok is False
    assert diag["ensure_open_result"] == "failed"
    attempt = diag["ensure_open_attempts"][0]
    assert attempt["clicked"] is True
    assert attempt["opened"] is False


# ─── 6. Per-leg hook inside ``_run`` ─────────────────────────────

def test_run_calls_ensure_slip_open_before_each_settle():
    """The per-leg loop in ``_run`` must call
    ``_ensure_slip_open`` IMMEDIATELY BEFORE ``_wait_slip_settle``
    so SGP re-grouping cannot leave the worker reading a
    minimized bar.  Source pin on the exact call sequence."""
    src = inspect.getsource(ba._run)
    assert "await _ensure_slip_open(page)" in src
    # The ensure call must appear BEFORE (or inside the same try
    # block as) the per-leg settle poll.
    idx_ensure = src.find("await _ensure_slip_open(page)")
    idx_settle = src.find("_wait_slip_settle(page, len(placed_selections)")
    assert 0 < idx_ensure < idx_settle, (
        "_ensure_slip_open must be called before the per-leg "
        "_wait_slip_settle so SGP re-minimization is caught"
    )


# ─── 7. Audit surfaces through to the pre-clear log ─────────────

def test_sanitize_slip_diag_passes_through_ensure_open_audit():
    slip = {
        "status": "unreadable",
        "count": 2,
        "selection_count": None,
        "component_count": None,
        "legs": [],
        "components": [],
        "selection_names": [],
        "combined_american": "+350",
        "raw_text": "",
        "diag": {
            "wager_field": False,
            "ensure_open_result": "failed",
            "ensure_open_attempts": [
                {"selector": "[data-testid='multi-betslip-bar']",
                 "clicked": True, "opened": False,
                 "aria_expanded": None, "visible": True},
            ],
        },
    }
    out = ba._sanitize_slip_diag(slip)
    assert out["diag"]["ensure_open_result"] == "failed"
    assert out["diag"]["ensure_open_attempts"][0]["selector"] \
        == "[data-testid='multi-betslip-bar']"
    assert out["diag"]["ensure_open_attempts"][0]["opened"] is False


def test_preclear_log_includes_ensure_open_result():
    """The ABORT log printed before clearing the slip must carry
    ``ensure_open_result`` and ``ensure_open_attempts`` so the
    operator can tell apart a reader defect from a failed
    re-open."""
    src = inspect.getsource(ba._run)
    assert "ensure_open_result={_slip_diag_inline.get('ensure_open_result')!r}" in src
    assert "ensure_open_attempts={_slip_diag_inline.get('ensure_open_attempts')!r}" in src
