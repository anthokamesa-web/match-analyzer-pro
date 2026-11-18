"""Iter 305 — Python-level regression for the "populated summary,
details not rendered" slip-reader defect.

Tests here exercise:

1. ``_sanitize_slip_diag`` surfaces the full pre-clear evidence —
   header count, structured selection_count, component_count,
   captured-leg count, active-root identity, empty / unreadable
   hints — so an operator can distinguish a reader defect from a
   genuine selection loss when reviewing the live abort log.

2. Source pins ensure the reader JS keeps the
   ``details_not_rendered`` guard and the ``view-all`` expansion
   step so the live-incident shape never regresses to the
   pre-iter-305 false zero.

3. Source pins ensure the pre-clear log carries header_count,
   structured_selection_count, component_count, legs_captured,
   root / root_visible / reason, rail_empty_hint,
   view_all_clicked, outer_quote_present and summary_names_count.

The actual DOM behaviour is exercised in
``/app/frontend/tests/iter305_slip_reader_summary_without_details.mjs``
via ``node`` + ``jsdom``.
"""
from __future__ import annotations

import inspect

import betway_automation as ba


# ─── 1. ``_sanitize_slip_diag`` — full evidence surface ──────────

def test_sanitize_populated_summary_details_not_rendered():
    """Live incident shape: header count 2, outer quote parsed,
    selection names parsed — but structured legs could not be
    captured.  The sanitised diag must preserve enough evidence to
    tell this apart from a real missing-leg abort."""
    slip = {
        "status": "unreadable",
        "kind": "parlay",
        "mode": "betslip",
        "count": 2,
        "selection_count": None,   # ← crucial: NOT a false zero
        "component_count": None,
        "legs": [],                # structured legs were not rendered
        "components": [],
        "selection_names": ["Arsenal to Win", "Over 2.5"],
        "combined_american": "+350",
        "sgp_prices": [],
        "raw_text": "2 Pick Parlay +350 View all Arsenal to Win, Over 2.5",
        "diag": {
            "wager_field": True,
            "card_candidates": 1,
            "rail_candidates": 1,
            "rail_empty_hint": False,
            "root": "ASIDE[]",
            "root_visible": True,
            "card_testid": "double_arsenal_liverpool",
            "reason": "details_not_rendered",
            "view_all_clicked": 1,
            "header_count": 2,
            "summary_names_count": 2,
            "outer_quote_present": True,
        },
    }
    out = ba._sanitize_slip_diag(slip)
    # High-level verdict — distinguishing unreadable from empty /
    # missing is critical for the post-add gate's decision.
    assert out["status"] == "unreadable"
    assert out["kind"] == "parlay"
    assert out["count"] == 2
    # The three count fields are now separate: the header count,
    # the structured count (None → "not readable") and the number
    # of legs actually captured (0).  Historical callers that only
    # used `count` still work; new callers can distinguish.
    assert out["selection_count"] is None
    assert out["component_count"] is None
    assert out["legs_captured"] == 0
    assert out["combined_american"] == "+350"
    assert out["selection_names_count"] == 2
    # Diag evidence must retain the live-incident fingerprint.
    diag = out["diag"]
    assert diag["reason"] == "details_not_rendered"
    assert diag["header_count"] == 2
    assert diag["summary_names_count"] == 2
    assert diag["outer_quote_present"] is True
    assert diag["root"] == "ASIDE[]"
    assert diag["root_visible"] is True
    assert diag["view_all_clicked"] == 1
    assert diag["rail_empty_hint"] is False
    # User-text (selection names, raw pick strings, event names)
    # must NOT appear in the sanitised diag.
    assert "selection_names" not in out
    assert "legs" not in out
    assert "components" not in out
    assert "raw_text" not in out


def test_sanitize_genuinely_empty_slip():
    """Confirmed empty slip — status=empty, selection_count=0,
    count=0 — is reported as zero, NOT as unreadable, so the
    post-add gate can distinguish a real 0-leg state from a
    reader defect."""
    slip = {
        "status": "empty",
        "kind": None,
        "mode": None,
        "count": 0,
        "selection_count": 0,
        "component_count": 0,
        "legs": [],
        "components": [],
        "selection_names": [],
        "combined_american": None,
        "raw_text": "Your bet slip is empty.",
        "diag": {
            "wager_field": False,
            "card_candidates": 0,
            "rail_candidates": 1,
            "rail_empty_hint": True,
            "root": "ASIDE[]",
            "root_visible": True,
        },
    }
    out = ba._sanitize_slip_diag(slip)
    assert out["status"] == "empty"
    assert out["count"] == 0
    assert out["selection_count"] == 0
    assert out["component_count"] == 0
    assert out["legs_captured"] == 0
    assert out["diag"]["rail_empty_hint"] is True


def test_sanitize_missing_leg_partial_render():
    """Partial render — header count 2 but only 1 leg is in the
    DOM — is reported as selection_count=1 (the real shortfall).
    This is a TRUE missing-leg, not the reader defect."""
    slip = {
        "status": "parlay",
        "kind": "parlay",
        "mode": "betslip",
        "count": 2,
        "selection_count": 1,
        "component_count": 1,
        "legs": [{"event": "Arsenal vs Chelsea",
                  "market": "Match Result",
                  "pick": "Arsenal to Win",
                  "period": None}],
        "components": [],
        "selection_names": [],
        "combined_american": "+350",
        "raw_text": "",
        "diag": {"root": "ASIDE[]", "root_visible": True,
                 "legs_captured": 1},
    }
    out = ba._sanitize_slip_diag(slip)
    assert out["status"] == "parlay"
    assert out["count"] == 2
    assert out["selection_count"] == 1
    assert out["legs_captured"] == 1
    # Never the reader defect reason on a partial render.
    assert out["diag"].get("reason") != "details_not_rendered"


# ─── 2. JS source pins — regression guards for the reader ────────

def test_reader_marks_populated_summary_as_unreadable():
    """When the slip summary is populated (header count ≥ 1 or
    names / outer quote) but legs.length === 0, the probe MUST
    emit status='unreadable' + selection_count=null +
    diag.reason='details_not_rendered'.  Never a false zero."""
    src = inspect.getsource(ba._read_slip_state)
    # Iter 309 — the summary-without-details guard still fires,
    # but now runs on the DEDUPED leg list (so a double-rendered
    # single pick doesn't confuse "no legs rendered" with "every
    # leg was a duplicate").
    assert "_hasSummary && _dedupedLegs.length === 0" in src, (
        "reader lost the summary-without-details guard"
    )
    assert "out.status = 'unreadable'" in src
    assert "out.selection_count = null" in src
    assert "details_not_rendered" in src
    # Diag must retain the header count and summary names count
    # for operator review of the pre-clear screenshot.
    assert "out.diag.header_count" in src
    assert "out.diag.summary_names_count" in src
    assert "out.diag.outer_quote_present" in src


def test_reader_expands_view_all_toggle_inside_active_slip():
    """The reader must click Betway CA's plain-text 'View All'
    toggle inside ``[data-testid='quickbet']`` from PYTHON (not
    JS) before extracting legs — the live slip renders View All
    as a span, not a button, so the pre-iter-308 JS scan never
    fired."""
    src = inspect.getsource(ba._read_slip_state)
    # Reader delegates to the shared helper.
    assert "_click_quickbet_view_all(page)" in src
    # Helper source pins the Python locator + 3-second wait for
    # legs to become visible after the click.
    helper_src = inspect.getsource(ba._click_quickbet_view_all)
    assert 'page.locator("[data-testid=\'quickbet\']")' in helper_src
    assert 'get_by_text("View All", exact=True)' in helper_src
    assert "timeout=3000" in helper_src
    # Pre-clear audit must carry the Python-side click result.
    assert "view_all_clicked" in src
    assert "view_all_wait_rendered" in src


def test_reader_prefers_visible_rail_with_pick_header():
    """Multiple slip rails can co-exist; the reader must prefer
    the one whose text contains the 'N Pick Parlay' header before
    falling through to the first match-all rail."""
    src = inspect.getsource(ba._read_slip_state)
    assert "rails.find(r => /\\d+\\s+Pick\\s+(?:Same\\s+Game\\s+)?Parlay/i.test" in src


# ─── 3. Post-add gate — richer pre-clear log ─────────────────────

def test_post_add_gate_logs_full_evidence_before_clear():
    """Pre-clear log must carry header count + structured
    selection count + component count + captured-leg count +
    active-root identity + unreadable evidence so an operator can
    tell apart a reader defect from a real missing-leg incident.
    """
    src = inspect.getsource(ba._run)
    # Header count (what Betway's summary shows).
    assert "header_count={_slip.get('count')}" in src
    # Structured selection count (None when details not rendered).
    assert "structured_selection_count={_slip.get('selection_count')!r}" in src
    # Component count + captured-leg count.
    assert "component_count={_slip.get('component_count')!r}" in src
    assert "legs_captured={len(_slip.get('legs') or [])}" in src
    # Active-root identity (helps diagnose which slip surface was read).
    assert "root={_slip_diag_inline.get('root')!r}" in src
    assert "root_visible={_slip_diag_inline.get('root_visible')!r}" in src
    # Reader-defect reason + rail empty hint (distinguishes defect
    # from a real empty slip).
    assert "reason={_slip_diag_inline.get('reason')!r}" in src
    assert "rail_empty_hint={_slip_diag_inline.get('rail_empty_hint')!r}" in src
    # Evidence that the view-all expansion attempt was made.
    assert "view_all_clicked={_slip_diag_inline.get('view_all_clicked')!r}" in src
    # Outer-quote-present + summary-names-count (so an operator
    # can see the slip really did have a populated summary).
    assert "outer_quote_present={bool(_slip.get('combined_american'))}" in src
    assert "summary_names_count={len(_slip.get('selection_names') or [])}" in src


def test_post_add_gate_routes_unreadable_to_slip_unreadable_stage():
    """When the slip reader returns status='unreadable' the gate
    must report stage='slip_unreadable' + skip_reason=
    'slip_unreadable_after_add' — NEVER stage='slip_leg_missing'
    which would mis-attribute the live-incident defect as a real
    selection loss.  A separate ``not_logged_in`` branch routes
    status='not_logged_in' to ``slip_not_logged_in`` with a
    distinct user-facing message."""
    src = inspect.getsource(ba._run)
    assert "slip_unreadable_after_add" in src
    assert "slip_leg_missing_after_add" in src
    # Iter 308 — dedicated not-logged-in branch at the gate.
    assert "slip_not_logged_in" in src
    # Iter 310 — the per-leg loop no longer checks ``_slip.get(
    # "status")`` because it polls the COLLAPSED header count.
    # The ``not_logged_in`` detection and the ``_is_unreadable``
    # decision still live in the gate itself (post-leg branch
    # that handles the collapsed-safe read's abort shape).
    assert "_is_not_logged_in" in src
    assert "_is_unreadable" in src


# ─── 4. ``_wait_slip_settle`` — unreadable is NEVER settled ──────

def test_wait_slip_settle_never_accepts_unreadable_as_terminal():
    """``_wait_slip_settle`` must keep polling while the reader is
    unreadable; accepting an unreadable reading as "settled when
    expected == 0" would silently mask slip_leg_missing failures.
    """
    src = inspect.getsource(ba._wait_slip_settle)
    assert 'last.get("status") != "unreadable"' in src
    # Prefer selection_count over the legacy header count for the
    # equality check.
    assert 'last.get("selection_count")' in src
    assert 'last.get("count")' in src
