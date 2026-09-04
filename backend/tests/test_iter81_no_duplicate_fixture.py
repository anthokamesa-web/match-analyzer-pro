"""Iter 81 — Top 20 Elite (NEW) enforces STRICT 1-market-per-fixture.

User rule:
    "For Top 20 Elite (NEW) you can not pick two markets on the same game."

Before Iter 81 the diversifier ran a tight 1-per-fixture pass first,
then relaxed to 2-per-fixture to fill slots when the qualifying pool
was short.  This regression removes the fallback so the list will
return fewer than 20 picks rather than double up on any fixture.
"""
import top20_elite as te


def _cand(match_id, market_type, prediction, score=90.0, confidence=88.0):
    return {
        "match_id": match_id, "fixture_id": match_id,
        "market_type": market_type, "prediction": prediction,
        "quality_score": score, "confidence": confidence,
        "tier": "A",
    }


def test_diversifier_never_returns_two_markets_for_same_fixture():
    """Even when a fixture generates 5 elite-scoring markets, only its
    strongest survives — the remaining 4 slots must come from other
    fixtures or the list returns short."""
    cands = [
        _cand("f1", "Double Chance", "Home Win or Draw", 95.0),
        _cand("f1", "1X2 Match Result", "Home Win", 94.0),
        _cand("f1", "HT BTTS", "No", 93.0),
        _cand("f1", "Over/Under 2.5", "Over 2.5", 92.0),
        _cand("f1", "Draw No Bet (DNB)", "Home Win (Draw Refunded)", 91.0),
    ]
    out = te._diversify(cands, target=20)
    assert len(out) == 1
    fids = [p["match_id"] for p in out]
    assert fids == ["f1"]


def test_diversifier_returns_fewer_than_target_rather_than_dup():
    """If only 5 unique fixtures qualify, the diversifier returns 5 —
    NOT 20 with duplicates."""
    cands = []
    for i in range(5):
        # Each fixture emits 4 candidate markets
        for mt, pred in [
            ("Double Chance", "Home Win or Draw"),
            ("1X2 Match Result", "Home Win"),
            ("Over/Under 2.5", "Over 2.5"),
            ("Draw No Bet (DNB)", "Home Win (Draw Refunded)"),
        ]:
            cands.append(_cand(f"f{i}", mt, pred, score=95.0 - i * 0.1))
    out = te._diversify(cands, target=20)
    assert len(out) == 5
    seen_fids = set(p["match_id"] for p in out)
    assert len(seen_fids) == 5


def test_diversifier_picks_highest_score_when_multiple_from_same_fixture():
    """When a fixture has multiple candidates, the strongest by
    quality_score wins the slot (candidates arrive pre-sorted)."""
    cands = [
        _cand("f1", "HT BTTS", "No", 97.0),
        _cand("f1", "Double Chance", "Home Win or Draw", 95.0),
        _cand("f1", "1X2 Match Result", "Home Win", 93.0),
    ]
    out = te._diversify(cands, target=20)
    assert len(out) == 1
    # HT BTTS (highest score) wins
    assert out[0]["market_type"] == "HT BTTS"


def test_diversifier_20_from_20_unique_fixtures():
    """20 unique fixtures each with one strong candidate → target hit."""
    cands = [_cand(f"f{i}", "Double Chance", "Home Win or Draw", score=95.0 - i * 0.1) for i in range(25)]
    out = te._diversify(cands, target=20)
    assert len(out) == 20
    fids = [p["match_id"] for p in out]
    assert len(set(fids)) == 20        # every pick a different fixture


def test_ht_cap_still_applied_alongside_1_per_fixture():
    """Iter 72 HT cap remains active — max 30% of 20 = 6 HT picks."""
    cands = []
    for i in range(15):
        cands.append(_cand(f"ht{i}", "HT BTTS", "No", score=98.0 - i * 0.01))
    for i in range(15):
        cands.append(_cand(f"dc{i}", "Double Chance", "Home Win or Draw", score=90.0 - i * 0.01))
    cands.sort(key=lambda c: -c["quality_score"])
    out = te._diversify(cands, target=20)
    ht_count = sum(1 for p in out if p["market_type"] in te.HT_MARKETS)
    assert ht_count <= 6
    # No fixture picked twice
    fids = [p["match_id"] for p in out]
    assert len(fids) == len(set(fids))
