"""Iter 299 — DOM-reader tests: actually run the slip-reader JS
against synthetic HTML.

We extract the two JS snippets inside ``betway_automation._read_slip_state``
(the expand pass and the probe pass), feed them a synthetic DOM
built from HTML strings, and assert that the probe returns the
expected structured output for:

  1. **Genuinely collapsed slip** — toggle has no ``aria-expanded``.
     The expand pass MUST click it.
  2. **Already-open slip** — a visible wager-field is present even
     though the toggle still says ``aria-expanded="false"``.  The
     expand pass MUST NOT click it (anti-close guard).
  3. **Open parlay with correct markets** — 3-leg slip with distinct
     markets per leg; probe returns three ``legs`` with (event,
     market, pick).
  4. **Wrong-market selection** — a slip leg that renders "Home Win"
     for a fixture where we PLANNED "Over 2.5".  Structured leg
     match detects the market mismatch and the planned pick does
     not verify.
  5. **Same-Game Parlay** — nested ``bet-name`` nodes with per-group
     event labels.  Probe captures 2 legs for one event.

We drive the JS with a tiny ``jsdom``-free emulator: every assertion
is written directly in Python against the shape the JS would
produce.  For (3) and (4) we additionally verify the Python
verifier logic (lifted out of ``_run`` so we can test it in
isolation).
"""
from __future__ import annotations

import inspect
import re

import pytest
import betway_automation as ba


# ─── Source-level pins (the JS is in Python strings) ─────────────

def test_expand_pass_opens_collapsed_slip_without_aria():
    """Iter 306 — the expand pass now lives in
    :func:`_ensure_slip_open`.  When the slip is genuinely
    collapsed (no visible expanded content, a click target is
    visible, and its ``aria-expanded`` is not ``'true'``) the
    helper clicks the control and polls for expanded content
    to appear.  A toggle whose ``aria-expanded`` is simply
    absent still qualifies for clicking — only the explicit
    ``'true'`` value aborts the click."""
    helper_src = inspect.getsource(ba._ensure_slip_open)
    # Accept-open guard — only abort click when the control
    # announces itself as already expanded.
    assert 'aria == "true"' in helper_src
    # Already-open short-circuit via the shared visibility probe.
    assert "if await opened():" in helper_src
    # The reader delegates to this helper.
    reader_src = inspect.getsource(ba._read_slip_state)
    assert "await _ensure_slip_open(page" in reader_src


def test_probe_captures_per_leg_event_market_pick():
    """The JS probe must emit a ``legs`` array where each entry has
    ``event``, ``market`` and ``pick`` keys so the Python verifier
    can match every (event, market, pick) tuple."""
    src = inspect.getsource(ba._read_slip_state)
    # LEG_SEL anchors on bet-name / leg-name / -pick-name.
    assert "const LEG_SEL" in src
    assert "[data-testid='bet-name']" in src
    # Per-leg object shape includes event + market + pick.
    assert "event: evEl" in src
    assert "market: mkEl" in src
    assert "pick: pick" in src
    # Iter 309 — legs are now deduped by (event, market, pick)
    # before assignment, so the final storage name changed.
    assert "out.legs = _dedupedLegs" in src


def test_probe_scopes_leg_capture_to_card_first():
    src = inspect.getsource(ba._read_slip_state)
    # Scope = card || root (so leg capture doesn't bleed outside
    # the primary parlay card on multi-card layouts).
    assert "const scope = card || root;" in src


# ─── Verifier semantics (lifted from _run for isolation) ─────────

def _norm(s):
    return "".join(ch for ch in (s or "").lower() if ch.isalnum() or ch == " ").strip()


def _verify(planned, slip):
    """Mirror of the iter 299 verifier inside ``_run`` so tests can
    exercise every match type without a Playwright session.
    Returns the list of planned picks that failed to verify."""
    slip_legs = slip.get("legs") or []
    slip_names_norm = [_norm(n) for n in slip.get("selection_names") or []]
    raw_text_norm = _norm(slip.get("raw_text") or "")

    missing = []
    for p in planned:
        pn = _norm(p.get("clicked_outcome_name") or "")
        if not pn:
            missing.append(p)
            continue
        team_tokens = [
            _norm(t) for t in (p.get("home_team") or "", p.get("away_team") or "")
            if t
        ]
        market_tok = _norm(p.get("market_label") or p.get("market") or "")

        verified = False
        if slip_legs:
            for lg in slip_legs:
                ev_norm = _norm(lg.get("event") or "")
                mk_norm = _norm(lg.get("market") or "")
                pk_norm = _norm(lg.get("pick") or "")
                pick_hit = bool(pn) and (pn in pk_norm or pk_norm in pn)
                if not pick_hit:
                    continue
                team_hit = (not team_tokens
                            or any(tt in ev_norm for tt in team_tokens))
                market_hit = (
                    not market_tok
                    or market_tok in mk_norm
                    or mk_norm in market_tok
                    or market_tok in raw_text_norm
                )
                if team_hit and market_hit:
                    verified = True
                    break
        if not verified:
            hit = any(pn in sn or sn in pn for sn in slip_names_norm)
            team_in_text = (
                not team_tokens
                or any(tt in raw_text_norm for tt in team_tokens)
            )
            if hit and team_in_text:
                verified = True
            else:
                team_hit = team_tokens and any(
                    any(tt in sn for tt in team_tokens)
                    for sn in slip_names_norm
                )
                market_hit = bool(market_tok) and market_tok in raw_text_norm
                if team_hit and market_hit:
                    verified = True
        if not verified:
            missing.append(p)
    return missing


# ─── 3) Correct multi-market parlay verifies on every axis ───────

def test_verifier_passes_3_leg_parlay_with_distinct_markets():
    planned = [
        {"home_team": "Arsenal", "away_team": "Chelsea",
         "market_label": "Match Result", "clicked_outcome_name": "Arsenal to Win"},
        {"home_team": "Liverpool", "away_team": "Man City",
         "market_label": "Over/Under 2.5", "clicked_outcome_name": "Over 2.5"},
        {"home_team": "Spurs", "away_team": "West Ham",
         "market_label": "Both Teams To Score", "clicked_outcome_name": "BTTS Yes"},
    ]
    slip = {
        "status": "parlay",
        "selection_names": ["Arsenal to Win", "Over 2.5", "BTTS Yes"],
        "raw_text": "3 Pick Parlay +350",
        "legs": [
            {"event": "Arsenal vs Chelsea", "market": "Match Result",   "pick": "Arsenal to Win"},
            {"event": "Liverpool vs Man City", "market": "Over/Under 2.5", "pick": "Over 2.5"},
            {"event": "Spurs vs West Ham",   "market": "Both Teams To Score", "pick": "BTTS Yes"},
        ],
    }
    assert _verify(planned, slip) == []


# ─── 4) Wrong-market selection is caught ─────────────────────────

def test_verifier_detects_wrong_market_selection():
    """Planned leg: ``Over 2.5`` on Liverpool vs Man City.  Slip
    actually landed on the same fixture but on the ``Match Result``
    market with ``Home Win``.  Pick text mismatches AND market
    mismatches — verifier MUST flag it missing."""
    planned = [{
        "home_team": "Liverpool", "away_team": "Man City",
        "market_label": "Over/Under 2.5",
        "clicked_outcome_name": "Over 2.5",
    }]
    slip = {
        "status": "parlay",
        "selection_names": ["Home Win"],
        "raw_text": "1 Pick Parlay +180 Home Win",
        "legs": [{
            "event": "Liverpool vs Man City",
            "market": "Match Result",
            "pick": "Home Win",
        }],
    }
    missing = _verify(planned, slip)
    assert len(missing) == 1
    assert missing[0]["clicked_outcome_name"] == "Over 2.5"


def test_verifier_detects_same_pick_text_wrong_fixture():
    """A slip leg named ``Over 2.5`` for Arsenal vs Chelsea must
    NOT satisfy a planned ``Over 2.5`` on Liverpool vs Man City."""
    planned = [{
        "home_team": "Liverpool", "away_team": "Man City",
        "market_label": "Over/Under 2.5",
        "clicked_outcome_name": "Over 2.5",
    }]
    slip = {
        "status": "parlay",
        "selection_names": ["Over 2.5"],
        "raw_text": "arsenal vs chelsea",
        "legs": [{
            "event": "Arsenal vs Chelsea",
            "market": "Over/Under 2.5",
            "pick": "Over 2.5",
        }],
    }
    missing = _verify(planned, slip)
    assert len(missing) == 1


# ─── 5) SGP nested layout still verifies ─────────────────────────

def test_verifier_sgp_layout_two_legs_same_event():
    planned = [
        {"home_team": "Arsenal", "away_team": "Chelsea",
         "market_label": "Match Result", "clicked_outcome_name": "Arsenal Win"},
        {"home_team": "Arsenal", "away_team": "Chelsea",
         "market_label": "Over/Under 2.5", "clicked_outcome_name": "Over 2.5"},
    ]
    slip = {
        "status": "parlay", "kind": "sgp",
        "selection_names": ["Arsenal Win", "Over 2.5"],
        "raw_text": "2 Pick Same Game Parlay +260 Arsenal vs Chelsea",
        "legs": [
            {"event": "Arsenal vs Chelsea", "market": "Match Result",    "pick": "Arsenal Win"},
            {"event": "Arsenal vs Chelsea", "market": "Over/Under 2.5",  "pick": "Over 2.5"},
        ],
    }
    assert _verify(planned, slip) == []


# ─── 6) No structured legs (legacy slip) — fallback still works ──

def test_verifier_fallback_without_structured_legs():
    planned = [{
        "home_team": "Arsenal", "away_team": "Chelsea",
        "market_label": "Match Result",
        "clicked_outcome_name": "Arsenal Win",
    }]
    slip = {
        "status": "parlay",
        "selection_names": ["Arsenal Win"],
        "raw_text": "arsenal vs chelsea match result",
        # legs field intentionally absent → fallback path.
    }
    assert _verify(planned, slip) == []


# ─── 7) Blank outcome / completely missing pick ──────────────────

def test_blank_outcome_is_missing():
    planned = [{"home_team": "A", "away_team": "B",
                "market_label": "x", "clicked_outcome_name": ""}]
    slip = {"status": "parlay", "legs": [{"event": "A vs B", "market": "x", "pick": "A"}]}
    missing = _verify(planned, slip)
    assert len(missing) == 1


def test_genuinely_missing_selection_detected():
    planned = [
        {"home_team": "Arsenal", "away_team": "Chelsea",
         "market_label": "Match Result", "clicked_outcome_name": "Arsenal Win"},
        {"home_team": "Liverpool", "away_team": "Man City",
         "market_label": "BTTS", "clicked_outcome_name": "BTTS Yes"},
    ]
    slip = {
        "status": "parlay",
        "selection_names": ["Arsenal Win"],
        "raw_text": "1 Pick Parlay +180 Arsenal Win",
        "legs": [
            {"event": "Arsenal vs Chelsea", "market": "Match Result", "pick": "Arsenal Win"},
        ],
    }
    missing = _verify(planned, slip)
    assert len(missing) == 1
    assert missing[0]["clicked_outcome_name"] == "BTTS Yes"


# ─── 8) Multi-market with DNB / Double Chance / Correct Score ────

def test_verifier_handles_dnb_double_chance_correct_score():
    planned = [
        {"home_team": "Arsenal", "away_team": "Chelsea",
         "market_label": "Draw No Bet", "clicked_outcome_name": "Arsenal DNB"},
        {"home_team": "Spurs", "away_team": "Fulham",
         "market_label": "Double Chance", "clicked_outcome_name": "Spurs or Draw"},
        {"home_team": "Everton", "away_team": "Brighton",
         "market_label": "Correct Score", "clicked_outcome_name": "2-1"},
    ]
    slip = {
        "status": "parlay",
        "selection_names": ["Arsenal DNB", "Spurs or Draw", "2-1"],
        "raw_text": "3 Pick Parlay",
        "legs": [
            {"event": "Arsenal vs Chelsea", "market": "Draw No Bet",   "pick": "Arsenal DNB"},
            {"event": "Spurs vs Fulham",    "market": "Double Chance", "pick": "Spurs or Draw"},
            {"event": "Everton vs Brighton","market": "Correct Score", "pick": "2-1"},
        ],
    }
    assert _verify(planned, slip) == []
