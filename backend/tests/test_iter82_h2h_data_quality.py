"""Iter 82 — Data-quality H2H component reads all known aliases.

Bug reported by user: a Stuttgart vs Köln fixture with a clearly-shown
"Last 10 meetings: 6W-2D-2W" in the dossier was still reporting
Data-Quality H2H = 0%.

Root cause: `compute_data_quality` only looked at
`payload["h2h"]["features"]["h2h_total_matches"]` (the Iter-55 shape
from `compute_h2h_features`).  The legacy `analyze_h2h_deep` path used
by the live predictions endpoint surfaces `meetings_played` at the top
level of the h2h dict instead — so the reader saw 0 and the deficient
list flagged h2h even when 10 meetings existed.

Iter 82 accepts any of these alias keys as the H2H sample count:
    h2h.features.h2h_total_matches   (Iter 55 canonical)
    h2h.h2h_features.h2h_total_matches (older Iter 55 alias)
    h2h.meetings_played              (analyze_h2h_deep — legacy)
    h2h.total_matches                (older summary shape)
    h2h.matches_played               (calculate_h2h_stats default)
"""
from algo_hardening import compute_data_quality


def _mk_payload(h2h_dict, form_n=5, xg=True, odds=True):
    return {
        "h2h": h2h_dict,
        "scope_form": {
            "home_domestic": {"matches": form_n},
            "away_domestic": {"matches": form_n},
            "scope_ready": True,
        },
        "performance_form": {"xg_available": 1 if xg else 0},
        "market_odds": {"1": 2.0, "X": 3.2, "2": 3.6} if odds else None,
    }


def test_h2h_iter55_features_shape_scored_correctly():
    p = _mk_payload({"features": {"h2h_total_matches": 10}})
    dq = compute_data_quality(p)
    assert dq["components"]["h2h"] == 1.0
    assert "h2h" not in dq["deficient"]


def test_h2h_legacy_features_shape_scored_correctly():
    p = _mk_payload({"h2h_features": {"h2h_total_matches": 10}})
    dq = compute_data_quality(p)
    assert dq["components"]["h2h"] == 1.0


def test_h2h_analyze_deep_meetings_played_key_scored_correctly():
    """This is the exact shape the /api/predictions endpoint returned
    for the Stuttgart-vs-Köln screenshot the user reported."""
    p = _mk_payload({
        "meetings_played": 10,
        "home_wins": 6, "draws": 2, "away_wins": 2,
        "avg_goals_per_game": 2.7, "btts_percentage": 70,
    })
    dq = compute_data_quality(p)
    assert dq["components"]["h2h"] == 1.0
    assert "h2h" not in dq["deficient"], f"h2h should not be deficient (got {dq['deficient']})"


def test_h2h_total_matches_alias():
    p = _mk_payload({"total_matches": 5})
    dq = compute_data_quality(p)
    assert dq["components"]["h2h"] == 0.7   # 3 <= n < 8


def test_h2h_matches_played_alias():
    p = _mk_payload({"matches_played": 4})
    dq = compute_data_quality(p)
    assert dq["components"]["h2h"] == 0.7


def test_h2h_thin_sample_returns_partial_credit():
    p = _mk_payload({"meetings_played": 1})
    dq = compute_data_quality(p)
    assert dq["components"]["h2h"] == 0.4


def test_h2h_zero_still_scores_zero():
    p = _mk_payload({"meetings_played": 0})
    dq = compute_data_quality(p)
    assert dq["components"]["h2h"] == 0.0
    assert "h2h" in dq["deficient"]


def test_h2h_missing_dict_scores_zero():
    p = _mk_payload({})
    dq = compute_data_quality(p)
    assert dq["components"]["h2h"] == 0.0


def test_reported_stuttgart_koln_scenario_ends_deficient_list_correctly():
    """End-to-end reproduction of the user-reported bug.  Payload has
    10 meetings + full form data.  h2h must NOT appear in deficient."""
    p = _mk_payload({"meetings_played": 10, "home_wins": 6, "draws": 2, "away_wins": 2})
    dq = compute_data_quality(p)
    assert dq["components"]["h2h"] == 1.0
    assert "h2h" not in dq["deficient"]
    # Score should climb since h2h now contributes its full 0.20 weight.
    # With form_n=5 (0.7 credit) + neutral lineup (0.5), max achievable is 0.86.
    assert dq["score"] >= 0.85
