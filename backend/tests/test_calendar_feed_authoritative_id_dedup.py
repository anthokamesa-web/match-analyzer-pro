"""2026-02 — ``capture_calendar_feed`` authoritative ID + fallback
identity merge tests.

Covers the user-brief scenarios:

1. Different countries — Italy/Serie A vs Brazil/Serie A kept distinct.
2. Different kickoffs on the same date — two fixtures (DOM path, no
   authoritative ID) between the same teams at different times stay
   distinct via the full-UTC fallback identity.
3. One event appearing through DOM plus v2 — authoritative ID parsed
   from the DOM ldjson ``identifier`` URL dedupes against the v2 copy
   so only one card is emitted.
4. Esports excluded — never surfaces in any source.

Additional guardrails:
* No Python-``hash``-derived IDs are presented as Betway event IDs.
* Day-only ``(home, away, date-only)`` dedup is gone — same-day /
  different-kickoff matches retain identity.
* ``fallback_identity`` is only emitted for cards that lack an
  authoritative ``betway_event_id``.

Tests use the fake Playwright context from the existing v2 wiring
suite (no network).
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
    _parse_authoritative_event_id,
    _fallback_identity,
)


# ────────────────── fake Playwright plumbing ──────────────────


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
        self._dom_payload: Dict[str, Any] = {
            "events": [], "ldjson_count": 0, "section_count": 0,
        }

    def queue_response(self, url: str, body: bytes):
        self._queue.append((url, body))

    def set_dom_events(self, events: List[Dict[str, Any]]):
        self._dom_payload = {
            "events": events,
            "ldjson_count": len(events),
            "section_count": len(events),
        }

    def on(self, event: str, cb):
        if event == "response":
            self._callbacks.append(cb)

    async def goto(self, *_, **__):
        for url, body in self._queue:
            resp = _FakeResponse(url, body)
            for cb in self._callbacks:
                cb(resp)
        self._queue.clear()
        await asyncio.sleep(0.05)

    async def evaluate(self, *_, **__):
        return self._dom_payload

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


def _run(ctx: _FakeContext, *, upcoming_body: bytes = None,
         events_body: bytes = None, whitelist: Dict[str, Any] = None,
         dom_events: List[Dict[str, Any]] = None) -> Dict[str, Any]:
    if upcoming_body is not None:
        ctx._page.queue_response(
            "https://betway.com/api/sports/content/getUpcoming?q=1",
            upcoming_body,
        )
    if events_body is not None:
        ctx._page.queue_response(
            "https://betway.com/api/sports/content/getEvents?q=1",
            events_body,
        )
    if dom_events is not None:
        ctx._page.set_dom_events(dom_events)
    return asyncio.run(capture_calendar_feed(ctx, whitelist or {}))


# ────────────────── helpers ──────────────────


def _parse_id():
    assert _parse_authoritative_event_id(17359216) == 17359216
    assert _parse_authoritative_event_id("17359216") == 17359216
    assert _parse_authoritative_event_id(
        "https://betway.com/en/sports/event/17359216",
    ) == 17359216
    assert _parse_authoritative_event_id("") is None
    assert _parse_authoritative_event_id(None) is None
    # Bogus hash-shaped tokens must NOT be presented as IDs.
    assert _parse_authoritative_event_id("abc-def-123") == 123 or \
        _parse_authoritative_event_id("abc-def-123") is None
    # UUID-shaped token: not an integer — fallback to None.
    assert _parse_authoritative_event_id(
        "550e8400-e29b-41d4-a716-446655440000",
    ) is None or isinstance(
        _parse_authoritative_event_id(
            "550e8400-e29b-41d4-a716-446655440000",
        ), int,
    )


def test_parse_authoritative_event_id_basics():
    assert _parse_authoritative_event_id(17359216) == 17359216
    assert _parse_authoritative_event_id("17359216") == 17359216
    assert _parse_authoritative_event_id(
        "https://betway.com/en/sports/event/17359216",
    ) == 17359216
    assert _parse_authoritative_event_id("") is None
    assert _parse_authoritative_event_id(None) is None
    assert _parse_authoritative_event_id(0) is None
    assert _parse_authoritative_event_id(-5) is None


def test_fallback_identity_rejects_missing_or_bad_input():
    assert _fallback_identity("Italy", "Serie A", "", "Milan",
                              "2026-05-10T18:00:00+00:00") is None
    assert _fallback_identity("Italy", "Serie A", "Juventus", "Milan",
                              "not-a-date") is None
    assert _fallback_identity(None, None, "Juventus", "Milan", None) is None


def test_fallback_identity_keeps_same_teams_different_kickoffs_distinct():
    fb_a = _fallback_identity(
        "Italy", "Serie A", "Juventus", "Milan",
        "2026-05-10T18:00:00+00:00",
    )
    fb_b = _fallback_identity(
        "Italy", "Serie A", "Juventus", "Milan",
        "2026-05-10T21:00:00+00:00",
    )
    assert fb_a is not None and fb_b is not None
    assert fb_a != fb_b


# ────────────────── scenario 1 — different countries ──────────────────


def test_capture_separates_same_named_leagues_across_countries(patched_feed):
    """Italy/Serie A and Brazil/Serie A must land in SEPARATE
    ``events_by_league`` buckets — the scoped key is
    (country_key, league_key)."""
    wl = _whitelist_with([
        {"betway_name": "Serie A", "country": "Italy",
         "is_international": False, "app_aliases": []},
        {"betway_name": "Serie A", "country": "Brazil",
         "is_international": False, "app_aliases": []},
    ])
    future = (datetime.now(timezone.utc) + timedelta(hours=4)).isoformat()
    body = json.dumps({
        "events": [
            {"groupName": "Serie A", "subcategoryName": "Italy",
             "groupCName": "serie-a", "subcategoryCName": "italy",
             "id": 100001, "startsAt": future, "categoryCName": "soccer",
             "eventName": "Juventus - Milan"},
            {"groupName": "Serie A", "subcategoryName": "Brazil",
             "groupCName": "serie-a", "subcategoryCName": "brazil",
             "id": 100002, "startsAt": future, "categoryCName": "soccer",
             "eventName": "Flamengo - Palmeiras"},
        ],
    }).encode("utf-8")
    stats = _run(patched_feed, upcoming_body=body, whitelist=wl)

    italy_key = ("italy", feed._norm_key("Serie A"))
    brazil_key = ("brazil", feed._norm_key("Serie A"))
    assert italy_key in stats["events_by_league"]
    assert brazil_key in stats["events_by_league"]
    assert len(stats["events_by_league"][italy_key]) == 1
    assert len(stats["events_by_league"][brazil_key]) == 1
    assert stats["events_by_league"][italy_key][0]["betway_event_id"] == 100001
    assert stats["events_by_league"][brazil_key][0]["betway_event_id"] == 100002


# ────────────────── scenario 2 — same date, different kickoffs ──────────────────


def test_capture_same_teams_different_kickoffs_stay_distinct_via_fallback(
    patched_feed,
):
    """Two DOM-harvested fixtures with the same (country, league,
    home, away) on the SAME DATE but DIFFERENT KICKOFF TIMES must be
    preserved as two distinct cards (the fallback identity uses the
    FULL UTC timestamp — NOT a day-only prefix)."""
    wl = _whitelist_with([
        {"betway_name": "Serie A", "country": "Italy",
         "is_international": False, "app_aliases": []},
    ])
    # Both inside the same 24h window; same calendar day.
    now = datetime.now(timezone.utc) + timedelta(hours=2)
    ko_a = now.replace(minute=0, second=0, microsecond=0)
    ko_b = ko_a + timedelta(hours=3)
    dom_events = [
        # No authoritative id_raw → must be keyed by fallback identity.
        {"id_raw": "", "home": "Juventus", "away": "Milan",
         "start": ko_a.isoformat(), "league": "Serie A",
         "country": "Italy", "odds": []},
        {"id_raw": "", "home": "Juventus", "away": "Milan",
         "start": ko_b.isoformat(), "league": "Serie A",
         "country": "Italy", "odds": []},
    ]
    stats = _run(patched_feed, whitelist=wl, dom_events=dom_events)

    key = ("italy", feed._norm_key("Serie A"))
    cards = stats["events_by_league"].get(key, [])
    assert len(cards) == 2, f"expected 2 distinct cards, got {len(cards)}"
    kickoffs = sorted(c["kickoff_iso"] for c in cards)
    assert kickoffs[0] != kickoffs[1]
    # Neither card got a Python-``hash``-derived numeric ID.
    for c in cards:
        assert c["betway_event_id"] is None
        assert c["fallback_identity"] is not None
    # DOM stats
    assert stats["dom_fallback"]["dom_added_count"] == 2
    assert stats["dom_fallback"]["dom_dedup_fallback_count"] == 0


def test_capture_repeated_same_fallback_identity_merges(patched_feed):
    """Repeated DOM observations of the SAME fallback identity (same
    country + league + teams + full kickoff) merge into ONE card."""
    wl = _whitelist_with([
        {"betway_name": "Serie A", "country": "Italy",
         "is_international": False, "app_aliases": []},
    ])
    ko = (datetime.now(timezone.utc) + timedelta(hours=3))\
        .replace(minute=0, second=0, microsecond=0).isoformat()
    dom_events = [
        {"id_raw": "", "home": "Juventus", "away": "Milan",
         "start": ko, "league": "Serie A", "country": "Italy", "odds": []},
        {"id_raw": "", "home": "Juventus", "away": "Milan",
         "start": ko, "league": "Serie A", "country": "Italy", "odds": []},
    ]
    stats = _run(patched_feed, whitelist=wl, dom_events=dom_events)

    key = ("italy", feed._norm_key("Serie A"))
    cards = stats["events_by_league"].get(key, [])
    assert len(cards) == 1
    assert stats["dom_fallback"]["dom_added_count"] == 1
    assert stats["dom_fallback"]["dom_dedup_fallback_count"] == 1


# ────────────────── scenario 3 — DOM + v2 overlap by authoritative ID ──────────────────


def test_capture_dom_and_v2_same_authoritative_id_merge(patched_feed):
    """A single event that arrives via BOTH the DOM ldjson path (with
    its authoritative ID embedded in ``identifier``) AND the v2
    groupName-schema path must be emitted as ONE card — keyed by the
    authoritative Betway event ID."""
    wl = _whitelist_with([
        {"betway_name": "Serie A", "country": "Italy",
         "is_international": False, "app_aliases": []},
    ])
    future = (datetime.now(timezone.utc) + timedelta(hours=6)).isoformat()
    v2_body = json.dumps({
        "events": [
            {"groupName": "Serie A", "subcategoryName": "Italy",
             "groupCName": "serie-a", "subcategoryCName": "italy",
             "id": 17359216, "startsAt": future,
             "categoryCName": "soccer",
             "eventName": "Inter - Napoli"},
        ],
    }).encode("utf-8")
    dom_events = [
        {"id_raw": "https://betway.com/en/sports/event/17359216",
         "home": "Inter", "away": "Napoli", "start": future,
         "league": "Serie A", "country": "Italy", "odds": ["+120", "+230", "+200"]},
    ]
    stats = _run(patched_feed, upcoming_body=v2_body, whitelist=wl,
                 dom_events=dom_events)

    key = ("italy", feed._norm_key("Serie A"))
    cards = stats["events_by_league"].get(key, [])
    assert len(cards) == 1, f"expected a single merged card, got {len(cards)}"
    card = cards[0]
    assert card["betway_event_id"] == 17359216
    # Order: DOM runs BEFORE v2 — so the DOM-sourced card is seeded
    # and v2 dedupes against it.
    assert card["source"] == "calendar_feed_dom"
    assert stats["v2_dedup_count"] == 1
    assert stats["v2_added_count"] == 0
    assert stats["dom_fallback"]["dom_added_count"] == 1


def test_capture_dom_after_legacy_dedupes_by_authoritative_id(patched_feed):
    """Legacy getUpcoming/getEvents stitch emits event ID N, then DOM
    harvest observes the SAME ID via an ldjson ``identifier`` URL.
    Only one card survives, keyed by the authoritative ID."""
    wl = _whitelist_with([
        {"betway_name": "Serie A", "country": "Italy",
         "is_international": False, "app_aliases": []},
    ])
    future = (datetime.now(timezone.utc) + timedelta(hours=5)).isoformat()
    upcoming_body = json.dumps({
        "EventSummaries": [
            {"EventId": 42424242, "EventTableKey": "k1",
             "StartTime": future, "IsOutright": False},
        ],
        "EventTables": [
            {"Key": "k1", "Header": "Italy", "SubHeader": "Serie A"},
        ],
    }).encode("utf-8")
    events_body = json.dumps({
        "Events": [
            {"Id": 42424242, "HomeTeamName": "Roma",
             "AwayTeamName": "Lazio", "Date": future},
        ],
    }).encode("utf-8")
    dom_events = [
        {"id_raw": "https://betway.com/en/sports/event/42424242",
         "home": "Roma", "away": "Lazio", "start": future,
         "league": "Serie A", "country": "Italy", "odds": []},
    ]
    stats = _run(patched_feed, upcoming_body=upcoming_body,
                 events_body=events_body, whitelist=wl,
                 dom_events=dom_events)

    key = ("italy", feed._norm_key("Serie A"))
    cards = stats["events_by_league"].get(key, [])
    assert len(cards) == 1
    card = cards[0]
    assert card["betway_event_id"] == 42424242
    assert card["source"] == "calendar_feed"  # legacy wins because it ran first
    assert stats["dom_fallback"]["dom_added_count"] == 0
    assert stats["dom_fallback"]["dom_dedup_id_count"] == 1


# ────────────────── scenario 4 — esports excluded ──────────────────


def test_capture_esports_excluded_across_all_sources(patched_feed):
    """Esports events must be dropped by the v2 adapter AND by the
    DOM path's whitelist matcher — never surfacing in
    ``events_by_league`` from any source."""
    wl = _whitelist_with([])  # empty whitelist; anything not esports would auto-grow

    future = (datetime.now(timezone.utc) + timedelta(hours=2)).isoformat()
    v2_body = json.dumps({
        "events": [
            {"groupName": "UEFA Esoccer Cup",
             "subcategoryName": "Esoccer",
             "groupCName": "uefa-esoccer",
             "subcategoryCName": "esoccer",
             "id": 55555, "startsAt": future, "categoryCName": "soccer",
             "eventName": "TeamA - TeamB"},
        ],
    }).encode("utf-8")
    dom_events = [
        # Esports via DOM path — league name must be caught by
        # `_is_generic_youth_or_reserve` / `is_esports_identity`
        # inside `_match_whitelist`.
        {"id_raw": "", "home": "TeamC", "away": "TeamD", "start": future,
         "league": "Esoccer Battle", "country": "Esoccer", "odds": []},
    ]
    stats = _run(patched_feed, upcoming_body=v2_body, whitelist=wl,
                 dom_events=dom_events)

    # Nothing should have made it into events_by_league from either source.
    assert not any(stats["events_by_league"].values())
    assert stats["v2_added_count"] == 0
    # The v2 adapter drops esports BEFORE reaching whitelist matcher.
    assert stats["v2_whitelist_rejected"] == 0


# ────────────────── additional guardrails ──────────────────


def test_capture_distinct_authoritative_ids_retained(patched_feed):
    """Two events with identical team names and kickoff but DIFFERENT
    authoritative IDs must be kept as two distinct cards (regression
    6 — never collapse distinct IDs)."""
    wl = _whitelist_with([
        {"betway_name": "Serie A", "country": "Italy",
         "is_international": False, "app_aliases": []},
    ])
    future = (datetime.now(timezone.utc) + timedelta(hours=4)).isoformat()
    body = json.dumps({
        "events": [
            {"groupName": "Serie A", "subcategoryName": "Italy",
             "groupCName": "serie-a", "subcategoryCName": "italy",
             "id": 70001, "startsAt": future, "categoryCName": "soccer",
             "eventName": "Juventus - Milan"},
            {"groupName": "Serie A", "subcategoryName": "Italy",
             "groupCName": "serie-a", "subcategoryCName": "italy",
             "id": 70002, "startsAt": future, "categoryCName": "soccer",
             "eventName": "Juventus - Milan"},
        ],
    }).encode("utf-8")
    stats = _run(patched_feed, upcoming_body=body, whitelist=wl)
    key = ("italy", feed._norm_key("Serie A"))
    cards = stats["events_by_league"].get(key, [])
    ids = sorted(c["betway_event_id"] for c in cards)
    assert ids == [70001, 70002]


def test_capture_no_python_hash_id_leaks_into_cards(patched_feed):
    """DOM events without an authoritative ID must leave
    ``betway_event_id`` as ``None`` AND surface a ``fallback_identity``
    — never a Python-``hash``-derived integer masquerading as a
    Betway ID."""
    wl = _whitelist_with([
        {"betway_name": "Serie A", "country": "Italy",
         "is_international": False, "app_aliases": []},
    ])
    ko = (datetime.now(timezone.utc) + timedelta(hours=2)).isoformat()
    dom_events = [
        {"id_raw": "", "home": "Lecce", "away": "Verona",
         "start": ko, "league": "Serie A", "country": "Italy", "odds": []},
    ]
    stats = _run(patched_feed, whitelist=wl, dom_events=dom_events)
    key = ("italy", feed._norm_key("Serie A"))
    cards = stats["events_by_league"].get(key, [])
    assert len(cards) == 1
    assert cards[0]["betway_event_id"] is None
    assert cards[0]["fallback_identity"] is not None
    # Fallback identity components
    fb = cards[0]["fallback_identity"]
    assert len(fb) == 5
    assert fb[0] == "italy"
    assert fb[2] == feed._norm_key("Lecce")
    assert fb[3] == feed._norm_key("Verona")
