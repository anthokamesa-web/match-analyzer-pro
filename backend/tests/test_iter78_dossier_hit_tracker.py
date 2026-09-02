"""Iter 78 — Dossier score display + hit-tracker grading fix.

Two bugs surfaced when the user asked to see the final score on finished
matches and the hit tracker:

1) `prediction_outcomes.annotate_outcomes` read `match["home_goals"]` /
   `match["away_goals"]` as its fallback — but API-Sports docs store the
   goals under `goals_home` / `goals_away`.  Result: every finished-match
   chip ended up `pending` and the hit tracker looked empty.

2) `prediction_outcomes._judge` matched market names like `"dnb"` or
   `"btts"` — but the real stored market_type strings are
   `"Draw No Bet (DNB)"`, `"Both Teams to Score (BTTS)"`,
   `"1X2 Match Result"`, `"HT BTTS"`, etc.  None matched, so every chip
   became `void` after bug 1 was fixed.

Iter 78 makes `annotate_outcomes` try `goals_home` / `goals_away` first
and delegate to `accuracy_tracker._evaluate_prediction` (the same grader
that powers the Accuracy page) so the dossier tracker agrees with the
public track record.
"""
import prediction_outcomes as po


def _finished(hg, ag, ht_h=None, ht_a=None):
    return {
        "status": "FT",
        "goals_home": hg, "goals_away": ag,
        "ht_home": ht_h, "ht_away": ht_a,
    }


def test_finished_match_grades_dnb_home_hit():
    pred = {"markets": [{
        "market_type": "Draw No Bet (DNB)", "prediction": "Home Win (Draw Refunded)",
    }]}
    out = po.annotate_outcomes(pred, _finished(2, 0))
    assert out["tracker_status"] == "finished"
    assert out["markets"][0]["tracker"] == "hit"
    assert out["tracker_summary"]["hit"] == 1
    assert out["tracker_summary"]["pending"] == 0


def test_finished_match_grades_over_25_miss_when_two_goals():
    pred = {"markets": [{
        "market_type": "Over/Under 2.5", "prediction": "Over 2.5 Goals",
    }]}
    out = po.annotate_outcomes(pred, _finished(2, 0))
    assert out["markets"][0]["tracker"] == "miss"


def test_finished_match_grades_btts_no_hit_when_clean_sheet():
    pred = {"markets": [{
        "market_type": "Both Teams to Score (BTTS)",
        "prediction": "No - Both Teams Won't Score",
    }]}
    out = po.annotate_outcomes(pred, _finished(2, 0))
    assert out["markets"][0]["tracker"] == "hit"


def test_finished_match_grades_double_chance_home_or_draw_hit():
    pred = {"markets": [{
        "market_type": "Double Chance", "prediction": "Home Win or Draw",
    }]}
    out = po.annotate_outcomes(pred, _finished(2, 0))
    assert out["markets"][0]["tracker"] == "hit"


def test_finished_match_grades_ht_ou_05_under_miss_with_ht_score():
    pred = {"markets": [{
        "market_type": "HT O/U 0.5", "prediction": "Under 0.5",
    }]}
    out = po.annotate_outcomes(pred, _finished(2, 0, ht_h=1, ht_a=0))
    assert out["markets"][0]["tracker"] == "miss"


def test_finished_match_grades_ht_btts_no_hit_when_ht_clean_sheet():
    pred = {"markets": [{
        "market_type": "HT BTTS", "prediction": "No",
    }]}
    out = po.annotate_outcomes(pred, _finished(2, 0, ht_h=1, ht_a=0))
    assert out["markets"][0]["tracker"] == "hit"


def test_finished_match_full_dossier_grasshoppers_scenario():
    """Real user scenario: Grasshoppers 2-0 FC St. Gallen (HT 1-0).
    Six pre-match markets → 4 hits + 2 misses (67% hit rate)."""
    pred = {"markets": [
        {"market_type": "Draw No Bet (DNB)",              "prediction": "Home Win (Draw Refunded)"},
        {"market_type": "Over/Under 2.5",                 "prediction": "Over 2.5 Goals"},
        {"market_type": "Both Teams to Score (BTTS)",     "prediction": "No - Both Teams Won't Score"},
        {"market_type": "Double Chance",                  "prediction": "Home Win or Draw"},
        {"market_type": "HT O/U 0.5",                     "prediction": "Under 0.5"},
        {"market_type": "HT BTTS",                        "prediction": "No"},
    ]}
    out = po.annotate_outcomes(pred, _finished(2, 0, ht_h=1, ht_a=0))
    trackers = [m["tracker"] for m in out["markets"]]
    assert trackers == ["hit", "miss", "hit", "hit", "miss", "hit"]
    s = out["tracker_summary"]
    assert s["hit"] == 4
    assert s["miss"] == 2
    assert s["void"] == 0
    assert s["pending"] == 0


def test_live_match_still_tracks_as_live():
    """Regression — the grader shouldn't kick in for live fixtures.
    Live markets stay in the `live` bucket regardless of current score."""
    pred = {"markets": [{
        "market_type": "Draw No Bet (DNB)", "prediction": "Home Win (Draw Refunded)",
    }]}
    match = {"status": "2H", "goals_home": 1, "goals_away": 0}
    out = po.annotate_outcomes(pred, match)
    assert out["tracker_status"] == "live"
    assert out["markets"][0]["tracker"] == "live"


def test_pre_match_stays_pending():
    """No goals + NS status → chips stay pending."""
    pred = {"markets": [{
        "market_type": "1X2 Match Result", "prediction": "Home Win",
    }]}
    match = {"status": "NS", "goals_home": None, "goals_away": None}
    out = po.annotate_outcomes(pred, match)
    assert out["tracker_status"] == "pending"
    assert out["markets"][0]["tracker"] == "pending"
