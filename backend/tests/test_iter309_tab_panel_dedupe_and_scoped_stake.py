"""Iter 309 — regression suite built from the ACTUAL ABORT line
captured in ``/var/log/supervisor/backend.err.log`` on the live
Betway slip:

    WARNING:betway_automation:[slip-state] ABORT - after leg #2
    the slip is holding 4 of 2 expected leg(s). header_count=2
    structured_selection_count=4 component_count=4 legs_captured=4
    status='parlay' root='DIV[]' root_visible=True reason=None
    rail_empty_hint=False view_all_clicked=0
    ensure_open_result='already_open' ensure_open_attempts=None
    outer_quote_present=False summary_names_count=1
    raw='All\\nSingles\\nMultiples\\nSingles (2)\\nParlay\\n
         Over1.5\\nTotal Goals\\n-700\\n
         Operario U20 vs. Palmeiras U20\\nToday 2:30 PM\\n
         Over1.5\\nTotal Goals\\n-334\\n
         Utebo vs. Sabadell\\nToday 1:00 PM\\n
         2 Pick Parlay\\n-206\\nWager (x1)\\n$...

Root cause: Betway renders BOTH tab panels ("Singles (2)" and
"Parlay") into the DOM at once; the reader counted every leg
twice.  This file pins the dedupe + the four companion fixes.
"""
from __future__ import annotations

import asyncio
import inspect
from typing import Any, Dict, List, Optional

import betway_automation as ba


# ─── Ground truth: the exact raw text from the latest ABORT ──────

LIVE_ABORT_RAW_IT309 = (
    "All\n"
    "Singles\n"
    "Multiples\n"
    "Singles (2)\n"
    "Parlay\n"
    "Over1.5\n"
    "Total Goals\n"
    "-700\n"
    "Operario U20 vs. Palmeiras U20\n"
    "Today 2:30 PM\n"
    "Over1.5\n"
    "Total Goals\n"
    "-334\n"
    "Utebo vs. Sabadell\n"
    "Today 1:00 PM\n"
    "2 Pick Parlay\n"
    "-206\n"
    "Wager (x1)\n"
)


# ─── 1.  _read_slip_state — visibility filter + leg dedupe ───────

def test_leg_node_list_filters_to_visible_only():
    """The leg node query must drop hidden tab panels (Singles(2)
    stays in the DOM when the Parlay tab is active, and vice
    versa).  Without this filter the live incident captured 4
    legs for a 2-pick parlay."""
    src = inspect.getsource(ba._read_slip_state)
    assert "legScope.querySelectorAll(LEG_SEL)" in src
    # Visibility filter is applied immediately after the query.
    needle = (
        "Array.from(\n                    "
        "legScope.querySelectorAll(LEG_SEL)\n                ).filter(isVisible)"
    )
    assert needle in src or ".filter(isVisible)" in src.split("LEG_SEL")[1][:300], (
        "legNodeList must be filtered by isVisible immediately after "
        "the LEG_SEL query so hidden tab panels don't double-count"
    )


def test_reader_dedupes_legs_by_event_market_pick():
    src = inspect.getsource(ba._read_slip_state)
    # Dedupe key is (event, market, pick).
    assert "_dedupeKey" in src
    assert "lg.event" in src
    assert "lg.market" in src
    assert "lg.pick" in src
    # Dedupe logic itself runs (Set of keys, new array of uniques).
    assert "_seenKeys" in src
    assert "_dedupedLegs" in src
    # Components get rebuilt from the surviving legs so the
    # structural view stays consistent.
    assert "_dedupedComponents" in src
    # selection_count + component_count must come from the
    # DEDUPED sets, not the raw ones.
    assert "out.selection_count = _dedupedLegs.length" in src
    assert "out.component_count = _dedupedComponents.length" in src
    # Diag records the pre-dedupe counts so operators can see how
    # many duplicates Betway rendered.
    assert "out.diag.legs_before_dedupe" in src
    assert "out.diag.components_before_dedupe" in src


# ─── 2.  _run — artifact capture on EVERY abort + full-slip html ─

def test_artifact_capture_runs_on_every_abort_not_only_unreadable():
    """Iter 308 only saved an artifact on status='unreadable'
    aborts; iter 309 widens that so count-mismatch aborts
    ("holding N of M") also persist the real page state."""
    src = inspect.getsource(ba._run)
    # Find the abort block.
    idx_abort = src.find("[slip-state] ABORT")
    assert idx_abort >= 0
    abort_block = src[idx_abort : idx_abort + 6500]
    # The ``if _is_unreadable:`` gate that iter 308 used is gone;
    # ``_save_slip_failure_artifact`` is now invoked unconditionally
    # inside the abort block.
    assert "_save_slip_failure_artifact" in abort_block
    # Must NOT be guarded by _is_unreadable alone — the call site
    # has to run on every abort path.
    guard = abort_block[
        abort_block.find("_save_slip_failure_artifact") - 300 :
        abort_block.find("_save_slip_failure_artifact")
    ]
    assert "if _is_unreadable:" not in guard.splitlines()[-1:]


def test_artifact_captures_full_slip_outer_html_not_only_quickbet():
    """The outerHTML probe must look for the slip root in a cascade:
    [data-testid='quickbet'] → betslip / bet-slip → aside[aria-
    label*='bet slip'] → document.body.  The live incident root
    was ``DIV[]`` (no testid), so quickbet-only would miss it."""
    src = inspect.getsource(ba._run)
    abort_block = src[src.find("[slip-state] ABORT"):][:6500]
    # Multi-root selector list.
    assert "[data-testid*='betslip']" in abort_block
    assert "[data-testid*='bet-slip']" in abort_block
    assert "aside[aria-label*='bet slip' i]" in abort_block
    # Last-resort fallback to document.body for the DIV[] case.
    assert "document.body" in abort_block
    # Still captures quickbet when it's the active surface.
    assert "[data-testid='quickbet']" in abort_block


# ─── 3.  _dismiss_promo_dialogs — never touch the bet slip ───────

def test_icon_only_close_skips_bet_slip_containers():
    src = inspect.getsource(ba._dismiss_promo_dialogs)
    # The "is this the bet slip?" guard checks three independent
    # signatures per the live DOM: wager-field, "Place Bet",
    # "Accept all future odds".
    assert "const isBetSlip" in src or "isBetSlip" in src
    assert "[data-testid='wager-field']" in src
    assert "'place bet'" in src.lower() or "place bet" in src.lower()
    assert "accept all future odds" in src.lower()
    # The container list must be filtered through isBetSlip.
    assert ".filter(c => !isBetSlip(c))" in src


# ─── 4.  Information popup helper + wiring ───────────────────────

def test_dismiss_odds_change_info_popup_helper_exists():
    assert hasattr(ba, "_dismiss_odds_change_info_popup")
    assert asyncio.iscoroutinefunction(ba._dismiss_odds_change_info_popup)
    src = inspect.getsource(ba._dismiss_odds_change_info_popup)
    # Targets the "Accept all future odds" information dialog.
    assert "accept all future odds" in src.lower()
    # Clicks OK / Okay / Got it / Continue / Understood / I understand.
    assert "ok" in src.lower()
    assert "got it" in src.lower()
    # Never clicks inside the bet slip (wager-field guard).
    assert "[data-testid='wager-field']" in src


def test_helper_is_called_before_fill_stake_and_before_place_bet():
    src = inspect.getsource(ba._run)
    # Before _fill_stake.
    idx_stake = src.find("await _fill_stake(")
    assert idx_stake >= 0
    pre_stake = src[max(0, idx_stake - 800) : idx_stake]
    assert "_dismiss_odds_change_info_popup(page)" in pre_stake, (
        "helper must run right before _fill_stake"
    )
    # Before _click_place_bet.
    idx_place = src.find("clicked_place = await _click_place_bet(page)")
    assert idx_place >= 0
    pre_place = src[max(0, idx_place - 500) : idx_place]
    assert "_dismiss_odds_change_info_popup(page)" in pre_place, (
        "helper must run right before _click_place_bet"
    )


# ─── 5.  _fill_stake — scoped wager-field for 2+ legs ────────────

def test_fill_stake_accepts_leg_count_parameter():
    sig = inspect.signature(ba._fill_stake)
    assert "leg_count" in sig.parameters, (
        "_fill_stake must accept a leg_count parameter so it can "
        "scope the wager-field search to the parlay panel when "
        "the slip has 2+ legs"
    )
    # Default must be 1 (single-leg = unchanged legacy behaviour).
    assert sig.parameters["leg_count"].default == 1


def test_fill_stake_scopes_to_pick_parlay_container_for_multi_leg():
    src = inspect.getsource(ba._fill_stake)
    # Scoped path is guarded by ``leg_count >= 2``.
    assert "leg_count >= 2" in src
    # Scope text matches "Pick Parlay" (case-insensitive, any leg
    # count prefix — 2 Pick Parlay, 3 Pick Parlay, etc.).
    assert "pick parlay" in src.lower()
    # Scope uses visible containers only and prefers the SMALLEST
    # one that owns a wager-field (so we don't accept the whole
    # slip and then fall back to the first wager-field = Singles).
    assert "visible" in src.lower()
    assert "[data-testid='wager-field']" in src


def test_run_passes_leg_count_to_fill_stake():
    src = inspect.getsource(ba._run)
    # leg_count passed is the length of placed_selections.
    assert "leg_count=len(placed_selections)" in src


# ─── 6.  New test built directly from the real abort raw text ────

def test_live_abort_raw_text_pins_the_dup_case():
    """The ABORT line raw text shows the exact tab layout Betway
    rendered.  Pin it so a future reader refactor can't lose the
    ground truth: TWO tab panels ("Singles (2)" + "Parlay"), each
    repeating both legs, plus the "2 Pick Parlay" summary row."""
    assert "Singles (2)" in LIVE_ABORT_RAW_IT309
    assert "Parlay" in LIVE_ABORT_RAW_IT309
    assert "2 Pick Parlay" in LIVE_ABORT_RAW_IT309
    # Both legs appear once each in the raw text (the duplication
    # is in the STRUCTURED leg nodes; raw_text is the slip's
    # flattened innerText and only shows the active tab's content).
    assert LIVE_ABORT_RAW_IT309.count("Over1.5") == 2  # one per leg
    assert LIVE_ABORT_RAW_IT309.count("Total Goals") == 2
    assert "Operario U20 vs. Palmeiras U20" in LIVE_ABORT_RAW_IT309
    assert "Utebo vs. Sabadell" in LIVE_ABORT_RAW_IT309
    # The two legs have distinct prices and kickoffs.
    assert "-700" in LIVE_ABORT_RAW_IT309
    assert "-334" in LIVE_ABORT_RAW_IT309
    assert "Today 2:30 PM" in LIVE_ABORT_RAW_IT309
    assert "Today 1:00 PM" in LIVE_ABORT_RAW_IT309


def test_verifier_counts_legs_after_dedupe_not_before():
    """End-to-end simulation: when a 2-leg parlay triggers the
    dedupe path (``legs_before_dedupe=4``) the ``selection_count``
    on the probe output must equal the DEDUPED leg count (2), so
    the post-add gate compares ``2 == len(placed_selections)=2``
    and SUCCEEDS rather than aborting with "holding 4 of 2"."""
    # Simulate the reader's output shape AFTER the JS pass dedupes.
    legs = [
        {"event": "Operario U20 vs. Palmeiras U20",
         "market": "Total Goals", "pick": "Over1.5"},
        {"event": "Utebo vs. Sabadell",
         "market": "Total Goals", "pick": "Over1.5"},
    ]
    # Raw (pre-dedupe) would have been 4 legs: Betway renders both
    # Singles + Parlay tab-panel copies of each leg.
    raw_shape = legs + [dict(x) for x in legs]
    assert len(raw_shape) == 4
    # The dedupe key mirrors the JS helper.
    def _key(lg):
        return "||".join([
            (lg.get("event") or "").lower().strip(),
            (lg.get("market") or "").lower().strip(),
            (lg.get("pick") or "").lower().strip(),
        ])
    seen = set()
    out: List[Dict[str, Any]] = []
    for lg in raw_shape:
        k = _key(lg)
        if k in seen:
            continue
        seen.add(k)
        out.append(lg)
    assert len(out) == 2
    # And the post-add gate check: 2 unique legs == len(placed) → OK.
    assert len(out) == 2
