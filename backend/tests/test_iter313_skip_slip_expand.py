"""Iter 313 — regression suite for SKIP_SLIP_EXPAND.

The flag keeps Betway's quickbet slip COLLAPSED for the entire run.
Every historical slip-expand side effect (``_ensure_slip_open``,
``_click_quickbet_view_all``, ``_expand_collapsed_slip``) has
caused a different incident; with the flag on none of them fire.
Leg integrity is verified from the per-click outcome metadata
already captured in ``placed_selections`` + the collapsed header
count ("N Legs" / "N Pick Parlay" / "Wager (xN)"), and the
combined price is read from the slip header text ("@ ±NNN").

Ground truth: the latest ``slip_failure_artifacts`` artifact
captured on the live production slip after iter 312 showed the
reader could not read a combined odds from the expanded shape at
all; the user chose to pivot to the collapsed-only strategy to
eliminate the entire class of expand-driven failures.
"""
from __future__ import annotations

import asyncio
import inspect
import re
from typing import Any, Dict

import betway_automation as ba


# ─── 1.  Flag plumbing ───────────────────────────────────────────

def test_skip_slip_expand_flag_defaults_to_true():
    assert hasattr(ba, "SKIP_SLIP_EXPAND")
    assert ba.SKIP_SLIP_EXPAND is True
    # Opt-out is env-driven so it can be flipped in a hotfix
    # without a redeploy.
    src = inspect.getsource(ba)
    assert 'os.environ.get("BETWAY_SKIP_SLIP_EXPAND"' in src


# ─── 2.  _read_slip_state never calls expand helpers ─────────────

def test_read_slip_state_skips_ensure_open_when_flag_on():
    src = inspect.getsource(ba._read_slip_state)
    # Both helpers must be gated by "if not SKIP_SLIP_EXPAND:" or
    # "if SKIP_SLIP_EXPAND:" so the flag shuts them off.
    assert "if not SKIP_SLIP_EXPAND:" in src
    # The _ensure_slip_open call is inside that guard (it is
    # indented one level deeper than the guard line).
    guard_idx = src.find("if not SKIP_SLIP_EXPAND:")
    ensure_idx = src.find("await _ensure_slip_open(page, diag=_ensure_open_diag)")
    assert 0 < guard_idx < ensure_idx


def test_read_slip_state_skips_view_all_click_when_flag_on():
    src = inspect.getsource(ba._read_slip_state)
    # View All click is inside "if SKIP_SLIP_EXPAND:" / "else:".
    assert "_view_all_clicked_py, _view_all_wait_rendered = await _click_quickbet_view_all" in src
    # The SKIP_SLIP_EXPAND short-circuit sets both to zero / False
    # without invoking the helper.
    sc_block = src.split("if SKIP_SLIP_EXPAND:")[1][:400]
    assert "_view_all_clicked_py = 0" in sc_block
    assert "_view_all_wait_rendered = False" in sc_block


# ─── 3.  _fill_stake never calls _expand_collapsed_slip when flag on

def test_fill_stake_skips_expand_collapsed_slip_when_flag_on():
    src = inspect.getsource(ba._fill_stake)
    # The _expand_collapsed_slip call must sit inside
    # "if not SKIP_SLIP_EXPAND:".
    assert "if not SKIP_SLIP_EXPAND:" in src
    guard_idx = src.find("if not SKIP_SLIP_EXPAND:")
    expand_idx = src.find("await _expand_collapsed_slip(page)")
    assert 0 < guard_idx < expand_idx


def test_fill_stake_fills_visible_quickbet_wager_field_directly():
    """When SKIP_SLIP_EXPAND is on, _fill_stake must target the
    visible ``[data-testid='wager-field']`` INSIDE
    ``[data-testid='quickbet']`` directly — no expand, no scoped
    Parlay search, no click on the bottom bar."""
    src = inspect.getsource(ba._fill_stake)
    skip_block = src.split(
        "SKIP_SLIP_EXPAND: fill the visible"
    )[1][:3500]
    # Scoping to quickbet.
    assert "document.querySelector" in skip_block
    assert "[data-testid='quickbet']" in skip_block
    # Wager-field selector.
    assert "[data-testid='wager-field']" in skip_block
    # Input React setter path OR role=textbox contenteditable path.
    assert "setter.set.call(wager, stake)" in skip_block
    # Visibility guard on the wager-field.
    assert "!visible(wager)" in skip_block


# ─── 4.  Collapsed-read fallbacks include "N Legs" + "@ ±NNN" ────

def test_collapsed_read_picks_up_legs_header_pattern():
    src = inspect.getsource(ba._read_slip_state)
    branch = src.split("if not expand:")[1][:6500]
    # Iter 313 — Betway CA quickbet renders "3 Legs @ +604" as its
    # own header strip when the slip stays collapsed.
    assert r"\b(\d{1,2})\s*(?:bet\s*slip|pick\s*parlay|legs?)\b" in branch


def test_collapsed_read_parses_combined_price_from_header():
    src = inspect.getsource(ba._read_slip_state)
    branch = src.split("if not expand:")[1][:6500]
    # "@ +604" or "@ -110" — signed integer with 2-4 digits.
    assert r"/@\s*([+-]\d{2,4})(?=$|\s|[^0-9])/" in branch
    assert "combined_american" in branch
    assert "combMatch" in branch


def test_collapsed_read_returns_combined_american_in_dict():
    src = inspect.getsource(ba._read_slip_state)
    # The return dict for the collapsed branch now carries the
    # combined_american field sourced from the header text.
    assert '"combined_american":' in src
    assert '(info or {}).get("combined_american")' in src


# ─── 5.  SGP branch in _run shuts off expand when flag on ────────

def test_sgp_branch_uses_collapsed_settle_when_flag_on():
    src = inspect.getsource(ba._run)
    anchor = "Iter 310 — Finalisation split by slip kind"
    assert anchor in src
    final_block = src.split(anchor)[1][:4500]
    sgp_block_start = final_block.find("if is_same_game_slip:")
    non_sgp_start = final_block.find("\n                else:", sgp_block_start)
    sgp_block = final_block[sgp_block_start:non_sgp_start]
    # Guard shape.
    assert "if SKIP_SLIP_EXPAND:" in sgp_block
    # Under the flag, _ensure_slip_open and _scroll_slip_to_bottom
    # DO NOT fire.
    skip_subblock = sgp_block.split("if SKIP_SLIP_EXPAND:")[1].split("else:")[0]
    assert "_ensure_slip_open(page)" not in skip_subblock
    assert "_scroll_slip_to_bottom(page)" not in skip_subblock
    assert "expand=False" in skip_subblock
    # Legacy expand path remains in the ``else:`` arm.
    legacy_subblock = sgp_block.split("else:", 1)[1]
    assert "await _ensure_slip_open(page)" in legacy_subblock
    assert "_scroll_slip_to_bottom(page)" in legacy_subblock
    assert "expand=True" in legacy_subblock


def test_non_sgp_branch_also_skips_scroll_and_full_read_when_flag_on():
    """For non-SGP slips the collapsed settle alone is enough —
    the scroll + full structured read must be gated by the flag."""
    src = inspect.getsource(ba._run)
    anchor = "Iter 310 — Finalisation split by slip kind"
    final_block = src.split(anchor)[1][:5500]
    non_sgp_start = final_block.rfind("\n                else:")
    non_sgp_block = final_block[non_sgp_start : non_sgp_start + 4500]
    # The scroll + full structured read live inside
    # "if not SKIP_SLIP_EXPAND:" in the non-SGP arm.
    assert "if not SKIP_SLIP_EXPAND:" in non_sgp_block
    guard_start = non_sgp_block.find("if not SKIP_SLIP_EXPAND:")
    legacy = non_sgp_block[guard_start : guard_start + 4500]
    assert "_scroll_slip_to_bottom(page)" in legacy
    # The legacy path ends with a final expand=True read.
    assert "expand=True" in legacy


# ─── 6.  Per-click metadata based leg verification ───────────────

def test_leg_check_uses_per_click_metadata_when_flag_on():
    """With SKIP_SLIP_EXPAND on, the matcher path must take a
    collapsed-count + per-click odds shortcut instead of running
    extract_slip_components / match_slip_against_plan on an empty
    legs list."""
    src = inspect.getsource(ba._run)
    assert 'if SKIP_SLIP_EXPAND and not (slip_state.get("legs") or []):' in src
    shortcut = src.split(
        'if SKIP_SLIP_EXPAND and not (slip_state.get("legs") or []):'
    )[1][:3500]
    # Reads the collapsed count.
    assert "_collapsed_count = (" in shortcut
    # Uses the per-click odds already recorded on placed_selections.
    assert "odds_american" in shortcut
    assert "placed_selections" in shortcut
    # Combined price from slip_state (populated by the collapsed
    # header-text parser).  The reference appears in a multi-line
    # f-string and in a dict assignment; both forms are valid.
    assert 'combined_american' in shortcut
    # _match_report is synthesised with source tag so the shortcut
    # is distinguishable from the structured matcher.
    assert '"source": "skip_slip_expand_per_click"' in shortcut
    # Result surfaces for operator audits.
    assert '"pre_place_collapsed_count"' in shortcut
    assert '"pre_place_clicked_odds"' in shortcut
    assert '"pre_place_combined_from_header"' in shortcut


def test_leg_check_ok_requires_matching_counts():
    """The ``ok`` flag of the SKIP_SLIP_EXPAND match_report must
    require BOTH the collapsed header count AND the placed count
    to equal planned_leg_count — a weaker check would let a
    partially-placed slip through."""
    src = inspect.getsource(ba._run)
    shortcut = src.split(
        'if SKIP_SLIP_EXPAND and not (slip_state.get("legs") or []):'
    )[1][:3500]
    assert "isinstance(_collapsed_count, int)" in shortcut
    assert "_collapsed_count == planned_leg_count" in shortcut
    assert "len(placed_selections) == planned_leg_count" in shortcut


# ─── 7.  SGP strict verifier gated by the flag ───────────────────

def test_sgp_strict_verifier_gated_by_flag():
    """``verify_slip_quotes`` used to run on every SGP slip; under
    SKIP_SLIP_EXPAND we never have sgp_prices so the strict
    group-quote check would bogusly abort the bet."""
    src = inspect.getsource(ba._run)
    assert "if is_same_game_slip and not SKIP_SLIP_EXPAND:" in src


# ─── 8.  Pre-place snapshot artifact ─────────────────────────────

def test_pre_place_snapshot_artifact_saved_before_place_bet_click():
    """Before the irreversible Place Bet click we must save a
    slip_failure_artifact of the collapsed slip (outerHTML +
    screenshot) so the price selector choice can be audited
    offline."""
    src = inspect.getsource(ba._run)
    # Locate the Place Bet click.
    click_idx = src.find("clicked_place = await _click_place_bet(page)")
    assert click_idx > 0
    pre_click = src[max(0, click_idx - 4000) : click_idx]
    # Snapshot save call.
    assert '_save_slip_failure_artifact(' in pre_click
    assert '"pre_place_snapshot"' in pre_click
    assert '"price_selector_confirmation"' in pre_click
    # Result dict carries the artifact id for later Mongo lookups.
    assert "pre_place_slip_artifact_id" in pre_click


# ─── 9.  Place Bet click still uses the canonical selector ───────

def test_place_bet_click_uses_place_bets_button_selector():
    src = inspect.getsource(ba._click_place_bet)
    assert "button[data-testid='place-bets-button']" in src


# ─── 10.  Odds-change popup dismissed before Place Bet click ─────

def test_odds_change_popup_dismissed_right_before_place_bet_click():
    src = inspect.getsource(ba._run)
    idx_click = src.find("clicked_place = await _click_place_bet(page)")
    assert idx_click > 0
    pre = src[max(0, idx_click - 800) : idx_click]
    assert "_dismiss_odds_change_info_popup(page)" in pre


# ─── 11.  Simulation of the full collapsed-read logic ────────────

def _simulate_collapsed_read(raw: str, single_nodes: int = 0,
                             quickbet_odds: int = 0) -> Dict[str, Any]:
    hdr = None
    for pat in (
        r"\b(\d{1,2})\s*(?:bet\s*slip|pick\s*parlay|legs?)\b",
        r"\bsingles\s*\(\s*(\d{1,2})\s*\)",
        r"\bbet\s*slip\s*\(\s*(\d{1,2})\s*\)",
    ):
        m = re.search(pat, raw, re.IGNORECASE)
        if m:
            hdr = int(m.group(1))
            break
    if hdr is None and single_nodes:
        hdr = single_nodes
    if hdr is None and quickbet_odds:
        hdr = quickbet_odds
    if hdr is None:
        m = re.search(r"wager\s*\(x\s*(\d+)\s*\)", raw, re.IGNORECASE)
        if m:
            hdr = int(m.group(1))
    comb = None
    cm = re.search(r"@\s*([+-]\d{2,4})(?=$|\s|[^0-9])", raw)
    if cm:
        comb = cm.group(1)
    return {"count": hdr, "combined_american": comb}


def test_collapsed_read_header_three_legs_at_plus_604():
    """The live-slip top strip text "3 Legs @ +604" produces
    count=3 and combined_american='+604'."""
    out = _simulate_collapsed_read("3 Legs @ +604  $5.00 Place Bet")
    assert out == {"count": 3, "combined_american": "+604"}


def test_collapsed_read_wager_x_plus_at_price():
    """Fallback-path shape: no "N Legs" header, but "Wager (x2)"
    row + "@ -110" combined price on a different line."""
    out = _simulate_collapsed_read(
        "Pick A -110\nPick B -110\n"
        "Wager (x2)\n$10.00\nTotal Returns @ -110",
    )
    assert out == {"count": 2, "combined_american": "-110"}


def test_collapsed_read_count_missing_still_captures_combined():
    """If every count fallback misses but the "@ +300" header text
    is present, combined is still captured.  count stays None, so
    the per-leg gate treats it as unknown (iter 311)."""
    out = _simulate_collapsed_read("… @ +300 random noise …")
    assert out == {"count": None, "combined_american": "+300"}
