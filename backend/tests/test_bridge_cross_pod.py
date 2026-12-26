"""Session Bridge across 2 pods.

The bridge websocket lives on exactly one pod.  Bridge-mode tasks must
follow the same routing as CDP mode: local -> run here, remote ->
hand to the owner pod through the Mongo tasks collection, offline ->
still fail with ``companion_offline``.
"""
import asyncio
from datetime import datetime, timezone

import pytest

try:
    from mongomock_motor import AsyncMongoMockClient
except Exception:  # pragma: no cover
    AsyncMongoMockClient = None

pytestmark = pytest.mark.skipif(AsyncMongoMockClient is None,
                                reason="mongomock_motor not installed")

import betway_automation as ba
import betway_bridge as bb
import routes.companion_routes as cr

USER = "U-bridge-xpod"
SEL = [{"match_id": "m1", "home": "A", "away": "B", "market": "1X2", "pick": "Home"}]


def _now():
    return datetime.now(tz=timezone.utc).isoformat()


@pytest.fixture
def db(monkeypatch):
    d = AsyncMongoMockClient().test_db
    monkeypatch.setattr(cr, "_DB", d)
    cr._LIVE_COMPANIONS.clear()
    return d


def _parlay(**kw):
    base = dict(username="u", password="REAL-PASSWORD", stake=1.0,
                selections=SEL, app_user_id=USER, action="place")
    base.update(kw)
    return ba.run_betway_parlay(**base)


async def _row(db, owner):
    await db[cr.COMPANIONS_COL].insert_one({
        "user_id": USER, "status": "online", "mode": "bridge",
        "owner_pod": owner, "last_seen_at": _now(),
    })


def test_socket_on_other_pod_dispatches_and_completes(db, monkeypatch):
    calls = []

    async def fake_bridge(_db, user_id, request, on_stage=None):
        calls.append((user_id, request))
        return {"success": True, "stage": "placed", "bet_id": "R1"}
    monkeypatch.setattr(bb, "run_bridge_parlay", fake_bridge)

    async def boom(**kw):
        raise AssertionError("CDP runner must not run for bridge mode")
    monkeypatch.setattr(ba, "_run", boom)

    async def go():
        await _row(db, "pod-B")          # we are not pod-B
        poller = asyncio.create_task(cr._task_poller_loop(pod_id="pod-B"))
        try:
            res = await asyncio.wait_for(_parlay(), 15)
        finally:
            poller.cancel()
        assert res == {"success": True, "stage": "placed", "bet_id": "R1"}
        assert len(calls) == 1 and calls[0][0] == USER
        assert calls[0][1]["selections"] == SEL
        assert "REAL-PASSWORD" not in str(calls)
        assert await db[cr.TASKS_COL].count_documents({}) == 0
    asyncio.run(go())


def test_remote_result_and_error_are_returned(db, monkeypatch):
    async def fake_bridge(_db, user_id, request, on_stage=None):
        return {"success": False, "stage": "needs_review",
                "message": "Bridge paused by verification: x"}
    monkeypatch.setattr(bb, "run_bridge_parlay", fake_bridge)

    async def go():
        await _row(db, "pod-B")
        poller = asyncio.create_task(cr._task_poller_loop(pod_id="pod-B"))
        try:
            res = await asyncio.wait_for(_parlay(), 15)
        finally:
            poller.cancel()
        assert res["stage"] == "needs_review"
    asyncio.run(go())


def test_socket_on_local_pod_runs_locally_without_task(db, monkeypatch):
    calls = []

    async def fake_bridge(_db, user_id, request, on_stage=None):
        calls.append(user_id)
        return {"success": True, "stage": "placed"}
    monkeypatch.setattr(bb, "run_bridge_parlay", fake_bridge)

    async def go():
        await _row(db, cr.POD_ID)
        cr._LIVE_COMPANIONS[USER] = {"ws": object(), "bridge_pending": {}}
        res = await asyncio.wait_for(_parlay(), 5)
        assert res["stage"] == "placed" and calls == [USER]
        assert await db[cr.TASKS_COL].count_documents({}) == 0
    asyncio.run(go())


def test_truly_offline_still_companion_offline(db):
    async def go():
        await db[cr.COMPANIONS_COL].insert_one({
            "user_id": USER, "status": "offline", "mode": "bridge",
            "last_seen_at": _now(),
        })
        res = await asyncio.wait_for(_parlay(), 5)
        assert res["stage"] == "bridge_error"
        assert "companion_offline" in res["message"]
    asyncio.run(go())


def test_bridge_rpc_request_ids_are_unique_uuids(db):
    sent = []

    class WS:
        async def send_json(self, m):
            sent.append(m["request_id"])
            fut = cr._LIVE_COMPANIONS[USER]["bridge_pending"].pop(m["request_id"])
            fut.set_result({"type": "bridge.status.result", "ok": True})

    async def go():
        cr._LIVE_COMPANIONS[USER] = {"ws": WS(), "bridge_pending": {}}
        await asyncio.gather(*[cr._bridge_rpc(USER, {"type": "bridge.status"})
                               for _ in range(50)])
    asyncio.run(go())
    assert len(set(sent)) == 50 and all(r.startswith("br-") and len(r) == 35 for r in sent)
