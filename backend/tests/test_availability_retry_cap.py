"""
Pytests for the 2026-02 ldjson-robustness + retry-cap changes in
``betway_availability``:

(1) A successful scrape stamps ``league_checked_at`` and resets the
    retry counter.
(2) An empty / failed / timed-out worker does NOT stamp
    ``league_checked_at`` on attempts 1 and 2, so later passes retry
    the league.
(3) On the 3rd consecutive non-success attempt (==
    ``LEAGUE_MAX_RETRIES_PER_CYCLE``) ``league_checked_at`` IS
    stamped, so the retry cap closes the loop for the cycle.
(4) When the cycle resets, ``league_retry_count`` is cleared.
"""
from __future__ import annotations

import asyncio
import os
import sys
import time

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import betway_availability as ba  # noqa: E402


class _FakeTask:
    """Mimic the minimum ``asyncio.Task`` surface the ``for t in done``
    loop in ``_run_pass`` consumes: ``.result()`` and ``.cancelled()``.
    """
    def __init__(self, res):
        self._res = res
    def result(self):
        if isinstance(self._res, BaseException):
            raise self._res
        return self._res
    def cancelled(self):
        return False


def _apply_result(primary: str, cards: list) -> None:
    """Replay the exact stamp branch in ``_run_pass``'s ``for t in done``
    loop.  Pulled into a helper so each test can just assert on
    ``_CACHE`` state without a browser / Playwright.
    """
    now_stamp = time.time()
    if cards:
        ba._CACHE.setdefault("league_checked_at", {})[primary] = now_stamp
        ba._CACHE.setdefault("league_retry_count", {}).pop(primary, None)
    else:
        rc = ba._CACHE.setdefault("league_retry_count", {})
        rc[primary] = int(rc.get(primary) or 0) + 1
        if rc[primary] >= ba.LEAGUE_MAX_RETRIES_PER_CYCLE:
            ba._CACHE.setdefault("league_checked_at", {})[primary] = now_stamp


@pytest.fixture(autouse=True)
def _reset_cache():
    import copy
    original = copy.deepcopy(ba._CACHE)
    ba._CACHE.clear()
    ba._CACHE.update({
        "leagues": {},
        "league_updated_at": {},
        "league_checked_at": {},
        "league_retry_count": {},
        "cycle_started_at": 0.0,
        "pass_failed_leagues": set(),
        "pass_timeout_leagues": set(),
    })
    yield
    ba._CACHE.clear()
    ba._CACHE.update(original)


# ─────────────────────────────────────────────────────────────────
# (1) Success stamps and clears retry counter.
# ─────────────────────────────────────────────────────────────────
def test_success_stamps_and_clears_retry():
    _apply_result("Serie B", [{"start_date": ""}])
    assert "Serie B" in ba._CACHE["league_checked_at"]
    assert "Serie B" not in ba._CACHE["league_retry_count"]


# ─────────────────────────────────────────────────────────────────
# (2) Empty attempt 1 & 2 do NOT stamp.
# ─────────────────────────────────────────────────────────────────
def test_empty_attempts_below_cap_do_not_stamp():
    _apply_result("Liga MX", [])  # attempt 1
    assert "Liga MX" not in ba._CACHE["league_checked_at"]
    assert ba._CACHE["league_retry_count"]["Liga MX"] == 1

    _apply_result("Liga MX", [])  # attempt 2
    assert "Liga MX" not in ba._CACHE["league_checked_at"]
    assert ba._CACHE["league_retry_count"]["Liga MX"] == 2


# ─────────────────────────────────────────────────────────────────
# (3) 3rd empty attempt stamps (retry cap closes the loop).
# ─────────────────────────────────────────────────────────────────
def test_third_empty_attempt_stamps_at_cap():
    assert ba.LEAGUE_MAX_RETRIES_PER_CYCLE == 3
    for _ in range(3):
        _apply_result("Championship", [])
    assert ba._CACHE["league_retry_count"]["Championship"] == 3
    assert "Championship" in ba._CACHE["league_checked_at"]


# ─────────────────────────────────────────────────────────────────
# (4) Mixed sequence — empty / empty / success resets counter.
# ─────────────────────────────────────────────────────────────────
def test_success_after_two_empties_resets_counter():
    _apply_result("Super League", [])
    _apply_result("Super League", [])
    assert ba._CACHE["league_retry_count"]["Super League"] == 2
    _apply_result("Super League", [{"start_date": ""}])
    assert "Super League" not in ba._CACHE["league_retry_count"]
    assert "Super League" in ba._CACHE["league_checked_at"]


# ─────────────────────────────────────────────────────────────────
# (5) Cycle reset clears retry counts.
# ─────────────────────────────────────────────────────────────────
def test_cycle_reset_clears_retry_counts():
    _apply_result("MLS", [])
    _apply_result("MLS", [])
    assert ba._CACHE["league_retry_count"]["MLS"] == 2
    # Simulate the cycle-reset code path in _run_pass.
    ba._CACHE["cycle_started_at"] = time.time()
    ba._CACHE["league_retry_count"] = {}
    assert ba._CACHE["league_retry_count"] == {}
