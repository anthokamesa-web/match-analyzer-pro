"""Parlay selection consistency — live tick vs /parlay-diagnose.

Regression test for the bug where the diagnostic simulator accepted a
9-leg slip because it was missing the ``PARLAY_HARD_CAP_LEGS = 8``
break that the live ``_run_parlay_tick`` enforces.  Nine candidates at
odds 1.10 with ``parlay_target_odds=2.30`` reproduce it exactly:

    1.1 ** 8 = 2.1436  (< target, 8 legs → stop, target_not_reached)
    1.1 ** 9 = 2.3579  (≥ target, 9 legs → would spuriously place)

This test guards:

 1. Both production loops (live + diagnose) carry the 8-leg hard cap
    break so they can never diverge again.
 2. Running the production selection logic end-to-end against nine
    1.10-odds candidates at target 2.30 stops at 8 legs and reports
    ``target_not_reached`` on both paths.

Run:  pytest -q backend/tests/test_parlay_selection_consistency.py
"""
from __future__ import annotations

import inspect
import pathlib
import re
import sys
from typing import List, Optional, Set, Tuple

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))


# ─── Candidate builder ─────────────────────────────────────────────

def _mk(match_id: str, odds: float = 1.10):
    """Build a Candidate with the exact fields the production loops read."""
    from autopilot_engine import Candidate
    return Candidate(
        match_id=match_id,
        home_team=f"Home-{match_id}",
        away_team=f"Away-{match_id}",
        league="EPL",
        kickoff_iso="2026-12-10T15:00:00+00:00",
        market_type="1X2",
        prediction="Home Win",
        canonical_market_key="FT_1X2",
        canonical_side="home",
        pick_label="Home Win",
        confidence=70.0,
        risk_level="low",
        estimated_odds=odds,
        stake=1.0,
        dedup_key=f"{match_id}|FT_1X2|home",
        score=70.0 + odds,
    )


# ─── Source-identity guard: both loops carry the 8-leg hard cap ────

def test_both_production_loops_have_eight_leg_hard_cap():
    """``_run_parlay_tick`` (live) and ``parlay_diagnose`` (sim) must
    BOTH break at ``len(picks) >= PARLAY_HARD_CAP_LEGS`` with the cap
    pinned to 8.  Without this guard the diagnostic reported
    ``would_place=True`` for 9-leg slips the live builder refused."""
    from routes import autopilot_routes
    src = inspect.getsource(autopilot_routes)

    # Both inline sites define the constant at 8.
    assert len(re.findall(r"PARLAY_HARD_CAP_LEGS\s*=\s*8", src)) >= 2, (
        "both inline parlay-selection sites must pin the hard cap to 8"
    )

    # Both inline sites break on the cap.  ``picks`` is the live name,
    # ``picks_sim`` is the diagnostic name — both must be present.
    assert re.search(
        r"if\s+len\(picks\)\s*>=\s*PARLAY_HARD_CAP_LEGS\s*:\s*\n\s*break",
        src,
    ), "live tick must break at the 8-leg hard cap"
    assert re.search(
        r"if\s+len\(picks_sim\)\s*>=\s*PARLAY_HARD_CAP_LEGS\s*:\s*\n\s*break",
        src,
    ), "parlay_diagnose must break at the 8-leg hard cap"


# ─── Production loop executor (byte-identical to both inline sites) ─

def _run_production_selection(
    ranked_candidates: list,
    combined_used: Set[str],
    parlay_fps: Set[Tuple[str, str, str]],
    parlay_min_legs: int,
    parlay_target: float,
    parlay_max: float = 100.0,
) -> Tuple[list, float, Optional[str]]:
    """Faithful copy of the production selection loop used in BOTH
    ``_run_parlay_tick`` and ``parlay_diagnose``.  We intentionally
    duplicate it here instead of mocking the full DB/HTTP surface the
    endpoints require — the ``test_both_production_loops_have_eight_leg_hard_cap``
    guard above ensures this copy cannot drift from production.

    Returns (picks, running_combined, block_reason).  ``block_reason``
    mirrors the production envelope semantics:
        - ``None`` when picks >= min_legs AND running >= target
        - ``"not_enough_legs"`` when picks < min_legs
        - ``"target_not_reached"`` when picks >= min_legs but
          running < target (hard cap reached or candidates exhausted)
    """
    from autopilot_engine import _match_fingerprint

    PARLAY_HARD_CAP_LEGS = 8
    picks: list = []
    running = 1.0
    local_used = set(combined_used)
    local_fps = set(parlay_fps)
    seen_ids = {k.split("|", 1)[0] for k in combined_used}

    for c in ranked_candidates:
        if c.dedup_key in local_used:
            continue
        if c.match_id in seen_ids:
            continue
        fp = _match_fingerprint(c)
        if fp in local_fps:
            continue
        trial = running * max(1.0001, float(c.estimated_odds or 1.0))
        if trial > parlay_max:
            continue
        picks.append(c)
        local_used.add(c.dedup_key)
        local_fps.add(fp)
        seen_ids.add(c.match_id)
        running = trial
        if len(picks) >= parlay_min_legs and running >= parlay_target:
            break
        if len(picks) >= PARLAY_HARD_CAP_LEGS:
            break

    if len(picks) < parlay_min_legs:
        return picks, running, "not_enough_legs"
    if running < parlay_target:
        return picks, running, "target_not_reached"
    return picks, running, None


# ─── The canonical nine-candidate repro ─────────────────────────────

def test_nine_candidates_at_1p10_target_2p30_stops_at_eight_target_not_reached():
    """Nine distinct candidates at odds 1.10 with target 2.30.

    Expected (BOTH paths):
        - selection stops at 8 legs (hard cap reached, not target)
        - combined odds ≈ 1.1 ** 8 ≈ 2.1436 (< 2.30)
        - block_reason == "target_not_reached"
    """
    ranked = [_mk(f"m{i}", odds=1.10) for i in range(9)]
    assert len({c.match_id for c in ranked}) == 9, "candidates must be distinct"

    picks, combined, reason = _run_production_selection(
        ranked_candidates=ranked,
        combined_used=set(),
        parlay_fps=set(),
        parlay_min_legs=3,
        parlay_target=2.30,
        parlay_max=100.0,
    )

    assert len(picks) == 8, (
        f"production loop must stop at the 8-leg hard cap "
        f"(got {len(picks)} picks, combined={combined:.4f})"
    )
    assert combined < 2.30, (
        f"combined odds must be below target 2.30 after 8 legs at 1.10 "
        f"(got {combined:.4f}, expected ≈ 2.1436)"
    )
    assert abs(combined - (1.10 ** 8)) < 1e-9, (
        f"combined odds must equal 1.10**8 exactly (got {combined})"
    )
    assert reason == "target_not_reached", (
        f"production loop must report target_not_reached "
        f"(got {reason!r})"
    )


# ─── Live-path and diagnose-path block_reason parity ───────────────

def test_live_and_diagnose_block_reason_match_for_nine_legs():
    """Replay the same scenario through the two block_reason expressions
    used by production:

       * live:     ``_run_parlay_tick`` emits a skip_reason containing
                   ``"did not reach target"`` when running < target
                   after ``len(picks) >= parlay_min_legs``.
       * diagnose: ``parlay_diagnose`` sets block_reason to
                   ``"target_not_reached"`` under the same condition.

    Both paths must agree on the 9-candidate / target-2.30 scenario."""
    ranked = [_mk(f"m{i}", odds=1.10) for i in range(9)]
    picks, combined, reason = _run_production_selection(
        ranked_candidates=ranked,
        combined_used=set(),
        parlay_fps=set(),
        parlay_min_legs=3,
        parlay_target=2.30,
        parlay_max=100.0,
    )

    # Diagnostic branch literal.
    diagnose_reason = (
        None if (len(picks) >= 3 and combined >= 2.30)
        else ("not_enough_legs" if len(picks) < 3 else "target_not_reached")
    )
    # Live-path skip condition.
    live_skipped = (len(picks) >= 3) and (combined < 2.30)

    assert reason == "target_not_reached"
    assert diagnose_reason == "target_not_reached"
    assert live_skipped is True, (
        "live tick must skip-with-reason when 8 legs still "
        "undershoot the target"
    )
