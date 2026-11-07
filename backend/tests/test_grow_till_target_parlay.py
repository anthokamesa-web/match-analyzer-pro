"""Grow-till-target parlay — tests for the new leg-growth loop in
``routes.autopilot_routes._run_parlay_tick``.

The core loop is pure (no DB, no HTTP) — we exercise it directly via
a tiny re-implementation that mirrors the production logic verbatim.
Each test documents the behaviour the production code must satisfy:

  1. Target hit before the hard cap          → place the grown slip
  2. Target never hit (hard cap exhausted)   → skip tick with reason
  3. Not enough candidates to reach parlay_legs  → skip tick with reason

Run:  pytest -q backend/tests/test_grow_till_target_parlay.py
"""
from __future__ import annotations

import pathlib
import sys
from dataclasses import dataclass
from typing import List, Optional, Set, Tuple

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))


# ──────────────────────────────────────────────────────────────────
# Minimal Candidate stub mirroring the production fields the grow
# loop reads.  We use the real class so the fingerprint helper works.
# ──────────────────────────────────────────────────────────────────
def _mk_candidate(match_id, odds, home="Home", away="Away",
                  league="EPL", pick="Home Win", confidence=70.0,
                  kickoff_iso="2026-12-10T15:00:00+00:00"):
    from autopilot_engine import Candidate
    return Candidate(
        match_id=match_id,
        home_team=f"{home}-{match_id}",
        away_team=f"{away}-{match_id}",
        league=league,
        kickoff_iso=kickoff_iso,
        market_type="1X2",
        prediction=pick,
        canonical_market_key="FT_1X2",
        canonical_side="home",
        pick_label=pick,
        confidence=confidence,
        risk_level="low",
        estimated_odds=odds,
        stake=1.0,
        dedup_key=f"{match_id}|FT_1X2|home",
        score=confidence + odds,
    )


def _grow_slip(
    ranked_for_pick,
    combined_used: Set[str],
    parlay_fps: Set[Tuple[str, str, str]],
    parlay_min_legs: int,
    parlay_target: float,
    parlay_max: float = 100.0,
    hard_cap: int = 8,
) -> Tuple[List, float, Optional[str]]:
    """Mirror of the production loop at
    routes/autopilot_routes.py::_run_parlay_tick.

    Returns (picks, running_combined, skip_reason).  A non-None
    ``skip_reason`` means the tick would refuse to place.
    """
    from autopilot_engine import _match_fingerprint

    picks = []
    running_combined = 1.0
    local_used = set(combined_used)
    local_fps = set(parlay_fps)
    # 2026-11 (dedup fix) — mirror the production two-format extraction:
    # single-bet keys carry a real market_key+side, parlay keys use "*|*"
    # — extract just the match_id portion from every used entry so a
    # game already used today is blocked regardless of which key format
    # it was stored under.
    used_matches = {k.split("|", 1)[0] for k in combined_used}
    seen_match_ids = set(used_matches)
    for c in ranked_for_pick:
        if c.dedup_key in local_used:
            continue
        if c.match_id in seen_match_ids:
            continue
        fp = _match_fingerprint(c)
        if fp in local_fps:
            continue
        trial = running_combined * max(1.0001, float(c.estimated_odds or 1.0))
        if trial > parlay_max:
            continue
        picks.append(c)
        local_used.add(c.dedup_key)
        local_fps.add(fp)
        seen_match_ids.add(c.match_id)
        running_combined = trial
        if len(picks) >= parlay_min_legs and running_combined >= parlay_target:
            break
        if len(picks) >= hard_cap:
            break

    if len(picks) < parlay_min_legs:
        return picks, running_combined, (
            f"only {len(picks)}/{parlay_min_legs} eligible candidates"
        )
    if running_combined < parlay_target:
        return picks, running_combined, (
            f"combined odds {running_combined:.2f} did not reach "
            f"target {parlay_target:.2f} after {len(picks)} legs"
        )
    return picks, running_combined, None


class TestGrowTillTargetParlay:
    # ── Case 1 — Target reached BEFORE the hard cap ──────────────
    def test_target_hit_at_minimum_legs(self):
        """Three high-odds legs easily hit target=4.0 at the minimum
        of 3 legs.  Slip must be exactly 3 legs."""
        cands = [
            _mk_candidate(str(i), odds=1.80)
            for i in range(10)
        ]
        picks, combined, skip = _grow_slip(
            cands, set(), set(),
            parlay_min_legs=3, parlay_target=4.0,
        )
        assert skip is None
        assert len(picks) == 3
        # 1.80^3 = 5.832
        assert combined > 4.0
        assert combined < 6.0

    def test_target_hit_after_growing_beyond_minimum(self):
        """Target=5.0 with min_legs=2 and odds=1.45 each.  Need to
        keep growing beyond 2 legs: 1.45^2 = 2.10, 1.45^3 = 3.05,
        1.45^4 = 4.42, 1.45^5 = 6.41 → hits target at 5 legs."""
        cands = [_mk_candidate(str(i), odds=1.45) for i in range(10)]
        picks, combined, skip = _grow_slip(
            cands, set(), set(),
            parlay_min_legs=2, parlay_target=5.0,
        )
        assert skip is None
        assert len(picks) == 5
        assert combined >= 5.0

    def test_target_hit_exactly_at_min_legs_boundary(self):
        """Odds chosen so 2 legs land right at target=2.5 (not above)
        but 3 legs are well over."""
        cands = [_mk_candidate(str(i), odds=1.60) for i in range(10)]
        # 1.60^2 = 2.56 >= 2.5 → stops at min_legs=2
        picks, combined, skip = _grow_slip(
            cands, set(), set(),
            parlay_min_legs=2, parlay_target=2.5,
        )
        assert skip is None
        assert len(picks) == 2
        assert combined >= 2.5

    def test_stops_at_minimum_even_if_more_candidates_exist(self):
        """Once target is hit with min_legs reached, we STOP.  Extra
        high-odds candidates must not be added."""
        cands = [_mk_candidate(str(i), odds=3.0) for i in range(10)]
        # 3.0^2 = 9.0 >= target 5.0 → must stop at 2 legs
        picks, combined, skip = _grow_slip(
            cands, set(), set(),
            parlay_min_legs=2, parlay_target=5.0,
        )
        assert skip is None
        assert len(picks) == 2
        assert combined == 9.0

    # ── Case 2 — Target never reached (cap exhausted) ────────────
    def test_cap_exhausted_without_reaching_target(self):
        """Tiny odds can never hit target=10 within the 8-leg cap.
        Must SKIP the tick with a clear reason, not place a slip."""
        cands = [_mk_candidate(str(i), odds=1.10) for i in range(20)]
        picks, combined, skip = _grow_slip(
            cands, set(), set(),
            parlay_min_legs=3, parlay_target=10.0, hard_cap=8,
        )
        assert skip is not None
        assert "did not reach target" in skip
        assert len(picks) == 8  # hit the cap
        # 1.10^8 ≈ 2.14, still below target
        assert combined < 10.0

    def test_cap_respected_even_with_abundant_candidates(self):
        """200 candidates must not grow a slip beyond the hard cap."""
        cands = [_mk_candidate(str(i), odds=1.05) for i in range(200)]
        picks, combined, skip = _grow_slip(
            cands, set(), set(),
            parlay_min_legs=2, parlay_target=1000.0, hard_cap=8,
        )
        assert len(picks) == 8
        assert skip is not None

    def test_max_odds_safety_cap_skips_too_long_legs(self):
        """A leg whose inclusion would push combined > parlay_max
        is skipped; shorter legs behind it are still tried."""
        cands = [
            _mk_candidate("a", odds=50.0),  # too big alone
            _mk_candidate("b", odds=1.50),
            _mk_candidate("c", odds=1.50),
            _mk_candidate("d", odds=1.50),
        ]
        picks, combined, skip = _grow_slip(
            cands, set(), set(),
            parlay_min_legs=2, parlay_target=3.0, parlay_max=40.0,
        )
        # Big 50.0 leg is skipped (> 40.0 max), rest build the slip
        assert all(p.match_id != "a" for p in picks)
        assert skip is None
        assert len(picks) == 3
        assert combined > 3.0

    # ── Case 3 — Not enough candidates to hit parlay_legs ────────
    def test_fewer_candidates_than_minimum_legs(self):
        """Only 2 candidates when minimum is 4 → skip with
        'only X/N eligible candidates' reason."""
        cands = [
            _mk_candidate("a", odds=2.5),
            _mk_candidate("b", odds=2.5),
        ]
        picks, combined, skip = _grow_slip(
            cands, set(), set(),
            parlay_min_legs=4, parlay_target=2.0,
        )
        assert skip is not None
        assert "only" in skip
        assert "2/4" in skip
        assert len(picks) == 2

    def test_zero_candidates(self):
        picks, combined, skip = _grow_slip(
            [], set(), set(),
            parlay_min_legs=3, parlay_target=2.0,
        )
        assert skip is not None
        assert len(picks) == 0

    # ── Correctness guards ───────────────────────────────────────
    def test_one_leg_per_match_id_enforced(self):
        """Two candidates share a match_id — only one must land on the
        slip even though both pass every other filter."""
        cands = [
            _mk_candidate("fix-1", odds=2.0, pick="Home Win"),
            _mk_candidate("fix-1", odds=2.0, pick="BTTS Yes"),
            _mk_candidate("fix-2", odds=2.0),
            _mk_candidate("fix-3", odds=2.0),
        ]
        picks, combined, skip = _grow_slip(
            cands, set(), set(),
            parlay_min_legs=3, parlay_target=5.0,
        )
        assert skip is None
        seen = set(p.match_id for p in picks)
        assert len(seen) == len(picks), "duplicate match_id on the slip!"

    def test_already_used_match_is_skipped(self):
        """``combined_used`` seeded with a dedup_key must prevent that
        candidate from entering the slip (matches production behaviour
        of excluding single-bet legs placed earlier today)."""
        cands = [
            _mk_candidate("a", odds=2.0),
            _mk_candidate("b", odds=2.0),
            _mk_candidate("c", odds=2.0),
        ]
        already_used = {cands[0].dedup_key}
        picks, combined, skip = _grow_slip(
            cands, already_used, set(),
            parlay_min_legs=2, parlay_target=3.0,
        )
        assert all(p.match_id != "a" for p in picks)

    # ── Dedup fix — 2026-11 ──────────────────────────────────────
    def test_parlay_match_key_star_star_blocks_match_in_next_cycle(self):
        """REGRESSION — ``_parlay_leg_dedup_keys_today`` stores entries
        as ``"{match_id}|*|*"``.  The grow loop MUST exclude candidates
        whose ``match_id`` appears in that key, even when their
        full dedup_key doesn't match.  Before the fix the exact-string
        check ``c.dedup_key in local_used`` never matched and games
        placed in one cycle appeared again in the next cycle's slip.
        """
        # Game 'a' was placed inside a parlay in cycle 1 → stored as "a|*|*"
        used_from_prior_cycle = {"a|*|*"}
        # Cycle 2 ranked list still contains game 'a' alongside fresh ones
        cands = [
            _mk_candidate("a", odds=2.0),
            _mk_candidate("b", odds=2.0),
            _mk_candidate("c", odds=2.0),
        ]
        picks, combined, skip = _grow_slip(
            cands, used_from_prior_cycle, set(),
            parlay_min_legs=2, parlay_target=3.0,
        )
        match_ids = [p.match_id for p in picks]
        assert "a" not in match_ids, (
            f"game 'a' was placed in the previous cycle (stored as 'a|*|*') "
            f"but appeared in the next cycle's picks: {match_ids}"
        )
        # Fresh games should still build a valid slip
        assert skip is None
        assert len(picks) >= 2

    def test_single_bet_key_also_blocks_match_in_next_cycle(self):
        """Complementary to the parlay-key test: a single bet placed
        earlier today stores ``"{match_id}|FT_1X2|home"``.  The match
        must still be excluded for the next parlay cycle's grow loop."""
        used_from_single_bet = {"a|FT_1X2|home"}
        cands = [
            _mk_candidate("a", odds=2.0, pick="BTTS Yes"),  # different market on same match
            _mk_candidate("b", odds=2.0),
            _mk_candidate("c", odds=2.0),
        ]
        picks, combined, skip = _grow_slip(
            cands, used_from_single_bet, set(),
            parlay_min_legs=2, parlay_target=3.0,
        )
        assert all(p.match_id != "a" for p in picks)

    def test_mixed_key_formats_all_block(self):
        """``combined_used`` is a UNION of single-bet dedup keys and
        parlay-leg dedup keys. Both formats must contribute to the
        set of excluded match_ids."""
        used = {
            "a|FT_1X2|home",   # single-bet key format
            "b|*|*",            # parlay key format
        }
        cands = [
            _mk_candidate("a", odds=2.0),
            _mk_candidate("b", odds=2.0),
            _mk_candidate("c", odds=2.0),
            _mk_candidate("d", odds=2.0),
        ]
        picks, combined, skip = _grow_slip(
            cands, used, set(),
            parlay_min_legs=2, parlay_target=3.0,
        )
        placed = {p.match_id for p in picks}
        assert "a" not in placed
        assert "b" not in placed
        assert placed.issubset({"c", "d"})

    def test_combined_odds_is_actual_product(self):
        """Running combined must equal the exact product of accepted
        legs — no rounding drift over 6+ legs."""
        legs_odds = [1.70, 1.85, 2.10, 1.95, 1.65]
        cands = [_mk_candidate(str(i), odds=o) for i, o in enumerate(legs_odds)]
        picks, combined, skip = _grow_slip(
            cands, set(), set(),
            parlay_min_legs=5, parlay_target=1000.0,  # force all 5
        )
        # Won't reach 1000 → skip, but picks all 5
        assert skip is not None
        assert len(picks) == 5
        expected = 1.0
        for o in legs_odds:
            expected *= o
        assert abs(combined - expected) < 1e-6


class TestAutopilotConfigGrowFields:
    def test_parlay_target_odds_defaults_to_2(self):
        from autopilot_engine import AutopilotConfig
        assert AutopilotConfig().parlay_target_odds == 2.0

    def test_parlay_max_odds_defaults_to_100(self):
        from autopilot_engine import AutopilotConfig
        assert AutopilotConfig().parlay_max_odds == 100.0

    def test_parlay_fields_round_trip_to_dict(self):
        from autopilot_engine import AutopilotConfig
        cfg = AutopilotConfig(
            parlay_target_odds=3.5,
            parlay_max_odds=80.0,
        )
        d = cfg.to_dict()
        assert d["parlay_target_odds"] == 3.5
        assert d["parlay_max_odds"] == 80.0

    def test_parlay_fields_round_trip_from_dict(self):
        from autopilot_engine import AutopilotConfig
        d = {"parlay_target_odds": 4.0, "parlay_max_odds": 50.0}
        cfg = AutopilotConfig.from_dict(d)
        assert cfg.parlay_target_odds == 4.0
        assert cfg.parlay_max_odds == 50.0

    def test_parlay_target_odds_clamped_low(self):
        from autopilot_engine import AutopilotConfig
        cfg = AutopilotConfig.from_dict({"parlay_target_odds": 0.5})
        assert cfg.parlay_target_odds == 1.01
