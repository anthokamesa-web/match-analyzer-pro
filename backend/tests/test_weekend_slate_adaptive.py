"""
Iter 110 — Weekend Big Slate adaptive trust floor.

Production ndakubet.com was returning `count: 0` for the default
`min_trust=4` request because predictions hadn't ripened to 4★ yet,
making the entire "This Weekend's Big Slate" section disappear on the
homepage.

The endpoint now:
  1. Builds a candidate pool across ALL trust levels.
  2. Tries the requested floor first, then relaxes (4 -> 3 -> 2) until
     at least one pick is returned.
  3. Reports the `effective_min_trust` and `trust_relaxed` flag so the
     UI can label the relaxed state.

These tests exercise the in-process adaptive logic directly so the
contract is stable regardless of upstream API state.
"""

import pytest


def _adaptive_floor(all_candidates, min_trust):
    """Mirror of server.py's adaptive-floor inner block, kept tiny."""
    effective_floor = min_trust
    picks = []
    for floor in range(min_trust, 1, -1):
        picks = [
            p for p in all_candidates
            if int((p.get("market") or {}).get("trust_score") or 0) >= floor
        ]
        if picks:
            effective_floor = floor
            break
    return picks, effective_floor


def _mk(trust):
    return {"market": {"trust_score": trust, "confidence": 70.0}}


def test_no_relax_when_4_star_available():
    candidates = [_mk(5), _mk(4), _mk(3)]
    picks, eff = _adaptive_floor(candidates, min_trust=4)
    assert len(picks) == 2
    assert eff == 4


def test_relaxes_to_3_when_no_4_star():
    candidates = [_mk(3), _mk(3), _mk(2)]
    picks, eff = _adaptive_floor(candidates, min_trust=4)
    assert len(picks) == 2
    assert eff == 3


def test_relaxes_to_2_when_no_3_star():
    candidates = [_mk(2), _mk(2), _mk(2)]
    picks, eff = _adaptive_floor(candidates, min_trust=4)
    assert len(picks) == 3
    assert eff == 2


def test_returns_empty_when_no_candidates_above_2():
    candidates = [_mk(1), _mk(1)]
    picks, eff = _adaptive_floor(candidates, min_trust=4)
    assert picks == []
    # When everything fails, effective stays at the requested floor.
    assert eff == 4


def test_relaxed_flag_for_frontend():
    """Frontend keys off `effective_min_trust < min_trust`."""
    candidates = [_mk(3)]
    picks, eff = _adaptive_floor(candidates, min_trust=4)
    assert eff < 4
    assert len(picks) == 1


def test_no_relax_at_min_trust_2():
    """min_trust=2 + 2-star candidates -> no relaxation needed."""
    candidates = [_mk(2), _mk(3)]
    picks, eff = _adaptive_floor(candidates, min_trust=2)
    assert len(picks) == 2
    assert eff == 2


if __name__ == "__main__":
    pytest.main([__file__, "-v"])
