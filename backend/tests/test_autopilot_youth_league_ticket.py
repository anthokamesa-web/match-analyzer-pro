"""Tests for the 2026-11 Autopilot "UEFA Youth League" ticket.

Covers all five changes requested in the ticket:
  1. ``_detect_betway_redirect`` recognises ``/notfound`` as its own
     ``league_url_dead`` reason.
  2. The hardcoded ``uefa youth league`` entry has been removed from
     ``_LEAGUE_URL_PATHS``.
  3. ``_MNF_PREFIXES`` in ``betway_supported_leagues`` now matches
     ``no pre-match fixtures found``, ``betway_redirect`` and
     ``league_url_dead`` reasons so a league that keeps failing with
     any of them will trip the auto-disable limit.
  4. ``verdict`` rejects seed-only intl rows that
     ``betway_league_last_seen`` has never confirmed on Betway's menu.
"""
from __future__ import annotations

import asyncio
import pathlib
import sys
from datetime import datetime, timezone

import pytest

BACKEND = pathlib.Path(__file__).resolve().parents[1]
if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))


def _run(coro):
    return asyncio.get_event_loop().run_until_complete(coro) \
        if asyncio.get_event_loop().is_running() is False else None


# ────────── 1. _detect_betway_redirect — /notfound branch ─────────

class _FakePage:
    def __init__(self, url: str, body_text: str = ""):
        self.url = url
        self._body = body_text
    async def evaluate(self, script):
        return self._body


def test_detect_betway_redirect_returns_league_url_dead_on_notfound():
    from betway_automation import _detect_betway_redirect
    page = _FakePage("https://betway.com/en-ca/notfound")
    out = asyncio.run(_detect_betway_redirect(page))
    assert out == "league_url_dead"


def test_detect_betway_redirect_returns_league_url_dead_even_with_query():
    """URL check must also fire when ``/notfound`` has trailing path
    or query string (``?from=...``)."""
    from betway_automation import _detect_betway_redirect
    page = _FakePage("https://www.betway.com/en-ca/notfound?from=league")
    assert asyncio.run(_detect_betway_redirect(page)) == "league_url_dead"


def test_detect_betway_redirect_live_still_separate():
    """``/sports/live`` must still return ``live`` — the ``notfound``
    check must not swallow it."""
    from betway_automation import _detect_betway_redirect
    page = _FakePage(
        "https://betway.com/en-ca/sports/live?categoryFilter=soccer",
    )
    assert asyncio.run(_detect_betway_redirect(page)) == "live"


# ────────── 2. _LEAGUE_URL_PATHS no longer carries Youth League ───

def test_league_url_paths_no_longer_contains_uefa_youth_league():
    """The hand-coded Betway Canada path for UEFA Youth League 404s;
    the entry must be removed from the hardcoded map."""
    from betway_automation import _LEAGUE_URL_MAP
    assert "uefa youth league" not in _LEAGUE_URL_MAP
    # And no path value points to the dead slug either.
    for k, v in _LEAGUE_URL_MAP.items():
        assert "uefa-youth-league" not in v, (
            f"Dead UEFA Youth League URL still referenced under key {k!r}: {v}"
        )


# ────────── 3. _MNF_PREFIXES covers the 3 new reason strings ──────

def test_mnf_prefixes_contains_new_reason_strings():
    from betway_supported_leagues import _MNF_PREFIXES
    for needed in (
        "no pre-match fixtures found",
        "betway_redirect",
        "league_url_dead",
    ):
        assert needed in _MNF_PREFIXES, (
            f"_MNF_PREFIXES missing {needed!r} — leagues that keep "
            f"failing with this reason will never auto-disable."
        )


def test_mnf_prefixes_still_contains_legacy_strings():
    """Must not accidentally break the original three reasons."""
    from betway_supported_leagues import _MNF_PREFIXES
    for needed in (
        "match_not_found",
        "couldn't locate",
        "betway doesn't currently list",
    ):
        assert needed in _MNF_PREFIXES


# ────────── 4. verdict rejects seed-only intl leagues never seen ──

def test_verdict_rejects_seed_only_intl_never_seen():
    """A seeded intl row that has NEVER appeared in
    ``betway_league_last_seen`` must get
    ``international_not_seen_on_betway``, so Autopilot's ranked
    list drops it and naturally backfills."""
    from betway_supported_leagues import verdict
    history = {
        "by_country": {},
        "intl": {
            "uefayouthleague": {
                "betway_name": "UEFA Youth League",
                "country": None,
                "is_international": True,
                "source": "seed",
            },
        },
        "mnf": {},
        "seen": {("spain", "laliga")},   # ledger is populated…
        "extensions": set(),
        "intl_seen_names": {"premierleague", "laliga"},  # …but not with Youth League
    }
    ok, why = verdict(history, "UEFA Youth League", None)
    assert ok is False
    assert why == "international_not_seen_on_betway"


def test_verdict_accepts_seed_only_intl_that_was_seen():
    """A seeded intl row that HAS appeared in the seen-ledger is
    allowed — this is the normal path for e.g. Champions League."""
    from betway_supported_leagues import verdict
    history = {
        "by_country": {},
        "intl": {
            "uefachampionsleague": {
                "betway_name": "UEFA Champions League",
                "country": None,
                "is_international": True,
                "source": "seed",
            },
        },
        "mnf": {},
        "seen": set(),
        "extensions": set(),
        "intl_seen_names": {"uefachampionsleague"},
    }
    ok, why = verdict(history, "UEFA Champions League", None)
    assert ok is True
    assert why == "international_competition"


def test_verdict_accepts_non_seed_intl_even_when_never_seen():
    """A row that reached us via the catalog-sync extensions path
    (``source != 'seed'``) is still allowed even if the seen-ledger
    hasn't recorded it yet — this is intentional, the extensions
    mechanism IS the fresh-evidence signal."""
    from betway_supported_leagues import verdict
    history = {
        "by_country": {},
        "intl": {
            "customintlcup": {
                "betway_name": "Custom Intl Cup",
                "country": None,
                "is_international": True,
                "source": "catalog_sync",
            },
        },
        "mnf": {},
        "seen": {("spain", "laliga")},
        "extensions": set(),
        "intl_seen_names": {"laliga"},   # customintlcup NOT in seen
    }
    ok, why = verdict(history, "Custom Intl Cup", None)
    assert ok is True


def test_verdict_fallsthrough_extensions_rescue_seed_intl_row():
    """Seed-only intl row that DOES show up in the daily
    catalog-sync extensions set is still accepted — extensions act
    as a parallel fresh-evidence signal."""
    from betway_supported_leagues import verdict
    history = {
        "by_country": {},
        "intl": {
            "uefayouthleague": {
                "betway_name": "UEFA Youth League",
                "country": None,
                "is_international": True,
                "source": "seed",
            },
        },
        "mnf": {},
        "seen": {("spain", "laliga")},
        # Extensions set DOES contain this intl league.
        "extensions": {("", "uefayouthleague")},
        "intl_seen_names": {"laliga"},  # not in seen-ledger, but extensions have it
    }
    ok, why = verdict(history, "UEFA Youth League", None)
    assert ok is True


def test_verdict_bypasses_intl_guard_when_ledger_empty():
    """Fresh pod with an empty seen-ledger must not silently drop
    every intl row — the guard only fires when the ledger has
    content."""
    from betway_supported_leagues import verdict
    history = {
        "by_country": {},
        "intl": {
            "uefayouthleague": {
                "betway_name": "UEFA Youth League",
                "country": None,
                "is_international": True,
                "source": "seed",
            },
        },
        "mnf": {},
        "seen": set(),
        "extensions": set(),
        "intl_seen_names": set(),  # empty → guard bypassed
    }
    ok, why = verdict(history, "UEFA Youth League", None)
    assert ok is True


# ────────── 3 + 4. Integration: mnf accounting + new reasons ──────

def _assemble_intl_mnf_setup(reason: str, count: int):
    """Minimal fake DB shape consumed by ``_load_whitelist`` +
    ``_load_mnf_counts`` so we can prove that a league failing
    repeatedly with ``reason`` trips the auto-disable limit."""
    def _dotted_get(d, path):
        """Mirror Mongo's dotted-path semantics: ``a.b.c`` walks
        nested dicts.  Returns ``None`` when any hop is missing."""
        cur = d
        for part in path.split("."):
            if not isinstance(cur, dict):
                return None
            cur = cur.get(part)
        return cur

    class _Cursor:
        def __init__(self, docs): self._docs = list(docs)
        def __aiter__(self):
            async def _gen():
                for d in self._docs: yield d
            return _gen()
    class _Coll:
        def __init__(self, docs=None): self._docs = list(docs or [])
        def find(self, q=None, proj=None):
            if q:
                def _ok(d):
                    for k, v in q.items():
                        val = _dotted_get(d, k)
                        if isinstance(v, dict):
                            if "$nin" in v and val in v["$nin"]:
                                return False
                            if "$in" in v and val not in v["$in"]:
                                return False
                        elif val != v:
                            return False
                    return True
                return _Cursor([d for d in self._docs if _ok(d)])
            return _Cursor(self._docs)
    class _DB:
        def __init__(self):
            self.betway_supported_leagues = _Coll([{
                "betway_name": "UEFA Youth League",
                "country": None,
                "is_international": True,
                "app_aliases": ["UEFA Youth League"],
                "source": "seed",
            }])
            self.auto_bet_tickets = _Coll([
                {
                    "state": "failed",
                    "timeline": [{"note": "stage=league_not_found"}],
                    "skipped_selections": [{"reason": reason}],
                    "request": {
                        "league": "UEFA Youth League",
                        "country": "World",
                    },
                }
                for _ in range(count)
            ])
            self.betway_league_last_seen = _Coll([])
            self.betway_league_extensions = _Coll([])
        def __getitem__(self, name):
            return getattr(self, name)
    return _DB()


def test_repeated_notfound_reason_trips_mnf_limit():
    from betway_supported_leagues import (
        _load_whitelist, _load_mnf_counts, _MATCH_NOT_FOUND_LIMIT,
    )
    # One over the limit so the counter definitely trips.
    db = _assemble_intl_mnf_setup("league_url_dead",
                                   _MATCH_NOT_FOUND_LIMIT + 1)
    wl = asyncio.run(_load_whitelist(db))
    mnf = asyncio.run(_load_mnf_counts(db, whitelist_index=wl))
    # Canonical pair of the row.
    pair = ("uefayouthleague", "")
    assert mnf.get(pair, 0) >= _MATCH_NOT_FOUND_LIMIT, (
        f"league_url_dead reason not accumulating: mnf={dict(mnf)}"
    )


def test_repeated_no_prematch_reason_trips_mnf_limit():
    from betway_supported_leagues import (
        _load_whitelist, _load_mnf_counts, _MATCH_NOT_FOUND_LIMIT,
    )
    db = _assemble_intl_mnf_setup(
        "no pre-match fixtures found on Betway for this competition",
        _MATCH_NOT_FOUND_LIMIT + 1,
    )
    wl = asyncio.run(_load_whitelist(db))
    mnf = asyncio.run(_load_mnf_counts(db, whitelist_index=wl))
    pair = ("uefayouthleague", "")
    assert mnf.get(pair, 0) >= _MATCH_NOT_FOUND_LIMIT


def test_repeated_betway_redirect_reason_trips_mnf_limit():
    from betway_supported_leagues import (
        _load_whitelist, _load_mnf_counts, _MATCH_NOT_FOUND_LIMIT,
    )
    db = _assemble_intl_mnf_setup(
        "betway_redirect: live",
        _MATCH_NOT_FOUND_LIMIT + 1,
    )
    wl = asyncio.run(_load_whitelist(db))
    mnf = asyncio.run(_load_mnf_counts(db, whitelist_index=wl))
    pair = ("uefayouthleague", "")
    assert mnf.get(pair, 0) >= _MATCH_NOT_FOUND_LIMIT
