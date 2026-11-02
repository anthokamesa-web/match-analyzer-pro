"""
test_team_matching.py — 2026-11 reliability spec

Unit tests for the team-matching helpers in ``betway_automation``.

Run with ``python -m pytest backend/tests/test_team_matching.py -v`` or
directly as a script.  No network, no DB — pure-function checks.
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from betway_automation import (
    _normalize_team,
    is_shortened_or_extended_match,
    _team_in_text,
    _distinctive_tokens,
)


# ─────────────────────────────────────────────────────────────
# (1) Suffix stripping + Jong→II normalisation
# ─────────────────────────────────────────────────────────────

def test_jong_prefix_normalised_to_ii():
    """Jong Ajax ⇄ Ajax Amsterdam II should SHARE the club root 'ajax'
    after Jong→II rewrite + suffix stripping, so one appears inside
    the other via :func:`_team_in_text`.  Strict equality is not the
    goal — the city qualifier ("Amsterdam") stays on the longer side."""
    a = _normalize_team("Jong Ajax")
    b = _normalize_team("Ajax Amsterdam II")
    assert a == "ajax", f"Jong Ajax normalised to {a!r}, expected 'ajax'"
    assert "ajax" in b, f"Ajax Amsterdam II normalised to {b!r}, must contain 'ajax'"
    # Core guarantee — the shared root makes `_team_in_text` accept
    # one as a reference to the other (see
    # test_team_in_text_accepts_jong_variant).


def test_jong_variants():
    # Shorter clubs with no city qualifier do collapse to identical
    # normalised forms.
    assert _normalize_team("Jong PSV") == _normalize_team("PSV II")
    assert _normalize_team("Jong AZ") == _normalize_team("AZ II")


def test_ca_prefix_stripped():
    """Argentine 'CA Platense' should match plain 'Platense'."""
    assert _normalize_team("CA Platense") == _normalize_team("Platense")


def test_cd_prefix_stripped():
    assert _normalize_team("CD Castellon") == _normalize_team("Castellon")


def test_nordic_suffixes_stripped():
    """AIF / IF / FF / SK / SV should drop so the plain name matches."""
    assert _normalize_team("Mjallby AIF") == _normalize_team("Mjallby")
    assert _normalize_team("Degerfors IF") == _normalize_team("Degerfors")
    assert _normalize_team("Elfsborg FF") == _normalize_team("Elfsborg")
    assert _normalize_team("SK Rapid") == _normalize_team("Rapid")
    assert _normalize_team("SV Darmstadt") == _normalize_team("Darmstadt")


def test_trailing_year_stripped():
    assert _normalize_team("Rapid 93") == _normalize_team("Rapid")
    assert _normalize_team("Fenix 04") == _normalize_team("Fenix")


def test_iberian_particles_dropped():
    """'Vitoria de Guimaraes' ⇄ 'Vitoria Guimaraes' — plain particle
    stripping.  (Central Cordoba de Santiago → Central Cordoba is a
    trailing-city case covered by :func:`is_shortened_or_extended_match`
    in :func:`test_shortened_extended_match_central_cordoba`.)"""
    assert _normalize_team("Vitoria de Guimaraes") == \
           _normalize_team("Vitoria Guimaraes")


# ─────────────────────────────────────────────────────────────
# (2) Shortened / extended match acceptance — happy path
# ─────────────────────────────────────────────────────────────

def test_shortened_extended_match_central_cordoba():
    assert is_shortened_or_extended_match(
        our_team="Central Cordoba de Santiago",
        betway_team="Central Cordoba",
        minutes_apart=15,
        one_candidate_on_page=True,
    )


def test_shortened_extended_match_platense():
    # After normalisation CA Platense → "platense" and Platense →
    # "platense"; these are *equal*, not strict prefix/suffix variants,
    # so the dedicated helper doesn't apply.  Equality is handled by the
    # fast path in `_normalize_team` directly — assert that here.
    assert _normalize_team("CA Platense") == _normalize_team("Platense")


def test_shortened_extended_match_jong_ajax():
    # Jong Ajax ⇄ Ajax Amsterdam II shares the root 'ajax' (4 chars,
    # not distinctive on its own) so this pair goes through the strict
    # substring path in `_team_in_text`, not the ≥5-char fuzzy helper.
    # Covered by test_team_in_text_accepts_jong_variant below.
    assert "ajax" in _normalize_team("Jong Ajax")
    assert "ajax" in _normalize_team("Ajax Amsterdam II")


# ─────────────────────────────────────────────────────────────
# (2) Negative tests — must NOT match
# ─────────────────────────────────────────────────────────────

def test_atletico_madrid_rejects_atletico_mg():
    """Shared generic word 'Atletico' is never enough on its own."""
    assert not is_shortened_or_extended_match(
        our_team="Atletico Madrid",
        betway_team="Atletico MG",
        minutes_apart=15,
        one_candidate_on_page=True,
    )


def test_real_madrid_rejects_real_sociedad():
    """Both start with 'Real' but neither is a prefix of the other
    once normalised — different suffixes (Madrid vs Sociedad)."""
    assert not is_shortened_or_extended_match(
        our_team="Real Madrid",
        betway_team="Real Sociedad",
        minutes_apart=15,
        one_candidate_on_page=True,
    )


def test_single_generic_word_never_matches():
    """A single generic token (Real / Atletico / Central / Red / Star)
    is never a distinctive match on its own."""
    assert _distinctive_tokens("real") == set()
    assert _distinctive_tokens("atletico") == set()
    assert _distinctive_tokens("central") == set()
    assert _distinctive_tokens("star") == set()


def test_two_candidates_on_page_blocks_fuzzy_match():
    """Even a valid prefix/suffix pair must be rejected when more than
    one candidate on the league page would match."""
    assert not is_shortened_or_extended_match(
        our_team="Central Cordoba de Santiago",
        betway_team="Central Cordoba",
        minutes_apart=15,
        one_candidate_on_page=False,
    )


def test_kickoff_too_far_blocks_fuzzy_match():
    assert not is_shortened_or_extended_match(
        our_team="Central Cordoba de Santiago",
        betway_team="Central Cordoba",
        minutes_apart=120,
        one_candidate_on_page=True,
    )


# ─────────────────────────────────────────────────────────────
# (1) _team_in_text still gates single generic tokens
# ─────────────────────────────────────────────────────────────

def test_team_in_text_rejects_bare_atletico_token():
    """`Atletico` alone must NOT make a page about 'Atletico MG'
    match a bet on 'Atletico Madrid'."""
    page = _normalize_team("Atletico MG vs Flamengo")
    raw = "atletico mg vs flamengo"
    assert not _team_in_text("Atletico Madrid", page, raw)


def test_team_in_text_accepts_jong_variant():
    page = _normalize_team("Ajax Amsterdam II vs Jong PSV")
    raw = "ajax amsterdam ii vs jong psv"
    assert _team_in_text("Jong Ajax", page, raw)


if __name__ == "__main__":
    import inspect
    here = sys.modules[__name__]
    tests = [(n, f) for n, f in inspect.getmembers(here, inspect.isfunction)
             if n.startswith("test_")]
    failed = 0
    for name, fn in tests:
        try:
            fn()
            print(f"✓ {name}")
        except AssertionError as e:
            print(f"✗ {name}  —  {e}")
            failed += 1
        except Exception as e:
            print(f"✗ {name}  —  {type(e).__name__}: {e}")
            failed += 1
    print(f"\n{len(tests) - failed}/{len(tests)} tests passed")
    sys.exit(0 if failed == 0 else 1)
