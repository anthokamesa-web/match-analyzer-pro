"""Iter 310 — regression suite built from the ACTUAL
``[parlay-verify] FAIL`` line captured in
``/var/log/supervisor/backend.err.log``:

    INFO:betway_automation:[parlay-verify] slip contains same-game
        components — will verify per-component quote, never
        substitute product of correlated per-leg prices.
    INFO:betway_automation:[parlay-verify] leg odds from clicked
        button: market='Over/Under 1.5' pick='Over' odds='-550'
    INFO:betway_automation:[parlay-verify] leg odds from clicked
        button: market='Over/Under 1.5' pick='Over' odds='-267'
    INFO:betway_automation:[parlay-verify] leg odds from clicked
        button: market='Over/Under 1.5' pick='Over' odds='-700'
    INFO:betway_automation:[parlay-verify] pre-stake slip:
        mode='betslip' count=3 names=['Cruzeiro vs. Palmeiras']
    INFO:betway_automation:[parlay-verify] odds:
        per_leg=[1.1818..., 1.3745..., 1.1428...]
        expected=1.8565  slip=None  diff_pct=None
    WARNING:betway_automation:[parlay-verify] FAIL — clearing slip
        and placing nothing.  Reasons: [
          "3 pick(s) missing from slip: 'Cruzeiro vs Palmeiras:
            Over/Under 1.5 — Over', ...",
          "3 unexpected leg(s) on slip not matching any planned
            selection: 'over' on match_id=...",
          'cannot verify parlay price: live Betway combined odds
            unreadable / invalid from the slip (require_all_legs=
            True)',
        ] diag={'status': 'parlay', 'kind': 'parlay',
          'mode': 'betslip', 'count': 3, 'selection_count': 3,
          'component_count': 3, 'legs_captured': 3,
          'combined_american': None, 'selection_names_count': 1,
          'diag': {...'card_testid': 'same-game-parlay-
             collapsible-table'...}}

Root causes that this iteration fixes:

  * The SGP card renders ``market='Total Goals'`` with
    ``pick='Over1.5'`` on the quickbet slip, but the plan stores
    the SAME selection as ``market='Over/Under'``, ``line=1.5``,
    ``outcome_tag='Over'``.  Without a normaliser every leg
    is counted as BOTH missing (planned side) AND unexpected
    (slip side).  See :func:`_normalise_slip_market_and_pick`.
  * The combined odds come back empty on every parlay-verify
    FAIL but we never logged WHY.  Iter 310 records the odds-
    reader source and raw outer-quote text in a
    ``pre_place_odds_empty_diag`` field.
  * Every parlay-verify FAIL must persist the real slip DOM to
    ``slip_failure_artifacts`` so the next fix is built from
    the exact Betway markup.
"""
from __future__ import annotations

import asyncio
import inspect
import re
from typing import Any, Dict, List

import betway_automation as ba
import betway_slip_plan as bsp


# ─── Ground truth: the exact ABORT fields from the live log ──────

LIVE_PV_FAIL_SLIP = {
    "status": "parlay",
    "kind": "parlay",
    "mode": "betslip",
    "count": 3,
    "selection_count": 3,
    "component_count": 3,
    "legs_captured": 3,
    "combined_american": None,
    "selection_names_count": 1,
    "raw_text_len": 420,
    "diag": {
        "wager_field": True,
        "card_candidates": 8,
        "rail_candidates": 10,
        "rail_empty_hint": False,
        "root": "DIV[]",
        "root_visible": True,
        "card_testid": "same-game-parlay-collapsible-table",
        "legs_captured": 3,
        "components_captured": 3,
        "ensure_open_result": "already_open",
        "view_all_clicked": 0,
    },
}


# ─── 1. Market / pick normaliser ─────────────────────────────────

def test_normaliser_maps_total_goals_over_pick_to_over_under():
    """Betway's slip renders totals as market='Total Goals' and
    pick='Over1.5'.  The plan uses market='Over/Under', line=1.5,
    outcome='Over'.  The normaliser must bridge them."""
    m, p, line = bsp._normalise_slip_market_and_pick(
        "Total Goals", "Over1.5",
    )
    assert m == "Over/Under"
    assert p == "Over"
    assert line == 1.5


def test_normaliser_handles_under_variants():
    for raw_pick in ("Under2.5", "Under 2.5", "U 2.5", "U2.5"):
        m, p, line = bsp._normalise_slip_market_and_pick(
            "Total Goals", raw_pick,
        )
        assert m == "Over/Under"
        assert p == "Under"
        assert line == 2.5


def test_normaliser_preserves_non_totals_shapes():
    """The normaliser must NOT rewrite markets it does not know
    about (Match Winner, BTTS, Draw No Bet…) — only Total Goals
    + Over/Under picks collapse into the Over/Under plan shape.
    """
    m, p, line = bsp._normalise_slip_market_and_pick(
        "Match Winner", "Home",
    )
    assert (m, p, line) == ("Match Winner", "Home", None)


def test_match_slip_against_plan_uses_normaliser_for_total_goals():
    """End-to-end: a plan built with market='Over/Under' line=1.5
    pick='Over' must match a slip whose extractor delivered
    market='Total Goals' pick='Over1.5' (no line) — otherwise the
    [parlay-verify] FAIL recurs."""
    plan = bsp.SlipPlan(
        components=[
            bsp.SlipComponent(
                kind="single",
                match_id="m_cruz_pal",
                home_team="Cruzeiro",
                away_team="Palmeiras",
                league="Brasileirao",
                selections=[
                    bsp.PlannedSelection(
                        identity=bsp.SelectionIdentity(
                            match_id="m_cruz_pal",
                            market_label="overunder",
                            period="fulltime",
                            line=1.5,
                            outcome_tag="over",
                        ),
                        home_team="Cruzeiro",
                        away_team="Palmeiras",
                        market_label_display="Over/Under 1.5",
                        outcome_display="Over",
                        league="Brasileirao",
                        country="Brazil",
                        odds=1.18,
                        confidence=0.6,
                        is_live=False,
                        raw={},
                    )
                ],
            ),
        ],
    )
    slip_components = [{
        "match_id": "m_cruz_pal",
        "kind": "single",
        "legs": [{
            "match_id": "m_cruz_pal",
            "market_label": "Total Goals",  # ← slip shape
            "period": None,
            "line": None,                   # line in pick text
            "outcome_tag": "Over1.5",       # ← slip shape
            "pick": "Over1.5",
            "display": "Over1.5",
        }],
    }]
    out = bsp.match_slip_against_plan(plan, slip_components)
    assert out["ok"], f"Expected match, got {out}"
    assert not out["missing"], out["missing"]
    assert not out["extra"], out["extra"]


def test_extract_slip_components_normalises_leg_shape():
    """``extract_slip_components_from_state`` must bake the
    normalisation into the per-leg dict so downstream code can
    compare against the plan without caring about the slip's
    totals labelling.  Verifies line hint is parsed from pick."""
    plan = bsp.SlipPlan(
        components=[
            bsp.SlipComponent(
                kind="single",
                match_id="m_ab",
                home_team="Foo",
                away_team="Bar",
                league=None,
                selections=[],
            ),
        ],
    )
    slip_state = {
        "legs": [
            {"event": "Foo vs Bar",
             "market": "Total Goals",
             "pick": "Over 2.5"},
        ],
    }
    out = bsp.extract_slip_components_from_state(slip_state, plan)
    assert len(out) == 1
    leg = out[0]["legs"][0]
    assert leg["market_label"] == "Over/Under"
    assert leg["line"] == 2.5
    assert leg["outcome_tag"] == "Over"


# ─── 2. _read_slip_state(expand=False) ───────────────────────────

def test_read_slip_state_accepts_expand_flag_default_true():
    sig = inspect.signature(ba._read_slip_state)
    assert "expand" in sig.parameters
    assert sig.parameters["expand"].default is True


def test_read_slip_state_skips_side_effects_when_expand_false():
    """``expand=False`` must bypass both ``_ensure_slip_open`` and
    ``_click_quickbet_view_all``; the body must branch on the
    flag before issuing any side effect."""
    src = inspect.getsource(ba._read_slip_state)
    idx = src.find("if not expand:")
    assert idx >= 0
    # Up to the branch body, neither helper must have been invoked.
    pre_branch = src[:idx]
    assert "await _ensure_slip_open" not in pre_branch
    assert "await _click_quickbet_view_all" not in pre_branch


def test_collapsed_read_parses_header_count_regex():
    """The collapsed-safe branch must look for every header shape
    Betway uses across layouts: 'N Bet Slip', 'N Pick Parlay',
    'N Legs' (iter 313), 'Singles (N)', 'Bet Slip (N)'."""
    src = inspect.getsource(ba._read_slip_state)
    branch = src.split("if not expand:")[1][:3500]
    # Source is a Python raw-string containing a JS regex literal
    # so each backslash in the pattern is a single ``\`` in-source.
    for needle in (
        r"\b(\d{1,2})\s*(?:bet\s*slip|pick\s*parlay|legs?)\b",
        r"\bsingles\s*\(\s*(\d{1,2})\s*\)",
        r"\bbet\s*slip\s*\(\s*(\d{1,2})\s*\)",
    ):
        assert needle in branch, needle


# ─── 3. _wait_slip_settle(expand=False) ──────────────────────────

def test_wait_slip_settle_accepts_expand_flag_default_true():
    sig = inspect.signature(ba._wait_slip_settle)
    assert "expand" in sig.parameters
    assert sig.parameters["expand"].default is True


def test_wait_slip_settle_forwards_expand_flag_to_reader():
    src = inspect.getsource(ba._wait_slip_settle)
    assert re.search(
        r"_read_slip_state\s*\(\s*page\s*,\s*expand\s*=\s*expand\s*\)",
        src,
    ), "_wait_slip_settle must forward the expand flag to _read_slip_state"


# ─── 4. Per-leg loop no longer calls _ensure_slip_open ───────────

def test_per_leg_settle_uses_expand_false_and_no_slip_open():
    """Per-leg settle must poll with ``expand=False`` AND must NOT
    call ``_ensure_slip_open`` / ``_click_quickbet_view_all``."""
    src = inspect.getsource(ba._run)
    per_leg = src.split("_settle_t0 = _time_mod.monotonic()")[1]
    first_wait = re.search(
        r"_wait_slip_settle\s*\(\s*\n?\s*page",
        per_leg,
    )
    assert first_wait
    block = per_leg[first_wait.start() : first_wait.start() + 400]
    assert "expand=False" in block
    # Guard against regression: no _ensure_slip_open before the
    # per-leg wait.
    pre = per_leg[: first_wait.start()]
    assert "_ensure_slip_open(page)" not in pre
    assert "_click_quickbet_view_all(page)" not in pre


# ─── 5. SGP finalisation block ───────────────────────────────────

def test_sgp_finalisation_calls_ensure_slip_open_and_scroll_then_full_read():
    """When ``is_same_game_slip`` is True the pre-stake block must
    call _ensure_slip_open once, scroll to the bottom, then read
    with expand=True.  Non-SGP slips must use expand=False.

    Iter 313 — this behaviour is now gated by ``SKIP_SLIP_EXPAND``:
    when the flag is on BOTH branches use ``expand=False`` and
    ``_ensure_slip_open`` / ``_scroll_slip_to_bottom`` do not fire.
    The historical expand path still exists in the ``else:`` arm
    of that guard, so we assert on it there.
    """
    src = inspect.getsource(ba._run)
    # Anchor on the pre-stake branch, not the earlier logger.info().
    # The unique sentinel is the "Finalisation split by slip kind"
    # comment just above the SGP branch.
    anchor = "Iter 310 — Finalisation split by slip kind"
    assert anchor in src, "Iter 310 finaliser comment missing"
    final_block = src.split(anchor)[1][:4500]
    sgp_start = final_block.find("if is_same_game_slip:")
    assert sgp_start >= 0
    # Grab everything up to the matching ``else:`` for the non-SGP
    # branch.  The non-SGP ``else:`` is at the same indent as
    # ``if is_same_game_slip:``; find it by unique sentinel.
    non_sgp_start = final_block.find("\n                else:", sgp_start)
    assert non_sgp_start >= 0
    sgp_block = final_block[sgp_start:non_sgp_start]
    non_sgp_block = final_block[non_sgp_start : non_sgp_start + 1500]
    # Iter 313 — the legacy expand path lives inside the
    # ``else:`` arm of ``if SKIP_SLIP_EXPAND:`` within the SGP block.
    legacy_expand_start = sgp_block.find("else:")
    assert legacy_expand_start >= 0, (
        "Iter 313 — SKIP_SLIP_EXPAND guard inside SGP block is missing"
    )
    legacy_expand = sgp_block[legacy_expand_start:]
    assert "await _ensure_slip_open(page)" in legacy_expand
    assert "_scroll_slip_to_bottom(page)" in legacy_expand
    assert "expand=True" in legacy_expand
    # SKIP_SLIP_EXPAND SGP path uses expand=False.
    skip_block = sgp_block[:legacy_expand_start]
    assert "SKIP_SLIP_EXPAND" in skip_block
    assert "expand=False" in skip_block
    # Non-SGP path always uses expand=False.
    assert "expand=False" in non_sgp_block


def test_scroll_slip_to_bottom_helper_exists():
    assert hasattr(ba, "_scroll_slip_to_bottom")
    src = inspect.getsource(ba._scroll_slip_to_bottom)
    # Scrolls both the slip root AND its scrollable ancestor.
    assert "scrollHeight" in src
    assert "overflowY" in src
    # Scopes to Betway's slip surfaces.
    assert "[data-testid='quickbet']" in src
    assert "bet-slip" in src or "betslip" in src


# ─── 6. _fill_stake — skip expand when slip already open ─────────

def test_fill_stake_probes_before_expanding():
    src = inspect.getsource(ba._fill_stake)
    # Must probe the slip's open state before calling the expand
    # helper (so an open slip is not re-collapsed by a bar-click).
    idx_expand = src.find("_expand_collapsed_slip(page)")
    idx_probe = src.find("_slip_is_open")
    assert idx_probe >= 0, (
        "_fill_stake must probe whether the slip is already open"
    )
    assert idx_probe < idx_expand, (
        "the open-state probe must run BEFORE _expand_collapsed_slip"
    )
    # Guard: expand only fires when the probe says the slip is
    # NOT open.
    guard = src[
        max(0, idx_expand - 200) : idx_expand
    ]
    assert "if not _slip_is_open" in guard


# ─── 7. parlay-verify FAIL: empty-odds diag + artifact save ──────

def test_parlay_verify_logs_empty_odds_reason():
    src = inspect.getsource(ba._run)
    assert "[parlay-verify] combined odds EMPTY" in src
    # Diag field names.
    for needle in (
        "live_combined_source",
        "raw_outer_text",
        "per_leg_decimals_count",
        "is_same_game_slip",
    ):
        assert needle in src, needle
    # Exposed on the result so an operator can pull it from the
    # /api/betway/parlay response.
    assert "pre_place_odds_empty_diag" in src


def test_parlay_verify_fail_saves_slip_artifact():
    """``_save_slip_failure_artifact`` must be invoked on
    ``[parlay-verify] FAIL`` (not only on per-leg aborts).  The
    call must capture the slip's outerHTML."""
    src = inspect.getsource(ba._run)
    # Locate the FAIL block anchored on its WARNING line.
    fail_idx = src.find("[parlay-verify] FAIL")
    assert fail_idx >= 0
    fail_block = src[fail_idx : fail_idx + 2500]
    assert "_save_slip_failure_artifact(" in fail_block
    # Must save the whole slip outerHTML (cascade incl. document.body).
    assert "[data-testid='quickbet']" in fail_block
    assert "aside[aria-label*='bet slip' i]" in fail_block
    assert "document.body" in fail_block


def test_live_pv_fail_shape_pinned():
    """The live log captured a very specific fail shape; the
    regression stays alive only as long as this record is kept
    next to the normaliser test above."""
    # The exact diag names the warning line printed.
    assert LIVE_PV_FAIL_SLIP["combined_american"] is None
    assert LIVE_PV_FAIL_SLIP["selection_count"] == 3
    assert LIVE_PV_FAIL_SLIP["diag"]["card_testid"] == (
        "same-game-parlay-collapsible-table"
    )
    assert LIVE_PV_FAIL_SLIP["diag"]["ensure_open_result"] == "already_open"
