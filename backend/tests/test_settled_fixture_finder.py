"""Tests for the Iter 203f settled-fixture finder (FT match resolution)."""
import sys, os
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


def test_find_settled_fixture_returns_ft_score_and_ht_score(monkeypatch):
    """When the match is FT, return a prediction-shaped dict with the
    final and half-time scores populated."""
    import settled_fixture_finder as sff
    fake_fx = [{
        "fixture": {"id": 1548329, "status": {"short": "FT", "elapsed": 90}},
        "teams": {"home": {"name": "Wydad AC"}, "away": {"name": "Olympique Safi"}},
        "score": {"halftime": {"home": 0, "away": 0},
                  "fulltime": {"home": 1, "away": 0}},
        "goals": {"home": 1, "away": 0},
    }]
    monkeypatch.setattr(sff, "_fetch_fixtures_for_date", lambda _d: fake_fx)
    res = sff.find_settled_fixture("Wydad Casablanca", "Olympic Safi")
    assert res is not None
    assert res["settled"] is True
    assert res["status"] == "FT"
    assert res["score"] == {"home": 1, "away": 0}
    assert res["ht_score"] == {"home": 0, "away": 0}
    assert res["ft_score_prediction"]["any_more_goals"]["expected_remaining_goals"] == 0.0
    # Home win → 100% home_win bucket.
    assert res["ft_score_prediction"]["outcome_probabilities"]["home_win_pct"] == 100


def test_find_settled_fixture_swaps_when_sides_reversed(monkeypatch):
    """If API-Sports lists the match in reversed order vs the slip, the
    finder must swap both ft_score and ht_score back to slip orientation."""
    import settled_fixture_finder as sff
    fake_fx = [{
        "fixture": {"id": 999, "status": {"short": "FT", "elapsed": 90}},
        # Slip says "Niger vs Mauritania" but API-Sports lists Mauritania first.
        "teams": {"home": {"name": "Mauritania"}, "away": {"name": "Niger"}},
        "score": {"halftime": {"home": 1, "away": 0},
                  "fulltime": {"home": 2, "away": 1}},
        "goals": {"home": 2, "away": 1},
    }]
    monkeypatch.setattr(sff, "_fetch_fixtures_for_date", lambda _d: fake_fx)
    res = sff.find_settled_fixture("Niger", "Mauritania")
    assert res is not None
    # Niger is now "home" from the slip perspective ⇒ scores must be swapped.
    assert res["score"] == {"home": 1, "away": 2}
    assert res["ht_score"] == {"home": 0, "away": 1}


def test_find_settled_fixture_returns_none_when_not_finished(monkeypatch):
    """In-play matches must defer to the live pipeline, not the FT
    settled-fixture finder."""
    import settled_fixture_finder as sff
    fake_fx = [{
        "fixture": {"id": 1, "status": {"short": "2H", "elapsed": 67}},
        "teams": {"home": {"name": "Team A"}, "away": {"name": "Team B"}},
        "score": {"halftime": {"home": 0, "away": 0},
                  "fulltime": {"home": None, "away": None}},
        "goals": {"home": 1, "away": 1},
    }]
    monkeypatch.setattr(sff, "_fetch_fixtures_for_date", lambda _d: fake_fx)
    res = sff.find_settled_fixture("Team A", "Team B")
    assert res is None


def test_find_settled_fixture_returns_none_when_team_not_listed(monkeypatch):
    import settled_fixture_finder as sff
    monkeypatch.setattr(sff, "_fetch_fixtures_for_date", lambda _d: [])
    res = sff.find_settled_fixture("Nowhere", "Notreal")
    assert res is None


def test_candidate_dates_covers_six_days():
    """Iter 203h — lookback expanded from today+yesterday to today + 5
    prior days so midweek fixtures still settle on later parlays."""
    import settled_fixture_finder as sff
    dates = sff._candidate_dates()
    assert len(dates) == 6, f"expected 6 dates, got {dates}"
    # Today comes first, then strictly older.
    from datetime import datetime, timezone
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    assert dates[0] == today
    # All entries unique + strictly decreasing.
    assert len(set(dates)) == 6
    assert dates == sorted(dates, reverse=True)


def test_settled_ft_fixture_drives_engine_to_definitive_outcome():
    """The settled-fixture finder must produce a prediction blob the
    coach engine resolves to exactly 1.0 or 0.0 for BTTS/DC/1X2."""
    from betway_coach_engine import market_probability_remaining
    pred = {
        "minute": 90,
        "status": "FT",
        "score": {"home": 1, "away": 0},
        "ht_score": {"home": 0, "away": 0},
        "settled": True,
        "ft_score_prediction": {
            "most_likely": "1-0", "most_likely_pct": 100,
            "outcome_probabilities": {"home_win_pct": 100, "draw_pct": 0, "away_win_pct": 0},
            "any_more_goals": {"p_at_least_one_more_pct": 0,
                                "p_no_more_goals_pct": 100,
                                "expected_remaining_goals": 0.0},
            "alternatives": [],
        },
    }
    # 1st-half BTTS No — HT was 0-0 ⇒ WON.
    p = market_probability_remaining(
        {"home_team": "Wydad", "away_team": "Olympic Safi",
         "market": "1st Half - Both Teams To Score", "selection": "No"},
        pred,
    )
    assert p == 1.0

    # Full-match Double Chance "Wydad or Draw" — FT home win ⇒ WON.
    p = market_probability_remaining(
        {"home_team": "Wydad Casablanca", "away_team": "Olympic Safi",
         "market": "Double Chance", "selection": "Wydad Casablanca or Draw"},
        pred,
    )
    assert p == 1.0

    # Full-match BTTS Yes — only home scored ⇒ LOST.
    p = market_probability_remaining(
        {"home_team": "A", "away_team": "B",
         "market": "Both Teams To Score", "selection": "Yes"},
        pred,
    )
    assert p == 0.0


if __name__ == "__main__":
    import pytest
    pytest.main([__file__, "-v"])
