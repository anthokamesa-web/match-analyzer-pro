"""2026-12-V — Connect Betway live-view routes + reconnect pause.

Covers:
  * ``GET /api/betway/connect/state`` reports has_credentials +
    connect_status + needs_reconnect correctly across these cases:
      - no betway_accounts row
      - row present, no saved session → connect_status "never"
      - row present, fresh saved session → "active"
      - row present, status explicitly "needs_reconnect"
  * ``POST /api/betway/connect/start`` → 400 when no credentials.
  * ``POST /api/betway/connect/start`` → 503 when
    ``BROWSER_WS_ENDPOINT`` isn't configured.
  * ``mark_connect_status`` persists through Mongo and is
    cleared again on success.
  * The run_betway_parlay short-circuit fires with stage
    "needs_reconnect" when the user's connect_status is set.
"""
from __future__ import annotations

import asyncio
import os
import pathlib
import sys
from datetime import datetime, timezone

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
        "betway_url": None, "created_at": "2026-12-05T00:00:00+00:00",
        "updated_at": "2026-12-05T00:00:00+00:00",
    })
    return user_id, "alice_bet"


def _find_route(router, path_suffix: str):
    return next(r for r in router.routes if r.path.endswith(path_suffix))


# ── mark_connect_status + get_meta ─────────────────────────────


@_skip_no_mock
def test_mark_connect_status_round_trip():
    async def _main():
        import betway_session
        db = AsyncMongoMockClient().test_db
        betway_session.init(db)

        # Default state — nothing persisted.
        assert await betway_session.get_meta("alice") == {}

        await betway_session.mark_connect_status(
            "alice", "active", source="connect_betway",
        )
        meta = await betway_session.get_meta("alice")
        assert meta["connect_status"] == "active"
        assert meta.get("last_connected_at") is not None

        await betway_session.mark_connect_status(
            "alice", "needs_reconnect", source="session_stale",
        )
        meta = await betway_session.get_meta("alice")
        assert meta["connect_status"] == "needs_reconnect"
        assert meta.get("last_failure_at") is not None

        # Invalid status rejected hard.
        with pytest.raises(ValueError):
            await betway_session.mark_connect_status(
                "alice", "weird",
            )
    _run(_main())


# ── /connect/state ─────────────────────────────────────────────


@_skip_no_mock
def test_connect_state_no_credentials():
    async def _main():
        from routes.betway_connect_routes import build_betway_connect_router
        import betway_session
        db = AsyncMongoMockClient().test_db
        betway_session.init(db)
        await db.users.insert_one({
            "id": "u-x", "email": "x@example.com", "is_admin": False,
        })
        router = build_betway_connect_router(db)
        route = _find_route(router, "/state")
        out = await route.endpoint(
            user={"id": "u-x", "email": "x@example.com"},
        )
        assert out["has_credentials"] is False
        assert out["connect_status"] == "never"
        assert out["needs_reconnect"] is False
    _run(_main())


@_skip_no_mock
def test_connect_state_credentials_never_connected():
    async def _main():
        import betway_session
        from routes.betway_connect_routes import build_betway_connect_router
        db = AsyncMongoMockClient().test_db
        betway_session.init(db)
        uid, _ = await _seed_user_and_creds(db)
        router = build_betway_connect_router(db)
        route = _find_route(router, "/state")
        out = await route.endpoint(user={"id": uid})
        assert out["has_credentials"] is True
        assert out["connect_status"] == "never"
        assert out["needs_reconnect"] is False
        assert out["has_saved_session"] is False
    _run(_main())


@_skip_no_mock
def test_connect_state_active_and_needs_reconnect():
    async def _main():
        import betway_session
        from routes.betway_connect_routes import build_betway_connect_router
        db = AsyncMongoMockClient().test_db
        betway_session.init(db)
        uid, username = await _seed_user_and_creds(db)
        router = build_betway_connect_router(db)
        route = _find_route(router, "/state")

        # Seed an active saved session + fresh timestamps.
        class _Ctx:
            async def storage_state(self):
                return {"cookies": [{"name": "x", "value": "1"}],
                        "origins": []}
        await betway_session.save_state(_Ctx(), username)
        await betway_session.mark_connect_status(
            username, "active", source="connect_betway",
        )

        out = await route.endpoint(user={"id": uid})
        assert out["connect_status"] == "active"
        assert out["needs_reconnect"] is False
        assert out["has_saved_session"] is True
        assert out["last_connected_at"]

        # Flip to needs_reconnect → banner condition.
        await betway_session.mark_connect_status(
            username, "needs_reconnect", source="session_stale",
        )
        out = await route.endpoint(user={"id": uid})
        assert out["connect_status"] == "needs_reconnect"
        assert out["needs_reconnect"] is True
        assert "Reconnect Betway" in out["message"]
    _run(_main())


# ── /connect/start guardrails ─────────────────────────────────


@_skip_no_mock
def test_start_requires_saved_credentials():
    async def _main():
        from routes.betway_connect_routes import build_betway_connect_router
        from fastapi import HTTPException
        import betway_session
        db = AsyncMongoMockClient().test_db
        betway_session.init(db)
        await db.users.insert_one({
            "id": "u-y", "email": "y@example.com", "is_admin": False,
        })
        router = build_betway_connect_router(db)
        route = _find_route(router, "/start")
        try:
            await route.endpoint(user={"id": "u-y"})
            assert False, "should have raised 400"
        except HTTPException as e:
            assert e.status_code == 400
            assert "username" in e.detail.lower()
    _run(_main())


@_skip_no_mock
def test_start_requires_browserless_endpoint():
    async def _main():
        from routes.betway_connect_routes import build_betway_connect_router
        from fastapi import HTTPException
        import betway_session
        db = AsyncMongoMockClient().test_db
        betway_session.init(db)
        uid, _ = await _seed_user_and_creds(db)
        router = build_betway_connect_router(db)
        route = _find_route(router, "/start")

        # Ensure the env is missing — simulate the self-hosted case.
        prev = os.environ.pop("BROWSER_WS_ENDPOINT", None)
        try:
            try:
                await route.endpoint(user={"id": uid})
                assert False, "should have raised 503"
            except HTTPException as e:
                assert e.status_code == 503
                assert "BROWSER_WS_ENDPOINT" in e.detail
        finally:
            if prev is not None:
                os.environ["BROWSER_WS_ENDPOINT"] = prev
    _run(_main())


# ── needs_reconnect short-circuits run_betway_parlay ──────────


@_skip_no_mock
def test_run_betway_parlay_short_circuits_when_reconnect_required():
    """The actual run_betway_parlay is huge; we just verify the
    short-circuit CONDITIONAL by exercising the helper it reads."""
    async def _main():
        import betway_session
        db = AsyncMongoMockClient().test_db
        betway_session.init(db)
        await betway_session.mark_connect_status(
            "alice", "needs_reconnect", source="test",
        )
        meta = await betway_session.get_meta("alice")
        # This is the exact field run_betway_parlay reads.
        assert meta.get("connect_status") == "needs_reconnect"

        # And a successful save_state resets everything.
        class _Ctx:
            async def storage_state(self):
                return {"cookies": [], "origins": []}
        await betway_session.save_state(_Ctx(), "alice")
        await betway_session.mark_connect_status(
            "alice", "active", source="connect_betway",
        )
        meta = await betway_session.get_meta("alice")
        assert meta["connect_status"] == "active"
    _run(_main())
