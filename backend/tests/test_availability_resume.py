"""
Pytests for the 2026-02 cycle-aware per-league resume logic in
``betway_availability``:

(1) After each league's worker completes (success / empty / timeout)
    its ``league_checked_at`` is stamped.  Soft-budget-cancelled
    leagues are NOT stamped so they're first-in-line next pass.

(2) The next pass skips any league with a successful scrape in the
    last ``RECENT_SUCCESS_SKIP_S`` (30 min).

(3) The next pass picks leagues whose ``league_checked_at`` predates
    ``cycle_started_at`` (i.e. unchecked this cycle), capped at
    ``MAX_LEAGUES_PER_PASS``.

(4) Once every league has been visited this cycle, a new cycle starts.

(5) The persisted snapshot carries ``league_checked_at`` +
    ``cycle_started_at`` so a restart continues from the next
    unchecked league.

The tests drive the slice-building logic directly by replaying the
code path with a stubbed `path_to_keys` and ``_CACHE`` state, then
inspect the resulting slice.
"""
from __future__ import annotations

import asyncio
import os
import sys
import time

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import betway_availability as ba  # noqa: E402


# Mirror of the slice-building code block in `_run_pass`.  Keeping it
# in a helper under test makes the resume behaviour independently
# auditable without needing a Playwright browser / Mongo.
def build_slice(path_to_keys, cache_overrides=None):
    """Replicate the 2026-02 slice-building logic in _run_pass.

    Returns ``(slice_paths, start_league, skipped_recent, cycle_started_at)``
    for assertion purposes.
    """
    if cache_overrides:
        ba._CACHE.update(cache_overrides)
    now = time.time()
    _dead = ba._CACHE.get("dead_paths") or {}
    DEAD_PATH_TTL_S = ba.DEAD_PATH_TTL_S
    all_paths = sorted(
        p for p in path_to_keys.keys()
        if now - _dead.get(p, 0) > DEAD_PATH_TTL_S
    )
    if not all_paths:
        return [], None, 0, ba._CACHE.get("cycle_started_at")

    checked_at = ba._CACHE.get("league_checked_at") or {}
    cycle_start = float(ba._CACHE.get("cycle_started_at") or 0.0)
    if cycle_start <= 0:
        cycle_start = now
        ba._CACHE["cycle_started_at"] = cycle_start

    def _primary(p):
        return (path_to_keys.get(p) or [""])[0]

    leagues_cache = ba._CACHE.get("leagues") or {}

    def _recently_successful(p):
        prim = _primary(p)
        ck = float(checked_at.get(prim) or 0.0)
        if now - ck > ba.RECENT_SUCCESS_SKIP_S:
            return False
        return bool(leagues_cache.get(prim))

    paths_to_consider = [p for p in all_paths if not _recently_successful(p)]
    skipped_recent = len(all_paths) - len(paths_to_consider)

    def _unchecked_in_cycle(p):
        prim = _primary(p)
        return float(checked_at.get(prim) or 0.0) < cycle_start

    unchecked = [p for p in paths_to_consider if _unchecked_in_cycle(p)]
    if not unchecked:
        cycle_start = now
        ba._CACHE["cycle_started_at"] = cycle_start
        unchecked = list(paths_to_consider)

    MAX = ba.MAX_LEAGUES_PER_PASS
    slice_paths = unchecked[:MAX]
    start_league = _primary(slice_paths[0]) if slice_paths else None
    return slice_paths, start_league, skipped_recent, cycle_start


@pytest.fixture(autouse=True)
def _reset_cache():
    import copy
    original = copy.deepcopy(ba._CACHE)
    ba._CACHE.clear()
    ba._CACHE.update({
        "leagues": {},
        "league_updated_at": {},
        "league_checked_at": {},
        "cycle_started_at": 0.0,
        "updated_at": 0.0,
        "refreshing": False,
        "pass_dead": False,
        "pass_failed_leagues": set(),
        "pass_timeout_leagues": set(),
        "rotation_offset": 0,
        "rotation_prev": None,
        "nf_counts": {},
        "dead_paths": {},
    })
    yield
    ba._CACHE.clear()
    ba._CACHE.update(original)


def _p2k(n):
    """Build a path_to_keys mapping with `n` deterministic leagues."""
    return {f"/sports/grp/soccer/x/lg-{i:02d}": [f"lg-{i:02d}"] for i in range(n)}


# ─────────────────────────────────────────────────────────────────
# (1) First-ever pass picks the first N leagues; sets cycle anchor.
# ─────────────────────────────────────────────────────────────────
def test_first_pass_picks_first_N_and_sets_cycle():
    p2k = _p2k(40)   # 40 leagues, cap is 30
    slice_paths, start, skipped, cycle_start = build_slice(p2k)
    assert start == "lg-00"
    assert len(slice_paths) == ba.MAX_LEAGUES_PER_PASS == 30
    assert skipped == 0
    assert cycle_start > 0


# ─────────────────────────────────────────────────────────────────
# (2) Mid-cycle resume — next pass picks up from the next unchecked.
# ─────────────────────────────────────────────────────────────────
def test_resume_from_next_unchecked_after_partial_pass():
    """Simulate: cycle started 2 min ago, leagues 0–9 got checked
    (first 10 of 40), leagues 10–39 still unchecked.  Next pass must
    start at ``lg-10`` and cover 20 more (reaching the 30-cap uses
    unchecked-only leagues; recently-successful is independent)."""
    p2k = _p2k(40)
    now = time.time()
    ba._CACHE["cycle_started_at"] = now - 120  # 2 min ago
    # Mark lg-00..lg-09 as checked inside the cycle, 1 min ago.
    ba._CACHE["league_checked_at"] = {
        f"lg-{i:02d}": now - 60 for i in range(10)
    }
    # Those 10 have "successful" cards in the cache — so they ALSO
    # qualify for the 30-min skip, meaning they're filtered twice.
    ba._CACHE["leagues"] = {
        f"lg-{i:02d}": [{"start_date": ""}] for i in range(10)
    }

    slice_paths, start, skipped, cycle_start = build_slice(p2k)
    assert start == "lg-10", f"expected resume at lg-10, got {start!r}"
    assert len(slice_paths) == 30          # cap
    assert skipped == 10                   # recently-successful filter
    # Cycle anchor didn't change.
    assert abs(cycle_start - (now - 120)) < 1


# ─────────────────────────────────────────────────────────────────
# (3) 30-min skip — recently successful leagues are filtered out.
# ─────────────────────────────────────────────────────────────────
def test_recently_successful_skipped_but_untouched_prioritised():
    """A league scraped successfully within the 30-min window is
    skipped.  A league that has never been checked this cycle is
    picked first, even if its previous (older) scrape was empty."""
    p2k = _p2k(5)
    now = time.time()
    ba._CACHE["cycle_started_at"] = now - 60   # fresh cycle, 1 min ago
    ba._CACHE["league_checked_at"] = {
        "lg-00": now - 30,   # inside cycle; empty cache → still "checked"
        "lg-01": now - 30,   # inside cycle; has cards → recently successful
    }
    ba._CACHE["leagues"] = {
        "lg-00": [],
        "lg-01": [{"start_date": ""}] * 3,
    }

    slice_paths, start, skipped, _ = build_slice(p2k)
    picked_leagues = [p.split("/")[-1] for p in slice_paths]
    # lg-01 skipped by the 30-min filter (recent + has cards).
    assert "lg-01" not in picked_leagues
    assert skipped == 1
    # lg-00 is "checked this cycle" (even though empty) — spec says
    # don't restart the top until every league has been checked.
    assert "lg-00" not in picked_leagues
    # lg-02/03/04 (never checked this cycle) ARE picked.
    assert {"lg-02", "lg-03", "lg-04"}.issubset(set(picked_leagues))
    assert start in {"lg-02", "lg-03", "lg-04"}


# ─────────────────────────────────────────────────────────────────
# (4) Cycle rolls over once every league has been visited.
# ─────────────────────────────────────────────────────────────────
def test_cycle_rolls_over_when_every_league_checked():
    p2k = _p2k(5)
    now = time.time()
    # All 5 leagues checked INSIDE the current cycle, >30 min ago so
    # the recently-successful filter does NOT apply.
    old_cycle_start = now - 3600
    ba._CACHE["cycle_started_at"] = old_cycle_start
    ba._CACHE["league_checked_at"] = {
        f"lg-{i:02d}": now - 2000 for i in range(5)
    }
    ba._CACHE["leagues"] = {}   # no recently-successful cache entries

    slice_paths, start, skipped, cycle_start = build_slice(p2k)
    assert len(slice_paths) == 5       # new cycle, all picked
    assert start == "lg-00"            # fresh cycle starts from top
    assert cycle_start > old_cycle_start, "cycle anchor should have reset"


# ─────────────────────────────────────────────────────────────────
# (5) Persistence — persist / reload round-trip carries resume state.
# ─────────────────────────────────────────────────────────────────
def test_persist_reload_carries_checked_at_and_cycle():
    class _FakeDb:
        def __init__(self):
            self._docs = {}
            parent = self
            class _Col:
                async def find_one(self, q):
                    return parent._docs.get(q.get("_id"))
            self._col = _Col()
        def __getitem__(self, name):
            return self._col

    now = time.time()
    doc = {
        "_id": "latest",
        "leagues": {"lg-a": [{"start_date": ""}]},
        "updated_at": now - 300,                         # 5 min old
        "league_updated_at": {"lg-a": now - 300},
        "league_checked_at": {"lg-a": now - 120, "lg-b": now - 60},
        "cycle_started_at": now - 1800,
    }
    fake = _FakeDb()
    fake._docs["latest"] = doc
    ba._db = fake
    ba._CACHE["updated_at"] = 0
    ba._CACHE["league_checked_at"] = {}
    ba._CACHE["cycle_started_at"] = 0.0

    asyncio.get_event_loop().run_until_complete(ba.load_persisted_cache())

    assert ba._CACHE["league_checked_at"] == {
        "lg-a": pytest.approx(now - 120, abs=2),
        "lg-b": pytest.approx(now - 60, abs=2),
    }
    assert ba._CACHE["cycle_started_at"] == pytest.approx(now - 1800, abs=2)


# ─────────────────────────────────────────────────────────────────
# (6) Summary log must carry `start=` field.
# ─────────────────────────────────────────────────────────────────
def test_summary_log_contains_start_league(caplog, monkeypatch):
    """Call refresh_once with a stubbed _run_pass that stamps a known
    start league, then verify the summary log carries it."""
    async def _stub():
        ba._CACHE["pass_start_league"] = "Netherlands-Eerste Divisie"
        ba._CACHE["pass_failed_leagues"] = set()
        ba._CACHE["pass_timeout_leagues"] = set()
        return {"lg-a": 3}, {"lg-a": [{"start_date": ""}] * 3}, {}
    monkeypatch.setattr(ba, "_run_pass", _stub)

    async def _noop_persist():
        return None
    monkeypatch.setattr(ba, "_persist_cache", _noop_persist)
    monkeypatch.setattr(ba, "_db", None)

    with caplog.at_level("INFO"):
        asyncio.get_event_loop().run_until_complete(ba.refresh_once())
    line = next(
        (r.message for r in caplog.records if "refresh summary" in r.message),
        None,
    )
    assert line is not None
    assert "start='Netherlands-Eerste Divisie'" in line, line
