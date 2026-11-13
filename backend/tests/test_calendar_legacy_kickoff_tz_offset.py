"""2026-02 — Legacy kickoff parser must respect timezone offsets.

Regression test for the bug in
``betway_calendar_feed.capture_calendar_feed`` around line 1700, where
the legacy-stitch path parsed ISO timestamps with::

    datetime.fromisoformat(
        kickoff.replace("Z", "").split("+")[0]
    ).replace(tzinfo=timezone.utc)

Two failure modes:
  (a) ``+03:00`` offsets were stripped and the wall-clock interpreted
      as UTC — accidentally in-window arithmetic that drifted by 3 h.
  (b) ``-03:00`` offsets were parsed (``split("+")`` doesn't touch
      minus-signed offsets) and then the aware tz was **overwritten**
      by ``.replace(tzinfo=timezone.utc)``, erasing the offset.  A
      fixture 25 h after now expressed with ``-03:00`` is 25 h UTC
      ahead — out of the 24 h window — but the old code treated it as
      25 h in a local-looking offset, destroyed the offset, and
      accepted it.

The fix: ``datetime.fromisoformat`` preserves offsets,
``astimezone(timezone.utc)`` converts to UTC, then the half-open
``[_window_start, _window_end)`` comparison is done in UTC.

These tests drive the REAL ``capture_calendar_feed`` function with a
fake Playwright context + a captured ``on_response`` hook, so the
actual legacy-stitch code path is exercised end-to-end.

Run: ``pytest -q backend/tests/test_calendar_legacy_kickoff_tz_offset.py``
"""
from __future__ import annotations

import asyncio
import json
import os
import pathlib
import sys
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Dict, List, Optional

os.environ.setdefault("FERNET_KEY", "x" * 43 + "=")

import pytest

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))


# ---------------------------------------------------------------------------
# Minimal Playwright fakes
# ---------------------------------------------------------------------------
class _FakeResponseHeaders(dict):
    async def __call__(self):  # pragma: no cover
        return self


class _FakeGotoResp:
    def __init__(self, url: str, status: int = 200, headers=None):
        self.url = url
        self.status = status
        self._headers = dict(headers or {})

    async def all_headers(self):
        return dict(self._headers)

    @property
    def headers(self):
        return dict(self._headers)


class _FakeXhrResp:
    """Behaves like a Playwright Response for an XHR payload."""

    def __init__(self, url: str, body_bytes: bytes,
                 status: int = 200, headers=None):
        self.url = url
        self.status = status
        self._body = body_bytes
        self._headers = dict(headers or {})

    async def body(self):
        return self._body

    async def all_headers(self):
        return dict(self._headers)


class _FakePage:
    def __init__(self, goto_resp: _FakeGotoResp):
        self._goto_resp = goto_resp
        self._response_handler: Optional[Callable[[Any], None]] = None
        self.url = goto_resp.url

    def on(self, event: str, handler):
        if event == "response":
            self._response_handler = handler

    async def goto(self, url, *_, **__):
        self.url = url
        return self._goto_resp

    async def evaluate(self, script, *args, **kwargs):
        # Match the shape of the two evaluate call-sites the function
        # cares about: _EXPAND_COLLAPSED_JS → returns a dict; the DOM
        # harvest IIFE → returns {events, sections_scanned}.
        if isinstance(script, str) and "SportsEvents from every ldjson" in script:
            return {"events": [], "sections_scanned": 0}
        if isinstance(script, str) and "aria-expanded" in script:
            return {"opened": 0, "scanned": 0}
        # Scroll-container probe inside _scroll_and_observe may call
        # page.evaluate too; return a benign stub.
        return {}

    async def close(self):
        pass


class _FakeCtx:
    def __init__(self, page: _FakePage):
        self._page = page

    async def new_page(self):
        return self._page

    async def close(self):
        pass


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------
def _build_getupcoming_payload(
    event_id: int, kickoff_iso: str,
) -> Dict[str, Any]:
    """Minimal payload the legacy stitch path consumes."""
    return {
        "EventSummaries": [{
            "EventId": event_id,
            "EventTableKey": "k1",
            "IsOutright": False,
            "StartTime": kickoff_iso,
        }],
        "EventTables": [{
            "Key": "k1",
            "Header": "England",
            "SubHeader": "Premier League",
        }],
    }


def _build_getevents_payload(event_id: int) -> Dict[str, Any]:
    return {
        "Events": [{
            "Id": event_id,
            "HomeTeamName": "Arsenal",
            "AwayTeamName": "Chelsea",
        }],
    }


def _whitelist_premier_league() -> Dict[str, Any]:
    from betway_calendar_feed import _country_norm_key, _norm_key
    row = {
        "betway_name": "Premier League",
        "country": "England",
        "is_international": False,
        "app_aliases": ["Premier League"],
    }
    return {
        "by_country": {
            (_country_norm_key("England"), _norm_key("Premier League")): row,
        },
        "intl": {},
    }


class _FrozenDatetime(datetime):
    """Subclass of ``datetime`` that pins ``now`` to a test-fixed
    UTC instant, so ``_window_start`` inside
    ``capture_calendar_feed`` is deterministic.  All other ``datetime``
    behaviour (``fromisoformat``, ``astimezone``, arithmetic) is
    inherited unchanged.
    """
    _FIXED: datetime  # class-attr set by the fixture

    @classmethod
    def now(cls, tz=None):
        if tz is None:
            return cls._FIXED.replace(tzinfo=None)
        return cls._FIXED.astimezone(tz)


async def _drive(
    monkeypatch, *,
    kickoff_iso: str,
    frozen_now: datetime,
) -> Dict[str, Any]:
    """Run ``capture_calendar_feed`` with a fake Playwright surface,
    delivering ONE legacy getUpcoming + getEvents payload whose
    ``StartTime`` is ``kickoff_iso``.

    Returns the stats envelope.
    """
    import betway_calendar_feed as bcf

    # Freeze ``datetime.now`` inside the module so
    # ``_window_start = datetime.now(timezone.utc)`` is deterministic.
    class _D(_FrozenDatetime):
        pass
    _D._FIXED = frozen_now
    monkeypatch.setattr(bcf, "datetime", _D)

    # Collapse the long idle/settle waits to 0 so the capture
    # returns quickly, WITHOUT patching ``asyncio.sleep`` itself —
    # that function still needs to yield to the event loop so the
    # ``capture_calendar_feed`` task progresses between our ticks.
    monkeypatch.setattr(bcf, "_IDLE_WAIT_S", 0)
    monkeypatch.setattr(bcf, "_SETTLE_S", 0)

    async def _fake_scroll(*_a, **_kw):
        return {"iterations": 0, "stop_reason": "test-stub"}
    monkeypatch.setattr(bcf, "_scroll_and_observe", _fake_scroll)

    # Fake context factory.
    goto_resp = _FakeGotoResp(
        url="https://betway.com/g/en-ca/sports/cat/soccer/calendar",
        status=200,
        headers={"content-type": "text/html"},
    )
    page = _FakePage(goto_resp)
    ctx = _FakeCtx(page)

    async def _fake_fresh_context_like(_c):
        return ctx
    monkeypatch.setattr(bcf, "_fresh_context_like",
                        _fake_fresh_context_like)

    # Build legacy XHR responses the listener will consume.
    up_body = json.dumps(
        _build_getupcoming_payload(42, kickoff_iso)
    ).encode()
    ev_body = json.dumps(_build_getevents_payload(42)).encode()
    up_resp = _FakeXhrResp(
        "https://betway.com/api/sports/content/getUpcoming",
        up_body,
    )
    ev_resp = _FakeXhrResp(
        "https://betway.com/api/sports/content/getEvents",
        ev_body,
    )

    # Kick off capture_calendar_feed and, after it registers the
    # response listener, deliver our fake XHR responses, then await
    # completion.
    outer_ctx = object()  # the caller's BrowserContext placeholder
    whitelist = _whitelist_premier_league()

    task = asyncio.create_task(
        bcf.capture_calendar_feed(outer_ctx, whitelist)
    )
    # Give the task a few ticks to register the handler.
    for _ in range(20):
        await asyncio.sleep(0)
        if page._response_handler is not None:
            break
    assert page._response_handler is not None, (
        "capture_calendar_feed did not register a response listener"
    )
    # Deliver legacy XHRs the way Playwright would.
    page._response_handler(up_resp)
    page._response_handler(ev_resp)
    # Let the asyncio.create_task wrappers run.
    for _ in range(50):
        await asyncio.sleep(0)
    stats = await task
    return stats


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------
# Fix "now" to a clean UTC instant well away from DST boundaries.
NOW_UTC = datetime(2026, 11, 14, 12, 0, 0, tzinfo=timezone.utc)


def _iso_with_offset(target_utc: datetime, offset_hours: int) -> str:
    """Express ``target_utc`` as an ISO string carrying the specified
    offset (e.g. ``+03:00`` or ``-03:00``).  The ABSOLUTE instant is
    preserved — only the wall-clock representation changes.
    """
    tz = timezone(timedelta(hours=offset_hours))
    walled = target_utc.astimezone(tz)
    s = walled.isoformat()
    # Python ISO uses ``±HH:MM`` already; nothing else needed.
    return s


@pytest.mark.asyncio
async def test_plus_offset_kickoff_23h_ahead_survives(monkeypatch):
    """A fixture 23 h after window-start expressed with ``+03:00``:
    IN WINDOW, must survive and reach ``events_by_league``.

    The bug would have correctly accepted this one (by accident) in
    the +03:00 case because the stripped wall-clock is also 23 h
    ahead of ``now``.  We still test it to pin the valid case.
    """
    target = NOW_UTC + timedelta(hours=23)
    kickoff = _iso_with_offset(target, +3)
    assert kickoff.endswith("+03:00"), kickoff
    stats = await _drive(monkeypatch, kickoff_iso=kickoff,
                         frozen_now=NOW_UTC)
    assert stats["whitelisted_event_count"] == 1, stats
    assert stats.get("filtered_out_window_count", 0) == 0, stats
    # Scoped (country_key, league_key) is the England/Premier League row.
    from betway_calendar_feed import _country_norm_key, _norm_key
    key = (_country_norm_key("England"), _norm_key("Premier League"))
    assert key in stats["events_by_league"]


@pytest.mark.asyncio
async def test_minus_offset_kickoff_25h_ahead_is_rejected(monkeypatch):
    """A fixture 25 h after window-start expressed with ``-03:00``:
    OUT OF WINDOW (25 h UTC-ahead > 24 h window), must be rejected.

    This is the headline regression — the old code destroyed the
    ``-03:00`` offset via ``.replace(tzinfo=timezone.utc)`` and
    let this through.
    """
    target = NOW_UTC + timedelta(hours=25)
    kickoff = _iso_with_offset(target, -3)
    assert kickoff.endswith("-03:00"), kickoff
    stats = await _drive(monkeypatch, kickoff_iso=kickoff,
                         frozen_now=NOW_UTC)
    assert stats["whitelisted_event_count"] == 0, stats
    assert stats.get("filtered_out_window_count", 0) >= 1, stats
    assert stats["events_by_league"] == {}, stats["events_by_league"]


@pytest.mark.asyncio
async def test_lower_boundary_is_inclusive(monkeypatch):
    """Kickoff == ``_window_start`` exactly → INCLUDED (half-open
    interval ``[start, end)``, lower bound is inclusive).
    """
    kickoff = _iso_with_offset(NOW_UTC, 0)  # Z-equivalent via +00:00
    stats = await _drive(monkeypatch, kickoff_iso=kickoff,
                         frozen_now=NOW_UTC)
    assert stats["whitelisted_event_count"] == 1, stats
    assert stats.get("filtered_out_window_count", 0) == 0


@pytest.mark.asyncio
async def test_upper_boundary_is_exclusive(monkeypatch):
    """Kickoff == ``_window_end`` (now + 24 h) exactly → EXCLUDED
    (half-open interval ``[start, end)``, upper bound is exclusive).
    """
    target = NOW_UTC + timedelta(hours=24)
    kickoff = _iso_with_offset(target, 0)
    stats = await _drive(monkeypatch, kickoff_iso=kickoff,
                         frozen_now=NOW_UTC)
    assert stats["whitelisted_event_count"] == 0, stats
    assert stats.get("filtered_out_window_count", 0) >= 1
