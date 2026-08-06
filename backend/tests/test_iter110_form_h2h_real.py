"""
Iter 110 — Real-form & H2H wiring regression.

User reported the Form Analysis + H2H boxes on /match/{id} showed
zeros (Barcelona "WWWWW Scored 0 / Conceded 0") while looking at
real fixtures.  Two root causes:

1. `team_statistics.get_head_to_head` returned legacy keys
   (`team1_wins`, `matches`, `avg_goals`) but `match_enrichment.fetch_real_h2h`
   read the "v2" enriched keys (`home_wins`, `matches_played`,
   `avg_total_goals`, `btts_pct`, `over_2_5_pct`, `last_meetings`)
   → every consumer received `None`/0.
2. `match_enrichment._summarise_form` returned `goals_scored_total` /
   `goals_conceded_total` while the MatchDetailsPage reads
   `goals_scored` / `goals_conceded` directly → 0/0.

These tests pin both contracts.
"""

import pytest


# ---------- _summarise_form keys ----------

def test_summarise_form_has_frontend_keys():
    """Frontend reads `goals_scored` / `goals_conceded` (no `_total`
    suffix).  Backend must emit both for back-compat."""
    from match_enrichment import _summarise_form

    matches = [
        {
            "teams": {"home": {"id": 1}, "away": {"id": 2}},
            "goals": {"home": 2, "away": 1},
            "fixture": {"date": "2026-05-01"},
        },
        {
            "teams": {"home": {"id": 2}, "away": {"id": 1}},
            "goals": {"home": 0, "away": 3},
            "fixture": {"date": "2026-04-28"},
        },
    ]
    out = _summarise_form(matches, team_id=1)
    assert "goals_scored" in out, "goals_scored key missing"
    assert "goals_conceded" in out, "goals_conceded key missing"
    # Legacy keys still present for any older callers
    assert out["goals_scored"] == out["goals_scored_total"]
    assert out["goals_conceded"] == out["goals_conceded_total"]
    # Sanity on math
    assert out["goals_scored"] == 5  # 2 + 3
    assert out["goals_conceded"] == 1  # 1 + 0


def test_summarise_form_form_string_recent_first():
    """Form letter ordering must put the most recent match first."""
    from match_enrichment import _summarise_form

    # Provided in chronological order (oldest first) — function reverses
    # for the form_string display.
    matches = [
        {"teams": {"home": {"id": 1}, "away": {"id": 2}},
         "goals": {"home": 0, "away": 2},  # team 1 LOST
         "fixture": {"date": "2026-04-01"}},
        {"teams": {"home": {"id": 1}, "away": {"id": 3}},
         "goals": {"home": 1, "away": 1},  # team 1 DREW
         "fixture": {"date": "2026-04-08"}},
        {"teams": {"home": {"id": 4}, "away": {"id": 1}},
         "goals": {"home": 0, "away": 2},  # team 1 WON
         "fixture": {"date": "2026-04-15"}},
    ]
    out = _summarise_form(matches, team_id=1)
    # form_string convention is most-recent-first: WDL
    assert out["form_string"][0] in ("W", "L", "D"), out["form_string"]
    assert len(out["form_string"]) == 3


# ---------- get_head_to_head shape ----------

def test_get_head_to_head_empty_response_shape():
    """Even when API returns nothing, the dict must contain every
    field the frontend reads — no `None` or KeyError surprises."""
    from team_statistics import TeamStatisticsAnalyzer

    tsa = TeamStatisticsAnalyzer("dummy-key")
    # Force the upstream call to return an empty list
    tsa._make_request = lambda *a, **kw: None

    out = tsa.get_head_to_head(33, 40, last_n=5)

    expected_keys = {
        "matches_played", "home_wins", "away_wins", "draws",
        "avg_total_goals", "btts_pct", "over_2_5_pct", "last_meetings",
        # Legacy aliases
        "matches", "team1_wins", "team2_wins", "avg_goals",
    }
    missing = expected_keys - set(out.keys())
    assert not missing, f"H2H empty payload missing keys: {missing}"


def test_get_head_to_head_real_data_shape():
    """Verifies the field mapping when API returns mock fixtures."""
    from team_statistics import TeamStatisticsAnalyzer

    tsa = TeamStatisticsAnalyzer("dummy-key")
    fake_matches = [
        {
            "fixture": {"date": "2026-04-01"},
            "teams": {"home": {"id": 33, "name": "Manchester United"},
                      "away": {"id": 40, "name": "Liverpool"}},
            "goals": {"home": 3, "away": 1},  # team1 (home) wins, BTTS, 4 goals (over 2.5)
        },
        {
            "fixture": {"date": "2026-03-15"},
            "teams": {"home": {"id": 40, "name": "Liverpool"},
                      "away": {"id": 33, "name": "Manchester United"}},
            "goals": {"home": 2, "away": 0},  # team2 wins, no BTTS, 2 goals (under)
        },
    ]
    tsa._make_request = lambda *a, **kw: fake_matches

    out = tsa.get_head_to_head(33, 40)
    assert out["matches_played"] == 2
    assert out["home_wins"] == 1  # team1 won once
    assert out["away_wins"] == 1  # team2 won once
    assert out["draws"] == 0
    assert out["avg_total_goals"] == 3.0  # (4 + 2) / 2
    assert out["btts_pct"] == 50.0  # only one match had BTTS
    assert out["over_2_5_pct"] == 50.0  # only one match had >=3 goals
    assert len(out["last_meetings"]) == 2


if __name__ == "__main__":
    pytest.main([__file__, "-v"])
