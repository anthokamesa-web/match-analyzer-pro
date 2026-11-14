"""Iter 289 — Bet Slip eligibility parity with autopilot.

Covers the five-state verdict model and the pre-placement enforcement.

Scenarios:
  1. League on autopilot's whitelist with a listed fixture + cached
     1X2 odds → ``selection_verified``.
  2. Same, but non-1X2 market (BTTS) → ``match_listed``.
  3. League supported, fixture NOT in availability cache → the state
     is ``league_supported`` and we DO NOT label it ``match_listed``.
  4. League not in whitelist → ``unavailable`` with the autopilot
     reason verbatim (``league_not_on_betway``).
  5. Autopilot alias ("Carabao Cup" → canonical row) still resolves.
  6. Manually disabled league → ``unavailable`` with reason
     ``manually_disabled``.
  7. Same league name in two different countries routes to the
     correct country-scoped verdict.
  8. Stale availability cache returns ``unknown`` / ``league_supported``
     (never a false-green "match_listed").
  9. ``is_placeable`` lets through everything except ``unavailable``.
 10. Pre-placement enforcement: the POST /parlay handler rejects when
     require_all_legs=True and any leg has state=``unavailable``.
"""
from __future__ import annotations

import asyncio
import os as _os
import time
from pathlib import Path as _Path
from typing import Any, Dict, List

# Load backend .env before any backend module imports happen — the
# security utils raise at import-time when FERNET_KEY is missing.
if not _os.environ.get("FERNET_KEY"):
    _env_path = _Path(__file__).resolve().parents[1] / ".env"
    if _env_path.exists():
        for _line in _env_path.read_text().splitlines():
            _line = _line.strip()
            if "=" not in _line or _line.startswith("#"):
                continue
            _k, _v = _line.split("=", 1)
            _os.environ.setdefault(_k.strip(), _v.strip().strip('"'))

import pytest

try:
    from mongomock_motor import AsyncMongoMockClient
    _HAS_MOCK = True
except ImportError:
    _HAS_MOCK = False
    AsyncMongoMockClient = None  # noqa: N816

_skip_no_mock = pytest.mark.skipif(not _HAS_MOCK, reason="mongomock_motor not installed")


def _run(coro):
    return asyncio.new_event_loop().run_until_complete(coro)


# ── test helpers ───────────────────────────────────────────────────

def _seed_cache_with_match(league_key: str, home: str, away: str,
                           *, country: str = None, href: str = "/evt/x",
                           odds: Dict[str, float] = None):
    """Populate ``betway_availability._CACHE`` with a fresh fixture
    card for the given league key.  ``league_key`` must already be
    the _normalize_team form of the league name.
    """
    from betway_availability import _CACHE, _normalize_team
    _CACHE["updated_at"] = time.time()
    card = {
        "home": _normalize_team(home),
        "away": _normalize_team(away),
        "href": href,
    }
    if odds:
        card["home_odds_decimal"] = odds.get("home")
        card["draw_odds_decimal"] = odds.get("draw")
        card["away_odds_decimal"] = odds.get("away")
    bucket = _CACHE["leagues"].setdefault(league_key, [])
    bucket.append(card)


def _reset_cache():
    from betway_availability import _CACHE
    _CACHE["leagues"] = {}
    _CACHE["updated_at"] = 0
    _CACHE["league_updated_at"] = {}


def _reset_history_cache():
    """Flush the ``betway_supported_leagues`` in-memory cache so every
    test sees the latest DB rows."""
    from betway_supported_leagues import _cache
    _cache.pop("data", None)
    _cache["at"] = 0


async def _seed_whitelist_row(db, *, betway_name: str, country: str,
                              aliases: List[str] = None,
                              manually_disabled: bool = False,
                              is_international: bool = False):
    from betway_supported_leagues import _key, _country_key
    doc = {
        "betway_name": betway_name,
        "betway_name_key": _key(betway_name),
        "country": country,
        "country_key": _country_key(country) if country else "",
        "app_aliases": aliases or [],
        "manually_disabled": bool(manually_disabled),
        "is_international": bool(is_international),
    }
    await db.betway_supported_leagues.insert_one(doc)


async def _seed_seen(db, *, betway_name: str, country: str):
    """Mark a league as seen in the last 48h (the recency ledger) so
    ``verdict`` doesn't reject with ``league_not_recently_seen_on_betway``.
    """
    from betway_supported_leagues import _key, _country_key
    from datetime import datetime, timezone
    await db.betway_league_last_seen.insert_one({
        "country_key": _country_key(country) if country else "",
        "name_key": _key(betway_name),
        "last_seen_at": datetime.now(timezone.utc).isoformat(),
    })


# ── 1) selection_verified when 1X2 odds cached ─────────────────────

async def _case_selection_verified():
    import betway_availability as _bav
    from betway_eligibility import check_selection_eligibility

    _reset_cache()
    _reset_history_cache()
    db = AsyncMongoMockClient()["iter289_verified"]
    await _seed_whitelist_row(db, betway_name="Premier League", country="England")
    await _seed_seen(db, betway_name="Premier League", country="England")

    # Stub availability so the fixture is listed and 1X2 odds exist.
    orig_a, orig_o = _bav.is_match_available, _bav.get_match_odds
    _bav.is_match_available = lambda *a, **k: True
    _bav.get_match_odds = lambda *a, **k: {"home": 2.1, "draw": 3.3, "away": 3.5}
    try:
        sel = {
            "league": "Premier League", "country": "England",
            "home_team": "Arsenal", "away_team": "Chelsea",
            "market_label": "Match Result", "pick": "Home",
        }
        v = await check_selection_eligibility(db, sel)
    finally:
        _bav.is_match_available = orig_a
        _bav.get_match_odds = orig_o

    assert v["state"] == "selection_verified", v
    assert v["side"] == "home"
    assert v["odd"] == 2.1


@_skip_no_mock
def test_selection_verified_1x2():
    _run(_case_selection_verified())


# ── 2) match_listed when non-1X2 market ────────────────────────────

async def _case_match_listed_non_1x2():
    import betway_availability as _bav
    from betway_eligibility import check_selection_eligibility

    _reset_cache()
    _reset_history_cache()
    db = AsyncMongoMockClient()["iter289_btts"]
    await _seed_whitelist_row(db, betway_name="Premier League", country="England")
    await _seed_seen(db, betway_name="Premier League", country="England")
    orig_a, orig_o = _bav.is_match_available, _bav.get_match_odds
    _bav.is_match_available = lambda *a, **k: True
    _bav.get_match_odds = lambda *a, **k: None
    try:
        sel = {
            "league": "Premier League", "country": "England",
            "home_team": "Arsenal", "away_team": "Chelsea",
            "market_label": "Both Teams To Score", "pick": "Yes",
        }
        v = await check_selection_eligibility(db, sel)
    finally:
        _bav.is_match_available = orig_a
        _bav.get_match_odds = orig_o
    assert v["state"] == "match_listed"
    assert v["reason"] == "fixture_listed_market_unchecked"


@_skip_no_mock
def test_match_listed_non_1x2():
    _run(_case_match_listed_non_1x2())


# ── 3) league_supported when fixture not in cache ──────────────────

async def _case_league_supported_only():
    from betway_eligibility import check_selection_eligibility
    from betway_availability import _CACHE
    import time as _time

    _reset_cache()
    _reset_history_cache()
    # Mark cache as "fresh and populated" so we hit the
    # "league_supported, fixture missing" branch (not the
    # stale-cache "unknown" branch).
    _CACHE["leagues"] = {"other-league": []}
    _CACHE["updated_at"] = _time.time()
    db = AsyncMongoMockClient()["iter289_leagueonly"]
    await _seed_whitelist_row(db, betway_name="Premier League", country="England")
    await _seed_seen(db, betway_name="Premier League", country="England")
    sel = {
        "league": "Premier League", "country": "England",
        "home_team": "Arsenal", "away_team": "Chelsea",
        "market_label": "Match Result", "pick": "Home",
    }
    v = await check_selection_eligibility(db, sel)
    assert v["state"] == "league_supported", v
    assert v["reason"] == "league_ok_but_fixture_unknown"


@_skip_no_mock
def test_league_supported_only():
    _run(_case_league_supported_only())


# ── 4) unavailable when league not on whitelist ────────────────────

async def _case_unavailable_unknown_league():
    from betway_eligibility import check_selection_eligibility

    _reset_cache()
    _reset_history_cache()
    db = AsyncMongoMockClient()["iter289_notonwhite"]
    # Seed ONE row so the country is registered (otherwise the verdict
    # is ``international_not_verified``).
    await _seed_whitelist_row(db, betway_name="Premier League", country="England")
    await _seed_seen(db, betway_name="Premier League", country="England")
    sel = {
        "league": "Vanarama National League", "country": "England",
        "home_team": "Barnet", "away_team": "Chesterfield",
        "market_label": "Match Result", "pick": "Home",
    }
    v = await check_selection_eligibility(db, sel)
    assert v["state"] == "unavailable"
    assert v["reason"] == "league_not_on_betway"


@_skip_no_mock
def test_unavailable_unknown_league():
    _run(_case_unavailable_unknown_league())


# ── 5) alias resolution ────────────────────────────────────────────

async def _case_alias_resolves():
    from betway_eligibility import check_selection_eligibility
    from betway_availability import _CACHE
    import time as _time

    _reset_cache()
    _reset_history_cache()
    _CACHE["leagues"] = {"placeholder": []}
    _CACHE["updated_at"] = _time.time()
    db = AsyncMongoMockClient()["iter289_alias"]
    await _seed_whitelist_row(
        db, betway_name="EFL Cup", country="England",
        aliases=["Carabao Cup", "Capital One Cup"],
    )
    await _seed_seen(db, betway_name="EFL Cup", country="England")
    sel = {
        "league": "Carabao Cup", "country": "England",
        "home_team": "Arsenal", "away_team": "Brighton",
        "market_label": "Match Result", "pick": "Home",
    }
    v = await check_selection_eligibility(db, sel)
    # League resolved; no availability cache → league_supported.
    assert v["state"] == "league_supported", v


@_skip_no_mock
def test_alias_resolves():
    _run(_case_alias_resolves())


# ── 6) manually_disabled ───────────────────────────────────────────

async def _case_manually_disabled():
    from betway_eligibility import check_selection_eligibility

    _reset_cache()
    _reset_history_cache()
    db = AsyncMongoMockClient()["iter289_disabled"]
    await _seed_whitelist_row(
        db, betway_name="Premier League", country="England",
        manually_disabled=True,
    )
    await _seed_seen(db, betway_name="Premier League", country="England")
    sel = {
        "league": "Premier League", "country": "England",
        "home_team": "Arsenal", "away_team": "Chelsea",
        "market_label": "Match Result", "pick": "Home",
    }
    v = await check_selection_eligibility(db, sel)
    assert v["state"] == "unavailable"
    assert v["reason"] == "manually_disabled"


@_skip_no_mock
def test_manually_disabled():
    _run(_case_manually_disabled())


# ── 7) same-name leagues in different countries ────────────────────

async def _case_same_name_different_countries():
    from betway_eligibility import check_selection_eligibility
    from betway_availability import _CACHE
    import time as _time

    _reset_cache()
    _reset_history_cache()
    _CACHE["leagues"] = {"placeholder": []}
    _CACHE["updated_at"] = _time.time()
    db = AsyncMongoMockClient()["iter289_dualcountry"]
    # Italy Serie A: enabled
    await _seed_whitelist_row(db, betway_name="Serie A", country="Italy")
    await _seed_seen(db, betway_name="Serie A", country="Italy")
    # Brazil Serie A: manually disabled
    await _seed_whitelist_row(
        db, betway_name="Serie A", country="Brazil", manually_disabled=True,
    )
    await _seed_seen(db, betway_name="Serie A", country="Brazil")

    it = await check_selection_eligibility(db, {
        "league": "Serie A", "country": "Italy",
        "home_team": "Juventus", "away_team": "Milan",
        "market_label": "Match Result", "pick": "Home",
    })
    br = await check_selection_eligibility(db, {
        "league": "Serie A", "country": "Brazil",
        "home_team": "Flamengo", "away_team": "Palmeiras",
        "market_label": "Match Result", "pick": "Home",
    })
    assert it["state"] == "league_supported", it  # IT allowed (league-only, no cache seeded)
    assert br["state"] == "unavailable"           # BR disabled
    assert br["reason"] == "manually_disabled"


@_skip_no_mock
def test_same_name_different_countries():
    _run(_case_same_name_different_countries())


# ── 8) stale availability cache returns league_supported ──────────

async def _case_stale_cache_no_false_green():
    """Even if the cache WOULD contain the match, a stale ``updated_at``
    makes ``is_match_available`` return None.  The eligibility helper
    must downgrade to ``league_supported`` and NEVER to ``match_listed``.
    """
    from betway_eligibility import check_selection_eligibility
    from betway_availability import _CACHE, _normalize_team, STALENESS_UNKNOWN_S

    _reset_cache()
    _reset_history_cache()
    db = AsyncMongoMockClient()["iter289_stale"]
    await _seed_whitelist_row(db, betway_name="Premier League", country="England")
    await _seed_seen(db, betway_name="Premier League", country="England")
    _seed_cache_with_match(
        _normalize_team("Premier League"), "Arsenal", "Chelsea",
        odds={"home": 2.1, "draw": 3.3, "away": 3.5},
    )
    # Flip the cache to be considered stale.
    _CACHE["updated_at"] = time.time() - (STALENESS_UNKNOWN_S + 60)

    sel = {
        "league": "Premier League", "country": "England",
        "home_team": "Arsenal", "away_team": "Chelsea",
        "market_label": "Match Result", "pick": "Home",
    }
    v = await check_selection_eligibility(db, sel)
    # Stale cache → state is "unknown", NOT a false-green
    # "match_listed" or "selection_verified".
    assert v["state"] == "unknown", v
    assert v["reason"] == "availability_cache_stale_or_empty"


@_skip_no_mock
def test_stale_cache_no_false_green():
    _run(_case_stale_cache_no_false_green())


# ── 9) is_placeable semantics ──────────────────────────────────────

def test_is_placeable_rules():
    from betway_eligibility import is_placeable
    assert is_placeable({"state": "selection_verified"})
    assert is_placeable({"state": "match_listed"})
    assert is_placeable({"state": "league_supported"})
    assert is_placeable({"state": "unknown"})
    assert not is_placeable({"state": "unavailable"})


# ── 11) cache-says-fixture-missing must NOT block (parity w/ autopilot)

async def _case_cache_says_missing_does_not_block():
    """When the cache IS fresh but says ``is_match_available==False``
    for this exact home/away/league tuple, we must downgrade to
    ``league_supported`` (NOT ``unavailable``).  Autopilot would still
    place this leg based on the league verdict alone — Bet Slip must
    not be stricter.
    """
    import betway_availability as _bav
    from betway_eligibility import check_selection_eligibility, is_placeable

    _reset_cache()
    _reset_history_cache()
    db = AsyncMongoMockClient()["iter289_notblocked"]
    await _seed_whitelist_row(db, betway_name="Premier League", country="England")
    await _seed_seen(db, betway_name="Premier League", country="England")

    orig = _bav.is_match_available
    _bav.is_match_available = lambda *a, **k: False  # explicit "no"
    try:
        sel = {
            "league": "Premier League", "country": "England",
            "home_team": "Arsenal", "away_team": "Chelsea",
            "market_label": "Match Result", "pick": "Home",
        }
        v = await check_selection_eligibility(db, sel)
    finally:
        _bav.is_match_available = orig

    assert v["state"] == "league_supported", v
    assert v["reason"] == "cache_reports_fixture_missing"
    # Crucial: not blocked.
    assert is_placeable(v) is True


@_skip_no_mock
def test_cache_says_missing_does_not_block():
    _run(_case_cache_says_missing_does_not_block())


# ── 10) Pre-placement 422 rejection for unavailable legs ───────────

async def _case_prepost_422_on_unavailable():
    """Exercise ``check_many`` and ``is_placeable`` the way the POST
    handler does.  A single ``unavailable`` leg must produce a
    non-empty ``blocked`` list which the handler returns as 422."""
    from betway_eligibility import check_many, is_placeable

    _reset_cache()
    _reset_history_cache()
    db = AsyncMongoMockClient()["iter289_prepost"]
    await _seed_whitelist_row(db, betway_name="Premier League", country="England")
    await _seed_seen(db, betway_name="Premier League", country="England")
    await _seed_whitelist_row(
        db, betway_name="Serie A", country="Italy", manually_disabled=True,
    )
    await _seed_seen(db, betway_name="Serie A", country="Italy")

    selections = [
        {
            "league": "Premier League", "country": "England",
            "home_team": "Arsenal", "away_team": "Chelsea",
            "market_label": "Match Result", "pick": "Home",
        },
        {
            "league": "Serie A", "country": "Italy",
            "home_team": "Juventus", "away_team": "Milan",
            "market_label": "Match Result", "pick": "Home",
        },
    ]
    results = await check_many(db, selections)
    blocked = [
        {"index": i, **v} for i, v in enumerate(results) if not is_placeable(v)
    ]
    assert len(blocked) == 1
    assert blocked[0]["index"] == 1
    assert blocked[0]["state"] == "unavailable"
    assert blocked[0]["reason"] == "manually_disabled"


@_skip_no_mock
def test_prepost_422_on_unavailable():
    _run(_case_prepost_422_on_unavailable())
