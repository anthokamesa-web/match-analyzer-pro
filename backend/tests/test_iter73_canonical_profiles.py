"""Iter 73 — Canonical prediction strings + D-fallback-3 hard-floor tightening.

Bugs found during the code audit:

  A) The profile aggregator keyed on `_norm_pred(pred)` which just
     lowercased.  Historical backfill emits short-form predictions
     ("Home or Draw", "Home") while the live prediction engine emits
     long-form ("Home Win or Draw", "Home Win") — so the 414k historical
     "Home or Draw" outcomes lived in a SEPARATE bucket from the 9k
     live "Home Win or Draw" picks.  Elite scored live picks on the
     shallow 9k corpus while ignoring the deep historical evidence.

  B) The D-fallback-3 stage runs with `require_profile=False` and
     bypassed the hard-floor check even when a real profile WAS
     available for the market.  Post-Iter-73 canonicalisation this
     leaked Championship / J1 DC picks with 66-70% historical accuracy
     through the gate.  Fix: enforce the hard floors whenever
     `profile.n > 0`, regardless of the stage's `require_profile` flag.

These tests lock both fixes so future refactors can't silently
re-introduce them.
"""
import top20_elite as te


# ── A) Canonicalisation of prediction strings ─────────────────────────

def test_canonicalise_double_chance_long_and_short_forms_merge():
    # Long form (live engine)
    assert te._norm_pred("Home Win or Draw", "Double Chance") == "home or draw"
    assert te._norm_pred("Away Win or Draw", "Double Chance") == "draw or away"
    # Short form (historical backfill)
    assert te._norm_pred("Home or Draw", "Double Chance") == "home or draw"
    assert te._norm_pred("Draw or Away", "Double Chance") == "draw or away"
    # Home or Away — the "12" bucket
    assert te._norm_pred("Home or Away", "Double Chance") == "home or away"
    assert te._norm_pred("Home Win or Away Win", "Double Chance") == "home or away"


def test_canonicalise_1x2_short_and_long_forms_merge():
    # Live: "Home Win" / Historical: "Home"
    assert te._norm_pred("Home Win", "1X2 Match Result") == "home win"
    assert te._norm_pred("Home", "1X2 Match Result") == "home win"
    assert te._norm_pred("Away Win", "1X2 Match Result") == "away win"
    assert te._norm_pred("Away", "1X2 Match Result") == "away win"
    assert te._norm_pred("Draw", "1X2 Match Result") == "draw"
    assert te._norm_pred("X", "1X2 Match Result") == "draw"


def test_canonicalise_ht_result_short_and_long_forms_merge():
    assert te._norm_pred("Home", "HT Result") == "home win"
    assert te._norm_pred("Home Win", "HT Result") == "home win"
    assert te._norm_pred("Away", "HT Result") == "away win"


def test_canonicalise_no_market_type_falls_back_to_lowercase():
    # Backwards-compatible: signature-only call still works.
    assert te._norm_pred("Home Win") == "home win"
    assert te._norm_pred("Whatever Foo") == "whatever foo"


def test_canonicalise_unknown_market_returns_lowercase():
    # Unknown market type → raw lowercase (safe default).
    assert te._norm_pred("Home Win", "SomeExoticMarket") == "home win"


# ── B) D-fallback-3 no longer bypasses hard floors when profile exists ─

def _profile(n=100, wins=70, r20_wins=None, r20_n=None, r10_wins=None, r10_n=None):
    acc = wins / n if n else 0
    return {
        "n": n, "wins": wins, "accuracy": acc,
        "recent_30_wins": r20_wins, "recent_30_n": r20_n,
        "recent_20_wins": r20_wins, "recent_20_n": r20_n,
        "recent_10_wins": r10_wins, "recent_10_n": r10_n,
        "recent_30_acc": (r20_wins / r20_n) if r20_n else None,
        "recent_20_acc": (r20_wins / r20_n) if r20_n else None,
        "recent_10_acc": (r10_wins / r10_n) if r10_n else None,
        "shrunk_acc": (wins + 0.60 * 15) / (n + 15),
        "consistency_score": 0.85, "volatility": 0.05,
    }


def _seed_cache(profiles, baselines=None):
    te._PROFILE_CACHE["data"] = profiles
    te._PROFILE_CACHE["baselines"] = baselines or {}
    te._PROFILE_CACHE["stamp"] = 9999999999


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


def test_d_fallback3_still_blocks_dc_below_hist_floor():
    """A Championship-style DC profile at 70% historical must NOT slip
    through D-fallback-3.  Pre-Iter-73 this was the exact leak that
    admitted 66-70% Championship / J1 League DC picks to the pool."""
    _seed_cache({
        (40, "Double Chance", "home or draw"): _profile(
            n=1676, wins=int(1676 * 0.70),               # 70% historical
            r20_wins=14, r20_n=20,                       # r20 = 70%
            r10_wins=7, r10_n=10,                        # r10 = 70%
        )
    }, {"Double Chance": 0.72})
    # Live pick uses long form; canonicalise to "home or draw" merges.
    markets = [_mkt(1, 40, "Double Chance", "Home Win or Draw", conf=90)]
    # D-fallback-3 stage → require_profile=False.  Pre-Iter-73 bug: this
    # would bypass the hard floor.  Post-Iter-73: still blocked because
    # profile.n > 0.
    out = te._build_candidates(
        markets, te._PROFILE_CACHE["data"], "D-fallback-3",
        min_confidence=70, min_sample=0, allow_medium_risk=True,
        require_profile=False,
    )
    assert out == [], f"70% DC profile must be blocked by hard floor (got {out})"


def test_d_fallback3_admits_when_profile_truly_missing():
    """A market with NO profile at all (new league, new market) should
    still be admitted in D-fallback-3 — that's the whole point of the
    stage.  We only tighten when a real profile exists."""
    _seed_cache({}, {"Double Chance": 0.72})           # empty profiles
    markets = [_mkt(2, 9999, "Double Chance", "Home Win or Draw", conf=90)]
    out = te._build_candidates(
        markets, te._PROFILE_CACHE["data"], "D-fallback-3",
        min_confidence=70, min_sample=0, allow_medium_risk=True,
        require_profile=False,
    )
    assert len(out) == 1, "profile-less market must still be admitted in D-fallback-3"


def test_d_fallback3_admits_when_real_profile_clears_floor():
    """Sanity check: 78% DC profile — comfortably above the 75% floor —
    is admitted even in D-fallback-3."""
    _seed_cache({
        (100, "Double Chance", "home or draw"): _profile(
            n=500, wins=int(500 * 0.78),                # 78% historical
            r20_wins=17, r20_n=20,                      # r20 = 85%
        )
    }, {"Double Chance": 0.72})
    markets = [_mkt(3, 100, "Double Chance", "Home Win or Draw", conf=90)]
    out = te._build_candidates(
        markets, te._PROFILE_CACHE["data"], "D-fallback-3",
        min_confidence=70, min_sample=0, allow_medium_risk=True,
        require_profile=False,
    )
    assert len(out) == 1, "78% DC profile should clear the floor"


def test_profile_lookup_uses_canonical_key():
    """End-to-end key harmony: a historical profile stored under the
    canonical short form ("home or draw") is looked up correctly when
    the live market uses the long form ("Home Win or Draw")."""
    # Historical bucket key (short form after canonicalisation)
    profiles = {
        (200, "Double Chance", "home or draw"): _profile(
            n=800, wins=int(800 * 0.85),                # 85% historical
            r20_wins=18, r20_n=20,
        )
    }
    _seed_cache(profiles, {"Double Chance": 0.72})
    # Live pick uses long form — canonicalise must find the historical row
    markets = [_mkt(4, 200, "Double Chance", "Home Win or Draw", conf=88)]
    out = te._build_candidates(
        markets, profiles, "A-preferred",
        min_confidence=70, min_sample=0, allow_medium_risk=False,
        require_profile=True,
    )
    assert len(out) == 1
    assert out[0]["sample_size"] == 800, "must inherit the deep 800-row historical bucket"
