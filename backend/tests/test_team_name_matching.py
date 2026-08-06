"""Iter 203h — Shared team-name matcher tests."""
import sys, os
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from team_name_matching import (
    name_match, name_norm, strong_tokens, edit_distance, fuzzy_token_match,
)


# ── Positives — clubs that MUST match across data sources ───────────────

POSITIVES = [
    ("KAC Marrakech", "KACM Marrakesh"),       # transliteration drift
    ("Marrakech FC", "Marrakesh"),
    ("Wydad Casablanca", "Wydad AC"),          # club-form noise
    ("WAC Casablanca", "Wydad Casablanca"),
    ("Olympic Safi", "Olympique Safi"),        # Romance suffix
    ("Olympique Safi", "Olympic Safi"),
    ("Manchester United", "Man United"),       # abbreviation prefix
    ("Inter Milan", "Internazionale"),         # strict prefix
    ("Manchester United", "Manchester United"),
    ("FC Barcelona", "Barcelona"),
]

# ── Negatives — distinct clubs that MUST stay separate ──────────────────

NEGATIVES = [
    ("Real Madrid", "Atletico Madrid"),
    ("Real Madrid", "Real Sociedad"),
    ("Real Madrid", "Real Betis"),
    ("Manchester United", "Manchester City"),
    ("Bayern Munich", "Borussia Monchengladbach"),
    ("Lens", "Lyon"),
    ("Olympic Safi", "Olympic Marseille"),
    ("Ajax", "Ajaccio"),
    ("Madrid", "Milan"),
    ("Malaga", "Madrid"),
    ("Madrid", "Madrigal"),                    # near-prefix gate keeps apart
]


def test_positives_all_match():
    for a, b in POSITIVES:
        assert name_match(a, b) is True, f"expected MATCH: {a!r} vs {b!r}"


def test_negatives_all_distinct():
    for a, b in NEGATIVES:
        assert name_match(a, b) is False, f"expected DISTINCT: {a!r} vs {b!r}"


def test_name_match_is_symmetric():
    for a, b in POSITIVES + NEGATIVES:
        assert name_match(a, b) == name_match(b, a), \
            f"asymmetric for {a!r} vs {b!r}"


def test_name_norm_lowercases_and_strips_punct():
    assert name_norm("F.C. Barcelona") == "fc barcelona"
    assert name_norm("Real-Madrid") == "real madrid"
    assert name_norm("  Bayern  ") == "bayern"
    assert name_norm("") == ""


def test_strong_tokens_drops_club_noise():
    assert strong_tokens("FC Barcelona") == {"barcelona"}
    assert strong_tokens("Manchester United FC") == {"manchester", "united"}
    # All-noise input has no strong tokens.
    assert strong_tokens("FC AC SC") == set()


def test_edit_distance_basic():
    assert edit_distance("foo", "foo") == 0
    assert edit_distance("marrakech", "marrakesh") == 1
    # Cap returns cap+1 when exceeded.
    assert edit_distance("madrid", "milan", cap=2) == 3


def test_fuzzy_token_match_handles_prefix_and_edit_distance():
    # Edit-distance ≤ 2 path.
    assert fuzzy_token_match({"marrakech"}, {"marrakesh"}) is True
    # Strict-prefix path.
    assert fuzzy_token_match({"inter"}, {"internazionale"}) is True
    # Near-prefix path (Olympic ↔ Olympique).
    assert fuzzy_token_match({"olympic"}, {"olympique"}) is True
    # Negative — distinct roots that share only short prefix.
    assert fuzzy_token_match({"madrid"}, {"madrigal"}) is False


def test_shared_matcher_used_by_all_three_modules():
    """Smoke test — the three consumers must export wrappers that
    return the same answers as the canonical matcher."""
    from betsapi_live_stats import _name_match as bs
    from settled_fixture_finder import _name_match as sff
    from routes.betway_coach_routes import _name_match as cr
    for a, b in POSITIVES + NEGATIVES:
        expected = name_match(a, b)
        assert bs(a, b) == expected, f"betsapi diverged on {a}/{b}"
        assert sff(a, b) == expected, f"settled_fixture_finder diverged on {a}/{b}"
        assert cr(a, b) == expected, f"betway_coach_routes diverged on {a}/{b}"


if __name__ == "__main__":
    import pytest
    pytest.main([__file__, "-v"])
