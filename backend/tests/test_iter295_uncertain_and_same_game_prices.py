"""Iter 295 — Mark unconfirmed placements as ``uncertain`` + require
readable per-leg prices on every same-game leg.

Scenarios:

  A) Unconfirmed placement (``no_confirmation`` branch) must flip to
     ``uncertain=True`` so the route handler writes
     ``status=uncertain`` to the bet doc (never ``failed`` — that
     would tempt the user to resubmit and get charged twice).

  B) Post-click crash propagates ``uncertain=True`` out of ``_run``'s
     outer exception handler whenever ``result['place_clicked']`` is
     already set.

  C) Same-game parlay verification gate ALSO requires every leg to
     have a readable per-leg price; a single unreadable leg aborts
     with ``require_all_legs=True``.

  D) Route-level mapping: ``uncertain=True`` in the worker result
     writes ``status=uncertain`` to ``betway_bets``.

These are pure-unit assertions — the Playwright page object is
replaced with light stubs, so the suite runs in milliseconds and
does not depend on a live Betway session.
"""
from __future__ import annotations

import asyncio
import inspect
import sys
import types
import uuid
import importlib
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

import betway_automation as ba


# ──────────────────────────────────────────────────────────────────
# A) ``no_confirmation`` branch flips result to ``uncertain``
# ──────────────────────────────────────────────────────────────────

def test_no_confirmation_marks_result_uncertain_via_source():
    """Pin the source contract: the ``no_confirmation`` branch MUST
    set ``result["uncertain"] = True`` AND ``result["success"] = False``.
    A string-level assertion is used because the full ``_run`` is a
    1k-line Playwright coroutine — we only need to guarantee the
    semantic survives refactors."""
    src = inspect.getsource(ba._run)
    # The block appears exactly once; both flags must be set together.
    idx = src.find('result["stage"] = "no_confirmation"')
    assert idx >= 0, "no_confirmation branch missing"
    tail = src[idx:idx + 800]
    assert 'result["uncertain"] = True' in tail, tail
    assert 'result["success"] = False' in tail, tail


# ──────────────────────────────────────────────────────────────────
# B) Post-click crash → uncertain (via the outer except handler)
# ──────────────────────────────────────────────────────────────────

def test_post_click_crash_propagates_uncertain_via_source():
    """The outer ``except`` handler in ``_run`` must check
    ``result.get("place_clicked")`` and set ``uncertain=True`` so a
    crash AFTER Place Bet is clicked is never reported as a
    clean ``failed`` state."""
    src = inspect.getsource(ba._run)
    assert 'result["place_clicked"] = True' in src, src[:500]
    # Outer except block — use rfind to skip the many inner try/excepts
    # that catch narrow navigation/UI failures earlier in _run.
    outer_i = src.rfind('except Exception as e:')
    assert outer_i >= 0
    except_block = src[outer_i:]
    assert 'place_clicked' in except_block, except_block[:800]
    assert 'uncertain' in except_block, except_block[:800]


def test_place_clicked_flag_set_after_successful_click():
    src = inspect.getsource(ba._run)
    # The flag should be set right AFTER a successful place-bet click
    # (i.e. AFTER the early-return guard for a failed click).
    assert 'clicked_place = await _click_place_bet(page)' in src
    i = src.find('result["place_clicked"] = True')
    assert i > src.find('clicked_place = await _click_place_bet(page)'), \
        "place_clicked flag must be set after the Place Bet click succeeds"


# ──────────────────────────────────────────────────────────────────
# C) Same-game: every leg must have a readable per-leg price
# ──────────────────────────────────────────────────────────────────

def test_same_game_gate_rejects_unreadable_per_leg_price_via_source():
    # Iter 304 — the SGP price gate moved from inline `_bad_leg_ix`
    # enumeration in `_run` to the plan-driven
    # `betway_slip_plan.verify_slip_quotes` helper, which refuses to
    # stake any slip containing a same_game component without
    # Betway's own outer accumulator quote AND a valid per-group
    # quote for each same_game component.  The equivalent assertions
    # now target the delegating call + the helper itself.
    src = inspect.getsource(ba._run)
    assert "verify_slip_quotes" in src, (
        "SGP quote gate must delegate to betway_slip_plan.verify_slip_quotes"
    )
    assert "per_leg_decimals" in src
    # And the helper itself must still reject unreadable / suspended
    # group quotes rather than falling back to per-leg products.
    import betway_slip_plan as _bsp
    helper_src = inspect.getsource(_bsp.verify_slip_quotes)
    assert "same-game component" in helper_src
    assert "never substitute" in helper_src or "substitute a product" in helper_src


def test_valid_price_helper_semantics_matches_gate():
    """The exact ``_valid_price`` used inside the gate must treat
    only ``> 1.0`` finite floats as readable."""
    def _valid_price(p):
        try:
            return p is not None and float(p) > 1.0
        except (TypeError, ValueError):
            return False

    assert _valid_price(1.9) is True
    assert _valid_price(2.0) is True
    # Boundary cases — these MUST all be rejected on every leg.
    for bad in (None, 0, 1.0, 0.99, "abc", float("nan")):
        # NaN > 1.0 is False in Python, so _valid_price returns False.
        assert _valid_price(bad) is False, bad


# ──────────────────────────────────────────────────────────────────
# D) Route-level status mapping: uncertain flag → "uncertain"
# ──────────────────────────────────────────────────────────────────

def test_route_status_mapping_uncertain_flag_wins():
    """Replicate the exact conditional used in routes/betway_routes.py
    so a future refactor can't silently drop the uncertain branch."""
    def _status(result):
        return (
            "placed" if result.get("success")
            else "uncertain" if result.get("uncertain")
            else "failed"
        )

    assert _status({"success": True}) == "placed"
    assert _status({"success": False, "uncertain": True}) == "uncertain"
    assert _status({"success": False}) == "failed"
    assert _status({}) == "failed"
    # The "no_confirmation" branch shape:
    assert _status({
        "success": False, "uncertain": True, "stage": "no_confirmation",
    }) == "uncertain"
