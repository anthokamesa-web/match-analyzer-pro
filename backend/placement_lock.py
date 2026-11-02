"""
placement_lock.py — Iter (2026-11 reliability spec)

Module-level async lock set while a Playwright betslip run is active.
The Betway availability refresher consults this and short-circuits so
it never fights a placement for the single Browserless slot (ticket
288530 symptom: refresh pass runs 240 s and blows the budget whenever
X5/T20 is placing a slip).

Usage::

    async with placement_lock():
        await run_betway_parlay(...)

Readers call ``is_placement_in_progress()``.
"""
from __future__ import annotations

import asyncio
import contextlib
import time
from typing import Dict, Optional

_lock = asyncio.Lock()
_state: Dict[str, Optional[float]] = {"started_at": None, "label": None}


def is_placement_in_progress() -> bool:
    """Non-blocking peek. Called from the availability refresh loop."""
    return _lock.locked()


def seconds_since_start() -> Optional[float]:
    s = _state.get("started_at")
    return (time.time() - s) if s else None


@contextlib.asynccontextmanager
async def placement_lock(label: str = "placement"):
    """Grab the lock for the duration of a Playwright placement run.

    Non-reentrant.  If a second placement starts while one is in
    flight it will wait; this matches real behaviour because
    Browserless only exposes one CDP endpoint anyway.
    """
    async with _lock:
        _state["started_at"] = time.time()
        _state["label"] = label
        try:
            yield
        finally:
            _state["started_at"] = None
            _state["label"] = None
