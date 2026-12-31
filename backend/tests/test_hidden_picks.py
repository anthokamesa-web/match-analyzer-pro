"""Platform-wide hidden picks: HT Under 0.5, HT BTTS Yes, FT Under 2.5."""
import sys

sys.path.insert(0, "/app/backend")

import hidden_picks as hp  # noqa: E402


def setup_function():
    hp._state["hidden"] = set(hp.PICKS)


HIDDEN = [
    ("HT O/U 0.5", "Under 0.5"), ("HT Over/Under 0.5", "Under 0.5"), ("HT O/U 0.5", "Under 0.5 HT"),
    ("First Half Goals", "Under 0.5"), ("HT Under 0.5", ""),
    ("HT BTTS", "Yes"), ("HT BTTS Yes", ""),
    ("Over/Under 2.5", "Under 2.5"), ("Over/Under 2.5", "Under 2.5 Goals"),
    ("Over/Under 2.5 Goals", "Under"), ("Under 2.5 Goals", ""),
]
SHOWN = [
    ("HT O/U 0.5", "Over 0.5"), ("HT BTTS", "No"), ("Over/Under 2.5", "Over 2.5"), ("Over/Under 2.5", ""),
    ("Both Teams to Score (BTTS)", "Yes"), ("BTTS", "Yes"), ("Over/Under 0.5", "Under 0.5"),
    ("Over/Under 1.5", "Under 1.5"), ("HT Over/Under 1.5", "Under 1.5"), ("Cards", "Under 2.5 (μ 2.59)"),
    ("Total Corners", "Under 2.5"), ("2nd Half Over/Under 0.5", "Under 0.5"),
    ("Home Team Over/Under 2.5", "Under 2.5"),
]


def test_only_the_three_picks_are_hidden():
    assert all(hp.is_hidden(m, p) for m, p in HIDDEN)
    assert not any(hp.is_hidden(m, p) for m, p in SHOWN)


def test_switching_one_back_on_shows_it():
    hp._state["hidden"] = {"ht_btts_yes", "ht_under_05"}
    assert not hp.is_hidden("Over/Under 2.5", "Under 2.5")
    assert hp.is_hidden("HT BTTS", "Yes")


def test_scrub_removes_hidden_picks_but_keeps_bet_records():
    payload = {
        "markets": [{"market_type": "HT BTTS", "prediction": "Yes"},
                    {"market_type": "HT BTTS", "prediction": "No"}],
        "ht_over_under": {"market_type": "HT O/U 0.5", "prediction": "Under 0.5"},
        "by_market": {"HT BTTS Yes": {"total": 5}, "HT BTTS No": {"total": 4}},
        "legacy": {"Over/Under 2.5": {"prediction": "Under 2.5"}},
        "probabilities": {"Under 2.5": 0.6},
        "bets": [{"stake": 10, "legs": [{"market_label": "Over/Under 2.5", "pick": "Under 2.5"}]}],
    }
    out = hp.scrub(payload)
    assert out["markets"] == [{"market_type": "HT BTTS", "prediction": "No"}]
    assert "ht_over_under" not in out
    assert list(out["by_market"]) == ["HT BTTS No"]
    assert out["legacy"] == {}
    assert out["probabilities"] == {"Under 2.5": 0.6}
    assert out["bets"][0]["legs"][0]["pick"] == "Under 2.5"


def test_mongo_filter_covers_each_hidden_pick():
    f = hp.mongo_row_filter()
    assert len(f["$nor"]) == 3
    hp._state["hidden"] = set()
    assert hp.mongo_row_filter() == {}


def test_engines_drop_hidden_candidates():
    from autopilot_engine import rank_candidates  # noqa: F401  (import check)
    from parlay_engine import _validate_leg, ParlayLeg
    from auto_bet_engine import AutoBetConfig
    leg = ParlayLeg(match_id="1", home_team="A", away_team="B", league=None,
                    market_label="Over/Under 2.5", pick="Under 2.5", odds=1.8,
                    quantum_confidence=90, event_match_confidence=1)
    v = _validate_leg(leg, AutoBetConfig(), 50)
    assert not v.ok and any("switched off" in r for r in v.reasons)


def test_gold_extractors_never_swap_sides():
    from gold_daily_picks import _extract_ht_btts_pick, _extract_ht_pick
    assert _extract_ht_btts_pick({"markets": {"half_time_btts": {"yes": 0.6, "no": 0.4}}}) is None
    pick = _extract_ht_pick({"markets": {"first_half_goals": {"over_0_5": 0.2, "over_1_5": 0.1}}})
    assert pick == ("HT Over/Under 1.5", "Under 1.5", 90.0)


def test_scrub_calibration_rows_with_side_in_label():
    payload = {
        "rows": [{"market_type": "HT BTTS - Yes", "n": 3}, {"market_type": "HT BTTS - No", "n": 4},
                 {"market_type": "Over/Under 2.5 - Under", "n": 5}, {"market_type": "Over/Under 2.5 - Over", "n": 6},
                 {"market_label": "Over/Under 2.5", "pick": "Under 2.5", "stake": 5}],
        "by_market": {"HT O/U 0.5 - Under": [1, 2], "HT O/U 0.5 - Over": [3]},
    }
    out = hp.scrub(payload)
    assert [r.get("market_type") or r.get("market_label") for r in out["rows"]] == [
        "HT BTTS - No", "Over/Under 2.5 - Over", "Over/Under 2.5"]
    assert list(out["by_market"]) == ["HT O/U 0.5 - Over"]
