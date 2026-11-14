"""Iter 287 — source-aware retry cutoff for X5 and T20 rollovers.

Before iter 287, both ``_tick_user`` helpers always loaded the
saved-list snapshot to compute the "stop retrying for the day"
cutoff.  Users whose ``cfg.pick_from == "live_schedule"`` have an
empty snapshot → cutoff became ``None`` → the scheduler would keep
retrying past the last live-schedule kickoff.

The fix adds ``_peek_picks_for_cutoff(db, cfg, date_str)`` in each
scheduler which routes to the live-schedule builder or the saved
loader based on ``cfg.pick_from``, and swallows errors (returns ``[]``).

Scenarios:
  1. X5 saved_list: peek reads saved snapshot, cutoff honoured.
  2. X5 live_schedule: peek calls the live builder (monkey-patched);
     saved snapshot is ignored entirely.
  3. X5 live_schedule: builder raises → peek returns [] → no cutoff
     → the per-tick path proceeds (no crash).
  4. T20 saved_list: peek reads saved-list builder.
  5. T20 live_schedule: peek calls the live builder; saved builder
     is NOT invoked.
  6. Direct ``_compute_cutoff_utc`` returns `max(ko) - lead_min` for
     non-empty picks and None for empty picks (invariant unchanged).
"""
from __future__ import annotations

import asyncio
from typing import Any, Dict, List

import pytest

try:
    from mongomock_motor import AsyncMongoMockClient
    _HAS_MOCK = True
except ImportError:
    _HAS_MOCK = False
    AsyncMongoMockClient = None  # noqa: N816

_skip_no_mock = pytest.mark.skipif(not _HAS_MOCK, reason="mongomock_motor not installed")


def _run(coro):
    return asyncio.new_event_loop().run_until_complete(coro)


def _pick(match_id: str, ko: str) -> Dict[str, Any]:
    return {
        "match_id": match_id,
        "home": "H", "away": "A",
        "market_type": "DC", "prediction": "1X",
        "confidence": 80.0, "kickoff_iso": ko,
    }


# ── 6) Pure cutoff math still correct for both schedulers ──────────

def test_compute_cutoff_utc_invariants_x5():
    from datetime import datetime, timezone, timedelta
    from x5_rollover_scheduler import _compute_cutoff_utc

    picks = [
        _pick("m1", "2026-02-10T12:00:00+00:00"),
        _pick("m2", "2026-02-10T18:00:00+00:00"),
        _pick("m3", "2026-02-10T15:00:00+00:00"),
    ]
    cutoff = _compute_cutoff_utc(picks, lead_min=60)
    assert cutoff == datetime(2026, 2, 10, 17, 0, tzinfo=timezone.utc)
    assert _compute_cutoff_utc([], lead_min=60) is None


def test_compute_cutoff_utc_invariants_t20():
    from datetime import datetime, timezone
    from t20_rollover_scheduler import _compute_cutoff_utc

    picks = [
        _pick("m1", "2026-02-10T08:00:00+00:00"),
        _pick("m2", "2026-02-10T22:00:00+00:00"),
    ]
    cutoff = _compute_cutoff_utc(picks, lead_min=30)
    assert cutoff == datetime(2026, 2, 10, 21, 30, tzinfo=timezone.utc)
    assert _compute_cutoff_utc([], lead_min=30) is None


# ── 1) X5 saved_list: peek reads saved snapshot ────────────────────

async def _case_x5_peek_saved_list():
    import x5_rollover_scheduler as mod

    db = AsyncMongoMockClient()["iter287_x5_saved"]
    await db["daily_picks_snapshots"].insert_one({
        "date": "2026-02-10",
        "type": "x5",
        "list_key": "x5::default",
        "picks": [
            _pick("m1", "2026-02-10T18:00:00+00:00"),
        ],
    })
    cfg = {"user_id": "u1", "pick_from": "saved_list"}

    picks = await mod._peek_picks_for_cutoff(db, cfg, "2026-02-10")
    assert len(picks) == 1
    assert picks[0]["match_id"] == "m1"


@_skip_no_mock
def test_x5_peek_saved_list():
    _run(_case_x5_peek_saved_list())


# ── 2) X5 live_schedule: peek calls the live builder, ignores DB ──

async def _case_x5_peek_live_schedule_uses_builder():
    import sys
    import types
    import x5_rollover_scheduler as mod

    # Inject a fake `x5_list_builder` with the live builder.
    fake_mod = types.ModuleType("x5_list_builder")
    calls: List[str] = []

    async def _fake_live(db, date_iso):
        calls.append(date_iso)
        return {
            "picks": [_pick("mLIVE", "2026-02-10T19:00:00+00:00")],
            "source": "live_schedule",
        }

    fake_mod.build_x5_from_live_schedule = _fake_live  # type: ignore[attr-defined]

    # Also expose load_x5_snapshot_picks so an accidental fallback is
    # detectable: if it got called, it would raise.
    async def _fail_saved(*a, **k):
        raise AssertionError("saved loader must NOT be used for live_schedule")

    orig_sys = sys.modules.get("x5_list_builder")
    orig_load = mod.load_x5_snapshot_picks
    sys.modules["x5_list_builder"] = fake_mod
    mod.load_x5_snapshot_picks = _fail_saved  # type: ignore[assignment]

    try:
        db = AsyncMongoMockClient()["iter287_x5_live"]
        cfg = {"user_id": "u1", "pick_from": "live_schedule"}
        picks = await mod._peek_picks_for_cutoff(db, cfg, "2026-02-10")
    finally:
        if orig_sys is not None:
            sys.modules["x5_list_builder"] = orig_sys
        else:  # pragma: no cover
            sys.modules.pop("x5_list_builder", None)
        mod.load_x5_snapshot_picks = orig_load  # type: ignore[assignment]

    assert calls == ["2026-02-10"]
    assert len(picks) == 1
    assert picks[0]["match_id"] == "mLIVE"


@_skip_no_mock
def test_x5_peek_live_schedule_uses_builder():
    _run(_case_x5_peek_live_schedule_uses_builder())


# ── 3) X5 live builder raises → empty picks, no crash ──────────────

async def _case_x5_peek_live_schedule_builder_error_swallowed():
    import sys
    import types
    import x5_rollover_scheduler as mod

    fake_mod = types.ModuleType("x5_list_builder")

    async def _boom(db, date_iso):
        raise RuntimeError("schedule compile failed")

    fake_mod.build_x5_from_live_schedule = _boom  # type: ignore[attr-defined]
    orig_sys = sys.modules.get("x5_list_builder")
    sys.modules["x5_list_builder"] = fake_mod
    try:
        db = AsyncMongoMockClient()["iter287_x5_err"]
        cfg = {"user_id": "u1", "pick_from": "live_schedule"}
        picks = await mod._peek_picks_for_cutoff(db, cfg, "2026-02-10")
    finally:
        if orig_sys is not None:
            sys.modules["x5_list_builder"] = orig_sys
        else:  # pragma: no cover
            sys.modules.pop("x5_list_builder", None)

    assert picks == []


@_skip_no_mock
def test_x5_peek_live_schedule_builder_error_swallowed():
    _run(_case_x5_peek_live_schedule_builder_error_swallowed())


# ── 4) T20 saved_list: peek uses build_or_load_t20_snapshot ────────

async def _case_t20_peek_saved_list():
    import sys
    import types
    import t20_rollover_scheduler as mod

    fake_mod = types.ModuleType("t20_list_builder")
    saved_calls: List[str] = []
    live_calls: List[str] = []

    async def _saved(db, date_iso):
        saved_calls.append(date_iso)
        return {"picks": [_pick("mSAVED", "2026-02-10T20:00:00+00:00")]}

    async def _live(db, date_iso):
        live_calls.append(date_iso)
        return {"picks": [_pick("mLIVE", "2026-02-10T20:00:00+00:00")]}

    fake_mod.build_or_load_t20_snapshot = _saved  # type: ignore[attr-defined]
    fake_mod.build_t20_from_live_schedule = _live  # type: ignore[attr-defined]
    orig_sys = sys.modules.get("t20_list_builder")
    sys.modules["t20_list_builder"] = fake_mod
    try:
        db = AsyncMongoMockClient()["iter287_t20_saved"]
        cfg = {"user_id": "u1", "pick_from": "saved_list"}
        picks = await mod._peek_picks_for_cutoff(db, cfg, "2026-02-10")
    finally:
        if orig_sys is not None:
            sys.modules["t20_list_builder"] = orig_sys
        else:  # pragma: no cover
            sys.modules.pop("t20_list_builder", None)

    assert saved_calls == ["2026-02-10"]
    assert live_calls == []
    assert picks[0]["match_id"] == "mSAVED"


@_skip_no_mock
def test_t20_peek_saved_list():
    _run(_case_t20_peek_saved_list())


# ── 5) T20 live_schedule: peek uses build_t20_from_live_schedule ───

async def _case_t20_peek_live_schedule():
    import sys
    import types
    import t20_rollover_scheduler as mod

    fake_mod = types.ModuleType("t20_list_builder")
    saved_calls: List[str] = []
    live_calls: List[str] = []

    async def _saved(db, date_iso):
        saved_calls.append(date_iso)
        raise AssertionError("saved loader must NOT be used for live_schedule")

    async def _live(db, date_iso):
        live_calls.append(date_iso)
        return {"picks": [_pick("mLIVE", "2026-02-10T20:00:00+00:00")]}

    fake_mod.build_or_load_t20_snapshot = _saved  # type: ignore[attr-defined]
    fake_mod.build_t20_from_live_schedule = _live  # type: ignore[attr-defined]
    orig_sys = sys.modules.get("t20_list_builder")
    sys.modules["t20_list_builder"] = fake_mod
    try:
        db = AsyncMongoMockClient()["iter287_t20_live"]
        cfg = {"user_id": "u1", "pick_from": "live_schedule"}
        picks = await mod._peek_picks_for_cutoff(db, cfg, "2026-02-10")
    finally:
        if orig_sys is not None:
            sys.modules["t20_list_builder"] = orig_sys
        else:  # pragma: no cover
            sys.modules.pop("t20_list_builder", None)

    assert saved_calls == []
    assert live_calls == ["2026-02-10"]
    assert picks[0]["match_id"] == "mLIVE"


@_skip_no_mock
def test_t20_peek_live_schedule():
    _run(_case_t20_peek_live_schedule())


# ── 7) T20 live builder raises → empty picks (parity with X5) ──────

async def _case_t20_peek_live_schedule_builder_error_swallowed():
    import sys
    import types
    import t20_rollover_scheduler as mod

    fake_mod = types.ModuleType("t20_list_builder")

    async def _boom(db, date_iso):
        raise RuntimeError("live compile failed")

    async def _never(db, date_iso):  # pragma: no cover
        raise AssertionError("saved loader must NOT be used")

    fake_mod.build_t20_from_live_schedule = _boom  # type: ignore[attr-defined]
    fake_mod.build_or_load_t20_snapshot = _never  # type: ignore[attr-defined]
    orig_sys = sys.modules.get("t20_list_builder")
    sys.modules["t20_list_builder"] = fake_mod
    try:
        db = AsyncMongoMockClient()["iter287_t20_err"]
        cfg = {"user_id": "u1", "pick_from": "live_schedule"}
        picks = await mod._peek_picks_for_cutoff(db, cfg, "2026-02-10")
    finally:
        if orig_sys is not None:
            sys.modules["t20_list_builder"] = orig_sys
        else:  # pragma: no cover
            sys.modules.pop("t20_list_builder", None)

    assert picks == []


@_skip_no_mock
def test_t20_peek_live_schedule_builder_error_swallowed():
    _run(_case_t20_peek_live_schedule_builder_error_swallowed())


# ── 8) Unknown pick_from values fall back to saved_list ────────────

async def _case_x5_peek_unknown_pick_from_defaults_to_saved():
    import x5_rollover_scheduler as mod

    db = AsyncMongoMockClient()["iter287_x5_default"]
    await db["daily_picks_snapshots"].insert_one({
        "date": "2026-02-10", "type": "x5", "list_key": "x5::default",
        "picks": [_pick("mDEFAULT", "2026-02-10T18:00:00+00:00")],
    })
    cfg = {"user_id": "u1", "pick_from": "garbage_value"}

    picks = await mod._peek_picks_for_cutoff(db, cfg, "2026-02-10")
    assert picks[0]["match_id"] == "mDEFAULT"


@_skip_no_mock
def test_x5_peek_unknown_pick_from_defaults_to_saved():
    _run(_case_x5_peek_unknown_pick_from_defaults_to_saved())
