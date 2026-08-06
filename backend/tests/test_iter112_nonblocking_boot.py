"""
Iter 112 — Backend cold-boot must NOT block on the fixtures-sync HTTP
fan-out.  Production previously returned 502 for 1-2 min after every
pod restart because:
  (a) `startup_sync_fixtures` awaited `sync_fixtures(days=7)` inline,
      which issued 7× blocking `requests.get` calls (≤20s each), AND
  (b) the cache-wipe at the end forced the prewarm compile to re-run
      across ~60 matches inside the event loop.

This regression test asserts:
  1. `_fetch_fixtures_for_date` IS async (delegates to `to_thread`) so
     it can't block the event loop.
  2. `startup_sync_fixtures` schedules the sync as a background task
     (calls `asyncio.create_task`) instead of awaiting it inline.
  3. The boot path no longer wipes `db.prediction_cache`.
"""
from __future__ import annotations

import asyncio
import inspect
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


def test_fetch_fixtures_for_date_is_async():
    """`_fetch_fixtures_for_date` must be a coroutine function that
    awaits `asyncio.to_thread` so the synchronous `requests.get` runs
    on a worker thread — never on the event loop."""
    from fixtures_sync import _fetch_fixtures_for_date, _fetch_fixtures_for_date_sync
    assert asyncio.iscoroutinefunction(_fetch_fixtures_for_date), (
        "_fetch_fixtures_for_date must be `async def`"
    )
    # The sync version exists and is plain callable (so it can be
    # passed to `asyncio.to_thread`).
    assert callable(_fetch_fixtures_for_date_sync)
    assert not asyncio.iscoroutinefunction(_fetch_fixtures_for_date_sync), (
        "the sync helper must be plain `def`, not `async def`"
    )
    src = inspect.getsource(_fetch_fixtures_for_date)
    assert "to_thread" in src, (
        "_fetch_fixtures_for_date must delegate to asyncio.to_thread"
    )


def test_fetch_fixture_by_id_is_async():
    """Same guarantee for the single-fixture fetch path used by
    /api/predictions/{fid}/analysis."""
    from fixtures_sync import _fetch_fixture_by_id, _fetch_fixture_by_id_sync
    assert asyncio.iscoroutinefunction(_fetch_fixture_by_id)
    assert callable(_fetch_fixture_by_id_sync)
    src = inspect.getsource(_fetch_fixture_by_id)
    assert "to_thread" in src


def test_sync_fixtures_uses_gather():
    """Day-by-day fetch should fan out concurrently via asyncio.gather
    rather than serially, so a 7-day sync isn't 7× single-call latency."""
    from fixtures_sync import sync_fixtures
    src = inspect.getsource(sync_fixtures)
    assert "asyncio.gather" in src, (
        "sync_fixtures must use asyncio.gather to fan out per-day fetches"
    )


def test_startup_sync_fixtures_is_non_blocking():
    """`startup_sync_fixtures` must schedule the actual sync as a
    background task — confirmed by checking the source uses either
    `asyncio.create_task` directly OR the Iter 116 `_bg(...)` helper.
    Inline await would re-introduce the 502."""
    server_path = Path(__file__).resolve().parents[1] / "server.py"
    src = server_path.read_text()
    m = re.search(
        r"async def startup_sync_fixtures.*?(?=\nasync def |\n@app\.|\Z)",
        src,
        flags=re.DOTALL,
    )
    assert m, "startup_sync_fixtures handler not found in server.py"
    body = m.group(0)
    assert "asyncio.create_task" in body or "_bg(" in body, (
        "startup_sync_fixtures must schedule sync_fixtures via "
        "asyncio.create_task / _bg() so it doesn't block FastAPI's startup"
    )


def test_startup_sync_does_not_wipe_prediction_cache():
    """Boot must NOT wipe `db.prediction_cache` — that triggered a heavy
    compile-storm via prewarm that starved login + slip endpoints."""
    server_path = Path(__file__).resolve().parents[1] / "server.py"
    src = server_path.read_text()
    m = re.search(
        r"async def startup_sync_fixtures.*?(?=\nasync def |\n@app\.|\Z)",
        src,
        flags=re.DOTALL,
    )
    assert m
    body = m.group(0)
    assert "prediction_cache.delete_many" not in body, (
        "startup_sync_fixtures must NOT wipe prediction_cache on boot — "
        "that triggers the deep-analyzer compile-storm via prewarm"
    )
