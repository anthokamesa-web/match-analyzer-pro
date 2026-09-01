"""Iter 62 — H2H Team Analysis cards no longer emit contradictory outputs."""
from match_analyzer import MatchAnalyzer


def _analyzer():
    # Bypass __init__ (needs a Mongo handle) by allocating without calling it.
    a = MatchAnalyzer.__new__(MatchAnalyzer)
    return a


def test_thin_venue_sample_falls_back_to_season():
    """Lecce 0-0-1 at home with 25 season matches → use season averages."""
    a = _analyzer()
    out = a._analyze_team_form(
        form={
            "home_wins": 0, "home_draws": 0, "home_losses": 1, "home_matches": 1,
            "home_avg_scored": 0.0, "home_avg_conceded": 4.0,
            "wins": 8, "draws": 6, "losses": 11, "matches_played": 25,
            "avg_goals_scored": 1.0, "avg_goals_conceded": 1.4,
            "clean_sheet_percentage": 20, "scoring_consistency": 55,
        },
        team_name="Lecce", is_home=True,
    )
    assert out["using_season_fallback"] is True
    assert out["record"] == "8W - 6D - 11L"
    assert out["sample_size"] == 25
    # Attack/defense ratings must be REAL now (not "Not enough data")
    assert out["attack"]["rating"] in ("Clinical", "Good", "Inconsistent")


def test_zero_matches_does_not_claim_100pct_scoring():
    """AS Roma 0-0-0 at away → must NOT show 'Clinical 100% + 0.0 avg goals'."""
    a = _analyzer()
    out = a._analyze_team_form(
        form={
            "away_wins": 0, "away_draws": 0, "away_losses": 0, "away_matches": 0,
            "away_avg_scored": 0.0, "away_avg_conceded": 0.0,
            "wins": 0, "draws": 0, "losses": 0, "matches_played": 0,
            "scoring_consistency": 100,  # bogus source value
        },
        team_name="AS Roma", is_home=False,
    )
    # zero-sample data must NOT produce a "Clinical" attack rating
    assert out["attack"]["rating"] == "Not enough data"
    assert out["defense"]["rating"] == "Not enough data"
    # Strengths should not claim consistent scoring with zero games
    assert not any("Consistent scoring" in s for s in out["strengths"])
    # No contradictory pairs
    assert not (any("Strong attacking" in s for s in out["strengths"])
                and any("Struggles to score" in w for w in out["weaknesses"]))


def test_contradictions_are_removed():
    """A team can't be both 'Strong attacking' AND 'Struggles to score'."""
    a = _analyzer()
    out = a._analyze_team_form(
        form={
            "home_wins": 5, "home_draws": 2, "home_losses": 1, "home_matches": 8,
            "home_avg_scored": 1.9, "home_avg_conceded": 0.7,
            "home_clean_sheets": 4,
            "wins": 10, "draws": 3, "losses": 4, "matches_played": 17,
            "avg_goals_scored": 1.6, "avg_goals_conceded": 0.9,
            "scoring_consistency": 82,
        },
        team_name="Molde", is_home=True,
    )
    strengths_str = " ".join(out["strengths"])
    weaknesses_str = " ".join(out["weaknesses"])
    if "Strong attacking" in strengths_str:
        assert "Struggles to score" not in weaknesses_str
    if "Solid defense" in strengths_str:
        assert "Defensive issues" not in weaknesses_str
    if "Consistent scoring" in strengths_str:
        assert "Inconsistent in front of goal" not in weaknesses_str


def test_healthy_venue_sample_uses_venue_data():
    a = _analyzer()
    out = a._analyze_team_form(
        form={
            "home_wins": 8, "home_draws": 1, "home_losses": 1, "home_matches": 10,
            "home_avg_scored": 2.5, "home_avg_conceded": 0.8, "home_clean_sheets": 4,
            "wins": 12, "draws": 3, "losses": 5,
            "matches_played": 20,
            "avg_goals_scored": 1.8, "avg_goals_conceded": 1.0,
            "scoring_consistency": 80,
        },
        team_name="Man City", is_home=True,
    )
    assert out["using_season_fallback"] is False
    assert out["record"] == "8W - 1D - 1L"
    assert out["sample_size"] == 10
    assert out["form_assessment"] == "Excellent form"
    assert out["attack"]["rating"] in ("Clinical", "Good")
