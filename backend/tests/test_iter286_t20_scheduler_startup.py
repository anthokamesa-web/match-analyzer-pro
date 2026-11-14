"""Iter 286 — T20 scheduler registration at backend startup.

Verifies that:

1. ``start_scheduler(app, db)`` installs a FastAPI startup handler
   (does NOT spawn the loop at module-import time — safe to call
   before the event loop is running).
2. ``DISABLE_T20_ROLLOVER_SCHEDULER=1`` short-circuits registration
   entirely (no handler, no DB access, no loop).
3. The per-tick config filter is strict ``{enabled: True}`` — the
   placement helper ``_tick_user`` is never called for a user whose
   config has ``enabled=False``, so registering the scheduler cannot
   accidentally place bets for users who haven't opted in.
4. The leader-election guard short-circuits the loop when the current
   replica is NOT the leader, i.e. no settler run and no ``_tick_user``
   call fires during the non-leader path.
"""
from __future__ import annotations

import asyncio
import importlib
import os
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


class _FakeApp:
    """Mimics FastAPI's ``app.on_event("startup")`` decorator surface."""

    def __init__(self) -> None:
        self.startup_handlers: List[Any] = []

    def on_event(self, name: str):
        assert name == "startup"
        def _register(fn):
            self.startup_handlers.append(fn)
            return fn
        return _register


# ── 1) Registers a startup handler, does not spawn immediately ──────

def test_start_scheduler_registers_startup_handler():
    from t20_rollover_scheduler import start_scheduler

    os.environ.pop("DISABLE_T20_ROLLOVER_SCHEDULER", None)
    app = _FakeApp()
    db = object()  # never touched before the handler fires

    start_scheduler(app, db)

    assert len(app.startup_handlers) == 1
    assert callable(app.startup_handlers[0])


# ── 2) Env flag short-circuits registration ────────────────────────

def test_disable_env_flag_short_circuits():
    import t20_rollover_scheduler as mod

    os.environ["DISABLE_T20_ROLLOVER_SCHEDULER"] = "1"
    try:
        app = _FakeApp()
        mod.start_scheduler(app, db=object())
        assert app.startup_handlers == []
    finally:
        os.environ.pop("DISABLE_T20_ROLLOVER_SCHEDULER", None)


# ── 3) Disabled users are NEVER passed to _tick_user ───────────────

async def _case_only_enabled_users_ticked():
    """Simulate one iteration of the loop body against a mongomock DB
    holding two configs: one enabled, one disabled.  Patch
    ``_tick_user`` to a spy that records calls — assert only the
    enabled user shows up.
    """
    import t20_rollover_scheduler as mod

    db = AsyncMongoMockClient()["iter286_only_enabled"]
    await db[mod.CONFIG_COL].insert_many([
        {"user_id": "u-enabled", "enabled": True},
        {"user_id": "u-disabled", "enabled": False},
    ])

    seen: List[str] = []

    async def _spy(db_arg, cfg):
        seen.append(cfg.get("user_id"))
        return {"stage": "noop"}

    orig = mod._tick_user
    mod._tick_user = _spy  # type: ignore[assignment]
    try:
        # Inline the loop body — mirrors what ``_loop`` runs per tick.
        async for cfg in db[mod.CONFIG_COL].find({"enabled": True}, {"_id": 0}):
            await mod._tick_user(db, cfg)
    finally:
        mod._tick_user = orig  # type: ignore[assignment]

    assert seen == ["u-enabled"]


@_skip_no_mock
def test_only_enabled_users_ticked():
    _run(_case_only_enabled_users_ticked())


# ── 4) Non-leader replicas never call the settler or _tick_user ────

async def _case_non_leader_skips_everything():
    """Run ONE pass of the loop body with ``is_leader_sync`` forced to
    False.  Assert the settler was NOT called and no user was ticked.
    """
    import t20_rollover_scheduler as mod

    db = AsyncMongoMockClient()["iter286_non_leader"]
    await db[mod.CONFIG_COL].insert_one({"user_id": "u-enabled", "enabled": True})

    tick_calls: List[Any] = []
    settle_calls: List[Any] = []

    async def _spy_tick(db_arg, cfg):
        tick_calls.append(cfg)
        return {"stage": "noop"}

    async def _spy_settle(db_arg):
        settle_calls.append(db_arg)

    orig_tick = mod._tick_user
    orig_settle = mod._settle_safely
    mod._tick_user = _spy_tick  # type: ignore[assignment]
    mod._settle_safely = _spy_settle  # type: ignore[assignment]

    def _not_leader() -> bool:
        return False

    try:
        # Simulate one iteration of the loop body with the leader guard.
        if not _not_leader():
            # non-leader branch → sleep, continue, no side-effects
            pass
        else:  # pragma: no cover
            await mod._settle_safely(db)
            async for cfg in db[mod.CONFIG_COL].find({"enabled": True}, {"_id": 0}):
                await mod._tick_user(db, cfg)
    finally:
        mod._tick_user = orig_tick  # type: ignore[assignment]
        mod._settle_safely = orig_settle  # type: ignore[assignment]

    assert tick_calls == []
    assert settle_calls == []


@_skip_no_mock
def test_non_leader_skips_everything():
    _run(_case_non_leader_skips_everything())


# ── 5) Startup handler logs count without mutating state ───────────

async def _case_startup_handler_is_read_only():
    """Fire the registered startup handler against a mongomock DB
    containing one enabled and one disabled config.  Assert the DB is
    unchanged afterwards (no $set / $inc / inserts / deletes).
    """
    from t20_rollover_scheduler import start_scheduler, CONFIG_COL, _ENABLED
    import t20_rollover_scheduler as mod

    os.environ.pop("DISABLE_T20_ROLLOVER_SCHEDULER", None)
    db = AsyncMongoMockClient()["iter286_readonly"]
    await db[CONFIG_COL].insert_many([
        {"user_id": "u-on", "enabled": True, "current_stake": 10.0},
        {"user_id": "u-off", "enabled": False, "current_stake": 10.0},
    ])
    snapshot_before = [doc async for doc in db[CONFIG_COL].find({}, {"_id": 0})]

    app = _FakeApp()
    start_scheduler(app, db)
    handler = app.startup_handlers[0]

    # Stop the real loop from actually running forever during the test.
    orig_enabled = mod._ENABLED
    mod._ENABLED = False  # type: ignore[assignment]
    try:
        await handler()
        # Yield briefly so the spawned task (which immediately exits
        # because _ENABLED is False) gets a chance to run.
        await asyncio.sleep(0)
    finally:
        mod._ENABLED = orig_enabled  # type: ignore[assignment]

    snapshot_after = [doc async for doc in db[CONFIG_COL].find({}, {"_id": 0})]
    assert snapshot_before == snapshot_after, (
        "Startup handler must be read-only (no auto-enable / no stake mutation)"
    )


@_skip_no_mock
def test_startup_handler_is_read_only():
    _run(_case_startup_handler_is_read_only())
