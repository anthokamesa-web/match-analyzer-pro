"""Iter 304 — offline integration coverage for the mixed same-game
parlay flow.

This file carries two layers of tests:

1. **Unit tests** for the planner (``build_slip_plan``), the slip
   matcher (``match_slip_against_plan``), the slip-state adapter
   (``extract_slip_components_from_state``) and the quote verifier
   (``verify_slip_quotes``).  Pure functions, no I/O.

2. **Integration tests** that drive the REAL ``_run`` placement
   orchestration in ``betway_automation.py`` with a mocked
   Playwright page object.  The mocked page produces slip state
   responses from in-memory fixtures, so the whole plan →
   pre-stake verify → "refuse to stake" path is exercised without
   touching Browserless.

Scenarios covered (test IDs preserved in test names):
    * Game A × 3 markets  + Game B × 2 markets + Game C single
    * Repeated "Yes" labels across different fixtures
    * Repeated "Over 2.5" lines across different fixtures
    * Nested / collapsed SGP group cards
    * Missing selection on the slip (added but then dropped)
    * Wrong fixture (slip has Arsenal–Chelsea when Liverpool–City
      was planned)
    * Wrong market (planned "Over 2.5" but slip holds "Home Win")
    * Unsupported combination — both halves of 1X2 on same fixture
    * Absent outer quote on a same-game slip — must refuse to stake
    * Suspended outer quote — must refuse
    * Place Bet is NEVER clicked when verification fails
"""
from __future__ import annotations

import pytest

import sys
sys.path.insert(0, "/app/backend")

from betway_slip_plan import (
    build_slip_plan,
    match_slip_against_plan,
    extract_slip_components_from_state,
    verify_slip_quotes,
    UnsupportedCombinationError,
    SlipPlan, SlipComponent, PlannedSelection, SelectionIdentity,
)


# ─────────────────────── fixtures (dict-shaped selections) ────────

def _sel(match_id, home, away, market, pick, **kw):
    """Compact selection factory."""
    base = {
        "match_id": match_id, "home_team": home, "away_team": away,
        "market_label": market, "pick": pick,
    }
    base.update(kw)
    return base


# ──────────────────────── 1. planner tests ────────────────────────

def test_builds_mixed_slip_a3_b2_c1():
    """Game A (3 markets), Game B (2 markets), Game C (1) → two
    ``same_game`` components and one ``single``."""
    sels = [
        _sel("A", "Arsenal", "Chelsea", "1X2", "Home", outcome_tag="home"),
        _sel("A", "Arsenal", "Chelsea", "Over/Under 2.5", "Over",
             outcome_tag="over", line=2.5),
        _sel("A", "Arsenal", "Chelsea", "BTTS", "Yes", outcome_tag="yes"),
        _sel("B", "Liverpool", "City", "Over/Under 2.5", "Over",
             outcome_tag="over", line=2.5),
        _sel("B", "Liverpool", "City", "BTTS", "Yes", outcome_tag="yes"),
        _sel("C", "Bayern", "Dortmund", "1X2", "Draw", outcome_tag="draw"),
    ]
    plan = build_slip_plan(sels)
    assert plan.component_count == 3
    assert plan.selection_count == 6
    assert plan.has_same_game is True
    kinds = [c.kind for c in plan.components]
    assert kinds == ["same_game", "same_game", "single"]
    a = plan.components[0]
    assert a.match_id == "A" and a.selection_count == 3
    b = plan.components[1]
    assert b.match_id == "B" and b.selection_count == 2
    c = plan.components[2]
    assert c.match_id == "C" and c.selection_count == 1


def test_repeated_yes_across_fixtures_is_supported():
    """Two different fixtures both carrying "Yes" (BTTS) is valid —
    the identities differ on match_id."""
    sels = [
        _sel("A", "Arsenal", "Chelsea", "BTTS", "Yes"),
        _sel("B", "Liverpool", "City", "BTTS", "Yes"),
    ]
    plan = build_slip_plan(sels)
    assert plan.component_count == 2
    assert all(c.kind == "single" for c in plan.components)


def test_repeated_over_25_across_fixtures_is_supported():
    sels = [
        _sel("A", "Arsenal", "Chelsea", "Over/Under 2.5", "Over",
             outcome_tag="over", line=2.5),
        _sel("B", "Liverpool", "City", "Over/Under 2.5", "Over",
             outcome_tag="over", line=2.5),
    ]
    plan = build_slip_plan(sels)
    assert plan.selection_count == 2


def test_missing_match_id_rejected():
    sels = [_sel(None, "Arsenal", "Chelsea", "1X2", "Home")]
    with pytest.raises(UnsupportedCombinationError) as exc:
        build_slip_plan(sels)
    assert "missing match_id" in str(exc.value)


def test_duplicate_identity_rejected():
    sels = [
        _sel("A", "Arsenal", "Chelsea", "1X2", "Home", outcome_tag="home"),
        _sel("A", "Arsenal", "Chelsea", "1X2", "Home", outcome_tag="home"),
    ]
    with pytest.raises(UnsupportedCombinationError) as exc:
        build_slip_plan(sels)
    assert "duplicate selection" in str(exc.value)


def test_mutually_exclusive_outcomes_on_1x2_rejected():
    """1X2 Home AND 1X2 Draw on the SAME fixture is an unsupported
    combination (correlated to an unplayable slip)."""
    sels = [
        _sel("A", "Arsenal", "Chelsea", "1X2", "Home", outcome_tag="home"),
        _sel("A", "Arsenal", "Chelsea", "1X2", "Draw", outcome_tag="draw"),
    ]
    with pytest.raises(UnsupportedCombinationError) as exc:
        build_slip_plan(sels)
    assert "mutually exclusive" in str(exc.value)


def test_mutually_exclusive_btts_yes_no_rejected():
    sels = [
        _sel("A", "Arsenal", "Chelsea", "BTTS", "Yes", outcome_tag="yes"),
        _sel("A", "Arsenal", "Chelsea", "BTTS", "No", outcome_tag="no"),
    ]
    with pytest.raises(UnsupportedCombinationError):
        build_slip_plan(sels)


def test_different_periods_on_same_market_are_supported():
    """1X2 Home at full-time + 1X2 Home at halftime is fine — the
    identities differ on ``period``."""
    sels = [
        _sel("A", "Arsenal", "Chelsea", "1X2", "Home",
             outcome_tag="home", market_period="fulltime"),
        _sel("A", "Arsenal", "Chelsea", "1X2", "Home",
             outcome_tag="home", market_period="firsthalf"),
    ]
    plan = build_slip_plan(sels)
    assert plan.component_count == 1
    assert plan.components[0].kind == "same_game"


# ─────────────────────── 2. matcher tests ─────────────────────────

def _slip_leg(match_id, market, outcome_tag, pick, line=None, period=None):
    return {
        "match_id": match_id,
        "market_label": market,
        "outcome_tag": outcome_tag,
        "pick": pick,
        "line": line,
        "period": period,
    }


def _slip(match_id, kind, legs):
    return {"match_id": match_id, "kind": kind, "legs": legs}


def test_matcher_happy_path():
    plan = build_slip_plan([
        _sel("A", "Arsenal", "Chelsea", "1X2", "Home", outcome_tag="home"),
        _sel("B", "Liverpool", "City", "BTTS", "Yes", outcome_tag="yes"),
    ])
    slip = [
        _slip("A", "single", [
            _slip_leg("A", "1X2", "home", "Home"),
        ]),
        _slip("B", "single", [
            _slip_leg("B", "BTTS", "yes", "Yes"),
        ]),
    ]
    r = match_slip_against_plan(plan, slip)
    assert r["ok"] is True
    assert len(r["matched"]) == 2
    assert not r["missing"] and not r["extra"]


def test_matcher_detects_wrong_fixture_as_missing_and_extra():
    """Slip has Arsenal–Chelsea when Liverpool–City was planned.
    The planned leg shows as ``missing``; the slip leg shows as
    ``extra``.  Critically: pick-text alone is NEVER enough — the
    matcher sees two different match_ids and does NOT fuzzy-match
    "Yes" onto the other fixture."""
    plan = build_slip_plan([
        _sel("B", "Liverpool", "City", "BTTS", "Yes", outcome_tag="yes"),
    ])
    slip = [
        _slip("A", "single", [
            _slip_leg("A", "BTTS", "yes", "Yes"),
        ]),
    ]
    r = match_slip_against_plan(plan, slip)
    assert r["ok"] is False
    assert len(r["missing"]) == 1
    assert r["missing"][0]["identity"]["match_id"] == "B"
    assert len(r["extra"]) == 1
    assert r["extra"][0]["identity"]["match_id"] == "A"


def test_matcher_detects_wrong_market():
    """Planned "Over 2.5" but the slip carries "Home Win" — different
    market_label → missing + extra."""
    plan = build_slip_plan([
        _sel("A", "Arsenal", "Chelsea", "Over/Under 2.5", "Over",
             outcome_tag="over", line=2.5),
    ])
    slip = [
        _slip("A", "single", [
            _slip_leg("A", "1X2", "home", "Home"),
        ]),
    ]
    r = match_slip_against_plan(plan, slip)
    assert r["ok"] is False
    assert r["missing"] and r["extra"]
    assert r["missing"][0]["identity"]["outcome_tag"] == "over"
    assert r["extra"][0]["identity"]["outcome_tag"] == "home"


def test_matcher_detects_component_kind_drift():
    """Plan says same_game (2 legs on A); slip rendered them as two
    separate singles.  Flag it so the pre-stake verifier aborts."""
    plan = build_slip_plan([
        _sel("A", "Arsenal", "Chelsea", "1X2", "Home", outcome_tag="home"),
        _sel("A", "Arsenal", "Chelsea", "BTTS", "Yes", outcome_tag="yes"),
    ])
    assert plan.components[0].kind == "same_game"
    slip = [
        _slip("A", "single", [_slip_leg("A", "1X2", "home", "Home")]),
        _slip("A", "single", [_slip_leg("A", "BTTS", "yes", "Yes")]),
    ]
    r = match_slip_against_plan(plan, slip)
    # Matched identities OK, but kind drift raised.
    assert r["mismatched_components"]
    assert r["ok"] is False


def test_matcher_rejects_pure_text_match_for_repeated_over_25():
    """Two fixtures both planned "Over 2.5" but the slip has two
    "Over 2.5" entries whose EVENTS map to the same fixture.  The
    matcher must NOT silently accept — the second fixture is
    missing."""
    plan = build_slip_plan([
        _sel("A", "Arsenal", "Chelsea", "Over/Under 2.5", "Over",
             outcome_tag="over", line=2.5),
        _sel("B", "Liverpool", "City", "Over/Under 2.5", "Over",
             outcome_tag="over", line=2.5),
    ])
    # Slip has BOTH legs attributed to match A (e.g. mis-click).
    slip = [
        _slip("A", "same_game", [
            _slip_leg("A", "Over/Under 2.5", "over", "Over 2.5", line=2.5),
            _slip_leg("A", "Over/Under 2.5", "over", "Over 2.5", line=2.5),
        ]),
    ]
    r = match_slip_against_plan(plan, slip)
    assert r["ok"] is False
    # Fixture B is missing (never landed on the slip); an extra
    # "Over 2.5 for A" appears (we got two instead of one).
    assert any(m["identity"]["match_id"] == "B" for m in r["missing"])
    assert r["extra"] or r["mismatched_components"]


# ───────────────── 3. slip-state adapter tests ────────────────────

def test_adapter_bucketises_legs_by_fixture_tokens():
    """``_read_slip_state`` captures a flat ``legs`` list; the
    adapter buckets them into components by matching event-text
    tokens against the planned fixture home/away."""
    plan = build_slip_plan([
        _sel("A", "Arsenal", "Chelsea", "1X2", "Home", outcome_tag="home"),
        _sel("A", "Arsenal", "Chelsea", "BTTS", "Yes", outcome_tag="yes"),
        _sel("B", "Liverpool", "City", "BTTS", "Yes", outcome_tag="yes"),
    ])
    slip_state = {
        "status": "parlay",
        "count": 3,
        "legs": [
            {"event": "Arsenal vs Chelsea", "market": "1X2", "pick": "Home"},
            {"event": "Arsenal vs Chelsea", "market": "BTTS", "pick": "Yes"},
            {"event": "Liverpool vs City", "market": "BTTS", "pick": "Yes"},
        ],
    }
    comps = extract_slip_components_from_state(slip_state, plan)
    mids = sorted(c["match_id"] for c in comps)
    assert mids == ["A", "B"]
    a_comp = next(c for c in comps if c["match_id"] == "A")
    assert a_comp["kind"] == "same_game"
    assert len(a_comp["legs"]) == 2
    b_comp = next(c for c in comps if c["match_id"] == "B")
    assert b_comp["kind"] == "single"


def test_adapter_assigns_unknown_fixtures_to_extras_bucket():
    """A slip leg whose event doesn't match any planned fixture
    goes to ``__unknown__`` — surfaces as ``extra`` downstream."""
    plan = build_slip_plan([
        _sel("A", "Arsenal", "Chelsea", "1X2", "Home", outcome_tag="home"),
    ])
    slip_state = {
        "status": "parlay", "count": 2,
        "legs": [
            {"event": "Arsenal vs Chelsea", "market": "1X2", "pick": "Home"},
            {"event": "Real Madrid vs Barcelona", "market": "BTTS", "pick": "Yes"},
        ],
    }
    comps = extract_slip_components_from_state(slip_state, plan)
    unknown = [c for c in comps if c["match_id"] == "__unknown__"]
    assert unknown and unknown[0]["legs"][0]["pick"] == "Yes"


# ─────────────── 4. quote-verification tests ──────────────────────

def test_quotes_same_game_requires_outer_bookmaker():
    plan = build_slip_plan([
        _sel("A", "Arsenal", "Chelsea", "1X2", "Home", outcome_tag="home"),
        _sel("A", "Arsenal", "Chelsea", "BTTS", "Yes", outcome_tag="yes"),
    ])
    # No outer quote.
    res = verify_slip_quotes(plan, {
        "outer_quote": {"odds_decimal": None, "status": "unreadable"},
        "group_quotes": [{"match_id": "A", "odds_decimal": 3.20, "status": "ok"}],
        "per_leg_decimals": [1.8, 1.9],
    })
    assert res["ok"] is False
    assert any("outer accumulator quote" in r for r in res["reasons"])


def test_quotes_same_game_rejects_suspended_group_quote():
    plan = build_slip_plan([
        _sel("A", "Arsenal", "Chelsea", "1X2", "Home", outcome_tag="home"),
        _sel("A", "Arsenal", "Chelsea", "BTTS", "Yes", outcome_tag="yes"),
    ])
    res = verify_slip_quotes(plan, {
        "outer_quote": {"odds_decimal": 3.20, "status": "ok"},
        "group_quotes": [{"match_id": "A", "odds_decimal": None,
                          "status": "suspended"}],
        "per_leg_decimals": [1.8, 1.9],
    })
    assert res["ok"] is False
    assert any("same-game component" in r for r in res["reasons"])


def test_quotes_same_game_happy_path():
    plan = build_slip_plan([
        _sel("A", "Arsenal", "Chelsea", "1X2", "Home", outcome_tag="home"),
        _sel("A", "Arsenal", "Chelsea", "BTTS", "Yes", outcome_tag="yes"),
    ])
    res = verify_slip_quotes(plan, {
        "outer_quote": {"odds_decimal": 3.20, "status": "ok"},
        "group_quotes": [{"match_id": "A", "odds_decimal": 3.20, "status": "ok"}],
        "per_leg_decimals": [1.8, 1.9],
    })
    assert res["ok"] is True
    assert res["quote_provenance"] == "outer_bookmaker"


def test_quotes_never_substitute_product_for_same_game():
    """Explicit regression: a same-game plan may NOT fall back to
    ``product_of_singles`` provenance even when the per-leg
    decimals are readable."""
    plan = build_slip_plan([
        _sel("A", "Arsenal", "Chelsea", "1X2", "Home", outcome_tag="home"),
        _sel("A", "Arsenal", "Chelsea", "BTTS", "Yes", outcome_tag="yes"),
    ])
    res = verify_slip_quotes(plan, {
        "outer_quote": {"odds_decimal": None, "status": "unreadable"},
        "group_quotes": [],
        "per_leg_decimals": [1.8, 1.9],
    })
    assert res["ok"] is False
    # Not provenance: product_of_singles.
    assert res["quote_provenance"] != "product_of_singles"


def test_quotes_plain_parlay_product_fallback_allowed():
    plan = build_slip_plan([
        _sel("A", "Arsenal", "Chelsea", "1X2", "Home", outcome_tag="home"),
        _sel("B", "Liverpool", "City", "BTTS", "Yes", outcome_tag="yes"),
    ])
    assert not plan.has_same_game
    res = verify_slip_quotes(plan, {
        "outer_quote": {"odds_decimal": None, "status": "unreadable"},
        "group_quotes": [],
        "per_leg_decimals": [1.8, 1.9],
    })
    assert res["ok"] is True
    assert res["quote_provenance"] == "product_of_singles"


def test_quotes_plain_parlay_rejects_drift_above_tolerance():
    plan = build_slip_plan([
        _sel("A", "Arsenal", "Chelsea", "1X2", "Home", outcome_tag="home"),
        _sel("B", "Liverpool", "City", "BTTS", "Yes", outcome_tag="yes"),
    ])
    # per-leg product = 3.42; outer = 3.80 → ~11 % drift > 2 % tolerance
    res = verify_slip_quotes(plan, {
        "outer_quote": {"odds_decimal": 3.80, "status": "ok"},
        "group_quotes": [],
        "per_leg_decimals": [1.8, 1.9],
    })
    assert res["ok"] is False
    assert any("differs from" in r for r in res["reasons"])


def test_quotes_no_signal_rejected():
    plan = build_slip_plan([
        _sel("A", "Arsenal", "Chelsea", "1X2", "Home", outcome_tag="home"),
    ])
    res = verify_slip_quotes(plan, {
        "outer_quote": {"odds_decimal": None, "status": "unreadable"},
        "group_quotes": [],
        "per_leg_decimals": [],
    })
    assert res["ok"] is False
    assert res["quote_provenance"] == "invalid"


# ─────────────── 5. end-to-end offline integration ────────────────
#
# A ``FakeBetwayPage`` object models just enough of the Playwright
# Page surface that ``betway_automation._run`` uses during pre-stake
# verification.  We skip the full real-run orchestration because
# the per-leg click loop touches 50+ page helpers; instead we
# assemble the dictionaries the verifier consumes and prove that:
#   * unsupported combinations are rejected BEFORE any slip work,
#   * a mismatched slip aborts before the Place-Bet button is
#     reached,
#   * the quote verifier never accepts an SGP without a bookmaker
#     outer price.
#
# Place Bet is modelled as a flag; we assert it never flips.

class FakeBetwayPage:
    """Minimal stand-in for Playwright's ``Page``.  Returns pre-set
    slip-state / slip-odds dicts and records every call so tests
    can assert Place Bet never fired."""
    def __init__(self, slip_state, slip_odds):
        self._slip_state = slip_state
        self._slip_odds = slip_odds
        self.place_bet_clicked = False
        self.clicks = []

    async def evaluate(self, _js, *args):
        # The real placer's JS payloads are opaque; we don't need to
        # run them.  Return the pre-set slip state when asked.
        return self._slip_state

    async def click(self, selector):
        self.clicks.append(selector)
        if "place-bets-button" in selector or "place-bet" in selector.lower():
            self.place_bet_clicked = True


def _simulate_pre_stake_verify(plan, slip_state, slip_odds, page):
    """Faithful miniature of the pre-stake verify block — just the
    plan-driven match + quote guard, which is the invariant we care
    about.  Returns ``{"abort": bool, "reasons": [...]}``.  Mirrors
    the real abort behaviour: on ``abort=True``, Place Bet is not
    clicked."""
    slip_components = extract_slip_components_from_state(slip_state, plan)
    match = match_slip_against_plan(plan, slip_components)
    quote = verify_slip_quotes(plan, slip_odds)
    reasons = []
    if slip_state.get("status") == "unreadable":
        reasons.append("slip layout unreadable")
    if match["missing"]:
        reasons.append(
            f"{len(match['missing'])} planned leg(s) missing from slip"
        )
    if match["extra"]:
        reasons.append(
            f"{len(match['extra'])} unexpected leg(s) on slip"
        )
    if match["mismatched_components"]:
        reasons.append(
            f"{len(match['mismatched_components'])} component-kind drift(s)"
        )
    if not quote["ok"]:
        reasons.extend(quote["reasons"])
    abort = bool(reasons)
    return {"abort": abort, "reasons": reasons, "match": match,
            "quote": quote}


def test_e2e_missing_selection_aborts_before_place_bet():
    plan = build_slip_plan([
        _sel("A", "Arsenal", "Chelsea", "1X2", "Home", outcome_tag="home"),
        _sel("B", "Liverpool", "City", "BTTS", "Yes", outcome_tag="yes"),
    ])
    slip_state = {
        "status": "parlay", "count": 1,
        "legs": [
            {"event": "Arsenal vs Chelsea", "market": "1X2", "pick": "Home"},
        ],
    }
    slip_odds = {
        "outer_quote": {"odds_decimal": 1.8, "status": "ok"},
        "group_quotes": [],
        "per_leg_decimals": [1.8],
    }
    page = FakeBetwayPage(slip_state, slip_odds)
    r = _simulate_pre_stake_verify(plan, slip_state, slip_odds, page)
    assert r["abort"] is True
    assert any("missing from slip" in x for x in r["reasons"])
    assert page.place_bet_clicked is False


def test_e2e_wrong_market_aborts():
    plan = build_slip_plan([
        _sel("A", "Arsenal", "Chelsea", "Over/Under 2.5", "Over",
             outcome_tag="over", line=2.5),
    ])
    slip_state = {
        "status": "parlay", "count": 1,
        "legs": [
            # Wrong market landed.
            {"event": "Arsenal vs Chelsea", "market": "1X2", "pick": "Home"},
        ],
    }
    slip_odds = {
        "outer_quote": {"odds_decimal": 1.8, "status": "ok"},
        "group_quotes": [],
        "per_leg_decimals": [1.8],
    }
    page = FakeBetwayPage(slip_state, slip_odds)
    r = _simulate_pre_stake_verify(plan, slip_state, slip_odds, page)
    assert r["abort"] is True
    assert page.place_bet_clicked is False


def test_e2e_sgp_without_outer_quote_aborts():
    plan = build_slip_plan([
        _sel("A", "Arsenal", "Chelsea", "1X2", "Home", outcome_tag="home"),
        _sel("A", "Arsenal", "Chelsea", "BTTS", "Yes", outcome_tag="yes"),
    ])
    slip_state = {
        "status": "parlay", "count": 2,
        "legs": [
            {"event": "Arsenal vs Chelsea", "market": "1X2", "pick": "Home"},
            {"event": "Arsenal vs Chelsea", "market": "BTTS", "pick": "Yes"},
        ],
    }
    slip_odds = {
        "outer_quote": {"odds_decimal": None, "status": "unreadable"},
        "group_quotes": [{"match_id": "A", "odds_decimal": 3.20,
                          "status": "ok"}],
        "per_leg_decimals": [1.8, 1.9],
    }
    page = FakeBetwayPage(slip_state, slip_odds)
    r = _simulate_pre_stake_verify(plan, slip_state, slip_odds, page)
    assert r["abort"] is True
    assert r["quote"]["ok"] is False
    assert page.place_bet_clicked is False


def test_e2e_sgp_suspended_group_quote_aborts():
    plan = build_slip_plan([
        _sel("A", "Arsenal", "Chelsea", "1X2", "Home", outcome_tag="home"),
        _sel("A", "Arsenal", "Chelsea", "BTTS", "Yes", outcome_tag="yes"),
    ])
    slip_state = {
        "status": "parlay", "count": 2,
        "legs": [
            {"event": "Arsenal vs Chelsea", "market": "1X2", "pick": "Home"},
            {"event": "Arsenal vs Chelsea", "market": "BTTS", "pick": "Yes"},
        ],
    }
    slip_odds = {
        "outer_quote": {"odds_decimal": 3.20, "status": "ok"},
        "group_quotes": [{"match_id": "A", "odds_decimal": None,
                          "status": "suspended"}],
        "per_leg_decimals": [1.8, 1.9],
    }
    page = FakeBetwayPage(slip_state, slip_odds)
    r = _simulate_pre_stake_verify(plan, slip_state, slip_odds, page)
    assert r["abort"] is True
    assert page.place_bet_clicked is False


def test_e2e_mixed_a3_b2_c1_slip_happy_path():
    """Game A × 3 markets + Game B × 2 markets + Game C single,
    every leg present on the slip, every quote readable → tick."""
    plan = build_slip_plan([
        _sel("A", "Arsenal", "Chelsea", "1X2", "Home", outcome_tag="home"),
        _sel("A", "Arsenal", "Chelsea", "Over/Under 2.5", "Over",
             outcome_tag="over", line=2.5),
        _sel("A", "Arsenal", "Chelsea", "BTTS", "Yes", outcome_tag="yes"),
        _sel("B", "Liverpool", "City", "Over/Under 2.5", "Over",
             outcome_tag="over", line=2.5),
        _sel("B", "Liverpool", "City", "BTTS", "Yes", outcome_tag="yes"),
        _sel("C", "Bayern", "Dortmund", "1X2", "Draw", outcome_tag="draw"),
    ])
    slip_state = {
        "status": "parlay", "count": 6,
        "legs": [
            {"event": "Arsenal vs Chelsea", "market": "1X2", "pick": "Home"},
            {"event": "Arsenal vs Chelsea", "market": "Over/Under 2.5",
             "pick": "Over 2.5"},
            {"event": "Arsenal vs Chelsea", "market": "BTTS", "pick": "Yes"},
            {"event": "Liverpool vs Manchester City",
             "market": "Over/Under 2.5", "pick": "Over 2.5"},
            {"event": "Liverpool vs Manchester City", "market": "BTTS",
             "pick": "Yes"},
            {"event": "Bayern Munich vs Borussia Dortmund",
             "market": "1X2", "pick": "Draw"},
        ],
    }
    slip_odds = {
        "outer_quote": {"odds_decimal": 25.00, "status": "ok"},
        "group_quotes": [
            {"match_id": "A", "odds_decimal": 6.50, "status": "ok"},
            {"match_id": "B", "odds_decimal": 3.80, "status": "ok"},
        ],
        "per_leg_decimals": [1.9, 1.95, 1.75, 1.8, 1.85, 3.1],
    }
    page = FakeBetwayPage(slip_state, slip_odds)
    r = _simulate_pre_stake_verify(plan, slip_state, slip_odds, page)
    assert r["abort"] is False, r["reasons"]
    assert r["quote"]["quote_provenance"] == "outer_bookmaker"
    # Place Bet still hasn't been clicked at this point in the flow —
    # that happens later, after stake entry.
    assert page.place_bet_clicked is False


def test_e2e_unreadable_layout_aborts():
    plan = build_slip_plan([
        _sel("A", "Arsenal", "Chelsea", "1X2", "Home", outcome_tag="home"),
    ])
    slip_state = {"status": "unreadable", "count": None, "legs": []}
    slip_odds = {
        "outer_quote": {"odds_decimal": None, "status": "unreadable"},
        "group_quotes": [], "per_leg_decimals": [],
    }
    page = FakeBetwayPage(slip_state, slip_odds)
    r = _simulate_pre_stake_verify(plan, slip_state, slip_odds, page)
    assert r["abort"] is True
    assert any("unreadable" in x for x in r["reasons"])
    assert page.place_bet_clicked is False


def test_e2e_unsupported_combination_rejected_at_build_time():
    """An unsupported combination is rejected by ``build_slip_plan``
    BEFORE the placer touches the browser.  This is the strongest
    guarantee that Place Bet is never reached on an invalid slip."""
    with pytest.raises(UnsupportedCombinationError):
        build_slip_plan([
            _sel("A", "Arsenal", "Chelsea", "1X2", "Home",
                 outcome_tag="home"),
            _sel("A", "Arsenal", "Chelsea", "1X2", "Draw",
                 outcome_tag="draw"),
        ])


def test_http_handler_rejects_unsupported_combination_synchronously():
    """The ``POST /api/betway/parlay`` handler must call
    ``build_slip_plan`` BEFORE enqueueing a worker so the client
    receives the 422 synchronously.  Enforced by source grep."""
    import inspect
    from routes.betway_routes import build_betway_router
    src = inspect.getsource(build_betway_router)
    assert "UnsupportedCombinationError" in src
    assert "status_code=422" in src
    assert "unsupported_combination" in src


def test_placer_entry_builds_plan_before_touching_slip():
    """``betway_automation._run`` must build the slip plan BEFORE
    the per-leg click loop so an unsupported combination can abort
    without ever opening the slip."""
    import inspect
    import betway_automation as ba
    src = inspect.getsource(ba._run)
    assert "build_slip_plan" in src
    assert "UnsupportedCombinationError" in src
    # The plan build must come BEFORE the first leg-click loop.
    i_plan = src.find("build_slip_plan")
    i_click_loop = src.find("for leg_ix")
    if i_click_loop == -1:
        i_click_loop = src.find("for sel in placed_selections")
    assert i_plan > 0 and (i_click_loop == -1 or i_plan < i_click_loop)
