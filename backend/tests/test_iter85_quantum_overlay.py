"""Iter 85 — Quantum promoted to primary via the quantum_overlay
merge. These tests exercise the pure-Python `merge_quantum_into_predictions`
so the swap logic is locked without needing a Mongo round-trip."""
from __future__ import annotations

from quantum_overlay import merge_quantum_into_predictions


ALL_QUANTUM = {  # every market routed to quantum (Iter 85 default)
    "default":                       "quantum",
    "1X2":                           "quantum",
    "Double Chance":                 "quantum",
    "Both Teams to Score (BTTS)":    "quantum",
    "Over/Under 1.5":                "quantum",
    "Over/Under 2.5":                "quantum",
    "Over/Under 3.5":                "quantum",
    "Asian Handicap":                "quantum",
    "HT BTTS":                       "quantum",
    "HT O/U 0.5":                    "quantum",
    "HT O/U 1.5":                    "quantum",
    "Goal Before 15'":               "quantum",
}


def _pred(fid=1, classic_markets=None):
    return {
        "match": {"fixture_id": fid, "id": fid, "home_team": {"name": "H"}, "away_team": {"name": "A"}, "league": {"id": 100}},
        "top_predictions": classic_markets or [],
    }


def _cm(mt, pr, conf=70.0):
    return {"market_type": mt, "prediction": pr, "confidence": conf, "risk_level": "Low"}


def _qm(mt, pr, conf=80.0):
    return {"market_type": mt, "prediction": pr, "confidence": conf, "risk_level": "Low",
            "raw_confidence": conf - 5, "rationale": "Q rationale",
            "_engine": "quantum", "_engine_version": "quantum-1.0.0"}


def test_quantum_replaces_classic_when_routing_is_quantum():
    preds = [_pred(1, [_cm("Over/Under 2.5", "Over 2.5 Goals", 65.0)])]
    q = {1: {"markets": [_qm("Over/Under 2.5", "Under 2.5 Goals", 78.0)], "meta": {"engine_version": "quantum-1.0.0"}}}
    merged, stats = merge_quantum_into_predictions(preds, q, ALL_QUANTUM)
    tp = merged[0]["top_predictions"]
    assert len(tp) == 1
    assert tp[0]["_engine"] == "quantum"
    assert tp[0]["prediction"] == "Under 2.5 Goals"
    assert tp[0]["confidence"] == 78.0
    assert tp[0]["classic_alt"]["prediction"] == "Over 2.5 Goals"
    assert stats["fixtures_merged"] == 1


def test_quantum_only_markets_are_added_to_dossier():
    """Markets classic doesn't publish (Asian Handicap, Over/Under 1.5,
    Over/Under 3.5, HT O/U 1.5, Goal Before 15') must appear in the
    merged dossier — this is the user's explicit request in Iter 85."""
    preds = [_pred(1, [_cm("1X2", "Home Win", 62.0)])]
    q = {1: {"markets": [
        _qm("1X2", "Home Win", 66.0),
        _qm("Asian Handicap", "Home +1.5", 75.0),
        _qm("Over/Under 1.5", "Over 1.5 Goals", 82.0),
        _qm("Over/Under 3.5", "Under 3.5 Goals", 74.0),
        _qm("HT O/U 1.5", "Under 1.5 HT", 79.0),
        _qm("HT O/U 0.5", "Over 0.5 HT", 71.0),
        _qm("Goal Before 15'", "No", 68.0),
    ], "meta": {"engine_version": "quantum-1.0.0"}}}
    merged, stats = merge_quantum_into_predictions(preds, q, ALL_QUANTUM)
    mts = {m["market_type"] for m in merged[0]["top_predictions"]}
    # Six user-requested markets must all be surfaced.
    for m in ["Asian Handicap", "Over/Under 1.5", "Over/Under 3.5",
              "HT O/U 1.5", "HT O/U 0.5", "Goal Before 15'"]:
        assert m in mts, f"{m} missing from merged dossier"
    # Added-count bucket must reflect the fresh additions.
    for m in ["Asian Handicap", "Over/Under 1.5", "Over/Under 3.5",
              "HT O/U 1.5", "HT O/U 0.5", "Goal Before 15'"]:
        assert m in stats["markets_added"], f"{m} not booked in markets_added"


def test_1x2_alias_merges_correctly():
    """Classic sometimes emits '1X2 Match Result' while quantum emits
    '1X2'.  The overlay must merge them via the alias map, not
    duplicate rows."""
    preds = [_pred(1, [_cm("1X2 Match Result", "Home Win", 55.0)])]
    q = {1: {"markets": [_qm("1X2", "Draw", 60.0)], "meta": {}}}
    merged, _ = merge_quantum_into_predictions(preds, q, ALL_QUANTUM)
    tp = merged[0]["top_predictions"]
    assert len(tp) == 1                          # no duplication
    assert tp[0]["market_type"] == "1X2"
    assert tp[0]["prediction"] == "Draw"
    assert tp[0]["classic_alt"]["prediction"] == "Home Win"


def test_classic_kept_when_routing_is_classic():
    routing = dict(ALL_QUANTUM)
    routing["Over/Under 2.5"] = "classic"
    preds = [_pred(1, [_cm("Over/Under 2.5", "Over 2.5 Goals", 65.0)])]
    q = {1: {"markets": [_qm("Over/Under 2.5", "Under 2.5 Goals", 90.0)], "meta": {}}}
    merged, stats = merge_quantum_into_predictions(preds, q, routing)
    tp = merged[0]["top_predictions"]
    assert tp[0]["_engine"] == "classic"
    assert tp[0]["prediction"] == "Over 2.5 Goals"
    assert stats["markets_kept_classic"].get("Over/Under 2.5") == 1


def test_best_route_picks_higher_confidence():
    routing = dict(ALL_QUANTUM)
    routing["Over/Under 2.5"] = "best"
    # Case A: quantum higher — quantum wins.
    preds = [_pred(1, [_cm("Over/Under 2.5", "Over 2.5 Goals", 60.0)])]
    q = {1: {"markets": [_qm("Over/Under 2.5", "Over 2.5 Goals", 75.0)], "meta": {}}}
    merged, _ = merge_quantum_into_predictions(preds, q, routing)
    assert merged[0]["top_predictions"][0]["_engine"] == "quantum"
    # Case B: classic higher — classic wins.
    preds = [_pred(2, [_cm("Over/Under 2.5", "Over 2.5 Goals", 90.0)])]
    q = {2: {"markets": [_qm("Over/Under 2.5", "Over 2.5 Goals", 55.0)], "meta": {}}}
    merged, _ = merge_quantum_into_predictions(preds, q, routing)
    kept = merged[0]["top_predictions"][0]
    assert kept["_engine"] == "classic"
    assert kept["quantum_alt"]["confidence"] == 55.0


def test_no_quantum_data_keeps_classic_and_stamps_engine():
    preds = [_pred(1, [_cm("Over/Under 2.5", "Over 2.5 Goals", 65.0)])]
    merged, stats = merge_quantum_into_predictions(preds, {}, ALL_QUANTUM)
    tp = merged[0]["top_predictions"]
    assert tp[0]["_engine"] == "classic"
    assert stats["fixtures_merged"] == 0
    assert stats["fixtures_touched"] == 1


def test_empty_predictions_is_a_noop():
    merged, stats = merge_quantum_into_predictions([], {}, ALL_QUANTUM)
    assert merged == []
    assert stats["fixtures_merged"] == 0


def test_classic_only_markets_survive_when_quantum_lacks_them():
    """If quantum doesn't publish a specific market, classic's version
    survives — we NEVER lose picks by overlaying."""
    preds = [_pred(1, [
        _cm("Draw No Bet (DNB)", "Home Win (Draw Refunded)", 70.0),
        _cm("1X2", "Home Win", 60.0),
    ])]
    q = {1: {"markets": [_qm("1X2", "Away Win", 65.0)], "meta": {}}}
    merged, _ = merge_quantum_into_predictions(preds, q, ALL_QUANTUM)
    tp = merged[0]["top_predictions"]
    mts = {m["market_type"] for m in tp}
    assert "Draw No Bet (DNB)" in mts              # classic-only survives
    assert "1X2" in mts                             # merged from quantum


def test_stable_ordering_classic_first_then_quantum_only():
    """Classic markets keep their dossier order; quantum-only additions
    come after."""
    preds = [_pred(1, [
        _cm("1X2", "Home Win", 60.0),
        _cm("Over/Under 2.5", "Over 2.5 Goals", 70.0),
    ])]
    q = {1: {"markets": [
        _qm("1X2", "Home Win", 66.0),
        _qm("Over/Under 2.5", "Over 2.5 Goals", 74.0),
        _qm("Asian Handicap", "Home +1.5", 78.0),
        _qm("Over/Under 1.5", "Over 1.5 Goals", 82.0),
    ], "meta": {}}}
    merged, _ = merge_quantum_into_predictions(preds, q, ALL_QUANTUM)
    mts = [m["market_type"] for m in merged[0]["top_predictions"]]
    assert mts[:2] == ["1X2", "Over/Under 2.5"]                # classic order preserved
    assert set(mts[2:]) == {"Asian Handicap", "Over/Under 1.5"}


def test_engine_overlay_meta_attached():
    preds = [_pred(1, [_cm("1X2", "Home Win", 60.0)])]
    q = {1: {"markets": [_qm("1X2", "Draw", 66.0)], "meta": {"engine_version": "quantum-1.0.0"},
            "generated_at": "2026-02-01T00:00:00+00:00"}}
    merged, _ = merge_quantum_into_predictions(preds, q, ALL_QUANTUM)
    ovr = merged[0]["_engine_overlay"]
    assert ovr["quantum_markets_count"] == 1
    assert ovr["classic_markets_count"] == 1
    assert ovr["quantum_generated_at"] == "2026-02-01T00:00:00+00:00"


def test_default_routing_applied_when_market_key_missing():
    """A market_type not explicitly listed in routing falls back to
    the `default` — with Iter 85 that's 'quantum'."""
    routing = {"default": "quantum"}                # no per-market entries
    preds = [_pred(1, [_cm("Some New Market", "Foo", 50.0)])]
    q = {1: {"markets": [_qm("Some New Market", "Bar", 80.0)], "meta": {}}}
    merged, _ = merge_quantum_into_predictions(preds, q, routing)
    assert merged[0]["top_predictions"][0]["_engine"] == "quantum"
    assert merged[0]["top_predictions"][0]["prediction"] == "Bar"


def test_missing_fixture_id_returns_prediction_unchanged():
    p = {"top_predictions": [_cm("1X2", "Home Win", 60.0)]}   # no match/fixture_id
    merged, stats = merge_quantum_into_predictions([p], {1: {"markets": []}}, ALL_QUANTUM)
    assert merged == [p]
    assert stats["fixtures_touched"] == 0
