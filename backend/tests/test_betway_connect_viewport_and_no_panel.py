"""2026-12-VII — Connect Betway live view: viewport + no-panel.

Covers:
  * The Browserless `liveURL` CDP call omits the ``instructions``
    block (no ``layout: 'panel'`` floating on top of the page).
  * The remote page's viewport is set to at least 390x844 BEFORE
    the live URL is requested so the Cloudflare Turnstile widget
    is never clipped.

Test strategy
-------------
``/start`` is huge and spins up real Playwright.  We don't need
to drive the whole thing — we just verify, via a monkey-patched
``async_playwright`` stack, that:

  1. ``page.set_viewport_size`` is called with
     ``{"width": >=390, "height": >=844}``, AND
  2. the ``cdp.send("Browserless.liveURL", payload)`` payload
     does NOT contain ``instructions`` (or any ``layout`` key).

Nothing of ours ever overlays the live view, so instructions
must live on OUR page, not in the Browserless chrome.
"""
from __future__ import annotations

import asyncio
import os
import pathlib
import sys
import uuid
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, MagicMock, patch

os.environ.setdefault("FERNET_KEY", "hcLrvIvJjGJNpbO9fRfu9mda-PtxsduDBpHWedmYhTQ=")

BACKEND = pathlib.Path(__file__).resolve().parents[1]
if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))

import pytest

try:
    from mongomock_motor import AsyncMongoMockClient
    _HAS_MOCK = True
except ImportError:
    _HAS_MOCK = False
    AsyncMongoMockClient = None  # noqa: N816

_skip_no_mock = pytest.mark.skipif(not _HAS_MOCK,
                                    reason="mongomock_motor not installed")


def _run(coro):
    return asyncio.new_event_loop().run_until_complete(coro)


async def _seed_user_and_creds(db, user_id="user-alice"):
    from security_utils import encrypt_pair
    enc_u, enc_p = encrypt_pair("alice_bet", "s3cret")
    await db.users.insert_one({
        "id": user_id, "email": "alice@example.com", "is_admin": False,
    })
    await db.betway_accounts.insert_one({
        "id": "ba-1", "user_id": user_id,
        "enc_username": enc_u, "enc_password": enc_p,
        "betway_url": "https://www.betway.com/",
        "created_at": "2026-12-05T00:00:00+00:00",
        "updated_at": "2026-12-05T00:00:00+00:00",
    })
    return user_id, "alice_bet"


def _find_route(router, path_suffix: str):
    return next(r for r in router.routes if r.path.endswith(path_suffix))


def _build_fake_playwright(captured):
    """Return a monkeypatchable ``async_playwright()`` chain.
    ``captured`` is a dict the test inspects after /start."""

    class _CDP:
        async def send(self, method, payload=None):
            captured.setdefault("cdp_sends", []).append(
                {"method": method, "payload": payload or {}}
            )
            if method == "Browserless.liveURL":
                return {
                    "liveURL":   "https://browserless/live/fake",
                    "liveURLId": "live-fake",
                }
            return {}

        async def detach(self):
            captured["cdp_detached"] = True

    class _Page:
        url = "https://www.betway.com/"
        context = None   # injected below

        async def set_viewport_size(self, size):
            captured["viewport_size"] = dict(size)

        async def goto(self, *args, **kwargs):
            captured["goto"] = args[0]

        async def wait_for_selector(self, *args, **kwargs):
            class _Btn:
                async def click(self, **kw): pass
            return _Btn()

    class _Context:
        pages = []
        async def new_cdp_session(self, page):
            return _CDP()
        async def new_page(self):
            p = _Page()
            p.context = self
            self.pages.append(p)
            return p
        async def storage_state(self):
            return {"cookies": [], "origins": []}
        async def close(self):
            pass

    ctx = _Context()
    # Pre-seed one page so the "reuse existing page" branch runs.
    p0 = _Page()
    p0.context = ctx
    ctx.pages.append(p0)

    class _Browser:
        contexts = [ctx]
        async def new_context(self, **kwargs):
            # 2026-12-XIII added `browser.new_context(**ctx_kwargs)`
            # to the live-view flow; tests just reuse the pre-seeded
            # context so the CDP/liveURL path still runs.
            captured["new_context_kwargs"] = dict(kwargs)
            return ctx
        async def close(self):
            pass

    class _PwInstance:
        class chromium:
            @staticmethod
            async def connect_over_cdp(url, **kwargs):
                captured["cdp_endpoint"] = url
                return _Browser()

        async def stop(self):
            captured["pw_stopped"] = True

    class _AsyncPW:
        async def start(self):
            return _PwInstance()

    return _AsyncPW


@_skip_no_mock
def test_start_sets_mobile_viewport_and_omits_panel_instructions():
    async def _main():
        from routes import betway_connect_routes as bcr
        db = AsyncMongoMockClient().test_db
        uid, _ = await _seed_user_and_creds(db)

        captured = {}

        # Ensure the env is set so the route reaches the Playwright path.
        os.environ["BROWSER_WS_ENDPOINT"] = (
            "wss://production-sfo.browserless.io?token=TEST"
        )

        import playwright.async_api as pw_api
        orig = pw_api.async_playwright

        fake_cls = _build_fake_playwright(captured)
        pw_api.async_playwright = fake_cls
        try:
            router = bcr.build_betway_connect_router(db)
            route = _find_route(router, "/start")
            out = await route.endpoint(user={"id": uid}, mobile=True)
        finally:
            pw_api.async_playwright = orig
            s = bcr._SESSIONS.pop(out["session_id"], None)
            if s and s.get("poller"):
                s["poller"].cancel()
                # Let the cancel finish here, so the task cannot run its cleanup
                # later against another test's database.
                await asyncio.gather(s["poller"], return_exceptions=True)

        # Viewport was set to at least 390x844 BEFORE the live URL
        # was requested.
        assert captured.get("viewport_size") == {"width": 390, "height": 844}

        # The Browserless.liveURL payload has NO instructions /
        # layout block anywhere.  Nothing of ours overlays Betway's
        # human-check.
        live_call = next(
            c for c in captured["cdp_sends"]
            if c["method"] == "Browserless.liveURL"
        )
        payload = live_call["payload"]
        assert "instructions" not in payload, (
            f"liveURL payload must not include instructions "
            f"(found: {payload.get('instructions')!r})"
        )
        assert "layout" not in payload
        assert payload.get("interactable") is True
        assert payload.get("timeout") == bcr.SESSION_TTL_SECONDS * 1000

        # Session was persisted to Mongo with the owner pod.
        row = await db[bcr.CONNECT_COL].find_one(
            {"session_id": out["session_id"]}, {"_id": 0},
        )
        assert row is not None
        assert row["user_id"] == uid
        assert row["owner_pod"] == bcr.POD_ID
        assert row["state"] == "waiting_for_login"
    _run(_main())


@_skip_no_mock
def test_start_tolerates_viewport_error_and_still_returns_live_url():
    """A flaky remote browser that rejects ``set_viewport_size``
    must NOT crash /start — the live URL is still returned, just
    at the browser's default viewport (the user can resize)."""
    async def _main():
        from routes import betway_connect_routes as bcr
        db = AsyncMongoMockClient().test_db
        uid, _ = await _seed_user_and_creds(db)

        captured = {}
        os.environ["BROWSER_WS_ENDPOINT"] = (
            "wss://production-sfo.browserless.io?token=TEST"
        )
        import playwright.async_api as pw_api
        orig = pw_api.async_playwright

        fake_cls = _build_fake_playwright(captured)

        async def _boom(size):
            captured["viewport_error_raised"] = True
            raise RuntimeError("remote refused")

        # Mutate the fake to raise on set_viewport_size for the
        # pre-seeded page AND any future page.
        _orig_build = fake_cls

        class _PatchedAsyncPW(_orig_build):
            async def start(self):
                inst = await super().start()
                browser = await inst.chromium.connect_over_cdp("x")
                for ctx in browser.contexts:
                    for pg in ctx.pages:
                        pg.set_viewport_size = _boom
                    # also patch future new_page
                    _orig_new_page = ctx.new_page
                    async def _new_page():
                        p = await _orig_new_page()
                        p.set_viewport_size = _boom
                        return p
                    ctx.new_page = _new_page
                return inst

        pw_api.async_playwright = _PatchedAsyncPW
        try:
            router = bcr.build_betway_connect_router(db)
            route = _find_route(router, "/start")
            out = await route.endpoint(user={"id": uid}, mobile=True)
        finally:
            pw_api.async_playwright = orig
            s = bcr._SESSIONS.pop(out["session_id"], None)
            if s and s.get("poller"):
                s["poller"].cancel()
                # Let the cancel finish here, so the task cannot run its cleanup
                # later against another test's database.
                await asyncio.gather(s["poller"], return_exceptions=True)

        assert captured.get("viewport_error_raised") is True
        assert out["state"] == "waiting_for_login"
        assert out["live_url"]
        # The liveURL request still fired AND had no overlay block.
        live_call = next(
            c for c in captured["cdp_sends"]
            if c["method"] == "Browserless.liveURL"
        )
        assert "instructions" not in live_call["payload"]
    _run(_main())


@_skip_no_mock
def test_start_viewport_dimensions_meet_minimum_of_390x844():
    """Regression guard: the viewport width and height must meet
    or exceed the iPhone-14-portrait minimum we promised in the
    spec, even if someone later bumps the constants.  The widths
    (300x65 Turnstile) are the real blocker."""
    async def _main():
        from routes import betway_connect_routes as bcr
        db = AsyncMongoMockClient().test_db
        uid, _ = await _seed_user_and_creds(db)

        captured = {}
        os.environ["BROWSER_WS_ENDPOINT"] = (
            "wss://production-sfo.browserless.io?token=TEST"
        )
        import playwright.async_api as pw_api
        orig = pw_api.async_playwright
        pw_api.async_playwright = _build_fake_playwright(captured)
        try:
            router = bcr.build_betway_connect_router(db)
            route = _find_route(router, "/start")
            out = await route.endpoint(user={"id": uid}, mobile=True)
        finally:
            pw_api.async_playwright = orig
            s = bcr._SESSIONS.pop(out["session_id"], None)
            if s and s.get("poller"):
                s["poller"].cancel()
                # Let the cancel finish here, so the task cannot run its cleanup
                # later against another test's database.
                await asyncio.gather(s["poller"], return_exceptions=True)

        vp = captured.get("viewport_size") or {}
        assert vp.get("width", 0) >= 390, (
            f"viewport width must be ≥ 390 (iPhone portrait) — got {vp}"
        )
        assert vp.get("height", 0) >= 844, (
            f"viewport height must be ≥ 844 — got {vp}"
        )
    _run(_main())
    async def _main():
        from routes import betway_connect_routes as bcr
        db = AsyncMongoMockClient().test_db
        uid, _ = await _seed_user_and_creds(db)

        captured = {}

        # Ensure the env is set so the route reaches the Playwright path.
        os.environ["BROWSER_WS_ENDPOINT"] = (
            "wss://production-sfo.browserless.io?token=TEST"
        )

        # Patch async_playwright AT IMPORT SITE (route imports it
        # lazily inside the function, so the module namespace is
        # the playwright.async_api module itself).
        import playwright.async_api as pw_api
        orig = pw_api.async_playwright

        fake_cls = _build_fake_playwright(captured)
        pw_api.async_playwright = fake_cls
        try:
            router = bcr.build_betway_connect_router(db)
            route = _find_route(router, "/start")
            out = await route.endpoint(user={"id": uid}, mobile=True)
        finally:
            pw_api.async_playwright = orig
            # Clean up the in-memory session to free Playwright
            # handles (we never created real ones, but the poller
            # was spawned — cancel it so the test stays fast).
            s = bcr._SESSIONS.pop(out["session_id"], None)
            if s and s.get("poller"):
                s["poller"].cancel()
                # Let the cancel finish here, so the task cannot run its cleanup
                # later against another test's database.
                await asyncio.gather(s["poller"], return_exceptions=True)

        # Viewport was set to at least 390x844 BEFORE the live URL
        # was requested.  (Both dimensions explicitly, not later.)
        assert captured.get("viewport_size") == {"width": 390, "height": 844}

        # The Browserless.liveURL payload has NO instructions /
        # layout block anywhere.  The whole point of this change is
        # that nothing of ours overlays Betway's human-check.
        live_call = next(
            c for c in captured["cdp_sends"]
            if c["method"] == "Browserless.liveURL"
        )
        payload = live_call["payload"]
        assert "instructions" not in payload, (
            f"liveURL payload must not include instructions "
            f"(found: {payload.get('instructions')!r})"
        )
        assert payload.get("interactable") is True
        assert payload.get("timeout") == bcr.SESSION_TTL_SECONDS * 1000

        # Session was persisted to Mongo with the owner pod.
        row = await db[bcr.CONNECT_COL].find_one(
            {"session_id": out["session_id"]}, {"_id": 0},
        )
        assert row is not None
        assert row["user_id"] == uid
        assert row["owner_pod"] == bcr.POD_ID
        assert row["state"] == "waiting_for_login"

    _run(_main())


def test_start_uses_desktop_viewport_when_not_mobile():
    """Ticket 335223: desktop users get a desktop-size window again."""
    async def _main():
        from routes import betway_connect_routes as bcr
        db = AsyncMongoMockClient().test_db
        uid, _ = await _seed_user_and_creds(db)
        captured = {}
        os.environ["BROWSER_WS_ENDPOINT"] = (
            "wss://production-sfo.browserless.io?token=TEST"
        )
        import playwright.async_api as pw_api
        orig = pw_api.async_playwright
        pw_api.async_playwright = _build_fake_playwright(captured)
        try:
            router = bcr.build_betway_connect_router(db)
            route = _find_route(router, "/start")
            out = await route.endpoint(user={"id": uid}, mobile=False)
        finally:
            pw_api.async_playwright = orig
            s = bcr._SESSIONS.pop(out["session_id"], None)
            if s and s.get("poller"):
                s["poller"].cancel()
                # Let the cancel finish here, so the task cannot run its cleanup
                # later against another test's database.
                await asyncio.gather(s["poller"], return_exceptions=True)
        assert captured.get("viewport_size") == {"width": 1280, "height": 900}
    _run(_main())
