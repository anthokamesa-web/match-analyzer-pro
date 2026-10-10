"""Iter 86b — Cron hardening + settle fixture-id coercion.

Three fixes:
  1. `settle_job` crashed on `hist-<fid>` ids coming from the
     historical-seasons backfill — `int("hist-1208021")` throws.
     The pool-builder now coerces via `_coerce_fid` and silently
     drops any non-numeric id.
  2. `_daily_loop` and `_interval_loop` now carry a running-guard:
     when the previous run is still in progress at the next scheduled
     tick, the tick is SKIPPED (and counted) rather than kicking off
     a second concurrent run.
  3. Collisions resolved: smart-slip 06:00 → 06:05, auto-route 02:15
     → 02:05, whatsapp-daily-double 07:05 → 07:10,
     halftime-betslip-precompile-week 23:30 → 23:40,
     double-chance-precompile-week 23:35 → 23:45.
"""
from __future__ import annotations

import pytest


# ────────────────────────────────────────────────────────────────
# Fix 1 — settle fixture-id coercion
# ────────────────────────────────────────────────────────────────
@pytest.mark.asyncio
async def test_settle_target_fixture_ids_skips_hist_namespace():
    """A `hist-<fid>` id must be dropped silently — the old code
    crashed with `invalid literal for int()`."""
    from accuracy_tracker import update_results_for_finished_matches

    # Mock enough of db to walk the targeted-mode branch without
    # hitting the live API.
    class _NullCollection:
        def find(self, *a, **kw):
            return _AsyncIterator([])
        async def find_one(self, *a, **kw):
            return None
        async def update_one(self, *a, **kw):
            return None
        def aggregate(self, *a, **kw):
            return _AsyncIterator([])

    class _AsyncIterator:
        def __init__(self, items): self._items = items
        def __aiter__(self): return self._it()
        async def _it(self):
            for i in self._items: yield i
        def limit(self, *a, **kw): return self
        def sort(self, *a, **kw): return self

    class _DB:
        def __getattr__(self, name):
            return _NullCollection()

    # Only non-numeric ids — the pipeline must drop them all before
    # hitting any downstream DB write.  The old `int(x)` crashed on
    # `hist-1208021` which is what we're regression-testing.
    result = await update_results_for_finished_matches(
        _DB(), "NO_API_KEY",
        target_fixture_ids=["hist-1208021", "hist-abc", None, "", "nope"],
    )
    assert result["fixtures_processed"] == 0
    assert (result.get("api_errors") or 0) == 0


# ────────────────────────────────────────────────────────────────
# Fix 2 — running-guard in _daily_loop / _interval_loop
# ────────────────────────────────────────────────────────────────
def test_daily_loop_has_running_guard_and_jitter():
    """Static assertion — the hardened `_daily_loop` must reference
    `JOB_STATE[name].get('running')` as a guard check, call
    `random.uniform` for jitter, and bump `skipped_count` on skip."""
    import inspect
    import cron_jobs
    src = inspect.getsource(cron_jobs._daily_loop)
    assert "running" in src
    assert "SKIPPING this tick" in src
    assert "skipped_count" in src
    assert "random.uniform" in src


def test_interval_loop_has_running_guard():
    import inspect
    import cron_jobs
    src = inspect.getsource(cron_jobs._interval_loop)
    assert "SKIPPING this tick" in src
    assert "skipped_count" in src


def test_startup_catchup_semaphore_caps_concurrency_at_two():
    """The startup catchup burst must funnel through a semaphore of
    size 2 so a dozen overdue jobs don't DDoS Mongo at the same instant."""
    import cron_jobs
    sem = cron_jobs._STARTUP_CATCHUP_SEMAPHORE
    assert sem._value == 2, f"expected cap=2, got {sem._value}"


# ────────────────────────────────────────────────────────────────
# Fix 3 — stagger collisions
# ────────────────────────────────────────────────────────────────
def test_cron_schedule_has_no_collisions():
    """Scan the cron registrations and assert every daily job runs
    on a UNIQUE (hour, minute) slot — no two jobs can share a tick."""
    import re
    import cron_jobs
    src = open(cron_jobs.__file__).read()
    # Match _daily_loop("...@HH:MM UTC", HH, MM, …)
    pattern = re.compile(
        r'_daily_loop\(\s*"([^"@]+)@(\d{2}):(\d{2}) UTC"\s*,\s*(\d+)\s*,\s*(\d+)',
    )
    slots: dict = {}
    collisions = []
    for m in pattern.finditer(src):
        name, hh_str, mm_str, h, mi = m.groups()
        slot = (int(h), int(mi))
        if slot in slots:
            collisions.append((slot, slots[slot], name))
        else:
            slots[slot] = name
    assert not collisions, f"cron collisions detected: {collisions}"
    # Spot-check the specific moves Iter 86b made.
    inv = {v: k for k, v in slots.items()}
    assert "smart-slip" in inv and inv["smart-slip"] == (6, 5)
    assert "auto-route" in inv and inv["auto-route"] == (2, 5)
    assert "whatsapp-daily-double-broadcast" in inv and inv["whatsapp-daily-double-broadcast"] == (7, 10)
    assert "halftime-betslip-precompile-week" in inv and inv["halftime-betslip-precompile-week"] == (23, 40)
    assert "double-chance-precompile-week" in inv and inv["double-chance-precompile-week"] == (23, 45)
