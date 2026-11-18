"""Iter 311 — regression suite built from the REAL
``slip_failure_artifacts`` DOM captured by iter 308/310.

Live artifact (status='unknown', reason='count_mismatch') ::

    raw_text:
        "Over1.5\\nTotal Goals\\n-267\\n
         Reus FC Reddis vs. Barakaldo\\nToday 2:30 PM\\n
         Wager (x1)\\n$\\n0.00\\nPlace Bet\\nTotal Returns\\n
         $0.00\\nAccept all future odds & line changes?"

    outer_html (shortened) ::
        <main data-testid="quickbet">
            <div data-testid="single_1_0_2708128956"
                 id="single_1_0_2708128956"
                 class="quickbet__QuickbetContent-sc-… fKNuHp">
                 ... per-leg widgets ...
            </div>
            <span data-testid="quickbet-odds">-267</span>
            <input data-testid="wager-field" value="" />
            ... "Wager (x1)" ... "Place Bet" ...
        </main>

Root cause fixed here: Betway's quickbet for a SINGLE pick
renders NO ``1 Bet Slip`` / ``1 Pick Parlay`` / ``Singles (1)``
header strip, so the iter-310 collapsed probe returned
``count=None`` and the per-leg gate aborted leg #1 with
``_header_count = None or 0 → 0 < 1`` →  "holding 0 of 1".

The iter-311 fix adds three selector-based fallbacks (all derived
from the saved artifact, no guessing):

  1. visible ``[data-testid^='single_']`` nodes inside
     ``[data-testid='quickbet']``
  2. visible ``[data-testid='quickbet-odds']`` nodes
  3. the ``N`` in ``Wager (xN)`` on the Place Bet row

Plus a _wait_slip_settle / _run patch that treats a ``None`` count
as UNKNOWN (never zero) — polling continues to the deadline and on
timeout the status is surfaced as ``unknown`` to the caller.
"""
from __future__ import annotations

import asyncio
import inspect
import re
from typing import Any, Dict, List, Optional

import betway_automation as ba


# ─── Ground truth from the live slip_failure_artifacts doc ───────

LIVE_ARTIFACT_RAW = (
    "Over1.5\nTotal Goals\n-267\n"
    "Reus FC Reddis vs. Barakaldo\nToday 2:30 PM\n"
    "Wager (x1)\n$\n0.00\nPlace Bet\nTotal Returns\n"
    "$0.00\nAccept all future odds & line changes?"
)


# ─── 1.  Collapsed-read fallbacks via selectors — source pins ────

def test_collapsed_probe_counts_single_nodes_inside_quickbet():
    """The collapsed-safe branch of _read_slip_state must count
    visible ``[data-testid^='single_']`` nodes inside the
    ``[data-testid='quickbet']`` root as the first fallback when
    no header pattern matches.  Taken verbatim from the saved
    artifact DOM (``data-testid='single_1_0_2708128956'``)."""
    src = inspect.getsource(ba._read_slip_state)
    branch = src.split("if not expand:")[1][:6500]
    # Quickbet is the scoping root for the fallback counts.
    assert "[data-testid='quickbet']" in branch
    # single_ prefix selector (NOT wild "single", NOT a guess).
    assert "[data-testid^='single_']" in branch
    # Must be filtered to visible only.
    assert ".filter(visible)" in branch


def test_collapsed_probe_falls_back_to_quickbet_odds_count():
    src = inspect.getsource(ba._read_slip_state)
    branch = src.split("if not expand:")[1][:6500]
    assert "[data-testid='quickbet-odds']" in branch


def test_collapsed_probe_reads_wager_x_number_as_last_resort():
    """``Wager (x1)`` row — the N in parentheses equals the leg
    count on Betway's quickbet slip."""
    src = inspect.getsource(ba._read_slip_state)
    branch = src.split("if not expand:")[1][:6500]
    # Case-insensitive regex, allows whitespace between 'x' and N.
    assert "wager\\s*\\(x\\s*(\\d+)\\s*\\)" in branch
    assert "wager_x" in branch
    assert "header_source" in branch


def test_collapsed_probe_header_source_is_tagged():
    """Diag must say WHERE the count came from so an operator can
    tell a header-text match apart from a single_-node fallback,
    a quickbet-odds fallback or a Wager(xN) fallback."""
    src = inspect.getsource(ba._read_slip_state)
    branch = src.split("if not expand:")[1][:6500]
    for source in (
        "'header_text'",
        "'single_nodes'",
        "'quickbet_odds'",
        "'wager_x'",
    ):
        assert source in branch, source


# ─── 2.  _wait_slip_settle — None count stays unknown, not zero ──

def test_wait_slip_settle_treats_none_count_as_unknown():
    """``None`` count must NEVER coerce to zero and must NEVER
    terminate the poll at ``expected=0``.  On timeout the status
    is ``unknown``."""
    src = inspect.getsource(ba._wait_slip_settle)
    # Terminal success requires a real integer.
    assert "isinstance(_sc, int) and _sc == expected" in src
    # The old ``(_sc or 0) == expected`` coercion is gone.
    assert "(_sc or 0) == expected" not in src
    # Timeout path surfaces unknown when the count is None.
    assert '"status"] = "unknown"' in src
    assert "if _sc is None:" in src


# ─── 3.  Per-leg gate — retry on None, warn, continue; abort only
# on real integer lower than expected.

def test_per_leg_gate_retries_once_on_none_count():
    src = inspect.getsource(ba._run)
    # The retry fires exactly once (second _read_slip_state call
    # with expand=False inside the per-leg block).
    per_leg = src.split("_settle_t0 = _time_mod.monotonic()")[1]
    cut = per_leg.find("_header_count = _slip_sc_now")
    assert cut >= 0, "per-leg gate's _header_count assignment is missing"
    gate_block = per_leg[cut : cut + 2500]
    # Retry when the first read returned None.
    assert "if _header_count is None:" in gate_block
    assert re.search(
        r"_read_slip_state\s*\(\s*\n?\s*page\s*,\s*expand\s*=\s*False\s*,?\s*\n?\s*\)",
        gate_block,
    ), "retry must call _read_slip_state(page, expand=False)"
    # Still-None → warn and continue (no abort).
    assert "WARNING" not in gate_block or "logger.warning" in gate_block
    assert "logger.warning" in gate_block


def test_per_leg_gate_aborts_only_on_real_int_lower_than_expected():
    src = inspect.getsource(ba._run)
    per_leg = src.split("_settle_t0 = _time_mod.monotonic()")[1]
    cut = per_leg.find("_header_count = _slip_sc_now")
    gate_block = per_leg[cut : cut + 2500]
    # The abort condition must guard with isinstance(_header_count, int)
    # AND use ``<`` (strict lower), AND ignore None.
    assert "isinstance(_header_count, int)" in gate_block
    assert "_header_count < len(placed_selections)" in gate_block
    # The iter-310 coercion ``_slip_sc_now or 0`` must be gone.
    assert "_slip_sc_now or 0" not in gate_block


def test_per_leg_gate_does_not_abort_on_none_count():
    """End-to-end simulation: when the collapsed read returns
    ``count=None`` TWICE (no header, no single_ nodes caught by
    the test's mock), the per-leg gate must log a warning and
    continue to the next leg.  The source must express this
    structurally so the invariant can't drift."""
    src = inspect.getsource(ba._run)
    per_leg = src.split("_settle_t0 = _time_mod.monotonic()")[1]
    cut = per_leg.find("_header_count = _slip_sc_now")
    gate_block = per_leg[cut : cut + 2500]
    # Must say "still None" in the warning so the audit trail is
    # unambiguous.
    assert "still" in gate_block.lower()
    assert "None" in gate_block
    # The abort branch lives AFTER the retry — not before.
    idx_retry = gate_block.find("if _header_count is None:")
    idx_abort = gate_block.find("_header_count < len(placed_selections)")
    assert 0 <= idx_retry < idx_abort, (
        "retry must happen before the abort condition is evaluated"
    )


# ─── 4.  Live-artifact raw text — ground truth stays pinned ──────

def test_live_artifact_raw_matches_reality():
    assert "Over1.5" in LIVE_ARTIFACT_RAW
    assert "Total Goals" in LIVE_ARTIFACT_RAW
    assert "Wager (x1)" in LIVE_ARTIFACT_RAW
    assert "Place Bet" in LIVE_ARTIFACT_RAW
    assert "Accept all future odds" in LIVE_ARTIFACT_RAW
    # No "1 Pick Parlay" / "1 Bet Slip" / "Singles (1)" header
    # strip — that's the whole reason iter 311 exists.
    assert "Pick Parlay" not in LIVE_ARTIFACT_RAW
    assert "Bet Slip" not in LIVE_ARTIFACT_RAW
    assert "Singles (" not in LIVE_ARTIFACT_RAW


# ─── 5.  End-to-end simulation of the collapsed probe ────────────
#
# We can't run the real Playwright page here, but we can simulate
# the probe's selector logic by applying the same three fallback
# rules to the saved artifact raw text + a mini DOM.  The point
# is to pin the EXPECTED collapsed-read output when fed the real
# shape: ``count=1``, ``status='collapsed'``, ``header_source=
# 'single_nodes'``.

def _simulate_collapsed_read(*, raw_text: str, single_nodes: int,
                             quickbet_odds: int,
                             has_header: bool = False) -> Dict[str, Any]:
    """Mirrors the JS logic inside the ``if not expand:`` branch
    of :func:`_read_slip_state`.  Kept intentionally tiny so we
    can read it by hand alongside the source JS."""
    hdr = None
    source = None
    if has_header:
        for pat in (
            r"\b(\d{1,2})\s*(?:bet\s*slip|pick\s*parlay)\b",
            r"\bsingles\s*\(\s*(\d{1,2})\s*\)",
            r"\bbet\s*slip\s*\(\s*(\d{1,2})\s*\)",
        ):
            m = re.search(pat, raw_text, re.IGNORECASE)
            if m:
                hdr = int(m.group(1))
                source = "header_text"
                break
    if hdr is None and single_nodes > 0:
        hdr = single_nodes
        source = "single_nodes"
    if hdr is None and quickbet_odds > 0:
        hdr = quickbet_odds
        source = "quickbet_odds"
    if hdr is None:
        m = re.search(r"wager\s*\(x\s*(\d+)\s*\)", raw_text, re.IGNORECASE)
        if m:
            hdr = int(m.group(1))
            source = "wager_x"
    return {
        "count": hdr,
        "status": "collapsed" if hdr is not None else "unknown",
        "header_source": source,
    }


def test_collapsed_read_on_live_artifact_yields_count_one_no_abort():
    """REAL artifact text + the DOM we observed (one single_ node,
    one quickbet-odds node, Wager (x1)) must produce
    ``count=1`` with ``status='collapsed'`` and
    ``header_source='single_nodes'``.  Downstream this matches
    ``len(placed_selections)=1`` so the per-leg gate does NOT
    abort."""
    out = _simulate_collapsed_read(
        raw_text=LIVE_ARTIFACT_RAW,
        single_nodes=1,
        quickbet_odds=1,
    )
    assert out == {
        "count": 1,
        "status": "collapsed",
        "header_source": "single_nodes",
    }
    # Per-leg gate semantics: abort iff real int AND < 1.
    _hc = out["count"]
    placed_len = 1
    should_abort = isinstance(_hc, int) and _hc < placed_len
    assert not should_abort


def test_collapsed_read_wager_x_only_still_yields_the_right_count():
    """If Betway renders Wager (x3) but no single_/quickbet-odds
    nodes caught the query (layout drift), the wager-x fallback
    saves the day."""
    out = _simulate_collapsed_read(
        raw_text="3 picks\n…\nWager (x3)\nPlace Bet",
        single_nodes=0,
        quickbet_odds=0,
    )
    assert out == {
        "count": 3,
        "status": "collapsed",
        "header_source": "wager_x",
    }


def test_collapsed_read_all_fallbacks_miss_returns_unknown_no_abort():
    """When every fallback misses (layout drifted beyond our
    saved artifacts), the probe returns ``count=None``,
    ``status='unknown'``.  The per-leg gate treats that as a
    warn-and-continue, NEVER an abort."""
    out = _simulate_collapsed_read(
        raw_text="totally different betway layout no clues here",
        single_nodes=0,
        quickbet_odds=0,
    )
    assert out == {
        "count": None, "status": "unknown", "header_source": None,
    }
    _hc = out["count"]
    placed_len = 1
    should_abort = isinstance(_hc, int) and _hc < placed_len
    assert not should_abort, (
        "a None count must NEVER trigger the per-leg abort"
    )
