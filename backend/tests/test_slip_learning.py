"""
Tests for slip_learning module (Iter 86).
Pure math verification — no DB required for is_safe_for_slip.
"""

import pytest
from slip_learning import (
    is_safe_for_slip,
    _bucket_trust,
    _signature,
    MIN_HIT_RATE,
    MIN_SAMPLE,
)


def test_bucket_trust():
    assert _bucket_trust(85) == "80+"
    assert _bucket_trust(75) == "70-79"
    assert _bucket_trust(60) == "60-69"
    assert _bucket_trust(50) == "<60"


def test_signature_matches():
    sig1 = _signature("BTTS", "Premier League", 75)
    sig2 = _signature("BTTS", "Premier League", 76)
    assert sig1 == sig2  # same trust bucket


def test_unknown_signature_passes():
    """No history → admit (innocent until proven guilty)."""
    rules = {}
    assert is_safe_for_slip(rules, "BTTS", "Premier League", 75)


def test_thin_sample_passes():
    """n < MIN_SAMPLE → admit even if hit-rate is low."""
    sig = _signature("BTTS", "Premier League", 75)
    rules = {sig: {"n": 3, "won": 0, "hit_rate": 0.0, "admit": False}}
    assert is_safe_for_slip(rules, "BTTS", "Premier League", 75)


def test_under_performer_rejected():
    sig = _signature("BTTS", "Premier League", 75)
    rules = {sig: {"n": MIN_SAMPLE + 5, "won": 1, "hit_rate": 0.10, "admit": False}}
    assert not is_safe_for_slip(rules, "BTTS", "Premier League", 75)


def test_strong_performer_admitted():
    sig = _signature("BTTS", "Premier League", 75)
    rules = {sig: {"n": MIN_SAMPLE + 5, "won": 9, "hit_rate": 0.82, "admit": True}}
    assert is_safe_for_slip(rules, "BTTS", "Premier League", 75)


def test_threshold_boundary():
    sig = _signature("DNB", "Cup", 65)
    # Exactly at threshold -> admit
    rules = {sig: {"n": MIN_SAMPLE, "won": int(MIN_SAMPLE * MIN_HIT_RATE) + 1,
                   "hit_rate": MIN_HIT_RATE, "admit": True}}
    assert is_safe_for_slip(rules, "DNB", "Cup", 65)


if __name__ == "__main__":
    pytest.main([__file__, "-v"])
