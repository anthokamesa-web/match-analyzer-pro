"""Iter 205 — Gold Finland phase engine tests.

Covers:
* Finnish Kolmonen (KuMu STPS vs KoPa) at HT  → HALFTIME payload, no FT.
* Finnish Ykkönen   (HIFK vs PEPO Lappeenranta) at HT → HALFTIME payload.
* Veikkausliiga match at minute 32             → EARLY payload, FT scores present.
* Kolmonen at minute 82                        → LATE payload, additional_goal lock + intensity boost.
* Non-Finland (Premier League) ignored.
* Lower-tier (Kolmonen) league NOT dropped by name fallback.
"""
import math
import pytest

from gold_finland_engine import (
    annotate_gold_finland,
    is_finland_fixture,
    predict_exact_score,
    _finland_intensity_multiplier,
)


def _make_row(*, league_name, league_country, home, away, status, minute,
              sh, sa, home_stats=None, away_stats=None, fixture_id=42):
    return {
        "fixture_id": fixture_id,
        "minute": minute,
        "status": status,
        "league": {"id": 1, "name": league_name, "country": league_country},
        "home_team": home, "away_team": away,
        "home_logo": None, "away_logo": None,
        "score_home": sh, "score_away": sa,
        "home": home_stats or {"shots_on_target": 2, "dangerous_attacks": 30, "xg": 0.6},
        "away": away_stats or {"shots_on_target": 1, "dangerous_attacks": 22, "xg": 0.4},
        "data_source": "api_sports+betsapi",
    }


# ── Finland detection ───────────────────────────────────────────────────

def test_kolmonen_detected_by_country():
    row = _make_row(
        league_name="Kolmonen - Group A", league_country="Finland",
        home="Kumu STPS", away="KoPa", status="HT", minute=45, sh=0, sa=1,
    )
    assert is_finland_fixture(row) is True


def test_kolmonen_detected_by_name_fallback():
    # Some providers mistag country as "Europe" / "" but keep the name.
    row = _make_row(
        league_name="Finnish Kolmonen", league_country="",
        home="Kumu STPS", away="KoPa", status="HT", minute=45, sh=0, sa=1,
    )
    assert is_finland_fixture(row) is True


def test_ykkonen_detected():
    row = _make_row(
        league_name="Ykkönen", league_country="Finland",
        home="HIFK", away="PEPO Lappeenranta", status="HT", minute=45, sh=0, sa=0,
    )
    assert is_finland_fixture(row) is True


def test_non_finland_excluded():
    row = _make_row(
        league_name="Premier League", league_country="England",
        home="Arsenal", away="Chelsea", status="HT", minute=45, sh=1, sa=0,
    )
    assert is_finland_fixture(row) is False


# ── Phase: HALFTIME ─────────────────────────────────────────────────────

def test_halftime_payload_kumu_kopa():
    row = _make_row(
        league_name="Finnish Kolmonen", league_country="Finland",
        home="Kumu STPS", away="KoPa", status="HT", minute=45, sh=0, sa=1,
        home_stats={"shots_on_target": 2, "dangerous_attacks": 28, "xg": 0.55},
        away_stats={"shots_on_target": 3, "dangerous_attacks": 35, "xg": 0.92},
    )
    pred = predict_exact_score(row)
    assert pred is not None
    assert pred["phase"] == "HALFTIME"
    assert pred["exact_scores"] is None
    assert pred["score_range"] is None
    assert pred["additional_goal"] is None
    assert pred["halftime_insight"] is not None
    insight = pred["halftime_insight"]
    assert "expected_2h_goals_total" in insight
    assert "note" in insight and len(insight["note"]) > 0
    # Away team (KoPa) had more SOT + DA + xG → next-goal lean = away.
    assert pred["next_goal_owner"] == "away"
    assert pred["tier"] == "AT HALFTIME"
    assert pred["is_gold"] is False  # never gold at HT by design


def test_halftime_payload_hifk_pepo_balanced():
    row = _make_row(
        league_name="Ykkönen", league_country="Finland",
        home="HIFK", away="PEPO Lappeenranta", status="HT", minute=45, sh=0, sa=0,
        home_stats={"shots_on_target": 2, "dangerous_attacks": 30, "xg": 0.55},
        away_stats={"shots_on_target": 2, "dangerous_attacks": 32, "xg": 0.50},
    )
    pred = predict_exact_score(row)
    assert pred["phase"] == "HALFTIME"
    # Very balanced — next-goal owner should be "none".
    assert pred["next_goal_owner"] == "none"
    assert pred["halftime_insight"]["expected_2h_goals_total"] > 0


def test_annotate_finland_includes_halftime_entries():
    row = _make_row(
        league_name="Finnish Kolmonen", league_country="Finland",
        home="Kumu STPS", away="KoPa", status="HT", minute=45, sh=0, sa=1,
    )
    entry = annotate_gold_finland(row)
    assert entry is not None
    assert entry["phase"] == "HALFTIME"
    assert entry["tier"] == "AT HALFTIME"
    assert entry["halftime_insight"] is not None


# ── Phase: EARLY ────────────────────────────────────────────────────────

def test_early_payload_has_ft_scores():
    row = _make_row(
        league_name="Veikkausliiga", league_country="Finland",
        home="HJK", away="FC Inter Turku", status="2H", minute=58, sh=1, sa=1,
        home_stats={"shots_on_target": 4, "dangerous_attacks": 60, "xg": 1.2},
        away_stats={"shots_on_target": 2, "dangerous_attacks": 45, "xg": 0.7},
    )
    pred = predict_exact_score(row)
    assert pred["phase"] == "EARLY"
    assert pred["exact_scores"] is not None
    assert len(pred["exact_scores"]) == 3
    assert pred["halftime_insight"] is None
    assert pred["additional_goal"] is None
    # No late intensity multiplier in EARLY.
    assert pred["intensity_multiplier"] == 1.0


# ── Phase: LATE ─────────────────────────────────────────────────────────

def test_late_payload_has_additional_goal_lock_and_intensity():
    row = _make_row(
        league_name="Kolmonen - Group A", league_country="Finland",
        home="MyPa", away="JäPS", status="2H", minute=82, sh=1, sa=1,
        home_stats={"shots_on_target": 5, "dangerous_attacks": 95, "xg": 1.55},
        away_stats={"shots_on_target": 3, "dangerous_attacks": 70, "xg": 0.95},
    )
    pred = predict_exact_score(row)
    assert pred["phase"] == "LATE"
    assert pred["additional_goal"] is not None
    assert pred["additional_goal"]["probability_pct"] > 0
    assert pred["additional_goal"]["projected_ft_score"]
    # Kolmonen → late intensity multiplier 1.30.
    assert pred["intensity_multiplier"] == pytest.approx(1.30, abs=0.001)
    # Note text must mention intensity.
    assert "intensity" in pred["additional_goal"]["note"].lower()


def test_intensity_multipliers():
    # Spot-check a few tiers.
    veikkaus = _finland_intensity_multiplier({"name": "Veikkausliiga", "country": "Finland"})
    kolmonen = _finland_intensity_multiplier({"name": "Finnish Kolmonen", "country": "Finland"})
    not_finland = _finland_intensity_multiplier({"name": "Premier League", "country": "England"})
    assert veikkaus == pytest.approx(1.18, abs=0.001)
    assert kolmonen == pytest.approx(1.30, abs=0.001)
    assert not_finland == 1.0


# ── PRE_GATE & FULL ─────────────────────────────────────────────────────

def test_pre_gate_returns_none():
    row = _make_row(
        league_name="Veikkausliiga", league_country="Finland",
        home="HJK", away="FC Inter Turku", status="1H", minute=8, sh=0, sa=0,
    )
    # Default call still returns None (other engines depend on this).
    assert predict_exact_score(row) is None


def test_pre_gate_force_finland_returns_payload():
    row = _make_row(
        league_name="Finnish Kolmonen", league_country="Finland",
        home="Kumu STPS", away="KoPa", status="1H", minute=6, sh=0, sa=0,
        home_stats={"shots_on_target": 0, "dangerous_attacks": 4, "xg": 0.05},
        away_stats={"shots_on_target": 1, "dangerous_attacks": 6, "xg": 0.10},
    )
    pred = predict_exact_score(row, force_finland=True)
    assert pred is not None
    assert pred["phase"] == "PRE_GATE"
    assert pred["tier"] == "PRE-GATE"
    assert pred["exact_scores"] is None
    assert pred["pregate_insight"] is not None
    assert "underway" in pred["pregate_insight"]["note"].lower()


def test_annotate_finland_surfaces_pregate_match():
    row = _make_row(
        league_name="Finnish Kolmonen", league_country="Finland",
        home="Kumu STPS", away="KoPa", status="1H", minute=6, sh=0, sa=0,
    )
    entry = annotate_gold_finland(row)
    # ALL Finland matches must surface — even at minute 6.
    assert entry is not None
    assert entry["phase"] == "PRE_GATE"
    assert entry["tier"] == "PRE-GATE"


def test_full_time_returns_none():
    row = _make_row(
        league_name="Veikkausliiga", league_country="Finland",
        home="HJK", away="FC Inter Turku", status="FT", minute=90, sh=2, sa=1,
    )
    assert predict_exact_score(row) is None
