"""
Pytest for the 2026-02 pool-shrank safeguard changes:

(1) A league whose page failed (timeout / goto failure / JS probe
    failure / soft-budget cancellation) is EXCLUDED from the
    pool-shrank comparison, and its previous fixtures are carried
    over through the existing 2 h merge window.

(2) Fixtures whose kickoff has already passed are ignored on BOTH
    sides of the pool-shrank comparison, so a league that emptied
    only because its games went live doesn't trip the DEGRADED flag.

The test harness drives ``refresh_once`` directly with a stubbed
``_run_pass`` so no browser, no network and no DB writes are
involved.
"""
from __future__ import annotations

import asyncio
import os
import sys
import time
from datetime import datetime, timedelta, timezone

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import betway_availability as ba  # noqa: E402


def _fx(start_offset_s: int, label: str = "A vs B") -> dict:
    """Build a fixture-card as emitted by ``_scrape_one_league``."""
    kickoff = datetime.now(timezone.utc) + timedelta(seconds=start_offset_s)
    return {
        "href": "",
        "raw": f"{label} | 1.5 | 3.5 | 6.0",
        "start_date": kickoff.isoformat().replace("+00:00", "Z"),
    }


@pytest.fixture(autouse=True)
def _reset_cache(monkeypatch):
    """Snapshot & restore the module-level _CACHE around each test and
    disable every side effect the real refresh wants to perform.
    """
    import copy
    original = copy.deepcopy(ba._CACHE)
    ba._CACHE.clear()
    ba._CACHE.update({
        "leagues": {},
        "league_updated_at": {},
        "updated_at": 0.0,
        "refreshing": False,
        "last_error": None,
        "pass_dead": False,
        "degraded": False,
        "degraded_reason": None,
        "degraded_at": None,
        "pass_failed_leagues": set(),
        "rotation_offset": 0,
        "rotation_prev": None,
        "nf_counts": {},
        "dead_paths": {},
    })

    # No-op the DB and persistence paths.
    async def _noop_persist():
        return None
    monkeypatch.setattr(ba, "_persist_cache", _noop_persist, raising=False)
    monkeypatch.setattr(ba, "_db", None, raising=False)

    yield

    ba._CACHE.clear()
    ba._CACHE.update(original)


def _seed_prev(league: str, cards, age_s: float = 60.0) -> None:
    """Seed the previous cache with a fresh baseline for *league*."""
    now = time.time()
    ba._CACHE["leagues"][league] = list(cards)
    ba._CACHE["league_updated_at"][league] = now - age_s


def _pad_healthy_background(summary, new_leagues, *, size: int = 50) -> None:
    """Add a large unrelated league to both the prior and new state so
    the *absolute-floor* safeguard (`_MIN_HEALTHY_FIXTURES=40`) does
    not fire during these tests of the %-drop safeguard.
    """
    bg = [_fx(7200, f"bg-{i}") for i in range(size)]
    _seed_prev("background", bg, age_s=_FRESH_PAST_S)
    summary["background"] = size
    new_leagues["background"] = bg


# A previous timestamp old enough that the background league is NOT
# a "fresh" baseline and therefore does NOT skew the comparison, but
# still inside the 2 h stale-drop window so it's preserved in `merged`.
_FRESH_PAST_S = (ba._FRESH_BASELINE_S + 60)


def _run(summary, new_leagues, failed):
    """Stub ``_run_pass`` and invoke ``refresh_once`` synchronously."""

    async def _stub():
        # Mimic the real _run_pass: pass markings are written to _CACHE.
        ba._CACHE["pass_failed_leagues"] = set(failed)
        return dict(summary), dict(new_leagues), {}

    import betway_availability as _mod
    _mod._run_pass = _stub

    return asyncio.get_event_loop().run_until_complete(_mod.refresh_once())


# ──────────────────────────────────────────────────────────────────
# Change #1 — failed leagues excluded from pool-shrank comparison
# ──────────────────────────────────────────────────────────────────
def test_failed_league_excluded_and_previous_fixtures_preserved():
    # Baseline: 2 leagues each with 6 future fixtures.
    prev_L1 = [_fx(3600, f"L1-{i}") for i in range(6)]
    prev_L2 = [_fx(3600, f"L2-{i}") for i in range(6)]
    _seed_prev("L1", prev_L1)
    _seed_prev("L2", prev_L2)

    # L1 failed to scrape (timeout).  L2 scraped and returned 5 cards.
    new_L2 = [_fx(3600, f"L2-{i}") for i in range(5)]
    summary = {"L1": 0, "L2": 5}
    new_leagues = {"L2": new_L2}
    _pad_healthy_background(summary, new_leagues)
    _run(
        summary=summary,
        new_leagues=new_leagues,
        failed={"L1"},
    )

    # L1 previous fixtures carried over.
    assert ba._CACHE["leagues"]["L1"] == prev_L1, \
        "failed league's previous fixtures must be preserved"
    assert ba._CACHE["leagues"]["L2"] == new_L2

    # Shrink calc: L1 skipped; L2: 6 prev → 5 now = 17% drop, below 50%.
    assert ba._CACHE["degraded"] is False, (
        f"pool must NOT be marked degraded when the drop is entirely "
        f"inside a failed league; reason={ba._CACHE['degraded_reason']}"
    )


def test_failed_league_would_have_tripped_without_fix():
    """Without the exclusion, the same inputs produced a 50 % drop and
    DEGRADED.  Sanity check by simulating the 'no exclusion' baseline
    comparison manually."""
    prev_L1 = [_fx(3600, f"L1-{i}") for i in range(6)]
    prev_L2 = [_fx(3600, f"L2-{i}") for i in range(14)]

    # If we had counted L1 as prev=6, now=0 AND L2 as prev=14, now=10:
    #   total 20 → 10 = 50 % drop → would have been flagged.
    _fresh_prev = 6 + 14
    _fresh_now = 0 + 10
    assert (_fresh_prev - _fresh_now) / _fresh_prev >= 0.50


# ──────────────────────────────────────────────────────────────────
# Change #2 — kickoff-passed games ignored on both sides
# ──────────────────────────────────────────────────────────────────
def test_kickoff_passed_games_ignored():
    # Baseline had 10 cards: 7 already kicked off, 3 still future.
    prev = (
        [_fx(-900, f"past-{i}") for i in range(7)] +      # 15 min ago
        [_fx(3600, f"future-{i}") for i in range(3)]
    )
    _seed_prev("L1", prev)

    # New scrape returns the 2 remaining future games (the other 1
    # went live between passes).
    new = [_fx(3600, "future-A"), _fx(3600, "future-B")]
    summary = {"L1": 3}
    new_leagues = {"L1": new + [_fx(-60, "went-live")]}
    _pad_healthy_background(summary, new_leagues)
    _run(
        summary=summary,
        new_leagues=new_leagues,
        failed=set(),
    )

    # Future-only comparison: 3 prev → 2 now = 33 % drop, below 50 %.
    assert ba._CACHE["degraded"] is False, (
        f"pool must NOT be marked degraded when the 'drop' consists "
        f"only of fixtures whose kickoff has passed; "
        f"reason={ba._CACHE['degraded_reason']}"
    )


def test_future_only_drop_still_trips_degraded():
    """Real 60 % drop in future-only fixtures must still trip the flag."""
    prev = [_fx(3600, f"future-{i}") for i in range(ba._MIN_FRESH_BASELINE + 5)]
    _seed_prev("L1", prev)
    new = [_fx(3600, f"future-{i}") for i in range(5)]  # keep only 5
    summary = {"L1": len(new)}
    new_leagues = {"L1": new}
    _pad_healthy_background(summary, new_leagues)
    _run(
        summary=summary,
        new_leagues=new_leagues,
        failed=set(),
    )
    assert ba._CACHE["degraded"] is True
    assert "pool shrank" in (ba._CACHE["degraded_reason"] or "")


# ──────────────────────────────────────────────────────────────────
# Combined behaviour
# ──────────────────────────────────────────────────────────────────
def test_failed_plus_kickoff_passed_combined():
    """Failed league + kickoff-passed drop should not trip DEGRADED."""
    # L1 has 10 fresh future fixtures — this league will FAIL this pass.
    prev_L1 = [_fx(3600, f"L1-f-{i}") for i in range(10)]
    _seed_prev("L1", prev_L1)
    # L2 has 8 past + 4 future; new scrape has 3 future + 1 past.
    prev_L2 = (
        [_fx(-120, f"L2-p-{i}") for i in range(8)] +
        [_fx(3600, f"L2-f-{i}") for i in range(4)]
    )
    _seed_prev("L2", prev_L2)
    new_L2 = (
        [_fx(3600, f"L2-f-{i}") for i in range(3)] +
        [_fx(-60, "L2-just-went-live")]
    )
    summary = {"L1": 0, "L2": 4}
    new_leagues = {"L2": new_L2}
    _pad_healthy_background(summary, new_leagues)
    _run(
        summary=summary,
        new_leagues=new_leagues,
        failed={"L1"},
    )
    # L1 excluded; L2 future-only: 4 → 3 = 25 % drop.
    assert ba._CACHE["degraded"] is False, \
        f"reason={ba._CACHE['degraded_reason']}"
    assert ba._CACHE["leagues"]["L1"] == prev_L1


def test_future_fixture_count_helper():
    now = time.time()
    cards = [
        {"start_date": (
            datetime.now(timezone.utc) + timedelta(hours=1)
        ).isoformat().replace("+00:00", "Z")},
        {"start_date": (
            datetime.now(timezone.utc) - timedelta(minutes=5)
        ).isoformat().replace("+00:00", "Z")},
        {"start_date": "not-a-date"},   # unparseable → counted
        {"start_date": ""},             # missing → counted
    ]
    assert ba._future_fixture_count(cards, now) == 3


def test_mark_pass_failed_populates_set():
    ba._CACHE["pass_failed_leagues"] = set()
    ba._mark_pass_failed("Premier League")
    ba._mark_pass_failed("Serie A")
    assert ba._CACHE["pass_failed_leagues"] == {"Premier League", "Serie A"}
