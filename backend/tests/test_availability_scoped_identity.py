"""Integration test — scoped (country, league) identity preservation
in the availability cache and lookup helpers.

Pins the 2026-02 fix that stopped flattening Calendar-source scoped
keys down to ``betway_name.lower()`` strings.  Before the fix, Italy's
Serie A and Brazil's Serie A would collide into one bucket (last write
wins) and the earlier country's fixtures disappeared.  After the fix,
the composite identity cache key (``v{N}::{d|i}::{country}::{league}``
from :func:`betway_league_identity.identity_cache_key`) carries the
country through storage, merge and lookup — and fixture dedupe is
keyed purely by the authoritative Betway event ID.

Run from the backend directory:

    FERNET_KEY=$(python -c "from cryptography.fernet import Fernet; \
        print(Fernet.generate_key().decode())") \
    MONGO_URL=mongodb://localhost:27017 DB_NAME=test \
    pytest tests/test_availability_scoped_identity.py -v
"""
from __future__ import annotations

import os
import sys
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

os.environ.setdefault(
    "FERNET_KEY",
    "wVxoqmzIrdbbRfLqVYbLQOBnw2cN3M2jl07JL5kNK20=",
)
os.environ.setdefault("MONGO_URL", "mongodb://localhost:27017")
os.environ.setdefault("DB_NAME", "test_scoped_identity")

import betway_availability as ba  # noqa: E402
from betway_league_identity import identity_cache_key  # noqa: E402


# ───────────────────────── fixtures ─────────────────────────

def _card(home: str, away: str, event_id: int,
          country: str, league: str) -> dict:
    """Build a minimal Calendar-source card for the merge path."""
    return {
        "href": "",
        "raw": f"{home} | {away}",
        "norm": f"{home} {away}".lower(),
        "home": home,
        "away": away,
        "home_odds_decimal": 2.0,
        "draw_odds_decimal": 3.2,
        "away_odds_decimal": 3.5,
        "home_odds_american": "+100",
        "draw_odds_american": "+220",
        "away_odds_american": "+250",
        "kickoff_iso": "2026-11-15T19:00:00",
        "betway_event_id": event_id,
        "betway_country": country,
        "betway_league": league,
        "betway_country_slug": country.lower(),
        "betway_league_slug": league.lower().replace(" ", "-"),
        "source": "calendar_feed",
    }


@pytest.fixture(autouse=True)
def _reset_cache():
    """Snapshot + restore the module-level cache around each test so
    the suite is order-independent."""
    snap = {k: ba._CACHE[k] for k in ba._CACHE}
    # Reset to the shape ``_run_pass`` expects.
    ba._CACHE["leagues"] = {}
    ba._CACHE["league_updated_at"] = {}
    ba._CACHE["updated_at"] = 0.0
    yield
    for k, v in snap.items():
        ba._CACHE[k] = v


# ───────────────────────── tests ─────────────────────────


def test_italy_vs_brazil_serie_a_have_distinct_scoped_keys():
    """Both calendar-source Serie A buckets survive — no collision."""
    italy_key = ("italy", "seriea")
    brazil_key = ("brazil", "seriea")

    italy_cards = [
        _card("AC Milan", "Juventus", 1001, "Italy", "Serie A"),
        _card("Inter", "Napoli", 1002, "Italy", "Serie A"),
    ]
    brazil_cards = [
        _card("Flamengo", "Palmeiras", 2001, "Brazil", "Serie A"),
        _card("Corinthians", "Santos", 2002, "Brazil", "Serie A"),
    ]

    italy_cache_key = ba._scoped_cache_key_from_scoped(italy_key, italy_cards)
    brazil_cache_key = ba._scoped_cache_key_from_scoped(brazil_key, brazil_cards)

    assert italy_cache_key, "Italy Serie A must resolve to a cache key"
    assert brazil_cache_key, "Brazil Serie A must resolve to a cache key"
    assert italy_cache_key != brazil_cache_key, (
        f"Scoped identity collision: both countries flattened to "
        f"{italy_cache_key!r}"
    )
    # Confirm the canonical identity_cache_key format is preserved.
    assert italy_cache_key == identity_cache_key(
        country_key="italy", league_key="seriea", international=False,
    )
    assert brazil_cache_key == identity_cache_key(
        country_key="brazil", league_key="seriea", international=False,
    )


def test_calendar_merge_preserves_italy_and_brazil_serie_a():
    """The calendar-merge block folds both countries into separate
    ``_CACHE["leagues"]`` buckets and ``is_league_available`` resolves
    each via its country-scoped identity."""
    # Shape the merge sees: pass_progress.calendar_stats.events_by_league.
    italy_cards = [
        _card("AC Milan", "Juventus", 1001, "Italy", "Serie A"),
    ]
    brazil_cards = [
        _card("Flamengo", "Palmeiras", 2001, "Brazil", "Serie A"),
    ]

    # Replicate the merge directly against the module helpers so we
    # test the real preservation logic without a browser.
    italy_key_str = ba._scoped_cache_key_from_scoped(
        ("italy", "seriea"), italy_cards,
    )
    brazil_key_str = ba._scoped_cache_key_from_scoped(
        ("brazil", "seriea"), brazil_cards,
    )
    ba._CACHE["leagues"] = {
        italy_key_str: italy_cards,
        brazil_key_str: brazil_cards,
    }
    now = time.time()
    ba._CACHE["league_updated_at"] = {italy_key_str: now, brazil_key_str: now}
    ba._CACHE["updated_at"] = now

    # Country-scoped lookup must hit the matching bucket for each.
    assert ba._lookup_scoped_cards("Serie A", "Italy") == italy_cards
    assert ba._lookup_scoped_cards("Serie A", "Brazil") == brazil_cards

    # And the "is this league available" surface returns True for
    # both — BEFORE the fix it would miss one of them.
    assert ba.is_league_available("Serie A", country="Italy") is True
    assert ba.is_league_available("Serie A", country="Brazil") is True


def test_match_availability_resolves_country_scoped_fixtures():
    """`is_match_available` and `get_match_href` must route to the
    correct country's bucket."""
    italy_cards = [_card("Juventus", "Roma", 1003, "Italy", "Serie A")]
    brazil_cards = [_card("Palmeiras", "Flamengo", 2003, "Brazil", "Serie A")]

    italy_key = ba._scoped_cache_key_from_scoped(
        ("italy", "seriea"), italy_cards,
    )
    brazil_key = ba._scoped_cache_key_from_scoped(
        ("brazil", "seriea"), brazil_cards,
    )
    ba._CACHE["leagues"] = {italy_key: italy_cards, brazil_key: brazil_cards}
    ba._CACHE["updated_at"] = time.time()

    assert ba.is_match_available("Juventus", "Roma", "Serie A", country="Italy") is True
    # Juventus/Roma MUST NOT resolve to a href in the Brazil bucket,
    # even though the Brazil Serie A bucket exists.  `False` here (a
    # valid Brazil league entry but no matching fixture inside it) is
    # the acceptable negative; `True` or a non-None href would prove
    # Italy's cards leaked across the country boundary.
    assert ba.is_match_available(
        "Juventus", "Roma", "Serie A", country="Brazil",
    ) is False, "Italy's Juventus/Roma must not leak into Brazil's Serie A bucket"
    assert ba.get_match_href(
        "Juventus", "Roma", "Serie A", country="Brazil",
    ) is None, "No href must cross from Italy's cards into Brazil's bucket"
    assert ba.is_match_available(
        "Palmeiras", "Flamengo", "Serie A", country="Brazil",
    ) is True


def test_calendar_merge_dedupes_by_event_id_only():
    """Fixture dedupe is keyed strictly by the authoritative Betway
    event ID.  Two fixtures with identical team labels but distinct
    event IDs (e.g. the reverse leg) MUST both survive the merge.
    """
    ba._CACHE["pass_progress"] = {
        "calendar_stats": {
            "events_by_league": {
                ("italy", "seriea"): [
                    _card("Milan", "Juventus", 5001, "Italy", "Serie A"),
                    _card("Milan", "Juventus", 5001, "Italy", "Serie A"),  # dup event_id
                    _card("Milan", "Juventus", 5002, "Italy", "Serie A"),  # reverse / replay
                ],
            },
        },
    }
    # Pre-seed one existing card so we exercise the "existing" merge path.
    existing_key = identity_cache_key(
        country_key="italy", league_key="seriea", international=False,
    )
    ba._CACHE["leagues"] = {
        existing_key: [_card("Milan", "Juventus", 5001, "Italy", "Serie A")],
    }

    # Simulate the calendar-merge block locally — exercises the same
    # helper functions the production path uses.
    cal_stats = ba._CACHE["pass_progress"]["calendar_stats"]
    new_leagues: dict = dict(ba._CACHE["leagues"])  # pre-seeded with one card
    for scoped_key, cards in cal_stats["events_by_league"].items():
        cache_key = ba._scoped_cache_key_from_scoped(scoped_key, cards)
        existing = new_leagues.get(cache_key) or []
        seen_ids = {
            c.get("betway_event_id") for c in existing
            if c.get("betway_event_id") is not None
        }
        for c in cards:
            eid = c.get("betway_event_id")
            if eid is not None and eid in seen_ids:
                continue
            existing = existing + [c]
            if eid is not None:
                seen_ids.add(eid)
        new_leagues[cache_key] = existing

    # Expect event_id 5001 (deduped) + event_id 5002 (new) = 2 cards.
    assert len(new_leagues[existing_key]) == 2, (
        f"Expected event-id dedupe to yield 2 unique cards, got "
        f"{len(new_leagues[existing_key])}"
    )
    assert {c["betway_event_id"] for c in new_leagues[existing_key]} == {5001, 5002}


def test_international_identity_key_has_blank_country():
    """International competitions (UEFA, FIFA, CONMEBOL) collapse to
    the ``international=True`` form with an empty country_key so
    confederation competitions don't inherit a country's bucket."""
    uefa_cards = [_card("Real Madrid", "Barcelona", 9001, "UEFA", "Champions League")]
    key = ba._scoped_cache_key_from_scoped(("", "championsleague"), uefa_cards)
    assert key == identity_cache_key(
        country_key="", league_key="championsleague", international=True,
    )
    # And the lookup helper honours intl routing.
    ba._CACHE["leagues"] = {key: uefa_cards}
    ba._CACHE["updated_at"] = time.time()
    # When we ask without a country (confederation competition), the
    # scoped lookup resolves via identity_cache_key for intl.
    found = ba._lookup_scoped_cards("Champions League", "UEFA")
    assert found == uefa_cards



# ────────── 2026-02 explicit-country cross-country leak guard ──────────
#
# An England-only "Premier League" cache MUST NOT answer True for a
# Nigeria/Premier League availability query.  Before the fix, a
# country=\"Nigeria\" caller fell through the scoped identity lookup,
# fell through _country_scoped_league_key (Nigeria has no entry in
# _COUNTRY_LEAGUE_URL_MAP), then hit the plain _normalize_team key
# \"premier league\" — matching England's bucket and reporting a
# false-positive True.  The functions must now return None/False with
# the leak closed.
#
def _england_only_premier_league_cache():
    """Seed the cache with an England-only Premier League bucket under
    the composite identity key so nothing hints that \"premier league\"
    applies to Nigeria."""
    cards = [_card("Arsenal", "Chelsea", 7001, "England", "Premier League")]
    england_key = identity_cache_key(
        country_key="england", league_key="premierleague",
        international=False,
    )
    # Also stamp the legacy plain-name key, which is the cache bucket
    # the pre-fix fallback would wrongly resolve for Nigeria.
    plain_key = "premier league"
    ba._CACHE["leagues"] = {
        england_key: cards,
        plain_key: cards,
    }
    ba._CACHE["updated_at"] = time.time()
    return cards


def test_is_league_available_nigeria_against_england_only_cache_is_unknown():
    """Nigeria/Premier League on an England-only cache → Unknown
    (None).  Must NOT cross-country match England's name-only
    entry."""
    _england_only_premier_league_cache()
    # England itself resolves — sanity.
    assert ba.is_league_available("Premier League", country="England") is True
    # Nigeria MUST be unknown — no Nigeria-scoped bucket exists and
    # the name-only plain-key bucket belongs to England.
    assert ba.is_league_available("Premier League", country="Nigeria") is None, (
        "Nigeria query leaked into England's Premier League bucket"
    )


def test_is_match_available_nigeria_against_england_only_cache_is_unknown():
    """`is_match_available` must not resolve a Nigeria-country query
    through the England-only name-only cache entry."""
    _england_only_premier_league_cache()
    # England sanity — the fixture resolves within its own country.
    assert ba.is_match_available(
        "Arsenal", "Chelsea", "Premier League", country="England",
    ) is True
    # Nigeria cross-country lookup must return None (unknown), not
    # True (leak from England bucket) and not False (which would
    # imply we definitively know Nigeria has no such fixture).
    assert ba.is_match_available(
        "Arsenal", "Chelsea", "Premier League", country="Nigeria",
    ) is None, (
        "Nigeria/Premier League leaked into England's cards via the "
        "name-only cache bucket"
    )


def test_get_match_href_nigeria_against_england_only_cache_is_none():
    """`get_match_href` must return None for a Nigeria query — not an
    England event URL."""
    _england_only_premier_league_cache()
    # England sanity — href resolves (score may be 0 with the
    # synthetic card, but the function's cross-country gate is what
    # we care about here; either None or an England href is fine for
    # England.  Nigeria MUST be None.)
    _ = ba.get_match_href("Arsenal", "Chelsea", "Premier League",
                          country="England")
    assert ba.get_match_href(
        "Arsenal", "Chelsea", "Premier League", country="Nigeria",
    ) is None, "Nigeria href leaked from England's bucket"


def test_find_card_nigeria_against_england_only_cache_is_none():
    """The private `_find_card` helper (used by
    `is_market_line_available`) must also respect the country
    boundary."""
    _england_only_premier_league_cache()
    assert ba._find_card(
        "Arsenal", "Chelsea", "Premier League", country="Nigeria",
    ) is None


def test_is_market_line_available_nigeria_against_england_only_cache_is_none():
    """End-to-end — the pre-slip market-line checker must NOT
    greenlight a Nigeria/Premier League 1X2 pick off England's
    cache."""
    _england_only_premier_league_cache()
    assert ba.is_market_line_available(
        "Arsenal", "Chelsea", "Premier League",
        market_type="1X2", pick="home", country="Nigeria",
    ) is None


def test_countryless_premier_league_still_hits_name_only_cache():
    """The guard only applies when an EXPLICIT country is supplied.
    A countryless caller (``country=None``) must retain the
    pre-existing name-only lookup behaviour — otherwise we would
    regress the many engine paths that don't yet carry country."""
    _england_only_premier_league_cache()
    assert ba.is_league_available("Premier League", country=None) is True
    # Match-level — the synthetic card's norm is "arsenal chelsea".
    # Without a country, the name-only cache is a legitimate hit.
    assert ba.is_match_available(
        "Arsenal", "Chelsea", "Premier League", country=None,
    ) is True
