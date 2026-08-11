"""Iter 56 — Team Scope-Aware Form unit tests.

Tests the pure-function surface (bucketing, weighted composite,
adjustments) with hand-crafted match rows.  Full DB integration is
exercised by the endpoint test suite.
"""
from __future__ import annotations


def _mk_row(*, result="W", gf=2, ga=1, is_home=True):
    return {"result": result, "goals_for": gf, "goals_against": ga, "is_home": is_home}


def test_blank_bucket_shape():
    from team_scope_form import _blank_bucket
    b = _blank_bucket()
    for k in ("matches", "wins", "draws", "losses", "ppg",
              "gf_pm", "ga_pm", "home_matches", "away_matches",
              "home_ppg", "away_ppg", "btts_rate", "over_25_rate",
              "over_15_rate", "clean_sheet_rate", "form_seq"):
        assert k in b


def test_add_and_finalise_bucket_home_win():
    from team_scope_form import _blank_bucket, _add_to_bucket, _finalise_bucket
    b = _blank_bucket()
    for _ in range(5):
        _add_to_bucket(b, _mk_row(result="W", gf=2, ga=0, is_home=True))
    _finalise_bucket(b)
    assert b["matches"] == 5
    assert b["wins"] == 5
    assert b["ppg"] == 3.0
    assert b["home_ppg"] == 3.0
    assert b["gf_pm"] == 2.0
    assert b["ga_pm"] == 0.0
    assert b["clean_sheet_rate"] == 1.0
    assert b["failed_to_score_rate"] == 0.0
    assert b["form_seq"] == "WWWWW"


def test_add_and_finalise_mixed_home_away_form():
    from team_scope_form import _blank_bucket, _add_to_bucket, _finalise_bucket
    b = _blank_bucket()
    _add_to_bucket(b, _mk_row(result="W", gf=3, ga=1, is_home=True))     # home W
    _add_to_bucket(b, _mk_row(result="L", gf=0, ga=2, is_home=False))    # away L
    _add_to_bucket(b, _mk_row(result="D", gf=1, ga=1, is_home=True))     # home D
    _add_to_bucket(b, _mk_row(result="W", gf=2, ga=1, is_home=False))    # away W
    _finalise_bucket(b)
    assert b["matches"] == 4
    assert b["wins"] == 2
    assert b["draws"] == 1
    assert b["losses"] == 1
    assert b["home_ppg"] == 2.0   # (3+1)/2
    assert b["away_ppg"] == 1.5   # (3+0)/2
    assert b["home_gf_pm"] == 2.0
    assert b["away_gf_pm"] == 1.0
    assert b["btts_rate"] == 0.75   # 3 of 4 had BTTS
    # Only game with 0 GF was away L
    assert b["failed_to_score_rate"] == 0.25


def test_compute_scope_form_delta_skips_when_not_continental():
    from team_scope_form import compute_scope_form_delta
    delta = compute_scope_form_delta(
        {"scope_ready": True, "domestic": {"ppg": 2.5, "gf_pm": 2.0, "ga_pm": 0.8}},
        {"scope_ready": True, "domestic": {"ppg": 1.2, "gf_pm": 1.1, "ga_pm": 1.5}},
        upcoming_ctx="LEAGUE",
    )
    assert delta["applied"] is False
    assert delta["reason"] == "upcoming_not_continental"
    assert delta["p_home_delta"] == 0.0


def test_compute_scope_form_delta_skips_when_sample_too_small():
    from team_scope_form import compute_scope_form_delta
    delta = compute_scope_form_delta(
        {"scope_ready": False, "domestic": {"ppg": 2.5, "gf_pm": 2.0, "ga_pm": 0.8}},
        {"scope_ready": True,  "domestic": {"ppg": 1.2, "gf_pm": 1.1, "ga_pm": 1.5}},
        upcoming_ctx="CONTINENTAL_CLUB",
    )
    assert delta["applied"] is False
    assert delta["reason"] == "insufficient_domestic_sample"


def test_compute_scope_form_delta_home_dominant_domestic():
    """Home team on 2.5 PPG in domestic league vs away on 1.2 PPG.
    Delta should push home probability up and total xG shifted up
    for the stronger side, bounded to caps."""
    from team_scope_form import compute_scope_form_delta
    delta = compute_scope_form_delta(
        {"scope_ready": True, "domestic": {"ppg": 2.5, "gf_pm": 2.0, "ga_pm": 0.8}},
        {"scope_ready": True, "domestic": {"ppg": 1.2, "gf_pm": 1.1, "ga_pm": 1.5}},
        upcoming_ctx="CONTINENTAL_CLUB",
    )
    assert delta["applied"] is True
    assert delta["p_home_delta"] > 0
    assert delta["p_away_delta"] < 0
    # Bounded ±3pp
    assert abs(delta["p_home_delta"]) <= 0.03
    assert abs(delta["p_away_delta"]) <= 0.03
    # Home xG lifted (strong attack + weak away defence)
    assert delta["home_xg_delta"] > 0
    # xG cap ±0.20 per side
    assert abs(delta["home_xg_delta"]) <= 0.20
    assert abs(delta["away_xg_delta"]) <= 0.20
    assert len(delta["audit"]) >= 2


def test_compute_scope_form_delta_balanced_returns_small():
    from team_scope_form import compute_scope_form_delta
    delta = compute_scope_form_delta(
        {"scope_ready": True, "domestic": {"ppg": 1.6, "gf_pm": 1.4, "ga_pm": 1.3}},
        {"scope_ready": True, "domestic": {"ppg": 1.5, "gf_pm": 1.35, "ga_pm": 1.35}},
        upcoming_ctx="CONTINENTAL_CLUB",
    )
    assert delta["applied"] is True
    # Very close PPG → very small shift
    assert abs(delta["p_home_delta"]) < 0.01
    assert abs(delta["p_away_delta"]) < 0.01


def test_competition_scope_classification():
    from competition_context import (
        competition_scope, LEAGUE, DOMESTIC_CUP, CONTINENTAL_CLUB,
        INTERNATIONAL_COMP, INTERNATIONAL_FRIENDLY, CLUB_FRIENDLY,
        SCOPE_DOMESTIC, SCOPE_CONTINENTAL, SCOPE_INTERNATIONAL_NT, SCOPE_FRIENDLY,
    )
    assert competition_scope(LEAGUE) == SCOPE_DOMESTIC
    assert competition_scope(DOMESTIC_CUP) == SCOPE_DOMESTIC
    assert competition_scope(CONTINENTAL_CLUB) == SCOPE_CONTINENTAL
    assert competition_scope(INTERNATIONAL_COMP) == SCOPE_INTERNATIONAL_NT
    assert competition_scope(INTERNATIONAL_FRIENDLY) == SCOPE_FRIENDLY
    assert competition_scope(CLUB_FRIENDLY) == SCOPE_FRIENDLY
    # From match dict
    assert competition_scope({"league": {"name": "UEFA Champions League", "country": "World"}}) == SCOPE_CONTINENTAL
    assert competition_scope({"league": {"name": "Premier League", "country": "England"}}) == SCOPE_DOMESTIC
    assert competition_scope({"league": {"name": "Club Friendlies", "country": "World"}}) == SCOPE_FRIENDLY


def test_classify_continental_by_name_alone():
    """Iter 56 — continental competitions must be recognised even when
    country is missing/empty (quantum-engine call site passes a bare
    {name} dict)."""
    from competition_context import classify_context, CONTINENTAL_CLUB
    for lname in [
        "UEFA Champions League", "UEFA Europa League", "UEFA Conference League",
        "UEFA Super Cup", "Copa Libertadores", "Copa Sudamericana",
        "CONCACAF Champions Cup", "AFC Champions League", "Club World Cup",
    ]:
        ctx = classify_context({"name": lname, "country": ""})
        assert ctx == CONTINENTAL_CLUB, f"{lname} → {ctx} (expected CONTINENTAL_CLUB)"
