"""Ticket 288530 - live-schedule X5 dropped MLS/USA games as "country not
verified" even though the customer's whitelist has MLS under "United States".
The provider (API-Sports) tags country "USA"; the whitelist row uses "United
States". Those must resolve to the same lookup key."""
from __future__ import annotations

import asyncio

from mongomock_motor import AsyncMongoMockClient

import betway_supported_leagues as bsl


def _run(coro):
    return asyncio.new_event_loop().run_until_complete(coro)


def _whitelist(db, *rows):
    async def go():
        for name, country in rows:
            await db.betway_supported_leagues.insert_one({
                "betway_name": name, "country": country, "is_international": False,
                "app_aliases": [name], "manually_disabled": False,
                "auto_disabled": False})
        bsl._cache.clear()
        bsl._cache["at"] = 0.0
    _run(go())


def test_usa_country_alias_matches_united_states_whitelist_row():
    db = AsyncMongoMockClient()["t"]
    _whitelist(db, ("Major League Soccer", "United States"))
    history = _run(bsl.get_history(db))

    ok, why = bsl.verdict(history, "Major League Soccer", "USA")
    assert ok and why == "reached_whitelist"


def test_unwhitelisted_us_league_is_league_not_on_betway_not_country_not_verified():
    db = AsyncMongoMockClient()["t"]
    _whitelist(db, ("Major League Soccer", "United States"))
    history = _run(bsl.get_history(db))

    ok, why = bsl.verdict(history, "USL League One", "USA")
    assert not ok and why == "league_not_on_betway"


def test_genuinely_unverified_country_still_rejected():
    db = AsyncMongoMockClient()["t"]
    _whitelist(db, ("Major League Soccer", "United States"))
    history = _run(bsl.get_history(db))

    ok, why = bsl.verdict(history, "Premier League", "Ghana")
    assert not ok and why == "country_not_verified_on_betway"
