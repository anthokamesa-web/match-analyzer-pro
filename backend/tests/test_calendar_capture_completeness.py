"""2026-02 — Calendar capture-completeness mechanics.

Exercises the new helpers wired into ``capture_calendar_feed``:

* ``_upstream_expected_total`` — reads the authoritative TotalCount
  from a getUpcoming payload metadata dict.
* ``_scroll_and_observe`` — bounded observable scroll loop with early
  exit on expected total, idle-at-bottom, and hard budget.
* ``_drain_response_tasks`` — awaits every outstanding ``page.on('response')``
  task so late payloads are not silently dropped at page close.
* Integration against the production ``capture_calendar_feed``:
  (a) response-processing tasks are tracked in a list;
  (b) collapsed sections are expanded on each pass;
  (c) finalisation DRAINS the task list before returning;
  (d) ``completion`` / ``response_drain`` / ``expand_result`` diagnostics
      land on the stats dict;
  (e) when the fixture-container scroll reports ``atBottom`` AND the
      event count stabilises, the loop stops with reason
      ``stable_at_bottom`` — no hard-budget stall.

These tests never touch the network — a fake Playwright page emits
scripted ``on_response`` callbacks + ``evaluate()`` results.
"""
from __future__ import annotations

import asyncio
import json
import os
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional

os.environ.setdefault("FERNET_KEY", "x" * 43 + "=")

import pytest

import betway_calendar_feed as feed
from betway_calendar_feed import (
    _drain_response_tasks,
    _scroll_and_observe,
    _upstream_expected_total,
    capture_calendar_feed,
)


# ────────── pure-logic: upstream total ──────────


def test_upstream_total_prefers_total_count():
    assert _upstream_expected_total({"TotalCount": 125}) == 125


def test_upstream_total_fallback_keys():
    assert _upstream_expected_total({"Total": 42}) == 42
    assert _upstream_expected_total({"TotalEvents": 7}) == 7


def test_upstream_total_ignores_zero_and_missing():
    assert _upstream_expected_total({"TotalCount": 0}) is None
    assert _upstream_expected_total({}) is None
    assert _upstream_expected_total({"TotalCount": None}) is None


def test_upstream_total_coerces_floats_but_rejects_negatives():
    assert _upstream_expected_total({"TotalCount": 12.0}) == 12
    assert _upstream_expected_total({"TotalCount": -3}) is None


# ────────── drain helper ──────────


def test_drain_zero_pending():
    out = asyncio.run(_drain_response_tasks([]))
    assert out == {"pending": 0, "drained": 0, "timed_out": 0}


def test_drain_waits_for_in_flight_task():
    async def _run():
        async def _work():
            await asyncio.sleep(0.02)
            return "done"

        t = asyncio.create_task(_work())
        out = await _drain_response_tasks([t], timeout_s=1.0)
        return out, t

    out, t = asyncio.run(_run())
    assert out["drained"] == 1
    assert out["timed_out"] == 0
    assert out["pending_at_start"] == 1
    assert t.done()


def test_drain_times_out_and_cancels_runaway():
    async def _run():
        async def _forever():
            try:
                await asyncio.sleep(10)
            except asyncio.CancelledError:
                raise

        t = asyncio.create_task(_forever())
        out = await _drain_response_tasks([t], timeout_s=0.05)
        # Give the cancellation one more loop tick to propagate.
        await asyncio.sleep(0)
        return out, t

    out, t = asyncio.run(_run())
    assert out["timed_out"] == 1
    assert out["drained"] == 0
    assert t.cancelled() or t.done()


# ────────── scroll-observe loop ──────────


class _ScriptedPage:
    """Playwright-ish fake that returns a scripted sequence of
    evaluate() results and lets the test drive a counter."""

    def __init__(self, scroll_results: List[Dict[str, Any]]):
        self._scroll_results = list(scroll_results)
        self.calls = 0

    async def evaluate(self, _script, _args=None):
        self.calls += 1
        if not self._scroll_results:
            return {"used": "window", "before": 0, "after": 0, "max": 0,
                    "atBottom": True}
        return self._scroll_results.pop(0)


def test_scroll_stops_on_expected_total():
    page = _ScriptedPage([
        {"used": "container", "atBottom": False},
        {"used": "container", "atBottom": False},
    ])
    counter = {"n": 0}

    def observe():
        counter["n"] += 1
        return counter["n"]

    out = asyncio.run(_scroll_and_observe(
        page, seed_selector="x", observe_count_fn=observe,
        hard_budget_s=10.0, idle_streak=5, step_wait_s=0.0,
        expected_total=2,
    ))
    assert out["reason"] == "reached_expected_total"
    assert out["expected_total"] == 2
    assert out["observed_count"] >= 2
    assert out["container_used"] == "container"


def test_scroll_stops_stable_at_bottom():
    page = _ScriptedPage([
        {"used": "container", "atBottom": True},
    ] * 20)

    def observe():
        # Count never grows — simulates container fully drained.
        return 5

    out = asyncio.run(_scroll_and_observe(
        page, seed_selector="x", observe_count_fn=observe,
        hard_budget_s=10.0, idle_streak=3, step_wait_s=0.0,
    ))
    assert out["reason"] == "stable_at_bottom"
    assert out["at_bottom"] is True
    assert out["idle_streak"] >= 3


def test_scroll_stops_stable_no_bottom_when_container_never_bottoms():
    page = _ScriptedPage([
        {"used": "window", "atBottom": False},
    ] * 50)

    def observe():
        return 3

    out = asyncio.run(_scroll_and_observe(
        page, seed_selector="x", observe_count_fn=observe,
        hard_budget_s=10.0, idle_streak=2, step_wait_s=0.0,
    ))
    assert out["reason"] == "stable_no_bottom"
    assert out["at_bottom"] is False


def test_scroll_stops_on_hard_budget():
    page = _ScriptedPage([
        {"used": "container", "atBottom": False},
    ] * 200)

    tick = {"n": 0}

    def observe():
        # Increment on every call so idle never triggers.
        tick["n"] += 1
        return tick["n"]

    out = asyncio.run(_scroll_and_observe(
        page, seed_selector="x", observe_count_fn=observe,
        hard_budget_s=0.05, idle_streak=100, step_wait_s=0.01,
    ))
    assert out["reason"] == "hard_budget_reached"
    assert out["observed_count"] >= 1


def test_scroll_handles_evaluate_error():
    class _Boom:
        async def evaluate(self, *_a, **_k):
            raise RuntimeError("playwright blew up")

    out = asyncio.run(_scroll_and_observe(
        _Boom(), seed_selector="x", observe_count_fn=lambda: 0,
        hard_budget_s=5.0, idle_streak=3, step_wait_s=0.0,
    ))
    assert out["reason"] == "scroll_eval_failed"
    assert "playwright blew up" in out["error"]


# ────────── integration against capture_calendar_feed ──────────


class _FakeResp:
    def __init__(self, url: str, body: bytes):
        self.url = url
        self._body = body

    async def body(self):
        return self._body


class _CapturePage:
    """FakePage that:

    * queues /getUpcoming + /getEvents responses to be delivered during
      the ``goto`` await;
    * returns scripted results from ``evaluate`` for the expand + scroll
      JS calls, and the DOM-fallback shape for the legacy evaluate.
    """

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
        # Let the spawned response tasks run their decode step.
        await asyncio.sleep(0.02)

    async def evaluate(self, script, _args=None):
        s = str(script)
        # Match the production JS blobs by a stable sentinel.
        if "expanded === 'true'" in s:
            self.evaluate_calls.append("expand")
            return self._expand_result
        if "findScrollable" in s:
            self.evaluate_calls.append("scroll")
            if self._scroll_results:
                return self._scroll_results.pop(0)
            return {"used": "container", "atBottom": True}
        # Legacy DOM fallback evaluate — empty.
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
    # Collapse wait budgets so tests complete in <1s each.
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


def test_capture_records_completeness_diagnostics(monkeypatch, _fast_budgets):
    """`stats` must carry completion + response_drain + expand_result
    + upstream_total so operators can see WHY the loop stopped."""
    future = (datetime.now(timezone.utc) + timedelta(hours=6)).isoformat()
    payload = json.dumps({
        "TotalCount": 1,
        "EventSummaries": [{
            "EventId": 55501, "EventTableKey": "k1",
            "StartTime": future, "IsOutright": False,
        }],
        "EventTables": [
            {"Key": "k1", "Header": "Italy", "SubHeader": "Serie A"},
        ],
        # v2 duplicate so observe_count is non-zero after first response.
        "events": [{
            "groupName": "Serie A", "subcategoryName": "Italy",
            "groupCName": "serie-a", "subcategoryCName": "italy",
            "id": 55501, "startsAt": future,
            "categoryCName": "soccer",
            "eventName": "Juventus - Milan",
        }],
    }).encode("utf-8")

    page = _CapturePage(
        queued_responses=[(
            "https://betway.com/api/sports/content/getUpcoming?x=1",
            payload,
        )],
        expand_result={"clicked": 2, "skipped": 1, "failed": 0},
        scroll_results=[{"used": "container", "atBottom": True}] * 5,
    )
    _install_fake(monkeypatch, page)

    wl = _whitelist_with([
        {"betway_name": "Serie A", "country": "Italy",
         "is_international": False, "app_aliases": []},
    ])
    stats = asyncio.run(capture_calendar_feed(_CaptureCtx(page), wl))

    # Hard assertions — the whole point of this ticket.
    assert isinstance(stats["expand_result"], dict)
    assert stats["expand_result"].get("clicked") == 2
    assert isinstance(stats["completion"], dict)
    # Expected-total branch OR stable_at_bottom branch — either is a
    # bounded observable completion signal (not hard-budget / error).
    assert stats["completion"]["reason"] in {
        "reached_expected_total", "stable_at_bottom",
    }, f"unexpected completion reason: {stats['completion']}"
    assert stats["upstream_total"] == 1
    assert isinstance(stats["response_drain"], dict)
    assert stats["response_drain"].get("timed_out", 0) == 0
    # expand + scroll + optional legacy dom_fallback probe all logged.
    assert "expand" in page.evaluate_calls
    assert "scroll" in page.evaluate_calls


def test_capture_hits_hard_budget_when_events_never_arrive(monkeypatch, _fast_budgets):
    """With NO upstream response and a fixed list of non-bottom scroll
    results, the loop must terminate at the hard budget rather than
    hang."""
    page = _CapturePage(
        queued_responses=[],       # nothing arrives
        expand_result={"clicked": 0, "skipped": 0, "failed": 0},
        scroll_results=[{"used": "container", "atBottom": False}] * 100,
    )
    _install_fake(monkeypatch, page)
    wl = _whitelist_with([])

    stats = asyncio.run(capture_calendar_feed(_CaptureCtx(page), wl))
    assert stats["completion"]["reason"] in {
        "hard_budget_reached", "stable_no_bottom",
    }, f"unexpected reason: {stats['completion']}"
    # No late tasks left behind.
    assert stats["response_drain"].get("timed_out", 0) == 0


def test_capture_drains_late_response_tasks(monkeypatch, _fast_budgets):
    """Delayed response bodies must be awaited by the drain — events
    that arrive after the scroll loop finishes still land in the
    output dict."""
    future = (datetime.now(timezone.utc) + timedelta(hours=8)).isoformat()

    class _SlowBodyResp:
        def __init__(self, url, body):
            self.url = url
            self._body = body

        async def body(self):
            # Simulates Betway taking ~60ms to serialise the payload.
            await asyncio.sleep(0.06)
            return self._body

    payload = json.dumps({
        "EventSummaries": [{
            "EventId": 66602, "EventTableKey": "k2",
            "StartTime": future, "IsOutright": False,
        }],
        "EventTables": [
            {"Key": "k2", "Header": "Italy", "SubHeader": "Serie A"},
        ],
        # v2 shape so teams land even without a getEvents call.
        "events": [{
            "groupName": "Serie A", "subcategoryName": "Italy",
            "groupCName": "serie-a", "subcategoryCName": "italy",
            "id": 66602, "startsAt": future,
            "categoryCName": "soccer",
            "eventName": "Inter - Napoli",
        }],
    }).encode("utf-8")

    class _SlowPage(_CapturePage):
        async def goto(self, *_, **__):
            # Deliver the SLOW response during goto; its body() awaits
            # 60 ms, so the scroll loop finishes BEFORE the decode.
            resp = _SlowBodyResp(
                "https://betway.com/api/sports/content/getUpcoming?s=1",
                payload,
            )
            for cb in self._callbacks:
                cb(resp)
            self._queued.clear()
            # Return immediately — do not await the slow body.

    page = _SlowPage(
        queued_responses=[],
        expand_result={"clicked": 0, "skipped": 0, "failed": 0},
        # Hit stable_at_bottom fast so we rely on the drain to catch
        # the slow response body.
        scroll_results=[{"used": "container", "atBottom": True}] * 5,
    )
    _install_fake(monkeypatch, page)

    wl = _whitelist_with([
        {"betway_name": "Serie A", "country": "Italy",
         "is_international": False, "app_aliases": []},
    ])
    stats = asyncio.run(capture_calendar_feed(_CaptureCtx(page), wl))

    # The drain MUST have waited for the slow decode — pending_at_start
    # should be >=1 (a task was still live at finalisation) and
    # timed_out must be 0.
    assert stats["response_drain"].get("timed_out", 0) == 0
    # Event landed in the output -> the drain really waited for it.
    key = ("italy", feed._norm_key("Serie A"))
    assert key in stats["events_by_league"], (
        "slow-decoded payload was dropped — drain did not wait"
    )
