"""Iter 75 — BTTS drop-instead-of-flip regression.

Post-mortem of 16,401 live BTTS picks:

    prediction label                            wins/total   rate
    ─────────────────────────────────────────  ──────────   ─────
    Yes - Both Teams to Score (raw Poisson)     1895/3358    56.4%
    No - At Least One Team Fails (raw Poisson)   650/1187    54.8%
    Yes (legacy compiler)                       1576/3213    49.1%
    No  (legacy compiler)                        234/438     53.4%
    No - Both Teams Won't Score (FLIPPED)       3536/8206    43.1%   ← BROKEN

The flipped bucket accounts for 50% of all BTTS picks and consistently
loses at every confidence band:

    conf 40-49 → 47.0%
    conf 50-59 → 44.2%
    conf 60-69 → 44.2%
    conf 70-79 → 39.8%    ← *higher confidence, LOWER hit rate*

Iter 75 removes BTTS + HT BTTS from `BINARY_FLIPS` and instead DROPS
the market when calibration puts the confidence below 50%.  The raw
Poisson side (`btts_probs`) already picks the majority side, so a
sub-50% calibrated confidence means the underlying signal was near
50/50 — inverting amplifies noise, dropping is honest.
"""
import re


def test_binary_flips_no_longer_contains_btts():
    """Static analysis lock — BTTS markets must NOT appear in the
    `BINARY_FLIPS` map in server.py."""
    src = open("/app/backend/server.py").read()
    # Locate the BINARY_FLIPS block.
    m = re.search(r"BINARY_FLIPS\s*=\s*\{(.+?)\}", src, re.DOTALL)
    assert m is not None, "BINARY_FLIPS block not found"
    block = m.group(1)
    assert "Both Teams to Score (BTTS)" not in block, (
        "BTTS must not be in BINARY_FLIPS — the flipped 'No - Both Teams Won't "
        "Score' bucket had 43% win rate.  See Iter 75 post-mortem."
    )
    assert "HT BTTS" not in block, "HT BTTS must not be in BINARY_FLIPS"


def test_btts_drop_filter_present():
    """Static analysis lock — server.py must drop BTTS markets whose
    calibrated confidence is below 50%."""
    src = open("/app/backend/server.py").read()
    assert "_BTTS_DROP_MARKETS" in src
    assert '"Both Teams to Score (BTTS)"' in src
    assert '"HT BTTS"' in src


def test_calibration_excludes_historical_backfill():
    """Calibration must learn from LIVE picks only — otherwise the
    bucket-0 baseline rows (with `confidence: 0`) flood the isotonic
    curve and pull adjacent buckets toward the market base rate."""
    src = open("/app/backend/calibration.py").read()
    # The critical query in rebuild_calibration_table
    assert "\"origin\": {\"$ne\": \"historical_backfill\"}" in src or \
           '"origin": {"$ne": "historical_backfill"}' in src, (
        "calibration.rebuild_calibration_table must filter out "
        "historical_backfill docs (Iter 75)"
    )


# ── Runtime behaviour ────────────────────────────────────────────────

class _Market:
    """Duck-typed PredictionMarket for testing the drop/flip loop
    without importing the full pydantic model."""
    def __init__(self, market_type, prediction, confidence, risk_level="Low"):
        self.market_type = market_type
        self.prediction = prediction
        self.confidence = confidence
        self.risk_level = risk_level
        self.rationale = ""


def _run_flip_drop_block(markets):
    """Replicates the server.py Iter 75 flip + drop block on a list of
    markets.  Keeping it as a mini-fixture avoids importing the huge
    `server` module which brings in the whole FastAPI app."""
    BINARY_FLIPS = {
        "Over/Under 2.5": (("Over 2.5", "Under 2.5"),),
        "HT O/U 0.5": (("Over 0.5", "Under 0.5"),),
    }
    for m in markets:
        if m.confidence >= 50.0 or m.market_type not in BINARY_FLIPS:
            continue
        pred_lower = (m.prediction or "").lower()
        for a, b in BINARY_FLIPS[m.market_type]:
            if a.lower() in pred_lower:
                m.prediction = b
                break
            if b.lower() in pred_lower:
                m.prediction = a
                break
        else:
            continue
        flipped_conf = round(min(100.0 - m.confidence, 75.0), 1)
        m.confidence = max(flipped_conf, 50.0)

    _BTTS_DROP_MARKETS = {"Both Teams to Score (BTTS)", "HT BTTS"}
    markets = [
        m for m in markets
        if not (m.market_type in _BTTS_DROP_MARKETS and m.confidence < 50.0)
    ]
    return markets


def test_btts_below_50_gets_dropped_not_flipped():
    markets = [
        _Market("Both Teams to Score (BTTS)", "Yes - Both Teams to Score", 42.5),
        _Market("Over/Under 2.5", "Over 2.5", 40.0),
    ]
    out = _run_flip_drop_block(markets)
    # BTTS dropped entirely
    assert not any(m.market_type == "Both Teams to Score (BTTS)" for m in out)
    # O/U 2.5 still gets flipped (that market's calibration is trusted)
    ou = [m for m in out if m.market_type == "Over/Under 2.5"][0]
    assert ou.prediction == "Under 2.5"
    assert ou.confidence >= 50.0


def test_btts_at_or_above_50_survives():
    markets = [
        _Market("Both Teams to Score (BTTS)", "Yes - Both Teams to Score", 55.0),
        _Market("HT BTTS", "No", 60.0),
    ]
    out = _run_flip_drop_block(markets)
    labels = [m.prediction for m in out]
    assert "Yes - Both Teams to Score" in labels
    assert "No" in labels
    # Confidence untouched
    assert next(m.confidence for m in out if m.market_type == "Both Teams to Score (BTTS)") == 55.0


def test_ht_btts_below_50_gets_dropped():
    """HT BTTS is symmetric to BTTS — same drop rule applies."""
    markets = [
        _Market("HT BTTS", "No", 48.0),
    ]
    out = _run_flip_drop_block(markets)
    assert out == []


def test_other_markets_untouched_by_drop_filter():
    """Only BTTS + HT BTTS drop below 50%; every other market stays
    even if its confidence is low."""
    markets = [
        _Market("1X2 Match Result", "Home Win", 30.0),
        _Market("Correct Score", "1-1", 12.0),
        _Market("Asian Handicap", "Home -0.5", 44.0),
    ]
    out = _run_flip_drop_block(markets)
    assert len(out) == 3
