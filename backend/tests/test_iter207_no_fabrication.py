"""Iter 207 — Anti-fabrication regression suite.

Locks in the new "return None / skip prediction" behavior so we never
again render predictions built from invented baselines:

  (a) `deep_analyzer.analyze_team_form` returns None when BOTH
      API-Sports and SofaScore fail.  Previously it returned a
      fabricated `matches=10, wins=3, draws=4, losses=3, win%=30,
      goals=12, clean_sheets=30%` baseline.
  (b) `deep_analyzer.calculate_btts_probability` returns None when
      ≥3 of 6 input factors are missing.  Previously the defaults
      (scoring_consistency=70, defensive_solidity=40, h2h_btts=50,
      clean_sheet=30) produced ~64% BTTS-Yes — exactly the inverted
      signal the calibration audit flagged.
  (c) `multi_source_consensus.build_consensus` returns `None` (not
      0.5) for over_25 / btts_yes when NO source has a value.
"""
import asyncio
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from deep_analyzer import DeepFootballAnalyzer
from multi_source_consensus import build_consensus


def _run(coro):
    return asyncio.get_event_loop().run_until_complete(coro)


# ── (a) team-form must not fabricate ────────────────────────────────────

def test_analyze_team_form_returns_none_when_all_providers_fail():
    """When every upstream source (cache → API-Sports stats →
    API-Sports fixtures → SofaScore) returns nothing, the analyzer
    MUST return None — not the old league-average fabrication."""
    analyzer = DeepFootballAnalyzer(api_key="x")
    analyzer.db = None
    # Force both API-Sports endpoints + SofaScore to return empty.
    with patch.object(analyzer, "_make_request", return_value=None), \
         patch("real_data_provider.get_real_data_provider") as mock_sf:
        sf_inst = MagicMock()
        sf_inst.get_team_stats.return_value = None
        mock_sf.return_value = sf_inst
        out = _run(analyzer.analyze_team_form(team_id=999, league_id=999, season=2025))
    assert out is None, (
        f"Expected None for no-data case, got: {out!r} — "
        f"fabrication regression!"
    )


def test_analyze_team_form_does_not_return_fabricated_baseline_dict():
    """Explicit regression: the old fabricated baseline had
    matches_played=10 and win_percentage=30. Make sure we never
    return that shape again."""
    analyzer = DeepFootballAnalyzer(api_key="x")
    analyzer.db = None
    with patch.object(analyzer, "_make_request", return_value=None), \
         patch("real_data_provider.get_real_data_provider") as mock_sf:
        sf_inst = MagicMock()
        sf_inst.get_team_stats.return_value = None
        mock_sf.return_value = sf_inst
        out = _run(analyzer.analyze_team_form(123, 456, season=2025))
    # The fabricated baseline always had this exact signature.
    if out is not None:
        assert not (
            out.get("matches_played") == 10
            and out.get("wins") == 3
            and out.get("draws") == 4
            and out.get("losses") == 3
            and out.get("win_percentage") == 30.0
        ), "Fabricated league-average baseline still leaking through!"


# ── (b) BTTS skips when ≥3 of 6 factors missing ─────────────────────────

def _analyzer():
    return DeepFootballAnalyzer(api_key="x")


def test_btts_returns_none_when_all_factors_missing():
    a = _analyzer()
    result = a.calculate_btts_probability(
        home_form={}, away_form={}, h2h={}, home_is_home=True,
    )
    assert result is None


def test_btts_returns_none_when_3_factors_missing():
    a = _analyzer()
    # 3 factors present, 3 missing — should skip.
    home = {"scoring_consistency": 60, "defensive_solidity": 55}
    away = {"scoring_consistency": 65}
    h2h = {}
    result = a.calculate_btts_probability(home, away, h2h, home_is_home=True)
    assert result is None


def test_btts_computes_when_5of6_factors_present():
    """5 of 6 factors → should compute (only 1 missing < threshold)."""
    a = _analyzer()
    home = {
        "scoring_consistency": 60, "defensive_solidity": 55,
        "clean_sheet_percentage": 35, "home_avg_scored": 1.4,
        "failed_to_score": 2, "matches_played": 12,
    }
    away = {
        "scoring_consistency": 50, "defensive_solidity": 45,
        "clean_sheet_percentage": 25, "away_avg_scored": 1.1,
        "failed_to_score": 4, "matches_played": 12,
    }
    h2h = {"btts_percentage": 60}
    result = a.calculate_btts_probability(home, away, h2h, home_is_home=True)
    assert result is not None
    assert 0.15 <= result <= 0.95


def test_btts_no_longer_returns_64pct_default_for_empty_inputs():
    """Smoking-gun regression: the OLD behaviour returned ~64% BTTS-Yes
    for completely empty inputs, fabricating a confident pick."""
    a = _analyzer()
    out = a.calculate_btts_probability({}, {}, {}, home_is_home=True)
    assert out is None, (
        f"Old fabrication path produced ~0.64 for empty inputs; "
        f"got {out} instead of None — regression!"
    )


# ── (c) consensus returns None when no source has data ──────────────────

def test_consensus_over25_returns_none_when_no_source():
    """No advanced engine over_25 prob, no enhanced, no sofascore →
    consensus.over_25 must be None, not 0.5."""
    out = build_consensus(
        advanced_pred={"probabilities": {}},   # empty probs
        deep_btts=None,
        enhanced_pred=None,
        sofascore_signal=None,
    )
    assert out["over_25"] is None
    assert out["under_25"] is None


def test_consensus_btts_returns_none_when_no_source():
    out = build_consensus(
        advanced_pred={"probabilities": {}},
        deep_btts=None,
        enhanced_pred=None,
        sofascore_signal=None,
    )
    assert out["btts_yes"] is None
    assert out["btts_no"] is None


def test_consensus_btts_uses_deep_when_other_sources_silent():
    """When deep_btts has a real value, consensus must use it instead
    of returning None or fabricating 0.5."""
    out = build_consensus(
        advanced_pred={"probabilities": {}},
        deep_btts=0.62,
        enhanced_pred=None,
        sofascore_signal=None,
    )
    assert out["btts_yes"] is not None
    assert 0.50 <= out["btts_yes"] <= 0.70
