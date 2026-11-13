"""2026-02 — Scoped coverage decision for Calendar / Availability.

Exercises the production coverage function
:func:`betway_availability.is_calendar_covered` and its proof helper
:func:`betway_calendar_feed.is_coverage_proven`, and verifies that
``capture_calendar_feed`` builds the ``coverage`` record correctly
(per-fixture counting, scoped identity, in/out-of-window split).

Key invariants under test:

* A single captured fixture does NOT suppress scraping of the rest
  of its league — coverage requires an authoritative ``expected_count``
  plus enough in-window captures plus ``complete=True``.
* Italy / Serie A coverage cannot cover Brazil / Serie A — the country
  axis is strictly enforced.
* Out-of-window fixtures bump ``out_of_window_count`` but never
  contribute to proven coverage.
* Unknown country (unparseable Betway path) always returns False
  (unproven) — the name-only fallback is removed.
* A proven complete scoped record CAN suppress redundant scraping.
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
    capture_calendar_feed,
    is_coverage_proven,
)
from betway_availability import is_calendar_covered


# ---------------------------------------------------------------------------
# Fakes — same shape as the capture-completeness tests.
# ---------------------------------------------------------------------------
class _FakeResp:
    def __init__(self, url: str, body: bytes):
        self.url = url
        self._body = body

    async def body(self):
        return self._body


class _CapturePage:
    def __init__(self, queued_responses: List[tuple], expand_result: Dict[str, Any],
                 scroll_results: List[Dict[str, Any]]):
        self._queued = list(queued_responses)
        self._expand_result = expand_result
        self._scroll_results = list(scroll_results)
        self._callbacks: List[Any] = []
        self.evaluate_calls: List[str] = []

    def on(self, _ev, cb):
        self._callbacks.append(cb)

    async def goto(self, *_, **__):
        for url, body in self._queued:
            resp = _FakeResp(url, body)
            for cb in self._callbacks:
                cb(resp)
        self._queued.clear()
        await asyncio.sleep(0.02)

    async def evaluate(self, script, _args=None):
        s = str(script)
        if "expanded === 'true'" in s:
            self.evaluate_calls.append("expand")
            return self._expand_result
        if "findScrollable" in s:
            self.evaluate_calls.append("scroll")
            if self._scroll_results:
                return self._scroll_results.pop(0)
            return {"used": "container", "atBottom": True}
        self.evaluate_calls.append("dom_fallback")
        return {"events": [], "ldjson_count": 0, "section_count": 0}

    async def close(self):
        return None


class _CaptureCtx:
    def __init__(self, page):
        self._page = page
        self.browser = None

    async def new_page(self):
        return self._page

    async def close(self):
        return None


def _whitelist_with(rows):
    wl = {"intl": {}, "by_country": {}}
    for row in rows:
        bw_key = feed._norm_key(row["betway_name"])
        if row.get("is_international"):
            wl["intl"][bw_key] = row
        else:
            ck = feed._country_norm_key(row.get("country"))
            wl["by_country"][(ck, bw_key)] = row
    return wl


@pytest.fixture
def _fast_budgets(monkeypatch):
    monkeypatch.setattr(feed, "_IDLE_WAIT_S", 0)
    monkeypatch.setattr(feed, "_SETTLE_S", 0)
    monkeypatch.setattr(feed, "_SCROLL_HARD_BUDGET_S", 0.5)
    monkeypatch.setattr(feed, "_SCROLL_STEP_WAIT_S", 0.0)
    monkeypatch.setattr(feed, "_SCROLL_IDLE_STREAK", 2)
    monkeypatch.setattr(feed, "_RESPONSE_DRAIN_TIMEOUT_S", 1.0)


def _install_fake(monkeypatch, page):
    ctx = _CaptureCtx(page)

    async def _no_fresh(_):
        return ctx

    monkeypatch.setattr(feed, "_fresh_context_like", _no_fresh)
    return ctx


# ===========================================================================
# Pure-logic tests for :func:`is_coverage_proven`
# ===========================================================================
def test_is_coverage_proven_rejects_none():
    assert is_coverage_proven(None) is False


def test_is_coverage_proven_rejects_missing_country():
    rec = {
        "country_key": "", "league_key": "seriea",
        "expected_count": 10, "in_window_count": 10, "complete": True,
    }
    assert is_coverage_proven(rec) is False


def test_is_coverage_proven_rejects_missing_league():
    rec = {
        "country_key": "italy", "league_key": "",
        "expected_count": 10, "in_window_count": 10, "complete": True,
    }
    assert is_coverage_proven(rec) is False


def test_is_coverage_proven_rejects_unknown_expected():
    rec = {
        "country_key": "italy", "league_key": "seriea",
        "expected_count": None, "in_window_count": 5, "complete": True,
    }
    assert is_coverage_proven(rec) is False


def test_is_coverage_proven_rejects_insufficient_in_window():
    rec = {
        "country_key": "italy", "league_key": "seriea",
        "expected_count": 10, "in_window_count": 4, "complete": True,
    }
    assert is_coverage_proven(rec) is False


def test_is_coverage_proven_rejects_incomplete_flag():
    rec = {
        "country_key": "italy", "league_key": "seriea",
        "expected_count": 10, "in_window_count": 10, "complete": False,
    }
    assert is_coverage_proven(rec) is False


def test_is_coverage_proven_accepts_fully_proven():
    rec = {
        "country_key": "italy", "league_key": "seriea",
        "expected_count": 10, "in_window_count": 10, "complete": True,
    }
    assert is_coverage_proven(rec) is True


def test_is_coverage_proven_rejects_scope_mismatch_country():
    rec = {
        "country_key": "italy", "league_key": "seriea",
        "expected_count": 10, "in_window_count": 10, "complete": True,
    }
    # Caller is asking about Brazil / Serie A — country axis MUST reject.
    assert is_coverage_proven(
        rec, path_country_key="brazil", path_league_key="seriea",
    ) is False


def test_is_coverage_proven_rejects_scope_mismatch_league():
    rec = {
        "country_key": "italy", "league_key": "seriea",
        "expected_count": 10, "in_window_count": 10, "complete": True,
    }
    assert is_coverage_proven(
        rec, path_country_key="italy", path_league_key="serieb",
    ) is False


# ===========================================================================
# Production :func:`is_calendar_covered` tests (betway_availability)
# ===========================================================================
def _proven_record(ck: str, lk: str, expected: int = 1, captured: int = 1) -> Dict[str, Any]:
    return {
        "country_key": ck, "league_key": lk,
        "country_slug": ck, "league_slug": lk,
        "window_start_utc": datetime.now(timezone.utc).isoformat(),
        "window_end_utc": (datetime.now(timezone.utc) + timedelta(hours=24)).isoformat(),
        "in_window_count": captured,
        "out_of_window_count": 0,
        "expected_count": expected,
        "complete": True,
    }


def test_production_coverage_rejects_single_fixture_as_proof():
    """Default records created by the capture (no expected_count) must
    NOT suppress scraping even when a fixture was captured."""
    cov = {
        ("italy", feed._norm_key("Serie A")): {
            "country_key": "italy",
            "league_key": feed._norm_key("Serie A"),
            "country_slug": "italy", "league_slug": "serie-a",
            "window_start_utc": datetime.now(timezone.utc).isoformat(),
            "window_end_utc": (datetime.now(timezone.utc) + timedelta(hours=24)).isoformat(),
            "in_window_count": 1,       # one fixture captured
            "out_of_window_count": 0,
            "expected_count": None,     # upstream total unknown
            "complete": False,          # NOT proven complete
        },
    }
    path = "/sports/grp/soccer/italy/serie-a"
    assert is_calendar_covered(path, "Serie A", cov) is False


def test_production_coverage_italy_does_not_cover_brazil():
    """Italy / Serie A proven coverage must NOT satisfy a Brazil /
    Serie A availability query — the country axis is enforced."""
    cov = {
        ("italy", feed._norm_key("Serie A")): _proven_record(
            "italy", feed._norm_key("Serie A"), expected=10, captured=10,
        ),
    }
    # Query against Italy — proven path.
    assert is_calendar_covered(
        "/sports/grp/soccer/italy/serie-a", "Serie A", cov,
    ) is True
    # Query against Brazil — must NOT be covered.
    assert is_calendar_covered(
        "/sports/grp/soccer/brazil/serie-a", "Serie A", cov,
    ) is False


def test_production_coverage_out_of_window_does_not_prove():
    """A record whose in_window_count is 0 (all fixtures out of
    window) can never be proven even if expected is known."""
    cov = {
        ("italy", feed._norm_key("Serie A")): {
            "country_key": "italy",
            "league_key": feed._norm_key("Serie A"),
            "country_slug": "italy", "league_slug": "serie-a",
            "window_start_utc": datetime.now(timezone.utc).isoformat(),
            "window_end_utc": (datetime.now(timezone.utc) + timedelta(hours=24)).isoformat(),
            "in_window_count": 0,
            "out_of_window_count": 5,
            "expected_count": 5,
            "complete": True,  # even if flagged complete
        },
    }
    assert is_calendar_covered(
        "/sports/grp/soccer/italy/serie-a", "Serie A", cov,
    ) is False


def test_production_coverage_unknown_country_returns_false():
    """Path that doesn't match ``/sports/grp/soccer/<country>/<league>``
    yields unknown country_key and MUST NOT establish coverage —
    name-only fallback has been removed."""
    cov = {
        ("italy", feed._norm_key("Serie A")): _proven_record(
            "italy", feed._norm_key("Serie A"),
        ),
    }
    # Unparseable path — no match.
    assert is_calendar_covered("/weird/unknown/path", "Serie A", cov) is False
    # Right league name, but path missing — still False.
    assert is_calendar_covered("", "Serie A", cov) is False


def test_production_coverage_proven_record_suppresses_scraping():
    """A record with known expected, matching in-window captures,
    scope match AND complete=True must allow suppression."""
    cov = {
        ("italy", feed._norm_key("Serie A")): _proven_record(
            "italy", feed._norm_key("Serie A"), expected=10, captured=12,
        ),
    }
    assert is_calendar_covered(
        "/sports/grp/soccer/italy/serie-a", "Serie A", cov,
    ) is True


def test_production_coverage_empty_cov_map_returns_false():
    assert is_calendar_covered(
        "/sports/grp/soccer/italy/serie-a", "Serie A", {},
    ) is False


# ===========================================================================
# capture_calendar_feed integration — coverage record shape
# ===========================================================================
def test_capture_builds_coverage_record_without_marking_complete(monkeypatch, _fast_budgets):
    """One captured fixture must land as in_window_count=1 but
    ``complete`` stays False and ``proven_covered_pairs`` is empty —
    one fixture must NOT suppress the whole league."""
    future = (datetime.now(timezone.utc) + timedelta(hours=6)).isoformat()
    payload = json.dumps({
        "TotalCount": 1,
        "EventSummaries": [{
            "EventId": 77701, "EventTableKey": "k1",
            "StartTime": future, "IsOutright": False,
        }],
        "EventTables": [
            {"Key": "k1", "Header": "Italy", "SubHeader": "Serie A"},
        ],
        "events": [{
            "groupName": "Serie A", "subcategoryName": "Italy",
            "groupCName": "serie-a", "subcategoryCName": "italy",
            "id": 77701, "startsAt": future,
            "categoryCName": "soccer",
            "eventName": "Juventus - Milan",
        }],
    }).encode("utf-8")

    page = _CapturePage(
        queued_responses=[(
            "https://betway.com/api/sports/content/getUpcoming?x=1",
            payload,
        )],
        expand_result={"clicked": 0, "skipped": 0, "failed": 0},
        scroll_results=[{"used": "container", "atBottom": True}] * 5,
    )
    _install_fake(monkeypatch, page)
    wl = _whitelist_with([
        {"betway_name": "Serie A", "country": "Italy",
         "is_international": False, "app_aliases": []},
    ])

    stats = asyncio.run(capture_calendar_feed(_CaptureCtx(page), wl))

    scope = ("italy", feed._norm_key("Serie A"))
    assert scope in stats["coverage"], stats["coverage"]
    rec = stats["coverage"][scope]
    assert rec["in_window_count"] >= 1
    assert rec["expected_count"] is None
    assert rec["complete"] is False
    # Critical guarantee — one fixture does not yield proven coverage.
    assert stats["proven_covered_pairs"] == set()
    assert stats["covered_pairs"] == set()

    # Running the production decision against that record must agree.
    assert is_calendar_covered(
        "/sports/grp/soccer/italy/serie-a", "Serie A", stats["coverage"],
    ) is False


def test_capture_records_window_metadata(monkeypatch, _fast_budgets):
    """Window boundaries must be stamped on ``stats`` for auditability."""
    page = _CapturePage(
        queued_responses=[],
        expand_result={"clicked": 0, "skipped": 0, "failed": 0},
        scroll_results=[{"used": "container", "atBottom": True}] * 5,
    )
    _install_fake(monkeypatch, page)
    stats = asyncio.run(capture_calendar_feed(_CaptureCtx(page), _whitelist_with([])))
    assert isinstance(stats["window_start_utc"], str)
    assert isinstance(stats["window_end_utc"], str)
    assert stats["window_start_utc"] < stats["window_end_utc"]
