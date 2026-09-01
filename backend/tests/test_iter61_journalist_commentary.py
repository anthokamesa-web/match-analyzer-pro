"""Iter 61 — Journalist commentary structure + no-slop tests."""
import re

import pytest

from expert_narrative import build_expert_narrative, contains_forbidden_phrases


def _rich_inputs():
    return dict(
        home_team="Molde",
        away_team="Rosenborg",
        league="Eliteserien",
        venue="Aker Stadion",
        home_form={
            "matches_played": 10,
            "wins": 7, "draws": 2, "losses": 1,
            "win_percentage": 70.0,
            "form_string": "WWWDL",
            "home_avg_scored": 2.1, "home_avg_conceded": 0.7,
            "avg_goals_scored": 1.9, "avg_goals_conceded": 0.9,
            "clean_sheet_percentage": 40,
        },
        away_form={
            "matches_played": 10,
            "wins": 3, "draws": 3, "losses": 4,
            "win_percentage": 30.0,
            "form_string": "LWDLL",
            "away_avg_scored": 1.0, "away_avg_conceded": 1.6,
            "avg_goals_scored": 1.3, "avg_goals_conceded": 1.4,
            "clean_sheet_percentage": 20,
        },
        h2h={
            "total_meetings": 8,
            "home_wins": 5, "draws": 2, "away_wins": 1,
            "avg_goals": 2.75,
            "btts_percentage": 62,
        },
        prediction_data={
            "probabilities": {"home": 0.62, "draw": 0.22, "away": 0.16},
        },
        key_factors=[
            {"factor": "Home form", "impact": "High", "description": "Molde have won 5 in a row at Aker"},
            {"factor": "H2H dominance", "impact": "Medium", "description": "Molde lead the head-to-head 5-2-1 in the last 8"},
        ],
        hardening_veto={"dampen_pct": 0.0},
    )


def _thin_inputs():
    return dict(
        home_team="Team A",
        away_team="Team B",
        league="Test League",
        venue=None,
        home_form={"matches_played": 2, "wins": 1, "draws": 0, "losses": 1,
                   "win_percentage": 50.0, "form_string": "WL",
                   "home_avg_scored": 0.9, "home_avg_conceded": 1.1,
                   "avg_goals_scored": 0.9, "avg_goals_conceded": 1.1,
                   "clean_sheet_percentage": 10},
        away_form={"matches_played": 3, "wins": 1, "draws": 1, "losses": 1,
                   "win_percentage": 33.0, "form_string": "WDL",
                   "away_avg_scored": 1.0, "away_avg_conceded": 1.5,
                   "avg_goals_scored": 1.0, "avg_goals_conceded": 1.5,
                   "clean_sheet_percentage": 5},
        h2h={"total_meetings": 0},
        prediction_data={"probabilities": {"home": 0.40, "draw": 0.30, "away": 0.30}},
        key_factors=[],
        hardening_veto={
            "dampen_pct": 6.5,
            "rules_fired": ["thin_team_form_sample", "no_h2h"],
            "adjusted_confidence_pct": 33.5,
        },
    )


def test_structure_contains_required_sections():
    text = build_expert_narrative(**_rich_inputs())
    for heading in ["Match Snapshot", "Form & Momentum", "Home vs Away", "Head-to-Head", "Verdict"]:
        assert heading in text, f"missing section: {heading}"


def test_no_robotic_phrasing():
    text = build_expert_narrative(**_rich_inputs())
    hits = contains_forbidden_phrases(text)
    assert hits == [], f"forbidden phrases surfaced: {hits}"


def test_word_count_target_band():
    """Balanced target ~350-450 words. Allow ±25% slack for edge cases."""
    text = build_expert_narrative(**_rich_inputs())
    # Strip markdown symbols for a fair count
    plain = re.sub(r"[#*`>_-]", " ", text)
    words = [w for w in plain.split() if w.strip()]
    assert 220 <= len(words) <= 620, f"word count out of band: {len(words)}"


def test_thin_sample_warning_woven_natively():
    """Sample-size caveats must appear in prose, NOT as a warning box."""
    text = build_expert_narrative(**_thin_inputs())
    lowered = text.lower()
    # Must mention the caveat somewhere organically
    assert any(hint in lowered for hint in ["asterisk", "thin", "small sample", "matches on the ledger", "seasoning"])
    # And hardening veto should surface a human sentence
    assert "hardening" in lowered or "dampen" in lowered or "trim" in lowered


def test_verdict_bolds_the_pick():
    text = build_expert_narrative(**_rich_inputs())
    # Verdict should always include a bold-formatted pick and probability trio.
    assert "**" in text
    assert "%" in text
    assert "Verdict" in text


def test_conflict_note_appears_when_signals_disagree():
    """Force a form/H2H mismatch and confirm the conflict section shows."""
    inputs = _rich_inputs()
    # Flip form so away side is stronger, but H2H still favours home.
    inputs["home_form"]["win_percentage"] = 22.0
    inputs["away_form"]["win_percentage"] = 68.0
    text = build_expert_narrative(**inputs)
    assert "Where the Signals Disagree" in text or "tension" in text.lower()


def test_deterministic_output_for_same_fixture():
    text1 = build_expert_narrative(**_rich_inputs())
    text2 = build_expert_narrative(**_rich_inputs())
    assert text1 == text2  # deterministic seed keyed on team names
