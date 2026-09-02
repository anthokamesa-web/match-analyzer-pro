"""Iter 72 — HT market hardening regression tests.

Post-mortem of the Aug-31 → Sep-2 Top 20 Elite / x5 Elite misses:
    * 2026-08-31  MLS Next Pro     Real Monarchs vs Tacoma       HT O/U 0.5 Over  81%
    * 2026-09-01  Uganda PL        Entebbe UPPC vs UPDF          HT BTTS No       86%
    * 2026-09-02  UEFA Euro W      Gintra vs Sturm Graz W        HT BTTS No       81%

All three were:
    (a) halftime markets (HT sample is 45 min → 2× variance vs full match)
    (b) in exotic / thin-corpus leagues

Iter 72 introduces HT-specific hard floors on top of the Iter 66 general
floors.  These tests lock those floors so future refactors can't silently
reopen the gate.
"""
import asyncio

import top20_elite as te


def _profile(
    n=30, wins=27,
    r20_wins=None, r20_n=None,
    r10_wins=None, r10_n=None,
    r30_wins=None, r30_n=None,
):
    acc = wins / n if n else 0
    p = {
        "n": n, "wins": wins, "accuracy": acc,
        "recent_30_wins": r30_wins, "recent_30_n": r30_n,
        "recent_20_wins": r20_wins, "recent_20_n": r20_n,
        "recent_10_wins": r10_wins, "recent_10_n": r10_n,
        "recent_30_acc": (r30_wins / r30_n) if r30_n else None,
        "recent_20_acc": (r20_wins / r20_n) if r20_n else None,
        "recent_10_acc": (r10_wins / r10_n) if r10_n else None,
        "shrunk_acc": (wins + 0.60 * 15) / (n + 15),
        "consistency_score": 0.85,
        "volatility": 0.05,
    }
    return p


def _seed(baselines=None):
    te._PROFILE_CACHE["baselines"] = baselines or {}
    te._PROFILE_CACHE["stamp"] = 9999999999
    te._PROFILE_CACHE["data"] = {}


def _mkt(mid, league_id, market_type, prediction, conf=85, risk="Low"):
    return {
        "match_id": mid, "fixture_id": mid, "league_id": league_id,
        "league_name": f"L{league_id}", "league_country": "Test",
        "home": f"H{mid}", "away": f"A{mid}",
        "kickoff_iso": "2026-09-01T18:00:00+00:00",
        "market_type": market_type, "prediction": prediction,
        "confidence": conf, "risk_level": risk,
        "outcome": None, "rationale": "", "betway_eligible": True,
    }


# ── Miss #1 — Aug-31 MLS Next Pro HT O/U 0.5 Over ─────────────────────
def test_ht_ou05_thin_sample_rejected():
    """Exotic-league HT market with thin (n=15) profile — must be blocked."""
    _seed({"HT O/U 0.5": 0.85})
    profiles = {
        (909, "HT O/U 0.5", "over 0.5"): _profile(
            n=15, wins=13,                                # 87% but only 15 games
            r20_wins=None, r20_n=None,
            r10_wins=9, r10_n=10,
        )
    }
    markets = [_mkt(1, 909, "HT O/U 0.5", "Over 0.5", conf=81)]
    out = te._build_candidates(
        markets, profiles, "A-preferred",
        min_confidence=70, min_sample=0, allow_medium_risk=True, require_profile=True,
    )
    assert out == [], f"HT n<25 must be rejected (got {out})"


# ── Miss #2 — Sep-1 Uganda PL HT BTTS No — historical accuracy too weak ─
def test_ht_btts_weak_historical_rejected():
    """HT BTTS No with 81% historical (< HT_MIN_HISTORICAL_ACC_FLOOR 0.82)."""
    _seed({"HT BTTS": 0.78})
    profiles = {
        (585, "HT BTTS", "no"): _profile(
            n=40, wins=32,                                # 80% — below floor
            r20_wins=17, r20_n=20,                        # r20 = 85%
        )
    }
    markets = [_mkt(2, 585, "HT BTTS", "No", conf=86.1)]
    out = te._build_candidates(
        markets, profiles, "A-preferred",
        min_confidence=70, min_sample=0, allow_medium_risk=True, require_profile=True,
    )
    assert out == [], f"HT acc<82% must be rejected (got {out})"


# ── Miss #3 — Sep-2 Women's Euro HT BTTS No — no recent form signal ────
def test_ht_market_without_recent_form_rejected():
    """HT market with strong long-term stats but NO recent-form signal
    (both r10 and r20 are None) — must be blocked.  Recent form is our
    strongest defence against variance spikes in exotic leagues."""
    _seed({"HT BTTS": 0.78})
    profiles = {
        (1191, "HT BTTS", "no"): _profile(
            n=50, wins=45,                                # 90% historical
            r20_wins=None, r20_n=None,
            r10_wins=None, r10_n=None,
        )
    }
    markets = [_mkt(3, 1191, "HT BTTS", "No", conf=81.1)]
    out = te._build_candidates(
        markets, profiles, "A-preferred",
        min_confidence=70, min_sample=0, allow_medium_risk=True, require_profile=True,
    )
    assert out == [], f"HT without recent form must be rejected (got {out})"


# ── Miss #3b — Recent form must clear HT_MIN_RECENT_20_FLOOR 0.80 ──────
def test_ht_market_weak_recent_20_rejected():
    _seed({"HT BTTS": 0.78})
    profiles = {
        (1191, "HT BTTS", "no"): _profile(
            n=50, wins=45,
            r20_wins=15, r20_n=20,                        # r20 = 75% — below floor
        )
    }
    markets = [_mkt(4, 1191, "HT BTTS", "No", conf=88)]
    out = te._build_candidates(
        markets, profiles, "A-preferred",
        min_confidence=70, min_sample=0, allow_medium_risk=True, require_profile=True,
    )
    assert out == [], "HT r20<80% must be rejected"


# ── Positive control — well-corroborated HT market IS admitted ──────
def test_ht_market_deep_corpus_and_strong_recent_admitted():
    """The safeguard should NOT block clean HT markets — verify a
    top-league HT profile with big corpus + fresh recent form still
    enters the pool.  Serie D style — the exact profile that produced
    zero misses in the Sep window."""
    _seed({"HT BTTS": 0.78})
    profiles = {
        (100, "HT BTTS", "no"): _profile(
            n=1000, wins=920,                             # 92% historical, big corpus
            r20_wins=19, r20_n=20,                        # r20 = 95%
            r10_wins=10, r10_n=10,
            r30_wins=28, r30_n=30,
        )
    }
    markets = [_mkt(5, 100, "HT BTTS", "No", conf=90)]
    out = te._build_candidates(
        markets, profiles, "A-preferred",
        min_confidence=70, min_sample=0, allow_medium_risk=True, require_profile=True,
    )
    assert len(out) == 1, f"clean HT profile must be admitted (got {out})"


# ── HT market cap — max 30% of picks may be HT ──────────────────────
def test_ht_cap_enforced_in_diversifier():
    """Even if 20 HT markets pass floors, only floor(20 * 0.30) = 6
    may reach the final list.  Remaining slots go to non-HT candidates."""
    _seed({"HT BTTS": 0.78, "Double Chance": 0.85})
    # 20 HT candidates + 20 DC candidates — all Tier A quality
    candidates = []
    for i in range(20):
        candidates.append({
            "match_id": 100 + i, "market_type": "HT BTTS", "prediction": "No",
            "quality_score": 95 - i * 0.01, "confidence": 90, "tier": "A",
        })
    for i in range(20):
        candidates.append({
            "match_id": 200 + i, "market_type": "Double Chance", "prediction": "Home Win or Draw",
            "quality_score": 90 - i * 0.01, "confidence": 88, "tier": "A",
        })
    # Sort DESC by quality (HT candidates score higher so they'd dominate)
    candidates.sort(key=lambda c: -c["quality_score"])
    picked = te._diversify(candidates, target=20)
    ht_count = sum(1 for p in picked if p["market_type"] in te.HT_MARKETS)
    assert len(picked) == 20
    assert ht_count <= 6, f"expected HT count <= 6, got {ht_count}"


# ── Iter 66 floors still enforced (regression) ───────────────────────
def test_iter66_recent10_floor_still_enforced_on_non_ht():
    """Non-HT market with recent_10 = 65% — Iter 66 floor still bites."""
    _seed({"Double Chance": 0.85})
    profiles = {
        (10, "Double Chance", "home win or draw"): _profile(
            n=100, wins=88,
            r20_wins=17, r20_n=20,
            r10_wins=6, r10_n=10,                          # 60% recent-10 — below Iter66 floor
        )
    }
    markets = [_mkt(6, 10, "Double Chance", "Home Win or Draw", conf=90)]
    out = te._build_candidates(
        markets, profiles, "A-preferred",
        min_confidence=70, min_sample=0, allow_medium_risk=True, require_profile=True,
    )
    assert out == [], "Iter 66 recent-10 floor must still block cold non-HT profiles"
