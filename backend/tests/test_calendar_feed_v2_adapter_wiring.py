"""2026-02 — Task 1 wiring tests: ``capture_calendar_feed`` must fold
v2 ``groupName``/``subcategoryName`` events into
``events_by_league`` using authoritative Betway event IDs and the
scoped ``(country_key, league_key)`` identity.

The payload shape mirrors what
``backend/tools/probe_betway_calendar_all.py`` observes: Betway
responds to /calendar with JSON where event rows carry
``groupName``, ``subcategoryName``, ``id``, ``startsAt`` and
``categoryCName`` (plus ``eventName`` / explicit team fields for
display).

These tests DO NOT hit the network — they monkey-patch the fresh
BrowserContext/Page helpers and inject raw payload bodies directly
into the registered ``on_response`` callback.
"""
from __future__ import annotations

import asyncio
import json
import os
from datetime import datetime, timezone, timedelta
from typing import Any, Dict, List

os.environ.setdefault("FERNET_KEY", "x" * 43 + "=")

import pytest

import betway_calendar_feed as feed
from betway_calendar_feed import (
    capture_calendar_feed,
    extract_group_name_schema_events,
    _teams_from_raw_v2,
)


# ────────────────── walker ──────────────────


def test_walker_collects_only_strict_schema_nodes():
    payload = {
        "events": [
            {
                "groupName": "Serie A", "subcategoryName": "Italy",
                "id": 1, "startsAt": "2026-02-10T19:30:00+00:00",
                "categoryCName": "soccer",
            },
            # Missing startsAt — must NOT be collected.
            {
                "groupName": "Serie B", "subcategoryName": "Italy",
                "id": 2, "categoryCName": "soccer",
            },
        ],
        # Nested promo tile with a stray groupName — must NOT be
        # collected (missing id / startsAt / categoryCName).
        "promo": {"groupName": "Featured Leagues"},
    }
    out = extract_group_name_schema_events(payload)
    ids = sorted(e["id"] for e in out)
    assert ids == [1]


def test_walker_does_not_recurse_into_matched_event():
    """A matched event's nested objects (odds markets, competitors)
    must not be double-collected even if they repeat ``groupName``.
    """
    nested_dupe = {
        "groupName": "Serie A", "subcategoryName": "Italy",
        "id": 42, "startsAt": "2026-02-10T19:30:00+00:00",
        "categoryCName": "soccer",
        "markets": [
            {
                # Nested echo of the full schema — must be IGNORED
                # because we already matched the outer event and do
                # not recurse into it.
                "groupName": "Serie A", "subcategoryName": "Italy",
                "id": 42, "startsAt": "2026-02-10T19:30:00+00:00",
                "categoryCName": "soccer",
                "price": 1.85,
            }
        ],
    }
    out = extract_group_name_schema_events({"events": [nested_dupe]})
    assert len(out) == 1
    assert out[0]["id"] == 42


# ────────────────── team extraction ──────────────────


@pytest.mark.parametrize("raw,expected", [
    ({"homeTeamName": "Juventus", "awayTeamName": "Milan"},
     ("Juventus", "Milan")),
    ({"eventName": "Inter - Napoli"}, ("Inter", "Napoli")),
    ({"eventName": "Roma vs Lazio"}, ("Roma", "Lazio")),
    ({"eventName": "Only One Side"}, ("", "")),
    ({}, ("", "")),
])
def test_teams_from_raw_v2(raw, expected):
    assert _teams_from_raw_v2(raw) == expected


# ────────────────── end-to-end wiring ──────────────────


class _FakeResponse:
    def __init__(self, url: str, body: bytes):
        self.url = url
        self._body = body

    async def body(self):
        return self._body


class _FakePage:
    def __init__(self):
        self._callbacks: List[Any] = []
        self._queue: List[tuple] = []

    def queue_response(self, url: str, body: bytes):
        """Queue a response to be delivered when the capture starts
        (via the first `goto` await).  Ensures all responses are
        registered before the production code processes them."""
        self._queue.append((url, body))

    def on(self, event: str, cb):
        if event == "response":
            self._callbacks.append(cb)

    async def goto(self, *_, **__):
        # Drain any queued responses NOW while the capture is
        # suspended inside this await.  Multiple fires happen before
        # the capture can resume into its stitching loop.
        for url, body in self._queue:
            resp = _FakeResponse(url, body)
            for cb in self._callbacks:
                cb(resp)
        self._queue.clear()
        # Let the created response tasks run.
        await asyncio.sleep(0.05)

    async def evaluate(self, *_, **__):
        return {"events": [], "ldjson_count": 0, "section_count": 0}

    async def close(self):
        return None


class _FakeContext:
    def __init__(self):
        self.browser = None
        self._page = _FakePage()

    async def new_page(self):
        return self._page

    async def close(self):
        return None


@pytest.fixture
def patched_feed(monkeypatch):
    """Patch `_fresh_context_like`, the asyncio.sleep budgets, and
    the scroll loop so the production `capture_calendar_feed` runs
    synchronously against our fake page."""
    fake_ctx = _FakeContext()

    async def _no_fresh(_):
        return fake_ctx

    monkeypatch.setattr(feed, "_fresh_context_like", _no_fresh)
    monkeypatch.setattr(feed, "_IDLE_WAIT_S", 0)
    monkeypatch.setattr(feed, "_SCROLL_STEPS", 0)
    monkeypatch.setattr(feed, "_SCROLL_WAIT_S", 0)
    monkeypatch.setattr(feed, "_SETTLE_S", 0)
    return fake_ctx


def _whitelist_with(rows: List[Dict[str, Any]]) -> Dict[str, Any]:
    wl: Dict[str, Any] = {"intl": {}, "by_country": {}}
    for row in rows:
        bw_key = feed._norm_key(row["betway_name"])
        if row.get("is_international"):
            wl["intl"][bw_key] = row
        else:
            ck = feed._country_norm_key(row.get("country"))
            wl["by_country"][(ck, bw_key)] = row
    return wl


def _run_capture_with_payload(ctx: _FakeContext, payload: Dict[str, Any],
                              whitelist: Dict[str, Any]) -> Dict[str, Any]:
    """Drive `capture_calendar_feed` with a single injected payload
    delivered as a /getUpcoming response."""
    body = json.dumps(payload).encode("utf-8")
    ctx._page.queue_response(
        "https://betway.com/api/sports/content/getUpcoming?q=1", body,
    )
    return asyncio.run(capture_calendar_feed(ctx, whitelist))


def test_capture_folds_v2_events_into_events_by_league(patched_feed):
    """A payload containing v2 groupName-schema events should land
    the matched row in ``events_by_league`` under the scoped
    ``(country_key, league_key)`` identity, with authoritative
    ``betway_event_id``."""
    wl = _whitelist_with([
        {"betway_name": "Serie A", "country": "Italy",
         "is_international": False, "app_aliases": []},
    ])
    future = (datetime.now(timezone.utc) + timedelta(hours=6)).isoformat()
    payload = {
        "events": [
            {
                "groupName": "Serie A", "subcategoryName": "Italy",
                "groupCName": "serie-a", "subcategoryCName": "italy",
                "id": 99001, "startsAt": future,
                "categoryCName": "soccer",
                "eventName": "Juventus - Milan",
            },
        ]
    }
    stats = _run_capture_with_payload(patched_feed, payload, wl)

    assert stats["v2_raw_count"] >= 1
    assert stats["v2_added_count"] == 1
    assert stats["v2_whitelist_rejected"] == 0

    key = ("italy", feed._norm_key("Serie A"))
    assert key in stats["events_by_league"]
    cards = stats["events_by_league"][key]
    assert len(cards) == 1
    card = cards[0]
    assert card["betway_event_id"] == 99001
    assert card["home"] == "Juventus"
    assert card["away"] == "Milan"
    assert card["source"] == "calendar_v2"
    assert card["betway_country"] == "Italy"
    assert card["betway_league"] == "Serie A"


def test_capture_dedups_v2_against_legacy_by_event_id(patched_feed):
    """When legacy getUpcoming already emitted a card for event ID
    N, the v2 copy with the same ID must be deduplicated."""
    wl = _whitelist_with([
        {"betway_name": "Serie A", "country": "Italy",
         "is_international": False, "app_aliases": []},
    ])
    future = (datetime.now(timezone.utc) + timedelta(hours=6)).isoformat()

    # Legacy-shape payload — EventSummaries+EventTables land on
    # getUpcoming, Events on getEvents.  The v2 copy with the same
    # ID is included in both so the walker can collect it once.
    upcoming_body = json.dumps({
        "EventSummaries": [
            {"EventId": 77777, "EventTableKey": "k1",
             "StartTime": future, "IsOutright": False},
        ],
        "EventTables": [
            {"Key": "k1", "Header": "Italy", "SubHeader": "Serie A"},
        ],
    }).encode("utf-8")
    events_body = json.dumps({
        "Events": [
            {"Id": 77777, "HomeTeamName": "Inter",
             "AwayTeamName": "Napoli", "Date": future},
        ],
        # v2-shape duplicate for the same event ID.
        "events": [
            {
                "groupName": "Serie A", "subcategoryName": "Italy",
                "groupCName": "serie-a", "subcategoryCName": "italy",
                "id": 77777, "startsAt": future,
                "categoryCName": "soccer",
                "eventName": "Inter - Napoli",
            },
        ],
    }).encode("utf-8")

    patched_feed._page.queue_response(
        "https://betway.com/api/sports/content/getUpcoming?q=1",
        upcoming_body,
    )
    patched_feed._page.queue_response(
        "https://betway.com/api/sports/content/getEvents?q=1",
        events_body,
    )
    stats = asyncio.run(capture_calendar_feed(patched_feed, wl))

    assert stats["v2_raw_count"] >= 1
    assert stats["v2_dedup_count"] == 1
    assert stats["v2_added_count"] == 0

    key = ("italy", feed._norm_key("Serie A"))
    cards = stats["events_by_league"][key]
    # Exactly one card — the legacy-stitched one — for this event.
    assert len(cards) == 1
    assert cards[0]["betway_event_id"] == 77777
    # Legacy stitch marks source as calendar_feed.
    assert cards[0]["source"] == "calendar_feed"


def test_capture_rejects_v2_esports_before_whitelist(patched_feed):
    """Esports events must be rejected by the adapter itself and
    never reach the whitelist matcher."""
    wl = _whitelist_with([])
    future = (datetime.now(timezone.utc) + timedelta(hours=2)).isoformat()
    payload = {
        "events": [
            {
                "groupName": "UEFA Esoccer Cup",
                "subcategoryName": "Esoccer",
                "groupCName": "uefa-esoccer",
                "subcategoryCName": "esoccer",
                "id": 11111, "startsAt": future,
                "categoryCName": "soccer",
                "eventName": "TeamA - TeamB",
            },
        ],
    }
    stats = _run_capture_with_payload(patched_feed, payload, wl)

    # Adapter filtered it out — no v2_added and no whitelist_rejected
    # (because the adapter returned None before whitelist matching).
    assert stats["v2_added_count"] == 0
    assert stats["v2_whitelist_rejected"] == 0


def test_capture_separates_same_named_leagues_by_country(patched_feed):
    """Italy/Serie A and Brazil/Serie A must land in SEPARATE
    buckets of ``events_by_league`` even though their league names
    are identical."""
    wl = _whitelist_with([
        {"betway_name": "Serie A", "country": "Italy",
         "is_international": False, "app_aliases": []},
        {"betway_name": "Serie A", "country": "Brazil",
         "is_international": False, "app_aliases": []},
    ])
    future = (datetime.now(timezone.utc) + timedelta(hours=4)).isoformat()
    payload = {
        "events": [
            {
                "groupName": "Serie A", "subcategoryName": "Italy",
                "groupCName": "serie-a", "subcategoryCName": "italy",
                "id": 55551, "startsAt": future,
                "categoryCName": "soccer",
                "eventName": "Juventus - Milan",
            },
            {
                "groupName": "Serie A", "subcategoryName": "Brazil",
                "groupCName": "serie-a", "subcategoryCName": "brazil",
                "id": 55552, "startsAt": future,
                "categoryCName": "soccer",
                "eventName": "Flamengo - Palmeiras",
            },
        ],
    }
    stats = _run_capture_with_payload(patched_feed, payload, wl)

    assert stats["v2_added_count"] == 2
    italy_key = ("italy", feed._norm_key("Serie A"))
    brazil_key = ("brazil", feed._norm_key("Serie A"))
    assert italy_key in stats["events_by_league"]
    assert brazil_key in stats["events_by_league"]
    assert italy_key != brazil_key
    assert len(stats["events_by_league"][italy_key]) == 1
    assert len(stats["events_by_league"][brazil_key]) == 1
    assert stats["events_by_league"][italy_key][0]["betway_event_id"] == 55551
    assert stats["events_by_league"][brazil_key][0]["betway_event_id"] == 55552


def test_capture_v2_intl_bucket_collapses_country_half(patched_feed):
    """International competitions (confederation buckets) collapse
    the country half of the scoped key to ``""`` so a confederation
    row is never mis-stamped with an unrelated country."""
    wl = _whitelist_with([
        {"betway_name": "UEFA Nations League", "country": None,
         "is_international": True, "app_aliases": []},
    ])
    future = (datetime.now(timezone.utc) + timedelta(hours=8)).isoformat()
    payload = {
        "events": [
            {
                "groupName": "UEFA Nations League",
                "subcategoryName": "UEFA International Competitions",
                "groupCName": "uefa-nations-league",
                "subcategoryCName": "uefa-international-competitions",
                "id": 33331, "startsAt": future,
                "categoryCName": "soccer",
                "eventName": "Germany - France",
            },
        ],
    }
    stats = _run_capture_with_payload(patched_feed, payload, wl)

    assert stats["v2_added_count"] == 1
    intl_key = ("", feed._norm_key("UEFA Nations League"))
    assert intl_key in stats["events_by_league"]
    card = stats["events_by_league"][intl_key][0]
    assert card["betway_event_id"] == 33331
    assert card["home"] == "Germany"
    assert card["away"] == "France"


def test_capture_v2_drops_event_with_no_teams(patched_feed):
    """A v2 event with no eventName / explicit team fields cannot
    produce a usable card and must be dropped from ``v2_added``."""
    wl = _whitelist_with([
        {"betway_name": "Serie A", "country": "Italy",
         "is_international": False, "app_aliases": []},
    ])
    future = (datetime.now(timezone.utc) + timedelta(hours=3)).isoformat()
    payload = {
        "events": [
            {
                "groupName": "Serie A", "subcategoryName": "Italy",
                "groupCName": "serie-a", "subcategoryCName": "italy",
                "id": 44441, "startsAt": future,
                "categoryCName": "soccer",
                # No eventName, no home/away fields.
            },
        ],
    }
    stats = _run_capture_with_payload(patched_feed, payload, wl)

    assert stats["v2_added_count"] == 0
    assert stats["v2_filtered_count"] == 1
    assert ("italy", feed._norm_key("Serie A")) not in stats["events_by_league"]
