"""Ticket 288530 follow-up - fix 1: confederation ("World") competitions,
transient menu failures, and "&" vs "and" in team names.

Offline: no browser, no live Betway.  The A-Z menu is driven through a fake
page object; the link lists below are shaped like Betway's markup but the real
slugs are unverified (see the report) - the tests pin the *logic*.
"""
from __future__ import annotations

import asyncio
import os

os.environ.setdefault("FERNET_KEY", "x" * 43 + "=")

import pytest

import betway_automation as ba
import betway_supported_leagues as bsl


def _run(coro):
    return asyncio.new_event_loop().run_until_complete(coro)


class _Resp:
    def __init__(self, status=200):
        self.status = status


class FakePage:
    """Minimal Playwright page: serves a body length, a link list, and
    records navigations.  `goto_exc` / `status` simulate transient failures."""

    def __init__(self, *, links=(), body_len=5000, goto_exc=None, status=200,
                 country_click=True):
        self.links = list(links)
        self.body_len = body_len
        self.goto_exc = goto_exc
        self.status = status
        self.country_click = country_click
        self.gotos = []
        self.url = ""

    async def goto(self, url, **kw):
        self.gotos.append(url)
        if self.goto_exc:
            raise self.goto_exc
        self.url = url
        return _Resp(self.status)

    async def evaluate(self, script, arg=None):
        s = script if isinstance(script, str) else ""
        if "innerText || '').length" in s:
            return self.body_len
        if "map(a => ({href" in s:
            return self.links
        if "const want = country.toLowerCase()" in s:
            return "button:x" if self.country_click else None
        return None


@pytest.fixture(autouse=True)
def _fast_sleep(monkeypatch):
    async def _nosleep(*a, **k):
        return None
    monkeypatch.setattr(ba.asyncio, "sleep", _nosleep)

    async def _noscrub(page):
        return None
    monkeypatch.setattr(ba, "_scrub_overlays", _noscrub)


LINKS = [
    {"href": "/sports/grp/soccer/afc/afc-champions-league-elite", "text": "AFC Champions League Elite"},
    {"href": "/sports/grp/soccer/afc/afc-champions-league-two", "text": "AFC Champions League Two"},
    {"href": "/sports/grp/soccer/england/premier-league", "text": "Premier League"},
]
URL = "https://www.betway.com/g/en-ca"


# ── "World"/AFC mapping ─────────────────────────────────────────────

def test_world_country_is_international_not_a_country_row():
    assert ba._is_intl_country("World")
    assert ba._is_intl_country("Asia")
    assert not ba._is_intl_country("Japan")


@pytest.mark.parametrize("name,conf", [
    ("AFC Champions League Two", "afc"),
    ("AFC Champions League Elite", "afc"),
    ("UEFA Champions League", "uefa"),
    ("Europa League", "uefa"),
    ("CONCACAF Champions Cup", "concacaf"),
    ("CONMEBOL Libertadores", "conmebol"),
    ("Copa Sudamericana", "conmebol"),
    ("CAF Champions League", "caf"),
    ("OFC Champions League", "ofc"),
    ("J1 League", None),
])
def test_confederation_detected_from_competition_name(name, conf):
    assert ba._intl_confederation(name) == conf


def test_world_afc_resolves_to_league_link_via_menu():
    """Kyoto Sanga vs Newcastle Jets: country "World", AFC Champions League Two."""
    page = FakePage(links=LINKS)
    status, url = _run(ba._navigate_via_country_menu(
        page, URL, "World", "AFC Champions League Two"))
    assert status == "ok"
    assert url.endswith("/afc/afc-champions-league-two")
    assert page.gotos[-1] == url


def test_afc_two_never_lands_on_elite_page():
    page = FakePage(links=[LINKS[0], LINKS[2]])  # Elite + EPL only
    status, url = _run(ba._navigate_via_country_menu(
        page, URL, "World", "AFC Champions League Two"))
    assert (status, url) == ("league_not_found", None)


def test_world_never_returns_country_not_found():
    page = FakePage(links=[])
    status, _ = _run(ba._navigate_via_country_menu(
        page, URL, "World", "AFC Champions League Two"))
    assert status == "league_not_found"


def test_intl_link_ignores_country_pages_with_same_name():
    links = [{"href": "/sports/grp/soccer/england/champions-league", "text": "Champions League"}]
    assert ba._pick_intl_link(links, "UEFA Champions League", ("uefa", "europe")) is None


def test_number_word_and_digit_forms_match():
    links = [{"href": "/sports/grp/soccer/afc/afc-champions-league-2", "text": "Champions League 2"}]
    assert ba._pick_intl_link(links, "AFC Champions League Two", ("afc",)) is not None


# ── transient failure vs real "country not found" ───────────────────

@pytest.mark.parametrize("page", [
    FakePage(goto_exc=TimeoutError("boom")),
    FakePage(status=503),
    FakePage(body_len=0),
])
def test_failed_hub_load_is_menu_load_failed_not_country_not_found(page):
    status, url = _run(ba._navigate_via_country_menu(page, URL, "Japan", "J1 League"))
    assert (status, url) == ("menu_load_failed", None)


def test_failed_hub_load_for_world_is_also_transient():
    status, _ = _run(ba._navigate_via_country_menu(
        FakePage(goto_exc=TimeoutError("x")), URL, "World", "AFC Champions League Two"))
    assert status == "menu_load_failed"


def test_loaded_hub_without_country_row_is_real_country_not_found():
    page = FakePage(country_click=False)
    status, _ = _run(ba._navigate_via_country_menu(page, URL, "Atlantis", "Premier League"))
    assert status == "country_not_found"


# ── filter history ──────────────────────────────────────────────────

def _ticket(country, league, reason, state="failed"):
    return {
        "state": state, "timeline": [],
        "request": {"league": league, "country": country},
        "skipped_selections": [{"reason": reason}],
    }


def _history(tickets):
    from mongomock_motor import AsyncMongoMockClient
    db = AsyncMongoMockClient()["t"]

    async def go():
        if tickets:
            await db.auto_bet_tickets.insert_many(tickets)
        return await bsl._load_history(db)
    return _run(go())


def test_menu_load_failed_is_not_learned_as_country_absent():
    h = _history([_ticket("Japan", "J2 League", "menu_load_failed: Betway menu did not load")])
    assert "japan" not in h["country_absent"]
    assert not h["league_absent"] and not h["mnf"]


def test_old_world_country_not_found_records_are_ignored():
    h = _history([_ticket("World", "AFC Champions League Two", "country_not_found")])
    assert "world" not in h["country_absent"]


def test_real_country_not_found_still_blocks():
    h = _history([_ticket("Atlantis", "Premier League", "country_not_found")])
    assert bsl.verdict(h, "Premier League", "Atlantis") == (False, "country_not_on_betway")


def test_afc_world_competition_allowed_by_filter():
    h = _history([_ticket("World", "AFC Champions League Two", "country_not_found")])
    assert bsl.verdict(h, "AFC Champions League Two", "World") == (True, "international_competition")
    assert bsl.verdict(h, "UEFA Champions League", "World")[0] is True


def test_unrecognised_world_competition_not_blanket_allowed():
    h = _history([])
    assert bsl.verdict(h, "Club Friendlies", "World")[0] is False


def test_intl_competition_blocked_after_its_own_league_not_found():
    h = _history([_ticket("World", "AFC Cup", "league_not_found")])
    assert bsl.verdict(h, "AFC Cup", "World") == (False, "league_not_on_betway")


def test_uganda_premier_league_still_does_not_block_england():
    h = _history([_ticket("Uganda", "Premier League", "country_not_found")])
    assert bsl.verdict(h, "Premier League", "England")[0] is True


# ── "and" vs "&" ────────────────────────────────────────────────────

@pytest.mark.parametrize("ours,theirs", [
    ("Hampton & Richmond", "Hampton and Richmond Borough"),
    ("Hampton and Richmond", "Hampton & Richmond Borough"),
    ("Hampton & Richmond", "Hampton & Richmond Borough"),
])
def test_and_ampersand_variants_match(ours, theirs):
    body = f"{theirs} vs Truro City".lower()
    assert ba._team_in_text(ours, ba._normalize_team(body), ba._strip_accents_lc(body))


def test_and_removal_does_not_merge_distinct_clubs():
    assert ba._normalize_team("Brighton and Hove Albion") == ba._normalize_team("Brighton & Hove Albion")
    assert ba._normalize_team("Hampton & Richmond") != ba._normalize_team("Richmond")
