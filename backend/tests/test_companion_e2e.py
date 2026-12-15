"""Ticket 335223 — Local Companion end to end, with a real browser.

Runs the REAL companion program (companion/ndakubet_companion.py,
headless Chromium) against the real companion routes served by
uvicorn, and drives the REAL betway_automation._run in companion mode
against the mock bookmaker (companion/mock/login.html).  No Betway,
no real bets.

Covers: pairing via first-message auth (not URL), heartbeat, a fresh
CDP connection per task (several tasks in a row), signed-out detection
with NO password typing, signed-in detection, and offline pause.
"""
import asyncio
import importlib.util
import json
import os
import pathlib
import socket
from datetime import datetime
import sys

# Same throwaway test key the other companion tests use (never a real key).
os.environ.setdefault("FERNET_KEY", "hcLrvIvJjGJNpbO9fRfu9mda-PtxsduDBpHWedmYhTQ=")
_BACKEND = pathlib.Path(__file__).resolve().parents[1]
if str(_BACKEND) not in sys.path:
    sys.path.insert(0, str(_BACKEND))

import pytest

try:
    from mongomock_motor import AsyncMongoMockClient
    import httpx
    import uvicorn
    import websockets
    from fastapi import FastAPI
    from playwright.async_api import async_playwright
except Exception:  # pragma: no cover
    AsyncMongoMockClient = None

APP = pathlib.Path(__file__).resolve().parents[2]
MOCK_LOGIN = (APP / "companion" / "mock" / "login.html").as_uri()
USER = "E2E_USER"
SECRET_PW = "SHOULD-NEVER-BE-TYPED"


def _chromium_available() -> bool:
    if AsyncMongoMockClient is None:
        return False

    async def probe():
        async with async_playwright() as pw:
            b = await pw.chromium.launch(headless=True)
            await b.close()
    try:
        asyncio.run(probe())
        return True
    except Exception:
        return False


pytestmark = pytest.mark.skipif(not _chromium_available(),
                                reason="Playwright Chromium not installed")


def _free_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


def _load_companion_module(tmp_path):
    spec = importlib.util.spec_from_file_location(
        "ndakubet_companion_e2e", APP / "companion" / "ndakubet_companion.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    mod.TOKEN_FILE = tmp_path / ".companion_token"
    mod.RECONNECT_BACKOFF_SEC = 1
    return mod


async def _wait_for(pred, timeout=30.0, step=0.2):
    loop = asyncio.get_event_loop()
    end = loop.time() + timeout
    while loop.time() < end:
        r = pred()
        if asyncio.iscoroutine(r):
            r = await r
        if r:
            return r
        await asyncio.sleep(step)
    raise AssertionError("condition not met in time")


def test_companion_end_to_end(tmp_path, monkeypatch):
    import routes.companion_routes as cr
    import betway_automation as ba

    db = AsyncMongoMockClient().e2e_db
    monkeypatch.setattr(cr, "build_auth_deps",
                        lambda _db: (lambda: {"id": USER}))
    monkeypatch.setattr(cr, "HEARTBEAT_SEC", 1)
    monkeypatch.setattr(cr, "AUTH_TIMEOUT_SEC", 2)
    cr._LIVE_COMPANIONS.clear()

    typed = []
    real_fill = ba._safe_fill

    async def spy_fill(page, sel, value, *a, **kw):
        typed.append(value)
        return await real_fill(page, sel, value, *a, **kw)
    monkeypatch.setattr(ba, "_safe_fill", spy_fill)

    port = _free_port()
    monkeypatch.setenv("PORT", str(port))
    app = FastAPI()
    app.include_router(cr.build_companion_router(db), prefix="/api")
    comp = _load_companion_module(tmp_path)

    async def scenario():
        server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port,
                                               log_level="warning", ws="websockets"))
        srv_task = asyncio.create_task(server.serve())
        await _wait_for(lambda: server.started, 15)
        base = f"http://127.0.0.1:{port}"
        comp_task = None
        try:
            async with httpx.AsyncClient(base_url=base) as http:
                # 1) Old URL-based auth is refused (code must be in first message).
                async with websockets.connect(f"ws://127.0.0.1:{port}/api/companion/ws?pair_code=ABCDEF") as ws:
                    msg = json.loads(await asyncio.wait_for(ws.recv(), 5))
                    assert msg["ok"] is False and "auth message required" in msg["error"]

                # 2) Pair the real companion program with a one-time code.
                code = (await http.post("/api/companion/pair")).json()["code"]
                comp_task = asyncio.create_task(comp._connect_and_run(
                    base, code, None, tmp_path / "profile", headless=True))
                await _wait_for(lambda: USER in cr._LIVE_COMPANIONS, 45)
                assert comp.TOKEN_FILE.exists()
                st = (await http.get("/api/companion/status")).json()
                assert st["paired"] and st["status"] == "online"
                assert await cr.companion_route(USER) == ("local", cr.POD_ID)

                # The same code cannot be used twice.
                async with websockets.connect(f"ws://127.0.0.1:{port}/api/companion/ws") as ws:
                    await ws.send(json.dumps({"__companion": "auth", "pair_code": code}))
                    msg = json.loads(await asyncio.wait_for(ws.recv(), 5))
                    assert msg["ok"] is False

                # 3) Heartbeat refreshes last_seen_at.
                row0 = await db[cr.COMPANIONS_COL].find_one({"user_id": USER})
                await asyncio.sleep(2.5)
                row1 = await db[cr.COMPANIONS_COL].find_one({"user_id": USER})
                assert datetime.fromisoformat(row1["last_seen_at"]) > datetime.fromisoformat(row0["last_seen_at"])

                run_kw = dict(username="bw-user", password=SECRET_PW, stake=1.0,
                              selections=[{"match_id": "m1", "market_label": "1X2",
                                           "pick": "Home", "home_team": "A",
                                           "away_team": "B"}],
                              headless=True, slowmo_ms=0, betway_url=MOCK_LOGIN,
                              action="place", app_user_id=USER, companion=True)

                # 4) Task 1: Betway (mock) signed out -> pause, no typing.
                res = await asyncio.wait_for(ba._run(**run_kw), 90)
                assert res["stage"] == "needs_reconnect", res.get("stage")
                row = await db[cr.COMPANIONS_COL].find_one({"user_id": USER})
                assert row["status"] == "signed_out"
                assert SECRET_PW not in typed
                # The tunnel closes when Playwright disconnects (async).
                await _wait_for(lambda: not cr._LIVE_COMPANIONS[USER]["tunnel_active"], 10)

                # 5) Task 2: the user signs in by hand in the companion's
                #    browser (fresh CDP connection again).
                async with async_playwright() as pw:
                    b = await pw.chromium.connect_over_cdp(
                        cr.build_cdp_url_for(USER, f"127.0.0.1:{port}"))
                    pg = await b.contexts[0].new_page()
                    await pg.goto(MOCK_LOGIN)
                    await pg.click("[data-testid='login-button']")
                    await pg.fill("#u", "human-user")
                    await pg.fill("#p", "typed-by-the-human")
                    await pg.check("#loginForm input[type=checkbox]")
                    await pg.click("#loginForm button[type=submit]")
                    await pg.wait_for_selector("[data-testid='my-account-button']", state="visible")
                    await pg.close()
                    await b.close()  # disconnect only; the user's Chrome stays open
                await _wait_for(lambda: not cr._LIVE_COMPANIONS[USER]["tunnel_active"], 10)

                # 6) Task 3: now signed in -> status signed_in, login step skipped.
                stages = []
                run3 = asyncio.create_task(ba._run(**{**run_kw, "on_stage": stages.append}))

                async def signed_in():
                    r = await db[cr.COMPANIONS_COL].find_one({"user_id": USER})
                    return r["status"] == "signed_in"
                await _wait_for(signed_in, 60)
                try:
                    await asyncio.wait_for(run3, 60)
                except (asyncio.TimeoutError, Exception):
                    run3.cancel()
                    await asyncio.gather(run3, return_exceptions=True)
                assert SECRET_PW not in typed
                assert not any("login" in str(s).lower() for s in stages), stages
                await _wait_for(lambda: not cr._LIVE_COMPANIONS[USER]["tunnel_active"], 15)

                # 7) Companion closed -> offline, Autopilot pauses, no fallback.
                comp_task.cancel()
                await asyncio.gather(comp_task, return_exceptions=True)
                comp_task = None
                await _wait_for(lambda: USER not in cr._LIVE_COMPANIONS, 15)
                st = (await http.get("/api/companion/status")).json()
                assert st["status"] == "offline" and st["online"] is False

                async def no_launch(*a, **kw):
                    raise AssertionError("must not launch any browser while offline")
                monkeypatch.setattr(ba, "_launch", no_launch)
                res = await ba.run_betway_parlay(
                    username="bw-user", password=SECRET_PW, stake=1.0,
                    selections=run_kw["selections"], app_user_id=USER)
                assert res["stage"] == "needs_reconnect"
        finally:
            if comp_task:
                comp_task.cancel()
                await asyncio.gather(comp_task, return_exceptions=True)
            server.should_exit = True
            await asyncio.gather(srv_task, return_exceptions=True)

    asyncio.run(scenario())
