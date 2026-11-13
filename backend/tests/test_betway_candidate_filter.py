"""2026-11 — Name-review candidate sanity filter.

Context
~~~~~~~
Slip ``935882c9`` (Saudi Arabia vs South Korea, Kuwait vs Syria, league
"Friendlies") routed the autopilot into Betway's in-play surface
(``/sports/live?categoryFilter=soccer``) via the search-box Enter
fallback.  The event-page / league-page / fixtures-on-page dumpers
then scraped the scoreboard DOM and offered 14 rows as candidate team
names — scores, 46' clocks, ``LIVE`` / ``HT`` / ``FT`` markers and
``Esoccer Battle`` rows.  Users had no way to pick a real team.

The fix (`betway_automation._filter_candidate_games` +
`team_name_aliases.is_real_team_name`) drops those rows before they
ever reach ``skipped_selections.candidate_games``; the user-side
``resolve_name_review`` endpoint refuses any ``betway_name`` that
fails the same rule.

Tests pin the filter:

  * ``test_live_page_candidate_list_fully_filtered`` — the 14-entry
    pathology list (home/away reconstructed from the live-page DOM
    the user reported seeing on slip ``935882c9``) must flatten to
    an empty result.
  * ``test_real_team_pair_survives_filter`` — Saudi Arabia / South
    Korea must still pass.
"""
from __future__ import annotations

import os

os.environ.setdefault("FERNET_KEY", "x" * 43 + "=")

import betway_automation as ba
from team_name_aliases import is_real_team_name


# Reconstructed 14-entry candidate dump the slip-935882c9 scraper
# offered when it landed on `/sports/live?categoryFilter=soccer`.
# Each row matches one of the four pathologies the user called out:
# scores, match clocks, LIVE / HT / FT labels, and `esoccer` rows.
LIVE_PAGE_FOURTEEN = [
    # pure scores
    {"home": "1",   "away": "0",   "start": None},
    {"home": "2-1", "away": "0-0", "start": None},
    {"home": "3",   "away": "1",   "start": None},
    # match clocks
    {"home": "46'", "away": "90'", "start": None},
    {"home": "23'", "away": "67'", "start": None},
    {"home": "90+2'", "away": "45+1'", "start": None},
    # LIVE / HT / FT labels
    {"home": "LIVE", "away": "HT",  "start": None},
    {"home": "FT",   "away": "LIVE", "start": None},
    {"home": "Half Time", "away": "Full Time", "start": None},
    # esoccer feeds
    {"home": "Esoccer Battle - 8 mins play", "away": "Esoccer H2H", "start": None},
    {"home": "Esoccer Adriatic League", "away": "Esoccer Live Arena", "start": None},
    {"home": "esoccer GT Leagues", "away": "esoccer Battle Volta", "start": None},
    # mixed trash
    {"home": "More Bets", "away": "Today", "start": None},
    {"home": "",        "away": "Live",    "start": None},
]


LIVE_URL = "https://betway.com/g/en-ca/sports/live?categoryFilter=soccer"
LEAGUE_URL = "https://betway.com/g/en-ca/sports/grp/soccer/international/friendlies"


def test_live_page_candidate_list_fully_filtered():
    """All 14 live-scoreboard rows from slip 935882c9 must be rejected."""
    # Rule 1: /sports/live scrapes always flatten to [].
    assert ba._filter_candidate_games(LIVE_PAGE_FOURTEEN, page_url=LIVE_URL) == []

    # Rule 2: even if the page_url is unknown, every individual row
    # must fail is_real_team_name — so the filtered list is still [].
    assert ba._filter_candidate_games(LIVE_PAGE_FOURTEEN, page_url=None) == []
    assert ba._filter_candidate_games(LIVE_PAGE_FOURTEEN, page_url=LEAGUE_URL) == []

    # Per-row: every one of the 14 home OR away sides must be refused.
    for row in LIVE_PAGE_FOURTEEN:
        assert not (
            is_real_team_name(row["home"]) and is_real_team_name(row["away"])
        ), f"row survived is_real_team_name both-sides: {row!r}"


def test_real_team_pair_survives_filter():
    """Saudi Arabia / South Korea (and the other slip-935882c9 real
    pair, Kuwait / Syria) must still pass — the filter only removes
    scoreboard junk, not national-team friendlies."""
    cards = [
        {"home": "Saudi Arabia", "away": "South Korea", "start": None},
        {"home": "Kuwait",       "away": "Syria",       "start": None},
    ]
    # No page_url guard, no kickoff window given — both cards pass.
    kept = ba._filter_candidate_games(cards, page_url=LEAGUE_URL)
    assert len(kept) == 2
    assert kept[0]["home"] == "Saudi Arabia"
    assert kept[0]["away"] == "South Korea"
    assert kept[1]["home"] == "Kuwait"
    assert kept[1]["away"] == "Syria"

    # Individual name-level check — each real name must be accepted.
    for card in cards:
        assert is_real_team_name(card["home"])
        assert is_real_team_name(card["away"])


def test_live_page_url_blocks_even_real_names():
    """Fire-walled: once the scrape source is `/sports/live`, even
    cards that happen to carry clean team names are discarded — the
    page content is wrong, not the parser."""
    cards = [{"home": "Saudi Arabia", "away": "South Korea", "start": None}]
    assert ba._filter_candidate_games(cards, page_url=LIVE_URL) == []


def test_kickoff_window_drops_far_future_cards():
    """When we have a kickoff for both our leg and the card, cards
    outside the ±3 h window are dropped."""
    cards = [
        {"home": "Alpha FC", "away": "Beta FC",
         "start": "2026-11-13T19:45:00+00:00"},  # within window
        {"home": "Gamma FC", "away": "Delta FC",
         "start": "2026-11-14T19:45:00+00:00"},  # ~24 h later
    ]
    kept = ba._filter_candidate_games(
        cards, page_url=LEAGUE_URL,
        our_kickoff_iso="2026-11-13T19:30:00+00:00",
    )
    assert len(kept) == 1
    assert kept[0]["home"] == "Alpha FC"


def test_friendlies_world_resolves_to_international_friendlies():
    """`_league_url_path('Friendlies', 'World')` points at the
    national-team friendlies surface, NOT the club-friendlies slug
    (`clubfriendlies` is a separate international segment that other
    whitelist rows live under)."""
    expected = "/sports/grp/soccer/international/friendlies"
    assert ba._league_url_path("Friendlies", "World") == expected
    assert ba._league_url_path("International Friendlies", "World") == expected
    assert ba._league_url_path("Friendly", "World") == expected
    # The hit must NOT bounce to the club-friendlies segment —
    # that slug (`clubfriendlies`) lives in the intl-segment token
    # list but never as a mapped league target.
    assert "clubfriendlies" not in ba._league_url_path("Friendlies", "World")
