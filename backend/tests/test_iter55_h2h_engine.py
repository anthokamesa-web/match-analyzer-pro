"""Iter 55 — H2H Engine unit tests.

Tests the pure-function surface (features + adjustments) without any DB
dependency. `fetch_h2h_meetings` is exercised in the endpoint test suite.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone


def _mk_meeting(*, home_id, away_id, home_goals, away_goals, ht_home=None, ht_away=None,
                days_ago=30, league_name="Premier League", country="England", ltype="League"):
    d = (datetime.now(timezone.utc) - timedelta(days=days_ago)).isoformat().replace("+00:00", "Z")
    return {
        "home_team": {"id": home_id},
        "away_team": {"id": away_id},
        "goals": {"home": home_goals, "away": away_goals},
        "ht_home": ht_home, "ht_away": ht_away,
        "date": d,
        "league": {"name": league_name, "country": country, "type": ltype},
        "status": {"short": "FT"},
    }


def test_blank_features_when_no_meetings():
    from h2h_engine import compute_h2h_features, _blank_features
    f = compute_h2h_features([], home_id=1, away_id=2)
    assert f["h2h_total_matches"] == 0
    assert f["h2h_confidence"] == 0.0
    assert f["h2h_sample_source"] == "empty"
    # Neutral defaults
    assert f["h2h_btts_rate"] == 0.5
    assert f["h2h_avg_total_goals"] == 2.6


def test_features_home_dominant_matchup():
    """Team 1 beats Team 2 heavily and consistently at home."""
    from h2h_engine import compute_h2h_features
    meetings = []
    for i in range(10):
        meetings.append(_mk_meeting(home_id=1, away_id=2, home_goals=3, away_goals=0, days_ago=30 + i * 30))
    for i in range(5):
        # Team 2 at home vs Team 1: team 1 still wins on the road 2-1
        meetings.append(_mk_meeting(home_id=2, away_id=1, home_goals=1, away_goals=2, days_ago=15 + i * 30))
    f = compute_h2h_features(meetings, home_id=1, away_id=2)
    assert f["h2h_total_matches"] == 15
    assert f["h2h_home_wins"] == 15   # Team 1 (upcoming home) wins all
    assert f["h2h_away_wins"] == 0
    assert f["h2h_dominance_score"] == 100.0
    assert f["h2h_long_term_trend"] == "home_dominant"
    # Team 1 outscores Team 2 heavily
    assert f["h2h_avg_home_goals"] > f["h2h_avg_away_goals"]
    assert f["h2h_confidence"] >= 0.9  # 15 effective league meetings → full trust
    # Venue splits distinguish home vs away
    assert f["h2h_venue_home_matches"] == 10
    assert f["h2h_venue_away_matches"] == 5
    assert f["h2h_home_venue_win_rate"] == 1.0


def test_features_balanced_matchup():
    from h2h_engine import compute_h2h_features
    meetings = [
        _mk_meeting(home_id=1, away_id=2, home_goals=2, away_goals=1, days_ago=30),
        _mk_meeting(home_id=1, away_id=2, home_goals=1, away_goals=1, days_ago=90),
        _mk_meeting(home_id=2, away_id=1, home_goals=2, away_goals=1, days_ago=150),
        _mk_meeting(home_id=2, away_id=1, home_goals=0, away_goals=0, days_ago=210),
    ]
    f = compute_h2h_features(meetings, home_id=1, away_id=2)
    assert f["h2h_total_matches"] == 4
    assert f["h2h_home_wins"] == 1
    assert f["h2h_away_wins"] == 1
    assert f["h2h_draws"] == 2
    assert f["h2h_long_term_trend"] == "balanced"


def test_features_season_bucketing():
    from h2h_engine import compute_h2h_features
    meetings = [
        _mk_meeting(home_id=1, away_id=2, home_goals=3, away_goals=0, days_ago=100),   # prev season
        _mk_meeting(home_id=1, away_id=2, home_goals=2, away_goals=1, days_ago=300),   # prev season
        _mk_meeting(home_id=1, away_id=2, home_goals=1, away_goals=1, days_ago=500),   # prev2 season
        _mk_meeting(home_id=1, away_id=2, home_goals=0, away_goals=0, days_ago=800),   # older
    ]
    f = compute_h2h_features(meetings, home_id=1, away_id=2)
    assert f["h2h_prev_season_matches"] == 2
    assert f["h2h_prev_two_seasons_matches"] == 1
    # Previous season saw Team 1 win both
    assert f["h2h_prev_season_home_wr"] == 1.0


def test_features_btts_over_rates():
    from h2h_engine import compute_h2h_features
    meetings = [
        _mk_meeting(home_id=1, away_id=2, home_goals=2, away_goals=2, days_ago=30),   # BTTS, O2.5, O1.5
        _mk_meeting(home_id=1, away_id=2, home_goals=3, away_goals=1, days_ago=90),   # BTTS, O2.5, O1.5, O3.5
        _mk_meeting(home_id=1, away_id=2, home_goals=1, away_goals=0, days_ago=150),  # no BTTS, U2.5
        _mk_meeting(home_id=1, away_id=2, home_goals=0, away_goals=0, days_ago=210),  # no BTTS, U2.5
    ]
    f = compute_h2h_features(meetings, home_id=1, away_id=2)
    assert f["h2h_btts_rate"] == 0.5      # 2/4
    assert f["h2h_over_25_rate"] == 0.5    # 2/4
    # O3.5 means total > 3.5 → 4+ goals. Both 2-2 (4) and 3-1 (4) qualify.
    assert f["h2h_over_35_rate"] == 0.5    # 2/4
    assert f["h2h_under_25_rate"] == 0.5


def test_adjustments_home_dominant_shifts_1x2():
    """A strong home-dominant H2H should push 1X2 probability toward home."""
    from h2h_engine import compute_h2h_features, compute_h2h_adjustments, apply_h2h_to_probs
    meetings = [_mk_meeting(home_id=1, away_id=2, home_goals=2, away_goals=0, days_ago=30 + i * 30)
                for i in range(15)]  # 15 straight home wins
    f = compute_h2h_features(meetings, home_id=1, away_id=2)
    adj = compute_h2h_adjustments(f, p_1x2=(0.40, 0.30, 0.30))
    assert adj["p_home_delta"] > 0
    assert adj["p_away_delta"] < 0
    assert abs(adj["p_home_delta"] * 100) <= 10.0  # bounded to ±10pp cap (Iter 80)
    # Apply and verify probs still sum to 1.
    new_p = apply_h2h_to_probs((0.40, 0.30, 0.30), adj)
    assert abs(sum(new_p) - 1.0) < 1e-6
    assert new_p[0] > 0.40   # home strengthened


def test_adjustments_high_goals_shifts_over_and_xg():
    from h2h_engine import compute_h2h_features, compute_h2h_adjustments
    meetings = [_mk_meeting(home_id=1, away_id=2, home_goals=3, away_goals=2, days_ago=30 + i * 30)
                for i in range(12)]  # 5g/match, always BTTS
    f = compute_h2h_features(meetings, home_id=1, away_id=2)
    assert f["h2h_avg_total_goals"] == 5.0
    assert f["h2h_btts_rate"] == 1.0
    adj = compute_h2h_adjustments(f, home_xg=1.4, away_xg=1.2)
    assert adj["btts_yes_delta"] > 0
    assert adj["over_25_delta"] > 0
    assert adj["home_xg_delta"] > 0
    assert adj["away_xg_delta"] > 0
    assert abs(adj["home_xg_delta"]) <= 0.40   # Iter 80 elevated cap
    assert abs(adj["away_xg_delta"]) <= 0.40   # Iter 80 elevated cap


def test_adjustments_small_sample_low_confidence():
    """With <3 meetings the module must return zero-magnitude deltas."""
    from h2h_engine import compute_h2h_features, compute_h2h_adjustments
    meetings = [_mk_meeting(home_id=1, away_id=2, home_goals=3, away_goals=0, days_ago=30)]
    f = compute_h2h_features(meetings, home_id=1, away_id=2)
    adj = compute_h2h_adjustments(f)
    assert adj["p_home_delta"] == 0.0
    assert adj["p_draw_delta"] == 0.0
    assert adj["p_away_delta"] == 0.0
    assert adj["btts_yes_delta"] == 0.0


def test_conflict_detection_flags_when_h2h_disagrees_with_form():
    from h2h_engine import compute_h2h_features, compute_h2h_adjustments, detect_h2h_conflict
    # Home team dominates historically (10-0) — but currently in poor form.
    meetings = [_mk_meeting(home_id=1, away_id=2, home_goals=3, away_goals=0, days_ago=90 + i * 60)
                for i in range(10)]
    f = compute_h2h_features(meetings, home_id=1, away_id=2)
    # Away side is in much better form (PPG 2.5 vs 1.0)
    note = detect_h2h_conflict(f, home_form_ppg=1.0, away_form_ppg=2.5)
    assert note is not None
    assert "conflict" in note.lower()

    adj = compute_h2h_adjustments(f, home_form_ppg=1.0, away_form_ppg=2.5)
    assert adj["conflict_flag"] is True
    # Conflict should dampen the 1X2 shift to half of unconflicted magnitude.
    adj_no_conflict = compute_h2h_adjustments(f, home_form_ppg=2.0, away_form_ppg=2.0)
    assert abs(adj["p_home_delta"]) < abs(adj_no_conflict["p_home_delta"]) + 1e-6


def test_competition_context_friendly_upcoming_upweights_friendlies():
    """When upcoming fixture is INTERNATIONAL_FRIENDLY, prior international
    friendlies should count fully (per iter 275n matrix)."""
    from h2h_engine import compute_h2h_features
    meetings = [
        _mk_meeting(home_id=1, away_id=2, home_goals=2, away_goals=1, days_ago=30 + i * 30,
                    league_name="Friendlies", country="World", ltype="Cup")
        for i in range(8)
    ]
    # Upcoming = friendly → historical friendlies weigh ~1.0
    f_friendly = compute_h2h_features(meetings, home_id=1, away_id=2,
                                        upcoming_ctx="INTERNATIONAL_FRIENDLY")
    # Upcoming = league → historical friendlies weigh ~0.15
    f_league = compute_h2h_features(meetings, home_id=1, away_id=2, upcoming_ctx="LEAGUE")
    # Effective sample size must reflect the down-weighting.
    assert f_friendly["h2h_effective_matches"] > f_league["h2h_effective_matches"] * 3
    # Confidence must be higher for the friendly upcoming.
    assert f_friendly["h2h_confidence"] > f_league["h2h_confidence"]


def test_apply_h2h_to_probs_renormalises():
    from h2h_engine import apply_h2h_to_probs
    adj = {"p_home_delta": 0.05, "p_draw_delta": -0.01, "p_away_delta": -0.04}
    new = apply_h2h_to_probs((0.4, 0.3, 0.3), adj)
    assert abs(sum(new) - 1.0) < 1e-6
    assert new[0] > 0.4


def test_ht_features_computed_when_ht_data_present():
    from h2h_engine import compute_h2h_features
    meetings = [
        _mk_meeting(home_id=1, away_id=2, home_goals=2, away_goals=1, ht_home=1, ht_away=0, days_ago=30),
        _mk_meeting(home_id=1, away_id=2, home_goals=1, away_goals=1, ht_home=0, ht_away=0, days_ago=60),
        _mk_meeting(home_id=1, away_id=2, home_goals=3, away_goals=2, ht_home=2, ht_away=1, days_ago=90),
    ]
    f = compute_h2h_features(meetings, home_id=1, away_id=2)
    # 2 of 3 meetings had at least 1 goal in the first half.
    assert f["h2h_ht_over_05_rate"] > 0.5
    # HT BTTS: only meeting #3 (2-1 HT)
    assert f["h2h_ht_btts_rate"] > 0.0


def test_venue_home_avg_goals_reflects_home_meetings_only():
    from h2h_engine import compute_h2h_features
    meetings = [
        _mk_meeting(home_id=1, away_id=2, home_goals=4, away_goals=0, days_ago=30),   # 1 at home
        _mk_meeting(home_id=1, away_id=2, home_goals=3, away_goals=1, days_ago=60),   # 1 at home
        _mk_meeting(home_id=2, away_id=1, home_goals=2, away_goals=1, days_ago=90),   # 1 away
    ]
    f = compute_h2h_features(meetings, home_id=1, away_id=2)
    # Home venue: 4-0, 3-1 → avg home goals 3.5, avg away goals 0.5
    assert f["h2h_home_venue_avg_home_goals"] == 3.5
    assert f["h2h_home_venue_avg_away_goals"] == 0.5


def test_build_h2h_payload_shape():
    """Integration smoke: features + adjustments + count returned cleanly."""
    from h2h_engine import compute_h2h_features, compute_h2h_adjustments
    meetings = [_mk_meeting(home_id=1, away_id=2, home_goals=1, away_goals=0, days_ago=30 + i * 30)
                for i in range(10)]
    f = compute_h2h_features(meetings, home_id=1, away_id=2)
    adj = compute_h2h_adjustments(f, p_1x2=(0.4, 0.3, 0.3), home_xg=1.5, away_xg=1.2)
    for k in ("p_home_delta", "p_draw_delta", "p_away_delta",
              "home_xg_delta", "away_xg_delta", "btts_yes_delta",
              "over_25_delta", "ht_over_05_delta",
              "conflict_flag", "confidence", "audit"):
        assert k in adj, f"missing key {k}"
    assert isinstance(adj["audit"], list) and len(adj["audit"]) > 0
