"""2026-02 — Hardening regression for ``_parse_authoritative_event_id``.

Scope
-----
Prove that the parser accepts ONLY:

* positive integers (incl. int-valued positive floats),
* strings that are PURELY digits,
* strings matching the explicit Betway event URL schema
  ``https://(www.)?betway.com/.../event/<digits>[/?#]``.

…and REJECTS everything else — notably:

* ``None``, booleans, zero, negatives,
* UUIDs (hex + hyphens),
* hash-shaped tokens (sha256-ish),
* non-Betway URLs that happen to contain ``/event/<digits>``,
* arbitrary strings whose trailing characters are digits
  (``"abc-123456"``, ``"session-id-78910"``),
* Betway URLs that do NOT carry a ``/event/<digits>`` segment
  (category index, sport hubs).

Also exercises the end-to-end ``capture_calendar_feed`` path to prove
that two DISTINCT DOM-harvested fixtures whose ``id_raw`` values both
end in the same digit run (but neither is a real Betway event URL)
are kept SEPARATE — the parser must NOT scrape those trailing digits
and both rows must dedupe through ``fallback_identity`` instead.

Also asserts esports stays excluded.

No network.  Reuses the fake Playwright plumbing shape from
``test_calendar_feed_authoritative_id_dedup.py`` but imports nothing
from it to keep this file self-contained.
"""
from __future__ import annotations

import asyncio
import json
import os
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List

os.environ.setdefault("FERNET_KEY", "x" * 43 + "=")

import pytest

import betway_calendar_feed as feed
from betway_calendar_feed import (
    _parse_authoritative_event_id,
    capture_calendar_feed,
)


# ────────────────────── strict rejection assertions ──────────────────────


class TestParserAcceptsOnlyVerifiedShapes:
    """Positive cases the parser MUST accept."""

    def test_positive_int(self):
        assert _parse_authoritative_event_id(17359216) == 17359216

    def test_positive_int_as_string(self):
        assert _parse_authoritative_event_id("17359216") == 17359216

    def test_positive_int_valued_float(self):
        assert _parse_authoritative_event_id(17359216.0) == 17359216

    def test_betway_event_url_en(self):
        assert _parse_authoritative_event_id(
            "https://betway.com/en/sports/event/17359216",
        ) == 17359216

    def test_betway_event_url_en_ca(self):
        assert _parse_authoritative_event_id(
            "https://www.betway.com/en-ca/sports/cat/soccer/event/42424242",
        ) == 42424242

    def test_betway_event_url_with_trailing_slash(self):
        assert _parse_authoritative_event_id(
            "https://betway.com/en/sports/event/42424242/",
        ) == 42424242

    def test_betway_event_url_with_query(self):
        assert _parse_authoritative_event_id(
            "https://betway.com/en/sports/event/42424242?utm=x",
        ) == 42424242

    def test_betway_event_url_with_fragment(self):
        assert _parse_authoritative_event_id(
            "https://betway.com/en/sports/event/42424242#odds",
        ) == 42424242

    def test_betway_event_url_scheme_insensitive(self):
        assert _parse_authoritative_event_id(
            "HTTPS://BETWAY.COM/EN/SPORTS/EVENT/42424242",
        ) == 42424242


class TestParserRejectsEverythingElse:
    """Strict rejection — the regression surface."""

    @pytest.mark.parametrize("v", [None, False, True, 0, -1, -17359216])
    def test_nonpositive_or_bool_or_none(self, v):
        assert _parse_authoritative_event_id(v) is None

    @pytest.mark.parametrize("v", [
        0.0, -1.0, 17359216.5, float("nan"), float("inf"), float("-inf"),
    ])
    def test_nonpositive_or_fractional_floats(self, v):
        assert _parse_authoritative_event_id(v) is None

    @pytest.mark.parametrize("v", ["", "   ", "\n\t "])
    def test_empty_or_whitespace_string(self, v):
        assert _parse_authoritative_event_id(v) is None

    @pytest.mark.parametrize("v", [
        "550e8400-e29b-41d4-a716-446655440000",             # UUID v4
        "123e4567-e89b-12d3-a456-426614174000",             # UUID
        "abc-def-123",                                       # hash-shaped
        "token_78910",                                       # token w/ digits
        "fixture-20260510-123456",                           # date-tagged
        "abc123456",                                         # trailing digits
        "session-id-78910",                                  # trailing digits
        "e1b2c3d4e5f67890abcdef1234567890",                  # hex blob
        # non-Betway URL happening to include /event/N
        "https://example.com/en/sports/event/17359216",
        # Betway URL WITHOUT the /event/ segment
        "https://betway.com/en/sports/cat/soccer/calendar",
        # Betway URL with /event/ but non-numeric trailing
        "https://betway.com/en/sports/event/abc",
        # Betway URL with /event/0 — zero is not a valid event id
        "https://betway.com/en/sports/event/0",
        # Betway URL with negative-looking /event/-5 — regex forbids
        "https://betway.com/en/sports/event/-5",
        # Betway URL where the /event/ segment appears only inside
        # the query string, not the path
        "https://betway.com/en/sports/calendar?ref=/event/17359216",
        # Subdomain other than www — strict host.
        "https://affiliates.betway.com/en/sports/event/17359216",
        # Look-alike host.
        "https://betway.com.evil.com/en/sports/event/17359216",
        # Protocol-relative — scheme required.
        "//betway.com/en/sports/event/17359216",
        # Bare integer with leading sign — isdigit() rejects.
        "+17359216",
        "-17359216",
    ])
    def test_string_rejections(self, v):
        assert _parse_authoritative_event_id(v) is None, (
            f"expected rejection for {v!r}, got "
            f"{_parse_authoritative_event_id(v)!r}"
        )

    @pytest.mark.parametrize("v", [
        [17359216], {"id": 17359216}, (17359216,), object(),
    ])
    def test_nonscalar_types(self, v):
        assert _parse_authoritative_event_id(v) is None


# ────────────────────── fake Playwright plumbing ──────────────────────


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


# ────────────────── capture-level regression ──────────────────


def test_capture_two_invalid_id_raws_same_trailing_digits_stay_separate(
    patched_feed,
):
    """Headline regression.

    Two DISTINCT DOM-harvested fixtures carry ``id_raw`` strings that
    are NOT valid Betway event URLs but happen to end in the same
    digit run ``"17359216"``:

      * ``"session-abc-17359216"``  (fixture A — Juventus vs Milan)
      * ``"xyz-token-17359216"``    (fixture B — Napoli vs Lazio)

    The pre-hardening parser would have scraped the trailing digits
    and returned ``17359216`` for BOTH, collapsing the two distinct
    fixtures into a single card (second one dedup'd by
    ``seen_ids_so_far``).

    After hardening, the parser must return ``None`` for both.  Each
    fixture must land as its own card, keyed by ``fallback_identity``
    (different teams → different fallback tuples).
    """
    wl = _whitelist_with([
        {"betway_name": "Serie A", "country": "Italy",
         "is_international": False, "app_aliases": []},
    ])
    ko = (datetime.now(timezone.utc) + timedelta(hours=4))\
        .replace(minute=0, second=0, microsecond=0).isoformat()
    dom_events = [
        {"id_raw": "session-abc-17359216",
         "home": "Juventus", "away": "Milan",
         "start": ko, "league": "Serie A", "country": "Italy", "odds": []},
        {"id_raw": "xyz-token-17359216",
         "home": "Napoli", "away": "Lazio",
         "start": ko, "league": "Serie A", "country": "Italy", "odds": []},
    ]
    stats = _run(patched_feed, whitelist=wl, dom_events=dom_events)

    key = ("italy", feed._norm_key("Serie A"))
    cards = stats["events_by_league"].get(key, [])
    assert len(cards) == 2, (
        f"expected 2 distinct cards (invalid id_raws must not be "
        f"scraped for trailing digits), got {len(cards)}: "
        f"{[(c.get('home'), c.get('away'), c.get('betway_event_id')) for c in cards]}"
    )
    # Neither card carries a Betway event ID — rejection path.
    for c in cards:
        assert c["betway_event_id"] is None, c
        assert c["fallback_identity"] is not None, c
    # The two fallback identities differ (different home/away).
    fb_pair = sorted([c["fallback_identity"] for c in cards])
    assert fb_pair[0] != fb_pair[1]
    # DOM path bookkeeping: both added, neither deduped on authoritative ID.
    assert stats["dom_fallback"]["dom_added_count"] == 2
    assert stats["dom_fallback"]["dom_dedup_id_count"] == 0


def test_capture_valid_betway_event_urls_are_still_honoured(patched_feed):
    """Counterpart: real Betway event URLs MUST still be parsed as
    authoritative IDs — hardening must not regress the happy path."""
    wl = _whitelist_with([
        {"betway_name": "Serie A", "country": "Italy",
         "is_international": False, "app_aliases": []},
    ])
    ko = (datetime.now(timezone.utc) + timedelta(hours=4))\
        .replace(minute=0, second=0, microsecond=0).isoformat()
    dom_events = [
        {"id_raw": "https://betway.com/en/sports/event/17359216",
         "home": "Juventus", "away": "Milan",
         "start": ko, "league": "Serie A", "country": "Italy", "odds": []},
        {"id_raw": "https://www.betway.com/en-ca/sports/event/42424242/",
         "home": "Napoli", "away": "Lazio",
         "start": ko, "league": "Serie A", "country": "Italy", "odds": []},
    ]
    stats = _run(patched_feed, whitelist=wl, dom_events=dom_events)

    key = ("italy", feed._norm_key("Serie A"))
    cards = stats["events_by_league"].get(key, [])
    assert len(cards) == 2
    ids = sorted(c["betway_event_id"] for c in cards)
    assert ids == [17359216, 42424242]


def test_capture_esports_remains_excluded(patched_feed):
    """Esports-shaped events via DOM must be dropped by whitelist /
    identity gates even when the ``id_raw`` would be valid-looking.
    Reaffirms the hardening does not relax esports exclusion.
    """
    wl = _whitelist_with([])  # empty — anything non-esports could auto-grow
    ko = (datetime.now(timezone.utc) + timedelta(hours=2)).isoformat()
    dom_events = [
        # Valid Betway /event/ URL, but the subcategory / league name
        # is esports — must still be rejected before adding.
        {"id_raw": "https://betway.com/en/sports/event/55555",
         "home": "TeamA", "away": "TeamB", "start": ko,
         "league": "Esoccer Battle", "country": "Esoccer", "odds": []},
    ]
    v2_body = json.dumps({
        "events": [
            {"groupName": "UEFA Esoccer Cup",
             "subcategoryName": "Esoccer",
             "groupCName": "uefa-esoccer",
             "subcategoryCName": "esoccer",
             "id": 66666, "startsAt": ko, "categoryCName": "soccer",
             "eventName": "TeamC - TeamD"},
        ],
    }).encode("utf-8")
    stats = _run(patched_feed, upcoming_body=v2_body, whitelist=wl,
                 dom_events=dom_events)

    assert not any(stats["events_by_league"].values()), (
        f"esports leaked into events_by_league: {stats['events_by_league']}"
    )
    assert stats["v2_added_count"] == 0
    assert stats["dom_fallback"]["dom_added_count"] == 0
