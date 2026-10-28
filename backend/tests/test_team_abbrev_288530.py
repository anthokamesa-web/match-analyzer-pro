"""Ticket 288530 — Betway event-page team matching.

Our schedule abbreviates some clubs to an initial ("U. Catolica",
"A. Italiano") and uses native names ("1. FC Nürnberg") while Betway
spells them out ("Universidad Catolica", "Audax Italiano") or uses the
English name ("Nuremberg").  Those legs failed with match_not_found even
though the game was listed.
"""
import os
os.environ.setdefault("FERNET_KEY", "x" * 43 + "=")

import pytest

import betway_automation as ba

NURNBERG = "1. FC Nürnberg"


def _on_page(team: str, page: str) -> bool:
    body = page.lower()
    return ba._team_in_text(team, ba._normalize_team(body), ba._strip_accents_lc(body))


@pytest.mark.parametrize("team,page", [
    ("U. Catolica", "Universidad Catolica vs Audax Italiano"),
    ("A. Italiano", "Universidad Catolica vs Audax Italiano"),
    ("U. Catolica", "U. Catolica vs A. Italiano"),
    ("A. Italiano", "U. Catolica vs A. Italiano"),
    ("Yokohama F. Marinos", "Yokohama F. Marinos vs Kashima Antlers"),
    (NURNBERG, "Bayer Leverkusen vs 1. FC Nuremberg"),
    (NURNBERG, "Bayer Leverkusen vs Nuremberg"),
    (NURNBERG, "Bayer Leverkusen vs 1. FC Nurnberg"),
    ("Bayer Leverkusen", "Bayer Leverkusen vs 1. FC Nuremberg"),
])
def test_listed_team_is_found(team, page):
    assert _on_page(team, page)


@pytest.mark.parametrize("team,page", [
    # The initial only stands in for ONE word; the rest must match in order.
    ("U. Catolica", "Universidad de Chile vs Audax Italiano"),
    ("A. Italiano", "Universidad Catolica vs Colo Colo"),
    ("U. Catolica", "Catolica vs Audax Italiano"),
    ("Yokohama F. Marinos", "Yokohama FC vs Kashima Antlers"),
    # Initial must match the first letter of the spelled-out word.
    ("U. Catolica", "Deportes Catolica vs Audax Italiano"),
    # Names without an initial are not loosened.
    ("Real Madrid", "Real Sociedad vs Rayo Vallecano"),
    (NURNBERG, "Bayer Leverkusen vs Hamburger SV"),
])
def test_other_team_is_not_matched(team, page):
    assert not _on_page(team, page)


# UEFA Youth League had no Betway path, so it fell back to menu clicking and
# failed with league_not_found (Benfica U19 vs Pafos U19, 2026-10-28).
def test_uefa_youth_league_resolves():
    assert ba._league_url_path("UEFA Youth League", "World") == \
        "/sports/grp/soccer/uefa-club-competitions/uefa-youth-league"


def test_discovered_paths_do_not_cross_countries():
    ba.set_dynamic_league_map({
        "primera division": "/sports/grp/soccer/argentina/primera-division",
        "premier league": "/sports/grp/soccer/canada/premier-league",
    })
    assert ba._league_url_path("Primera División", "Chile") != \
        "/sports/grp/soccer/argentina/primera-division"
    assert ba._league_url_path("Premier League", "Uganda") != \
        "/sports/grp/soccer/canada/premier-league"
    assert ba._league_url_path("Premier League", "England") == \
        "/sports/grp/soccer/england/premier-league"


# Top-20 Rollover 2026-10-28: two legs never got onto the slip because of the
# "NK" club prefix and an i/y transliteration.
@pytest.mark.parametrize("team,page,expected", [
    ("NK Lokomotiva Zagreb", "NK Varazdin vs Lokomotiva Zagreb", True),
    ("Nestos Chrisoupolis", "Nestos Chrysoupolis vs Kalamata", True),
    ("NK Lokomotiva Zagreb", "Dinamo Zagreb vs NK Varazdin", False),
    ("Nestos Chrisoupolis", "Panachaiki vs Kalamata", False),
])
def test_prefix_and_transliteration(team, page, expected):
    assert _on_page(team, page) is expected


def test_unplaceable_legs_are_replaced_not_kept():
    from x5_rollover_engine import build_search_subsets, drop_unplaceable_legs
    picks = [{"home": f"H{i}", "away": f"A{i}"} for i in range(8)]
    skipped = [{"home_team": "H2", "away_team": "A2"}, {"home_team": "H3", "away_team": "A3"}]
    left = drop_unplaceable_legs(picks, skipped)
    assert [p["home"] for p in left] == ["H0", "H1", "H4", "H5", "H6", "H7"]
    assert [p["home"] for p in build_search_subsets(left, max_size=5, min_size=2)[0]] == \
        ["H0", "H1", "H4", "H5", "H6"]
    assert drop_unplaceable_legs(picks, None) == picks
