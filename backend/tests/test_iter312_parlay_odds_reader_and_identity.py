"""Iter 312 — regression suite for the five fixes on top of iter
310/311.  Ground truth comes from the latest ``[parlay-verify]
FAIL`` and the saved slip_failure_artifacts DOM:

  * Plan carried market="Over/Under 1.5", pick="Over", line=None
    (frontend never sent a separate ``line`` field).  Slip reader
    emits market="Total Goals", pick="Over1.5".  The two must
    produce the IDENTICAL identity tuple so the matcher stops
    reporting the same leg as BOTH missing and unexpected.
  * Team names carry diacritics ("Colón") in the plan and no
    diacritics ("Colon") on the slip; tokenisation must ignore
    combining marks.
  * Betway CA's bet-slip overlay scrolls inside its
    ``.overflow-y-auto`` child; the pre-iter-312 walker sometimes
    scrolled the wrong element.
  * Combined odds on a regular (non-SGP) parlay live inside the
    ``[data-testid^='double_']`` / ``[data-testid^='treble_']``
    section that owns an ``[data-testid='accumulator-name']``;
    the odds live on ``[data-testid='betslip-odds']`` in that
    section.
  * Place Bet button renders a ``[data-testid='total-payout']``
    child with "Total Returns $X.YZ"; the caller logs it before
    the irreversible click.
"""
from __future__ import annotations

import asyncio
import inspect
import re

import betway_automation as ba
import betway_slip_plan as bsp


# ─── 1.  _selection_to_identity collapses the totals market label ─

def test_identity_matches_slip_adapter_for_plan_without_explicit_line():
    """The exact shape the FRONTEND sends — ``market_label='Over/
    Under 1.5'``, ``pick='Over'``, ``line=None`` — must produce
    the same identity tuple the slip-side adapter emits from the
    saved artifact text (``market='Total Goals'``, ``pick='Over1.5'``)."""
    plan_sel = {
        "match_id": "m_cruz_pal",
        "market_label": "Over/Under 1.5",
        "pick": "Over",
        "market_period": None,
        "line": None,
        "outcome_tag": None,
    }
    plan_identity = bsp._selection_to_identity(plan_sel).as_tuple()

    # Slip reader emits legs in this shape (iter 310 behaviour).
    slip_state = {
        "status": "parlay", "count": 1, "selection_count": 1,
        "component_count": 1,
        "legs": [{
            "event": "Cruzeiro vs. Palmeiras",
            "market": "Total Goals",
            "pick": "Over1.5",
        }],
    }
    plan = bsp.build_slip_plan([{
        **plan_sel,
        "home_team": "Cruzeiro", "away_team": "Palmeiras",
    }])
    reader_comps = bsp.extract_slip_components_from_state(
        slip_state, plan,
    )
    assert reader_comps and reader_comps[0]["legs"]
    reader_leg = reader_comps[0]["legs"][0]
    reader_identity = (
        reader_leg["match_id"],
        bsp._canonical_market_label(reader_leg["market_label"]),
        bsp._normalise_period(reader_leg["period"]),
        bsp._coerce_line(reader_leg["line"]),
        bsp._normalise_outcome_label(reader_leg["outcome_tag"]),
    )
    assert plan_identity == reader_identity, (
        f"plan identity {plan_identity} != reader identity {reader_identity}"
    )


def test_identity_market_label_strips_totals_line_suffix():
    sel = {
        "match_id": "x",
        "market_label": "Over/Under 2.5",
        "pick": "Over",
    }
    ident = bsp._selection_to_identity(sel)
    assert ident.market_label == "overunder"
    assert ident.line == 2.5


def test_identity_market_label_total_goals_suffix_also_collapses():
    sel = {
        "match_id": "x",
        "market_label": "Total Goals 1.5",
        "pick": "Over",
    }
    ident = bsp._selection_to_identity(sel)
    assert ident.market_label == "overunder"
    assert ident.line == 1.5


# ─── 2.  Accent-stripping team tokeniser ─────────────────────────

def test_tokeniser_strips_combining_marks_from_team_names():
    assert "colon" in bsp._tokenise_team("Colón")
    # "Colón" and "Colon" must produce the SAME token set.
    assert bsp._tokenise_team("Colón") == bsp._tokenise_team("Colon")


def test_tokeniser_handles_multiple_diacritics():
    # Spanish, Portuguese, German-style marks.
    assert bsp._tokenise_team("São Paulo") == ["sao", "paulo"]
    assert bsp._tokenise_team("Köln") == ["koln"]
    assert bsp._tokenise_team("Múnich") == ["munich"]


# ─── 3.  Combined odds reader targets double_/treble_ section ────

def test_read_slip_state_prefers_accumulator_section_for_combined_odds():
    src = inspect.getsource(ba._read_slip_state)
    # New selectors must appear.
    assert "[data-testid^='double_']" in src
    assert "[data-testid^='treble_']" in src
    assert "[data-testid='accumulator-name']" in src
    assert "[data-testid='betslip-odds']" in src
    # Must be checked BEFORE the fall-through OUTER_SEL cascade.
    idx_section = src.find("[data-testid^='double_']")
    idx_outer_fallback = src.find("for (const el of outerCandidates)")
    assert idx_section >= 0 and idx_outer_fallback >= 0
    assert idx_section < idx_outer_fallback, (
        "accumulator-section lookup must run before the cascade"
    )


# ─── 4.  _scroll_slip_to_bottom targets overlay .overflow-y-auto ─

def test_scroll_targets_overlay_overflow_container():
    src = inspect.getsource(ba._scroll_slip_to_bottom)
    assert "[data-testid='overlay-bet-slip']" in src
    assert ".overflow-y-auto" in src
    # Source for this attempt is logged distinctly.
    assert "overlay_overflow_y_auto" in src


def test_scroll_called_for_regular_parlays_too():
    """The non-SGP finalisation branch must also call
    ``_scroll_slip_to_bottom`` before the structured read so
    regular 4+ leg parlays don't lose the bottom legs to
    virtualisation."""
    src = inspect.getsource(ba._run)
    anchor = "Iter 310 — Finalisation split by slip kind"
    assert anchor in src
    final_block = src.split(anchor)[1][:4500]
    sgp_start = final_block.find("if is_same_game_slip:")
    non_sgp_start = final_block.find("else:", sgp_start)
    non_sgp_block = final_block[non_sgp_start : non_sgp_start + 2500]
    assert "_scroll_slip_to_bottom(page)" in non_sgp_block, (
        "Iter 312 — non-SGP branch must scroll before full read"
    )


# ─── 5.  _fill_stake scrolls Parlay wager-field into view ────────

def test_fill_stake_scrolls_parlay_wager_into_view_before_filling():
    src = inspect.getsource(ba._fill_stake)
    # Iter 313 — the SKIP_SLIP_EXPAND quickbet fill runs FIRST and
    # fills the already-visible wager-field without a scroll (the
    # slip is explicitly kept collapsed).  The legacy Pick-Parlay
    # scoped block retains its scrollIntoView-then-fill ordering
    # for the fall-through path (BETWAY_SKIP_SLIP_EXPAND=0).  Pin
    # each path on its own anchor so a refactor can't drop either.
    # SKIP_SLIP_EXPAND fast-path anchor — the dedicated block
    # starts with the sentinel "SKIP_SLIP_EXPAND: fill the visible".
    skip_block = src.split(
        "SKIP_SLIP_EXPAND: fill the visible"
    )[1][:3000]
    assert "quickbet.querySelector(" in skip_block
    assert "[data-testid='wager-field']" in skip_block
    # Legacy Pick-Parlay scoped fill still has scrollIntoView
    # BEFORE its setter call.
    legacy = src.split("Iter 309 — scoped Parlay-panel wager-field")[1]
    idx_wager = legacy.find("wager.scrollIntoView")
    idx_fill = legacy.find("setter.set.call(wager, stake)")
    assert idx_wager >= 0 and idx_fill >= 0
    assert idx_wager < idx_fill
    assert "block: 'center'" in legacy


# ─── 6.  Total Returns read + Place Bet click wiring ─────────────

def test_read_place_bet_total_payout_helper_exists():
    assert hasattr(ba, "_read_place_bet_total_payout")
    assert asyncio.iscoroutinefunction(ba._read_place_bet_total_payout)
    src = inspect.getsource(ba._read_place_bet_total_payout)
    # Scopes to the Place Bet button.
    assert "button[data-testid='place-bets-button']" in src
    # Reads the child [data-testid='total-payout'].
    assert "[data-testid='total-payout']" in src


def test_run_reads_total_payout_before_place_bet_click():
    src = inspect.getsource(ba._run)
    # The payout read must be invoked.
    assert "_read_place_bet_total_payout(page)" in src
    # It must run BEFORE _click_place_bet.
    idx_payout = src.find("_read_place_bet_total_payout(page)")
    idx_click = src.find("await _click_place_bet(page)")
    assert 0 < idx_payout < idx_click
    # And the dismiss-odds-change popup must sit between the
    # payout read and the click.
    idx_dismiss = src.rfind(
        "_dismiss_odds_change_info_popup(page)",
        idx_payout, idx_click,
    )
    assert idx_payout < idx_dismiss < idx_click
    # The result dict carries the diag so operators can see what
    # Betway re-priced the parlay at.
    assert "pre_place_total_payout" in src


def test_place_bet_click_uses_place_bets_button_selector():
    """``_click_place_bet`` has always targeted
    ``button[data-testid='place-bets-button']`` — pin it so a
    refactor can't silently change the click target."""
    src = inspect.getsource(ba._click_place_bet)
    assert "button[data-testid='place-bets-button']" in src


# ─── 7.  Full end-to-end match on the exact live incident shape ──

def test_total_goals_cruzeiro_palmeiras_matches_cleanly():
    """Full pipeline with the EXACT live-incident shapes:

    plan:  Over/Under 1.5, Over    (frontend-style, line omitted)
    slip:  Total Goals, Over1.5    (reader-extracted)

    Must produce ``match['ok'] == True`` with no missing / extra
    legs after iter 312.
    """
    plan = bsp.build_slip_plan([{
        "match_id": "m_cp", "home_team": "Cruzeiro",
        "away_team": "Palmeiras",
        "market_label": "Over/Under 1.5", "pick": "Over",
    }])
    slip_state = {
        "status": "parlay", "count": 1,
        "legs": [{"event": "Cruzeiro vs. Palmeiras",
                  "market": "Total Goals", "pick": "Over1.5"}],
    }
    reader_comps = bsp.extract_slip_components_from_state(
        slip_state, plan,
    )
    out = bsp.match_slip_against_plan(plan, reader_comps)
    assert out["ok"], out
    assert not out["missing"]
    assert not out["extra"]
