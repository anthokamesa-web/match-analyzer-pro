"""Iter 87 — Deterministic cross-provider match + market tests.

Covers every category the spec §21 (match reconciliation) and §22
(market mapping) demand.  All tests are hermetic — no network, no
Mongo — so they run under 1s and gate CI."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from canonical_event_resolver import (
    CanonicalFixture,
    MatchStatus,
    ProviderFixtureCandidate,
    reconcile_fixture,
    score_candidate,
)
from canonical_market_taxonomy import (
    REGISTRY,
    Period,
    Scope,
    Side,
    from_provider_label,
    markets_equivalent,
    parse_handicap,
    parse_line,
    parse_market_label,
    registry_size,
    resolve_selection,
)


# ────────────────────────────────────────────────────────────────
# §21 — Cross-provider matching
# ────────────────────────────────────────────────────────────────
def _canon(home, away, comp, kickoff=None, season="2025/26"):
    return CanonicalFixture(
        canonical_event_id="evt-1",
        home_team=home, away_team=away,
        competition=comp, season=season,
        kickoff_utc=kickoff,
    )


def _cand(home, away, comp, kickoff=None, provider="betway", pid="b1", season="2025/26"):
    return ProviderFixtureCandidate(
        provider=provider, provider_event_id=pid,
        home_team=home, away_team=away,
        competition=comp, season=season,
        kickoff_utc=kickoff,
    )


KICKOFF = datetime(2026, 2, 10, 19, 30, tzinfo=timezone.utc)


def test_exact_team_name_match_passes():
    canon = _canon("Chelsea", "Arsenal", "Premier League", KICKOFF)
    r = reconcile_fixture(canon, [_cand("Chelsea", "Arsenal", "Premier League", KICKOFF)])
    assert r.status == MatchStatus.MATCHED
    assert r.confidence >= 0.95
    assert r.is_executable()


def test_common_abbreviation_matches_via_alias_db():
    canon = _canon("Manchester United", "Chelsea", "Premier League", KICKOFF)
    r = reconcile_fixture(canon, [_cand("Man Utd", "Chelsea", "Premier League", KICKOFF)])
    assert r.status == MatchStatus.MATCHED
    assert r.confidence >= 0.85


def test_known_alias_matches():
    canon = _canon("Paris Saint-Germain", "Marseille", "Ligue 1", KICKOFF)
    r = reconcile_fixture(canon, [_cand("PSG", "Marseille", "Ligue 1", KICKOFF)])
    assert r.status == MatchStatus.MATCHED


def test_punctuation_differences_do_not_block_match():
    canon = _canon("1899 Hoffenheim", "Bayern München", "Bundesliga", KICKOFF)
    r = reconcile_fixture(canon, [_cand("Hoffenheim", "Bayern Munchen", "Bundesliga", KICKOFF)])
    assert r.status == MatchStatus.MATCHED


def test_unicode_accents_do_not_block_match():
    canon = _canon("Atlético Madrid", "Barcelona", "La Liga", KICKOFF)
    r = reconcile_fixture(canon, [_cand("Atletico Madrid", "Barcelona", "La Liga", KICKOFF)])
    assert r.status == MatchStatus.MATCHED


def test_youth_team_rejected_even_if_name_token_matches():
    canon = _canon("Chelsea", "Arsenal", "Premier League", KICKOFF)
    r = reconcile_fixture(canon, [_cand("Chelsea U19", "Arsenal U19", "Premier League U19", KICKOFF)])
    assert r.status == MatchStatus.NAME_MISMATCH


def test_women_team_rejected_even_if_name_token_matches():
    canon = _canon("Chelsea", "Arsenal", "Premier League", KICKOFF)
    r = reconcile_fixture(canon, [_cand("Chelsea Women", "Arsenal Women", "WSL", KICKOFF)])
    assert r.status == MatchStatus.NAME_MISMATCH


def test_reserves_team_rejected():
    canon = _canon("Barcelona", "Real Madrid", "La Liga", KICKOFF)
    r = reconcile_fixture(canon, [_cand("Barcelona B", "Real Madrid Reserves", "Segunda B", KICKOFF)])
    assert r.status == MatchStatus.NAME_MISMATCH


def test_reversed_home_away_flagged_not_matched():
    canon = _canon("Chelsea", "Arsenal", "Premier League", KICKOFF)
    # Same two clubs but swapped — this could flip a market orientation.
    r = reconcile_fixture(canon, [_cand("Arsenal", "Chelsea", "Premier League", KICKOFF)])
    assert r.status == MatchStatus.REVERSED_HOME_AWAY
    assert not r.is_executable()


def test_different_competition_rejected():
    canon = _canon("Chelsea", "Arsenal", "Premier League", KICKOFF)
    r = reconcile_fixture(canon, [_cand("Chelsea", "Arsenal", "FA Cup", KICKOFF)])
    assert r.status == MatchStatus.DIFFERENT_COMPETITION


def test_kickoff_outside_tolerance_rejected():
    canon = _canon("Chelsea", "Arsenal", "Premier League", KICKOFF)
    bad = KICKOFF + timedelta(hours=6)
    r = reconcile_fixture(canon, [_cand("Chelsea", "Arsenal", "Premier League", bad)])
    assert r.status == MatchStatus.DIFFERENT_KICKOFF


def test_kickoff_inside_tolerance_passes():
    canon = _canon("Chelsea", "Arsenal", "Premier League", KICKOFF)
    r = reconcile_fixture(canon, [_cand("Chelsea", "Arsenal", "Premier League", KICKOFF + timedelta(minutes=20))])
    assert r.status == MatchStatus.MATCHED


def test_timezone_naive_kickoff_treated_as_utc():
    canon = _canon("Chelsea", "Arsenal", "Premier League",
                   datetime(2026, 2, 10, 19, 30))                        # naive
    r = reconcile_fixture(canon, [_cand("Chelsea", "Arsenal", "Premier League", KICKOFF)])
    assert r.status == MatchStatus.MATCHED


def test_ambiguous_two_viable_candidates_blocks_execution():
    canon = _canon("Chelsea", "Arsenal", "Premier League", KICKOFF)
    # Two near-identical candidates on different provider_ids — must not
    # auto-pick either.
    cands = [
        _cand("Chelsea", "Arsenal", "Premier League", KICKOFF, pid="b1"),
        _cand("Chelsea", "Arsenal", "Premier League", KICKOFF, pid="b2"),
    ]
    r = reconcile_fixture(canon, cands)
    # Both score 1.00 → tie → AMBIGUOUS.
    assert r.status == MatchStatus.AMBIGUOUS
    assert not r.is_executable()


def test_unmatched_when_no_candidates_given():
    canon = _canon("Chelsea", "Arsenal", "Premier League", KICKOFF)
    r = reconcile_fixture(canon, [])
    assert r.status == MatchStatus.UNMATCHED
    assert r.confidence == 0.0


def test_matched_with_highest_confidence_wins_over_weaker():
    canon = _canon("Chelsea", "Arsenal", "Premier League", KICKOFF)
    # One strong, one weaker (wrong competition — fails).
    r = reconcile_fixture(canon, [
        _cand("Chelsea", "Arsenal", "FA Cup", KICKOFF, pid="weak"),
        _cand("Chelsea", "Arsenal", "Premier League", KICKOFF, pid="strong"),
    ])
    assert r.status == MatchStatus.MATCHED
    assert r.best_candidate.provider_event_id == "strong"


def test_confidence_breakdown_included_in_result():
    canon = _canon("Chelsea", "Arsenal", "Premier League", KICKOFF)
    r = reconcile_fixture(canon, [_cand("Chelsea", "Arsenal", "Premier League", KICKOFF)])
    assert "confidence_breakdown" in r.detail


# ────────────────────────────────────────────────────────────────
# §22 — Market mapping tests
# ────────────────────────────────────────────────────────────────
def test_registry_has_every_core_market():
    for key in ("FT_1X2", "FT_DOUBLE_CHANCE", "FT_DNB", "FT_OU_GOALS",
                "FT_BTTS", "HT_1X2", "HT_OU_GOALS", "HT_BTTS",
                "FT_ASIAN_HANDICAP", "FT_EUROPEAN_HANDICAP",
                "FT_CORRECT_SCORE", "HT_FT", "GOAL_BEFORE_15",
                "FT_CORNERS_OU", "FT_CARDS_OU",
                "FT_HOME_OU_GOALS", "FT_AWAY_OU_GOALS"):
        assert key in REGISTRY, f"missing canonical market: {key}"


@pytest.mark.parametrize("label,expected", [
    ("Match Winner",       "FT_1X2"),
    ("1X2",                "FT_1X2"),
    ("FT Result",          "FT_1X2"),
    ("Full Time Result",   "FT_1X2"),
    ("Match Result",       "FT_1X2"),
    ("Double Chance",      "FT_DOUBLE_CHANCE"),
    ("Draw No Bet",        "FT_DNB"),
    ("Over/Under",         "FT_OU_GOALS"),
    ("Goals Over/Under",   "FT_OU_GOALS"),
    ("Both Teams To Score","FT_BTTS"),
    ("BTTS",               "FT_BTTS"),
    ("First Half Result",  "HT_1X2"),
    ("Half Time Result",   "HT_1X2"),
    ("Half-Time BTTS",     "HT_BTTS"),
    ("HT BTTS",            "HT_BTTS"),
    ("First Half Goals",   "HT_OU_GOALS"),
    ("Asian Handicap",     "FT_ASIAN_HANDICAP"),
    ("European Handicap",  "FT_EUROPEAN_HANDICAP"),
    ("Correct Score",      "FT_CORRECT_SCORE"),
    ("Halftime/Fulltime",  "HT_FT"),
    ("Corners",            "FT_CORNERS_OU"),
    ("Cards",              "FT_CARDS_OU"),
])
def test_provider_label_maps_to_canonical_key(label, expected):
    assert from_provider_label(label) == expected


def test_unknown_label_returns_none_not_a_guess():
    assert from_provider_label("Weirdo Special Market") is None


def test_ft_result_vs_ht_result_are_different_markets():
    # Spec §22: full-time result ≠ halftime result.
    assert from_provider_label("Full Time Result") != from_provider_label("Half Time Result")


def test_ft_goals_vs_ht_goals_are_different_markets():
    assert from_provider_label("Over/Under") != from_provider_label("First Half Goals")


def test_ft_btts_vs_ht_btts_are_different_markets():
    assert from_provider_label("BTTS") != from_provider_label("HT BTTS")


def test_double_chance_not_equivalent_to_dnb():
    assert from_provider_label("Double Chance") != from_provider_label("Draw No Bet")


def test_asian_handicap_not_equivalent_to_european_handicap():
    assert from_provider_label("Asian Handicap") != from_provider_label("European Handicap")


def test_match_total_goals_vs_home_team_goals_are_different():
    assert from_provider_label("Total Goals") != from_provider_label("Home Team Goals")


# ────────────────────────────────────────────────────────────────
# Parameter extraction + equivalence
# ────────────────────────────────────────────────────────────────
@pytest.mark.parametrize("label,expected_line", [
    ("Over 2.5 Goals",          2.5),
    ("Under 2.5 Goals",         2.5),
    ("Over 0.5 HT",             0.5),
    ("Over 3.5 Goals",          3.5),
])
def test_parse_line_extracts_total(label, expected_line):
    assert parse_line(label) == expected_line


def test_parse_handicap_extracts_signed_value():
    assert parse_handicap("Home +1.5") == 1.5
    assert parse_handicap("Away -0.5") == -0.5


def test_full_market_label_parse_returns_structured_dict():
    out = parse_market_label("Over 2.5 Goals")
    assert out["canonical_key"] is None       # label itself isn't a market name
    out = parse_market_label("Over/Under")
    assert out["canonical_key"] == "FT_OU_GOALS"


def test_markets_equivalent_rejects_different_lines():
    # Over 2.5 FT ≠ Over 3.5 FT even though both are canonical OU.
    assert markets_equivalent("FT_OU_GOALS", 2.5, None, "FT_OU_GOALS", 2.5, None) is True
    assert markets_equivalent("FT_OU_GOALS", 2.5, None, "FT_OU_GOALS", 3.5, None) is False


def test_markets_equivalent_rejects_different_handicaps():
    assert markets_equivalent("FT_ASIAN_HANDICAP", None, 1.5, "FT_ASIAN_HANDICAP", None, 1.5) is True
    assert markets_equivalent("FT_ASIAN_HANDICAP", None, 1.5, "FT_ASIAN_HANDICAP", None, 0.5) is False


def test_markets_equivalent_never_mixes_different_canonical_keys():
    # Even if lines agree, FT_OU and HT_OU are different markets.
    assert markets_equivalent("FT_OU_GOALS", 2.5, None, "HT_OU_GOALS", 2.5, None) is False


# ────────────────────────────────────────────────────────────────
# Selection resolution — side-aware per market
# ────────────────────────────────────────────────────────────────
def test_home_selection_resolves_on_ft_1x2():
    assert resolve_selection("FT_1X2", "Home") == Side.HOME
    assert resolve_selection("FT_1X2", "1") == Side.HOME
    assert resolve_selection("FT_1X2", "Home Win") == Side.HOME


def test_draw_selection_resolves_on_ft_1x2():
    assert resolve_selection("FT_1X2", "X") == Side.DRAW
    assert resolve_selection("FT_1X2", "Draw") == Side.DRAW


def test_away_selection_resolves_on_ft_1x2():
    assert resolve_selection("FT_1X2", "2") == Side.AWAY
    assert resolve_selection("FT_1X2", "Away Win") == Side.AWAY


def test_over_resolves_on_total_market():
    assert resolve_selection("FT_OU_GOALS", "Over 2.5") == Side.OVER
    assert resolve_selection("FT_OU_GOALS", "Under 2.5 Goals") == Side.UNDER


def test_yes_no_resolves_on_btts():
    assert resolve_selection("FT_BTTS", "Yes") == Side.YES
    assert resolve_selection("FT_BTTS", "No") == Side.NO


def test_double_chance_sides():
    assert resolve_selection("FT_DOUBLE_CHANCE", "1X") == Side.HOME_OR_DRAW
    assert resolve_selection("FT_DOUBLE_CHANCE", "Home or Draw") == Side.HOME_OR_DRAW
    assert resolve_selection("FT_DOUBLE_CHANCE", "X2") == Side.DRAW_OR_AWAY
    assert resolve_selection("FT_DOUBLE_CHANCE", "12") == Side.HOME_OR_AWAY


def test_home_label_rejected_on_boolean_market():
    """Spec: 'Home' is NOT a valid selection on a BTTS market — must
    NOT silently map to Side.YES or anything else."""
    assert resolve_selection("FT_BTTS", "Home") is None


def test_yes_label_rejected_on_three_way_market():
    """Spec: 'Yes' is NOT a valid selection on FT_1X2 — must return None."""
    assert resolve_selection("FT_1X2", "Yes") is None


def test_unknown_market_key_returns_none():
    assert resolve_selection("WEIRDO_UNKNOWN_MARKET", "Home") is None


def test_registry_size_sane():
    # We should carry at least the 17 core markets.
    assert registry_size() >= 17
