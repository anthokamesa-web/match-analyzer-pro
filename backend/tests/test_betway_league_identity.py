"""2026-11 — ``backend/betway_league_identity`` unit tests.

These pin the behaviour the regression cases depend on
(regressions 1 Algeria/Ligue 1 ≠ France/Ligue 1, 2 Nigeria PL stays
discoverable alongside England/Ukraine, 3 Italy & Brazil Serie A
coexist, 4 esports exclusion, 8 identity preserves original
creation data).
"""
from __future__ import annotations

import pytest

from betway_league_identity import (
    IDENTITY_VERSION,
    LeagueIdentity,
    build_identity,
    canonical_country_name,
    country_match_key,
    fold_accents,
    identity_cache_key,
    is_esports_identity,
    is_international_country,
    league_match_key,
    normalise_text,
    parse_cache_key,
)


# ─── accents / normalisation ─────────────────────────────────────


def test_accent_folding_matches_plain_ascii():
    assert fold_accents("Türkiye") == "Turkiye"
    assert fold_accents("Revelação") == "Revelacao"
    # Idempotent on plain ASCII.
    assert fold_accents("Ligue 1") == "Ligue 1"


def test_normalise_collapses_whitespace_and_lowercases():
    assert normalise_text("  La   Liga  2 ") == "la liga 2"
    assert normalise_text("Türkiye Süper Lig") == "turkiye super lig"


# ─── country alias policy ────────────────────────────────────────


@pytest.mark.parametrize(
    "variant,expected",
    [
        ("USA",                       "unitedstates"),
        ("U.S.A.",                    "unitedstates"),
        ("United States",             "unitedstates"),
        ("United States of America",  "unitedstates"),
        ("Türkiye",                   "turkey"),
        ("Turkey",                    "turkey"),
        ("South Korea",               "southkorea"),
        ("Korea Republic",            "southkorea"),
        ("FYR Macedonia",             "northmacedonia"),
        ("North Macedonia",           "northmacedonia"),
        ("Ivory Coast",               "ivorycoast"),
        ("Côte d'Ivoire",             "ivorycoast"),
    ],
)
def test_country_match_key_aliases(variant, expected):
    assert country_match_key(variant) == expected


def test_canonical_country_name_display_ready():
    assert canonical_country_name("USA") == "United States"
    assert canonical_country_name("Türkiye") == "Turkey"
    # Unknown countries get a title-cased fallback, NOT a guess at
    # mapping to a different country.
    assert canonical_country_name("Pangea") == "Pangea"
    # Empty → None (so the UI shows "—" instead of inventing).
    assert canonical_country_name(None) is None
    assert canonical_country_name("") is None


# ─── international buckets ───────────────────────────────────────


@pytest.mark.parametrize(
    "bucket",
    ["World", "UEFA", "AFC", "CAF", "CONCACAF", "Europe", "Asia",
     "South America", "UEFA International Competitions",
     "CAF International Competitions"],
)
def test_international_bucket_detection(bucket):
    assert is_international_country(bucket) is True


def test_sovereign_countries_are_not_international():
    for c in ("England", "Algeria", "Italy", "Brazil", "Türkiye"):
        assert is_international_country(c) is False


# ─── esports predicate (regression 4) ────────────────────────────


@pytest.mark.parametrize(
    "country,league",
    [
        (None,         "Esoccer Battle - 8 mins play"),
        ("Esoccer",    "Valhalla Cup"),
        (None,         "Valkyrie Cup"),
        (None,         "GT Leagues"),
        (None,         "AdriaticLeague"),
        ("E-Sports",   "Dota 2"),
        (None,         "Esports Battle"),
        # Confederation prefix MUST NOT bypass — "UEFA Esoccer" is
        # still esports.
        ("UEFA",       "UEFA Esoccer Cup"),
    ],
)
def test_esports_excluded(country, league):
    assert is_esports_identity(country=country, league=league) is True


@pytest.mark.parametrize(
    "country,league",
    [
        ("England",      "Premier League U18"),
        ("Spain",        "Primera Division Women"),
        ("Germany",      "Bundesliga II"),
        ("Italy",        "Serie A"),
        ("Brazil",       "Serie A"),
        ("Portugal",     "Liga Revelação Sub-23"),
        # "Reserve" sides are real football, not virtual.
        ("Scotland",     "Premiership Reserves"),
    ],
)
def test_real_football_not_flagged_as_esports(country, league):
    assert is_esports_identity(country=country, league=league) is False


def test_esports_alias_also_triggers():
    assert is_esports_identity(
        country="England", league="Premier League",
        aliases=("Esoccer Live Arena",),
    ) is True


# ─── LeagueIdentity + cache keys (regressions 1, 2, 3) ──────────


def test_identity_resolution_requires_country_or_intl():
    naked = build_identity(league="Ligue 1")
    assert naked.is_resolved() is False

    uefa = build_identity(country="UEFA", league="Champions League")
    assert uefa.is_resolved() is True
    assert uefa.international is True

    algeria = build_identity(country="Algeria", league="Ligue 1")
    assert algeria.is_resolved() is True
    assert algeria.international is False


def test_identity_cache_keys_scope_by_country():
    """Regressions 1 & 3 — Algeria/Ligue 1 and France/Ligue 1 must
    resolve to DIFFERENT cache keys so one cannot overwrite the
    other.  Likewise Italy/Serie A and Brazil/Serie A."""
    algeria = build_identity(country="Algeria", league="Ligue 1").cache_key()
    france  = build_identity(country="France",  league="Ligue 1").cache_key()
    assert algeria != france

    italy  = build_identity(country="Italy",  league="Serie A").cache_key()
    brazil = build_identity(country="Brazil", league="Serie A").cache_key()
    assert italy != brazil

    # Same (country, league) → same key, regardless of slug drift.
    i1 = build_identity(country="Italy", league="Serie A", league_slug="serie-a-2024")
    i2 = build_identity(country="Italy", league="Serie A", league_slug="serie-a")
    assert i1.cache_key() == i2.cache_key()


def test_identity_cache_keys_round_trip():
    ident = build_identity(country="Nigeria", league="Premier League")
    parsed = parse_cache_key(ident.cache_key())
    assert parsed is not None
    assert parsed["version"] == IDENTITY_VERSION
    assert parsed["country_key"] == "nigeria"
    assert parsed["league_key"] == "premierleague"
    assert parsed["international"] is False


def test_same_league_name_different_countries_is_discoverable():
    """Regression 2 — Nigeria Premier League must stay distinct
    from England and Ukraine."""
    england = build_identity(country="England",  league="Premier League").cache_key()
    ukraine = build_identity(country="Ukraine",  league="Premier League").cache_key()
    nigeria = build_identity(country="Nigeria",  league="Premier League").cache_key()
    assert len({england, ukraine, nigeria}) == 3


def test_intl_identity_without_country_but_with_confederation_prefix():
    """UEFA Nations League / AFC Asian Cup — no country param but
    the league name itself declares intl.  country_key stays ''."""
    ident = build_identity(league="UEFA Nations League")
    assert ident.international is True
    assert ident.country_key == ""
    # Still resolved because an intl identity with a league counts.
    assert ident.is_resolved() is True


def test_bare_confederation_without_league_is_unresolved():
    ident = build_identity(country="UEFA")
    assert ident.is_resolved() is False  # no competition name


# ─── esports flag on built identity (regression 4) ──────────────


def test_build_identity_marks_esports_rows():
    esoccer = build_identity(country="Esoccer", league="Battle - 8 mins play")
    assert esoccer.is_esports() is True

    # "UEFA Esoccer" must still be rejected despite the UEFA prefix.
    conf_esports = build_identity(country="UEFA", league="UEFA Esoccer Cup")
    assert conf_esports.is_esports() is True


def test_build_identity_preserves_display_and_slug_separately():
    ident = build_identity(
        country="Türkiye",
        league="Süper Lig",
        country_slug="turkey",
        league_slug="super-lig",
        betway_event_id="12345",
        source="calendar",
    )
    # Match keys are accent-folded.
    assert ident.country_key == "turkey"
    assert ident.league_key == "superlig"
    # Display names stay faithful to Betway for the UI.
    assert ident.country_display == "Türkiye"
    assert ident.league_display == "Süper Lig"
    assert ident.country_slug == "turkey"
    assert ident.league_slug == "super-lig"
    assert ident.betway_event_id == "12345"
    assert ident.source == "calendar"


# ─── round-trip (regression 8 — to_dict / from_dict preserves
# original metadata so whitelist upserts don't reset created_at) ───


def test_identity_to_dict_from_dict_round_trip():
    ident = build_identity(
        country="Italy", league="Serie A",
        country_slug="italy", league_slug="serie-a",
        aliases=("Serie A TIM",),
        source="whitelist",
    )
    restored = LeagueIdentity.from_dict(ident.to_dict())
    assert restored == ident


def test_identity_from_dict_ignores_unknown_fields():
    """Guards against a future schema addition breaking older
    reload paths — unknown keys are silently dropped."""
    raw = {
        "country_key": "spain",
        "league_key": "laliga",
        "country_display": "Spain",
        "league_display": "La Liga",
        "aliases": ["Primera Division"],
        "version": IDENTITY_VERSION,
        # not part of the schema:
        "mystery_future_field": "ignored",
    }
    ident = LeagueIdentity.from_dict(raw)
    assert ident.country_key == "spain"
    assert ident.aliases == ("Primera Division",)


def test_parse_cache_key_rejects_malformed_input():
    assert parse_cache_key(None) is None
    assert parse_cache_key("") is None
    assert parse_cache_key("not-a-key") is None
    # Wrong version char.
    assert parse_cache_key("v1::x::italy::seriea") is None


# ─── never-infer-country-from-name (spec invariant) ────────────


def test_build_identity_does_not_guess_country_from_league_name():
    """Caller gave no country and the league name is NOT an intl
    marker — identity stays unresolved with country_key='' even
    though the name "Premier League" historically lived in
    England."""
    ident = build_identity(league="Premier League")
    assert ident.country_key == ""
    assert ident.international is False
    assert ident.is_resolved() is False
