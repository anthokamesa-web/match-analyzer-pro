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
