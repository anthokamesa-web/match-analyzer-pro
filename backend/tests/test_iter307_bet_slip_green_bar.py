"""Iter 307 / 308 — regression for the green "(2) Bet Slip"
bottom-bar handling AFTER the betway-sgp.patch rewrite.

The patch kept the four behavioural contracts from iter 307 but
restructured the helper.  This suite pins the contracts against
the new source shape:

  * Direct-selector list carries ``multi-betslip-bar`` first and
    every observed opener variant.
  * Accessible-text fallback locates the bottom bar via the
    ``/^\\s*\\(?\\s*\\d*\\s*\\)?\\s*Bet\\s*Slip\\s*$/i`` regex
    (viewport-bottom scope enforced inside the fallback).
  * Badge count alone is never "open" — the readiness probe
    requires visible content INSIDE a non-bar slip root.
  * Pre-stake identity + quote verification still gates Place
    Bet (the patch did not weaken the ``_run`` guard).
"""
from __future__ import annotations

import inspect

import betway_automation as ba


def test_direct_selector_list_starts_with_multi_betslip_bar():
    src = inspect.getsource(ba._ensure_slip_open)
    # The direct-selector list is the ``targets = [...]`` block;
    # it terminates at the next ``target = None`` assignment.
    import re as _re
    m = _re.search(r"targets\s*=\s*\[(.*?)\n\s+target\s*=\s*None",
                   src, _re.DOTALL)
    assert m is not None, "targets list literal not found"
    body = m.group(1)
    first_line = body.strip().splitlines()[0]
    assert "'multi-betslip-bar'" in first_line
    # Every observed opener testid from iter 306/307.
    for sel in (
        "multi-betslip-bar", "betslip-bar", "bet-slip-bar",
        "bet-slip-trigger", "bet-slip-button", "bet-slip-count",
        "betslip-toggle", "open-betslip", "mobile-betslip-toggle",
    ):
        assert sel in body, sel


def test_accessible_text_fallback_uses_bet_slip_regex():
    src = inspect.getsource(ba._ensure_slip_open)
    # Label regex covers "(2) Bet Slip" / "2 Bet Slip" / "Bet Slip".
    assert r"\d*\s*\)?\s*Bet\s*Slip" in src
    # Scoped to the bottom 55 % of the viewport.
    assert ".55" in src or "0.55" in src
    # Bounded element height so we never match a huge panel.
    assert "r.height<=100" in src or "r.height <= 100" in src


def test_fallback_runs_only_when_no_direct_target_matches():
    src = inspect.getsource(ba._ensure_slip_open)
    # The direct-selector loop appears before the text fallback.
    idx_targets = src.find("targets =")
    idx_fallback_marker = src.find("Bet Slip")
    assert 0 < idx_targets < idx_fallback_marker, (
        "fallback must run AFTER direct selector loop"
    )
    # The fallback is guarded by ``target is None``.
    assert "target is None" in src


def test_is_open_requires_wager_field_or_visible_leg():
    """The badge count alone does NOT authorize staking: the
    readiness probe only returns true when a visible content
    node (wager-field / bet-name / leg-name / *-pick-name) is
    found INSIDE a slip root whose testid is not a bar/toggle/
    count."""
    src = inspect.getsource(ba._ensure_slip_open)
    assert "wager-field" in src
    # Exclusion rule for bars / toggles / count chips.
    assert "bar|toggle|trigger|button|count" in src


def test_pre_stake_identity_and_quote_verification_preserved():
    """Even after a successful re-open, ``_run`` must verify the
    exact SGP markets via identity + quote reports before any
    stake fill or Place Bet click."""
    src = inspect.getsource(ba._run)
    assert "extract_slip_components_from_state" in src
    assert "match_slip_against_plan" in src
    assert "verify_slip_quotes" in src
    assert "slip_unreadable_after_add" in src
    # The pre-clear diagnostic log still includes
    # ``ensure_open_result`` so an operator can tell apart a
    # reader defect from a failed re-open.
    assert "ensure_open_result={_slip_diag_inline.get('ensure_open_result')!r}" in src


def test_module_level_state_is_weakkey_dict():
    """Per-page state must auto-release so long-lived processes
    don't leak locks.  A ``WeakKeyDictionary`` satisfies this;
    an ordinary dict would be a resource leak."""
    import weakref
    assert isinstance(ba._SLIP_OPEN_STATE, weakref.WeakKeyDictionary)
