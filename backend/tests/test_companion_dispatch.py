"""Ticket 335223 — Local Companion routing across backend pods.

Production runs 2 pods.  These tests pin the rules:
  * no companion            -> normal path (unchanged)
  * companion offline/stale -> needs_reconnect, the browser code is NEVER called
  * link held by other pod  -> task handed over, runs there, stages forwarded,
                               Betway password never written to Mongo
  * caller gives up          -> owner pod cancels the run (no late bet)
"""
import asyncio
from datetime import datetime, timedelta, timezone

import pytest

try:
    from mongomock_motor import AsyncMongoMockClient
except Exception:  # pragma: no cover
    AsyncMongoMockClient = None

pytestmark = pytest.mark.skipif(AsyncMongoMockClient is None,
                                reason="mongomock_motor not installed")

import betway_automation as ba
import routes.companion_routes as cr

USER = "U-dispatch"


def _iso(delta_s=0):
    return (datetime.now(tz=timezone.utc) + timedelta(seconds=delta_s)).isoformat()


@pytest.fixture
def db(monkeypatch):
    d = AsyncMongoMockClient().test_db
    monkeypatch.setattr(cr, "_DB", d)
    cr._LIVE_COMPANIONS.clear()
    return d


def _run_parlay(**kw):
    base = dict(username="bw-user", password="REAL-PASSWORD", stake=1.0,
                selections=[{"match_id": "m1"}], app_user_id=USER)
    base.update(kw)
    return ba.run_betway_parlay(**base)


def test_no_companion_keeps_normal_path(db):
    async def go():
        assert await cr.companion_route(USER) == (None, None)
        await db[cr.COMPANIONS_COL].insert_one({"user_id": USER, "status": "unpaired"})
        assert await cr.companion_route(USER) == (None, None)
    asyncio.run(go())


def test_stale_heartbeat_is_offline_and_never_falls_back(db, monkeypatch):
    async def boom(**kw):
        raise AssertionError("browser code must not run for an offline companion")
    monkeypatch.setattr(ba, "_run", boom)

    async def go():
        await db[cr.COMPANIONS_COL].insert_one({
            "user_id": USER, "status": "signed_in",
            "owner_pod": "pod-B", "last_seen_at": _iso(-200),
        })
        assert cr.effective_status(await db[cr.COMPANIONS_COL].find_one({"user_id": USER})) == "offline"
        res = await _run_parlay()
        assert res["stage"] == "needs_reconnect" and res["needs_reconnect"] is True
    asyncio.run(go())


def test_remote_owner_runs_task_and_forwards_stages(db, monkeypatch):
    seen_kwargs = {}

    async def fake_run(**kw):
        seen_kwargs.update(kw)
        # The password must never be stored in the hand-over task.
        n = await db[cr.TASKS_COL].count_documents({"kwargs.password": "REAL-PASSWORD"})
        assert n == 0
        await kw["on_stage"]("adding legs")
        return {"success": True, "stage": "placed"}
    monkeypatch.setattr(ba, "_run", fake_run)

    async def go():
        await db[cr.COMPANIONS_COL].insert_one({
            "user_id": USER, "status": "signed_in",
            "owner_pod": "pod-B", "last_seen_at": _iso(),
        })
        poller = asyncio.create_task(cr._task_poller_loop(pod_id="pod-B"))
        stages = []
        try:
            res = await asyncio.wait_for(_run_parlay(on_stage=stages.append), 15)
        finally:
            poller.cancel()
        assert res == {"success": True, "stage": "placed"}
        assert stages == ["adding legs"]
        assert seen_kwargs["companion"] is True and seen_kwargs["password"] == ""
        assert await db[cr.TASKS_COL].count_documents({}) == 0
    asyncio.run(go())


def test_caller_timeout_cancels_run_on_owner(db, monkeypatch):
    state = {"cancelled": False}

    async def slow_run(**kw):
        try:
            await asyncio.sleep(30)
        except asyncio.CancelledError:
            state["cancelled"] = True
            raise
        return {"success": True}
    monkeypatch.setattr(ba, "_run", slow_run)

    async def go():
        await db[cr.COMPANIONS_COL].insert_one({
            "user_id": USER, "status": "online",
            "owner_pod": "pod-B", "last_seen_at": _iso(),
        })
        poller = asyncio.create_task(cr._task_poller_loop(pod_id="pod-B"))
        try:
            with pytest.raises(asyncio.TimeoutError):
                await asyncio.wait_for(_run_parlay(), 2)
            for _ in range(40):
                if state["cancelled"]:
                    break
                await asyncio.sleep(0.1)
        finally:
            poller.cancel()
        assert state["cancelled"] is True
    asyncio.run(go())


def test_unclaimed_task_returns_reconnect(db, monkeypatch):
    monkeypatch.setattr(cr, "TASK_PICKUP_SEC", 0)

    async def go():
        await db[cr.COMPANIONS_COL].insert_one({
            "user_id": USER, "status": "online",
            "owner_pod": "pod-gone", "last_seen_at": _iso(),
        })
        res = await asyncio.wait_for(_run_parlay(), 15)  # nobody polls pod-gone
        assert res["stage"] == "needs_reconnect"
        assert await db[cr.TASKS_COL].count_documents({}) == 0
    asyncio.run(go())


def test_failed_pairing_attempts_are_rate_limited():
    ip = "203.0.113.9"
    cr._FAILED_AUTH.pop(ip, None)
    for _ in range(cr.MAX_FAILED_AUTH):
        assert not cr._auth_blocked(ip)
        cr._note_failed_auth(ip)
    assert cr._auth_blocked(ip)
