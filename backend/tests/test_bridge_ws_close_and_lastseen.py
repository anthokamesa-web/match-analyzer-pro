"""Bridge socket hardening.

1. A request pending when the companion socket closes fails promptly
   with ``companion_offline`` (not after the RPC timeout).
2. ``last_seen_at`` is written to Mongo at most once per 10 s, however
   many frames arrive, without blocking frame handling.
"""
import asyncio
import json
import os
import pathlib
import socket
import sys
import time

os.environ.setdefault("FERNET_KEY", "hcLrvIvJjGJNpbO9fRfu9mda-PtxsduDBpHWedmYhTQ=")
_BACKEND = pathlib.Path(__file__).resolve().parents[1]
if str(_BACKEND) not in sys.path:
    sys.path.insert(0, str(_BACKEND))

import pytest

pytest.importorskip("mongomock_motor")
import uvicorn
import websockets
from fastapi import FastAPI
from mongomock_motor import AsyncMongoMockClient

import routes.companion_routes as cr

USER = "WS_USER"
TOKEN = "tok-ws-user"


def _c(obj) -> str:
    # The server matches frames by the literal prefix '{"type":"bridge.',
    # so send compact JSON exactly like the companion does.
    return json.dumps(obj, separators=(",", ":"))


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class _CountingDB:
    """Proxy for ``cr._DB`` counting last_seen_at writes."""

    def __init__(self, db):
        self._db, self.last_seen_writes = db, 0

    def __getitem__(self, name):
        coll = self._db[name]
        outer = self
        if name != cr.COMPANIONS_COL:
            return coll

        class _C:
            def __getattr__(self, a):
                return getattr(coll, a)

            async def update_one(self, flt, upd, *a, **kw):
                if "last_seen_at" in (upd.get("$set") or {}):
                    outer.last_seen_writes += 1
                return await coll.update_one(flt, upd, *a, **kw)
        return _C()


async def _serve(monkeypatch):
    db = AsyncMongoMockClient().ws_db
    monkeypatch.setattr(cr, "build_auth_deps", lambda _db: (lambda: {"id": USER}))
    cr._LIVE_COMPANIONS.clear()
    app = FastAPI()
    app.include_router(cr.build_companion_router(db), prefix="/api")
    await db[cr.COMPANIONS_COL].insert_one({
        "user_id": USER, "token_hash": cr._hash(TOKEN), "status": "offline",
        "mode": "bridge",
    })
    port = _free_port()
    server = uvicorn.Server(uvicorn.Config(
        app, host="127.0.0.1", port=port, log_level="warning", ws="websockets"))
    task = asyncio.create_task(server.serve())
    for _ in range(100):
        if server.started:
            break
        await asyncio.sleep(0.1)
    return db, port, server, task


async def _connect(port):
    ws = await websockets.connect(f"ws://127.0.0.1:{port}/api/companion/ws")
    await ws.send(json.dumps({"__companion": "auth", "token": TOKEN, "mode": "bridge"}))
    assert json.loads(await asyncio.wait_for(ws.recv(), 5))["ok"] is True
    for _ in range(100):
        if USER in cr._LIVE_COMPANIONS:
            break
        await asyncio.sleep(0.05)
    return ws


def test_pending_rpc_fails_fast_on_socket_close(monkeypatch, caplog):
    async def scenario():
        db, port, server, task = await _serve(monkeypatch)
        try:
            ws = await _connect(port)
            t0 = time.monotonic()
            rpc = asyncio.create_task(
                cr._bridge_rpc(USER, {"type": "bridge.exec"}, timeout=30))
            await asyncio.wait_for(ws.recv(), 5)        # the frame was sent
            await ws.close()
            with pytest.raises(RuntimeError, match="companion_offline"):
                await asyncio.wait_for(rpc, 5)
            assert time.monotonic() - t0 < 3, "must not wait for the 30 s RPC timeout"
            assert USER not in cr._LIVE_COMPANIONS
        finally:
            server.should_exit = True
            await task
    caplog.set_level("INFO")
    asyncio.run(scenario())
    closed = [r.getMessage() for r in caplog.records if "[companion-ws] closed" in r.getMessage()]
    assert closed and "pending_failed=1" in closed[0] and "close_code=" in closed[0]
    assert TOKEN not in caplog.text


def test_last_seen_written_at_most_once_per_10s_under_burst(monkeypatch):
    async def scenario():
        db, port, server, task = await _serve(monkeypatch)
        proxy = _CountingDB(db)
        monkeypatch.setattr(cr, "_DB", proxy)
        try:
            ws = await _connect(port)
            t0 = time.monotonic()
            for i in range(100):
                await ws.send(_c({"type": "bridge.status.result", "i": i}))
            # a pong burst too
            for _ in range(20):
                await ws.send(_c({"__companion": "pong"}))
            await asyncio.sleep(1.0)
            elapsed = time.monotonic() - t0
            assert elapsed < cr.LAST_SEEN_WRITE_SEC
            assert proxy.last_seen_writes == 1, proxy.last_seen_writes
            live = cr._LIVE_COMPANIONS[USER]
            assert live["last_seen_mem"] >= t0          # in-memory stamp is live
            # Past the window the next frame triggers exactly one more write.
            live["last_seen_written"] -= cr.LAST_SEEN_WRITE_SEC + 1
            await ws.send(_c({"type": "bridge.status.result"}))
            await asyncio.sleep(0.5)
            assert proxy.last_seen_writes == 2
            await ws.close()
        finally:
            server.should_exit = True
            await task
    asyncio.run(scenario())
