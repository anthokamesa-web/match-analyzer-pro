"""Iter 63 — Top 20 Elite selector unit tests."""
import pytest

from top20_elite import _classify_tier, _quality_score, _detect_contradictions


def _profile(n=30, wins=27, r20_wins=20, r20_n=20, r10_wins=10, r10_n=10):
    acc = wins / n if n else 0
    r20 = r20_wins / r20_n if r20_n else None
    r10 = r10_wins / r10_n if r10_n else None
    return {
        "n": n, "wins": wins, "accuracy": acc,
        "recent_20_wins": r20_wins, "recent_20_n": r20_n, "recent_20_acc": r20,
        "recent_10_wins": r10_wins, "recent_10_n": r10_n, "recent_10_acc": r10,
        "shrunk_acc": (wins + 0.60*15) / (n + 15),
    }


# ── Tier classification ────────────────────────────────────────────────────
def test_tier_elite_needs_all_bars():
    p = _profile(n=25, wins=24, r20_wins=19, r20_n=20)  # 96% acc, 95% recent
    assert _classify_tier(p, confidence=90, risk="Low") == "ELITE"
    # Same profile but Medium risk → drops to VERY_STRONG
    assert _classify_tier(p, confidence=90, risk="Medium") == "VERY_STRONG"
    # Confidence too low → drops out entirely (still ≥85 so VERY_STRONG survives)
    assert _classify_tier(p, confidence=84, risk="Low") is None


def test_tier_recency_downgrade():
    # 92% historical but recent 20 collapsed to 60%
    p = _profile(n=25, wins=23, r20_wins=12, r20_n=20)
    tier = _classify_tier(p, confidence=90, risk="Low")
    # Rule §5 — recency < 0.85 blocks ELITE. VERY_STRONG requires ≥0.80 so also blocked.
    # STRONG requires n≥30 which we don't have → None.
    assert tier is None


def test_exceptional_recent_smaller_sample():
    """Rule §3 exceptional path: n≥10, acc≥90%, conf≥90, Low risk, recent≥85%."""
    p = _profile(n=10, wins=9, r20_wins=9, r20_n=10, r10_wins=9, r10_n=10)
    p["accuracy"] = 0.90
    p["recent_20_acc"] = 0.90
    assert _classify_tier(p, confidence=91, risk="Low") == "VERY_STRONG"


def test_tier_none_when_sample_too_small():
    p = _profile(n=5, wins=5, r20_wins=5, r20_n=5, r10_wins=5, r10_n=5)
    p["recent_20_acc"] = None
    p["recent_10_acc"] = None
    assert _classify_tier(p, confidence=95, risk="Low") is None


# ── Contradictions ─────────────────────────────────────────────────────────
def test_contradiction_recent_slump():
    p = _profile(n=40, wins=36, r20_wins=12, r20_n=20)  # 90% hist, 60% recent
    issues = _detect_contradictions(p, {"risk_level": "Low"})
    assert any("Recent 20" in i for i in issues)


def test_contradiction_thin_sample():
    p = _profile(n=6, wins=6, r20_wins=6, r20_n=6, r10_wins=6, r10_n=6)
    p["recent_20_acc"] = 1.0
    p["recent_10_acc"] = 1.0
    issues = _detect_contradictions(p, {"risk_level": "Low"})
    assert any("Insufficient sample" in i for i in issues)


def test_contradiction_high_risk_flag():
    p = _profile()
    issues = _detect_contradictions(p, {"risk_level": "High"})
    assert any("High-risk flag" in i for i in issues)


# ── Quality score ──────────────────────────────────────────────────────────
def test_quality_score_bounds():
    p = _profile()
    q = _quality_score(p, confidence=90, risk="Low")
    assert 0 <= q <= 100


def test_quality_score_favours_large_sample():
    small = _profile(n=15, wins=14)
    big   = _profile(n=200, wins=180)  # slightly lower rate, huge sample
    q_small = _quality_score(small, confidence=88, risk="Low")
    q_big   = _quality_score(big,   confidence=88, risk="Low")
    # 90% × 200 sample should still beat 93% × 15 sample thanks to shrinkage
    assert q_big > q_small


def test_quality_score_low_risk_beats_medium():
    p = _profile()
    q_low = _quality_score(p, confidence=88, risk="Low")
    q_med = _quality_score(p, confidence=88, risk="Medium")
    assert q_low > q_med
