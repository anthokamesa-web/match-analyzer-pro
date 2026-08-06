"""
Iter 110 — Adaptive confidence floor for HT BTTS Acca + Big Leagues Premium fallback.

Both surfaces previously hard-filtered candidates and could go empty on
production cold-cache (predictions hadn't ripened above 70% / no fresh
top15 entries).  These tests pin the relaxation logic directly so the
contract is stable across refactors.
"""

import pytest


def _adaptive_conf_floor(raw_candidates, requested=70.0, absolute=55.0, step=5.0):
    """Mirror of server.py's HT BTTS adaptive-floor inner block."""
    candidates = []
    effective = requested
    floor = requested
    while floor >= absolute:
        candidates = [c for c in raw_candidates if c["confidence"] >= floor]
        if candidates:
            effective = floor
            break
        floor -= step
    return candidates, effective


def _mk(conf):
    return {"confidence": conf}


def test_no_relax_when_above_70():
    out, eff = _adaptive_conf_floor([_mk(72), _mk(80)])
    assert len(out) == 2
    assert eff == 70.0


def test_relax_to_65_when_no_70():
    out, eff = _adaptive_conf_floor([_mk(67), _mk(66)])
    assert len(out) == 2
    assert eff == 65.0


def test_relax_to_60_when_no_65():
    out, eff = _adaptive_conf_floor([_mk(62), _mk(60)])
    assert len(out) == 2
    assert eff == 60.0


def test_relax_to_55_when_no_60():
    out, eff = _adaptive_conf_floor([_mk(55), _mk(57)])
    assert len(out) == 2
    assert eff == 55.0


def test_empty_when_all_below_55():
    out, eff = _adaptive_conf_floor([_mk(50), _mk(54)])
    assert out == []
    # Nothing matched — effective stays at the originally requested floor.
    assert eff == 70.0


def test_picks_at_exactly_70_dont_trigger_relax():
    out, eff = _adaptive_conf_floor([_mk(70.0)])
    assert len(out) == 1
    assert eff == 70.0


if __name__ == "__main__":
    pytest.main([__file__, "-v"])
