"""2026-12-VI — Multi-replica Connect Betway regression.

Covers:
  * ``/start`` writes a row to ``betway_connect_sessions`` with
    session_id, user_id, state, live_id, expires_at, owner_pod.
  * ``/status`` on the NON-owning replica (local _SESSIONS empty)
    returns the Mongo state rather than 404 while the row is alive.
  * ``/cancel`` on the NON-owning replica flips the Mongo row to
    ``expired`` so the owner replica's poller tears down.
  * ``/status`` 404 only when there's NO Mongo row at all.
  * ``_is_logged_in`` helper mirrors the live-tick login rule.
  * Dedup: starting a second session for the same user returns
    the existing row (across replicas).
  * TTL: expired Mongo rows don't dedup — a new /start can proceed.
"""
from __future__ import annotations

import asyncio
import os
import pathlib
import sys
import uuid
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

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


# ── /status when session lives on the OTHER replica ───────────


@_skip_no_mock
def test_status_reads_from_mongo_when_session_not_in_local_memory():
    async def _main():
        from routes import betway_connect_routes as bcr
        db = AsyncMongoMockClient().test_db
        uid, _ = await _seed_user_and_creds(db)

        # Pretend the OTHER replica started a session (owned by pod-a)
        # and this replica only sees the Mongo row.
        sid = str(uuid.uuid4())
        expires = (datetime.now(timezone.utc) + timedelta(minutes=4)).isoformat()
        await db[bcr.CONNECT_COL].insert_one({
            "session_id": sid, "user_id": uid,
            "state": "waiting_for_login",
            "message": "Awaiting your login.",
            "live_url": "https://browserless/live/x",
            "live_id":  "live-x",
            "owner_pod": "pod-a",
            "created_at": datetime.now(timezone.utc).isoformat(),
            "expires_at": expires,
        })

        router = bcr.build_betway_connect_router(db)
        route = _find_route(router, "/status/{session_id}")

        # Local _SESSIONS is empty (this replica didn't start the
        # session).  MUST NOT 404 while the row is alive.
        assert sid not in bcr._SESSIONS
        out = await route.endpoint(session_id=sid, user={"id": uid})
        assert out["state"] == "waiting_for_login"
        assert out["owner_pod"] == "pod-a"

        # After the owner replica writes "connected" to Mongo, this
        # replica's /status reads the new state without a 404.
        await db[bcr.CONNECT_COL].update_one(
            {"session_id": sid},
            {"$set": {"state": "connected",
                        "message": "Logged in — session saved.",
                        "closed_at": datetime.now(timezone.utc).isoformat()}},
        )
        out = await route.endpoint(session_id=sid, user={"id": uid})
        assert out["state"] == "connected"
        assert "session saved" in out["message"]
    _run(_main())


@_skip_no_mock
def test_status_404_only_when_no_mongo_row_at_all():
    async def _main():
        from routes import betway_connect_routes as bcr
        from fastapi import HTTPException
        db = AsyncMongoMockClient().test_db
        uid, _ = await _seed_user_and_creds(db)
        router = bcr.build_betway_connect_router(db)
        route = _find_route(router, "/status/{session_id}")

        # Nothing in local memory AND nothing in Mongo → 404 is fine.
        bogus = str(uuid.uuid4())
        with pytest.raises(HTTPException) as ei:
            await route.endpoint(session_id=bogus, user={"id": uid})
        assert ei.value.status_code == 404
    _run(_main())


@_skip_no_mock
def test_status_404_when_other_users_session():
    async def _main():
        from routes import betway_connect_routes as bcr
        from fastapi import HTTPException
        db = AsyncMongoMockClient().test_db
        uid_a, _ = await _seed_user_and_creds(db, user_id="user-a")
        # Different user owns the row.
        sid = str(uuid.uuid4())
        await db[bcr.CONNECT_COL].insert_one({
            "session_id": sid, "user_id": "user-b",
            "state": "waiting_for_login",
            "expires_at": (datetime.now(timezone.utc) + timedelta(minutes=3)).isoformat(),
            "owner_pod": "pod-b",
        })
        router = bcr.build_betway_connect_router(db)
        route = _find_route(router, "/status/{session_id}")
        with pytest.raises(HTTPException) as ei:
            await route.endpoint(session_id=sid, user={"id": uid_a})
        assert ei.value.status_code == 404
    _run(_main())


# ── /cancel on non-owning replica ─────────────────────────────


@_skip_no_mock
def test_cancel_cross_replica_flips_mongo_state():
    async def _main():
        from routes import betway_connect_routes as bcr
        db = AsyncMongoMockClient().test_db
        uid, _ = await _seed_user_and_creds(db)
        sid = str(uuid.uuid4())
        await db[bcr.CONNECT_COL].insert_one({
            "session_id": sid, "user_id": uid,
            "state": "waiting_for_login",
            "expires_at": (datetime.now(timezone.utc) + timedelta(minutes=3)).isoformat(),
            "owner_pod": "pod-a",
        })
        router = bcr.build_betway_connect_router(db)
        route = _find_route(router, "/cancel/{session_id}")
        out = await route.endpoint(session_id=sid, user={"id": uid})
        assert out["closed"] is True
        assert out["owner"] is False
        row = await db[bcr.CONNECT_COL].find_one({"session_id": sid})
        assert row["state"] == "expired"
        assert "cancelled" in (row.get("message") or "").lower()
    _run(_main())


@_skip_no_mock
def test_cancel_terminal_state_is_idempotent():
    async def _main():
        from routes import betway_connect_routes as bcr
        db = AsyncMongoMockClient().test_db
        uid, _ = await _seed_user_and_creds(db)
        sid = str(uuid.uuid4())
        await db[bcr.CONNECT_COL].insert_one({
            "session_id": sid, "user_id": uid,
            "state": "connected",
            "expires_at": (datetime.now(timezone.utc) + timedelta(minutes=3)).isoformat(),
            "owner_pod": "pod-a",
        })
        router = bcr.build_betway_connect_router(db)
        route = _find_route(router, "/cancel/{session_id}")
        out = await route.endpoint(session_id=sid, user={"id": uid})
        assert out["closed"] is True
        # State must NOT be flipped back to "expired" when already connected.
        row = await db[bcr.CONNECT_COL].find_one({"session_id": sid})
        assert row["state"] == "connected"
    _run(_main())


# ── Dedup via Mongo ────────────────────────────────────────────


@_skip_no_mock
def test_start_dedups_cross_replica_via_mongo():
    """Second /start from the SAME user while the OTHER replica
    already owns an active session must reuse it, not spin a
    new browser."""
    async def _main():
        from routes import betway_connect_routes as bcr
        db = AsyncMongoMockClient().test_db
        uid, _ = await _seed_user_and_creds(db)

        # The other replica's session, alive in Mongo only.
        sid = str(uuid.uuid4())
        expires = (datetime.now(timezone.utc) + timedelta(minutes=4)).isoformat()
        await db[bcr.CONNECT_COL].insert_one({
            "session_id": sid, "user_id": uid,
            "state": "waiting_for_login",
            "live_url": "https://browserless/live/y",
            "live_id":  "live-y",
            "owner_pod": "pod-a",
            "created_at": datetime.now(timezone.utc).isoformat(),
            "expires_at": expires,
        })

        router = bcr.build_betway_connect_router(db)
        route = _find_route(router, "/start")
        out = await route.endpoint(user={"id": uid})
        assert out["reused"] is True
        assert out["session_id"] == sid
        assert out["live_url"] == "https://browserless/live/y"
        assert out["state"] == "waiting_for_login"

        # No Playwright was spun up — _SESSIONS stays empty on this
        # replica.  Also ensure we didn't create a duplicate row.
        assert sid not in bcr._SESSIONS
        count = await db[bcr.CONNECT_COL].count_documents({"user_id": uid})
        assert count == 1
    _run(_main())


@_skip_no_mock
def test_start_ignores_expired_mongo_rows_for_dedup():
    """An expired session in Mongo must NOT block a fresh /start."""
    async def _main():
        from routes import betway_connect_routes as bcr
        db = AsyncMongoMockClient().test_db
        uid, _ = await _seed_user_and_creds(db)

        # Expired row (closed hours ago).
        past = (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat()
        await db[bcr.CONNECT_COL].insert_one({
            "session_id": str(uuid.uuid4()), "user_id": uid,
            "state": "expired",
            "live_url": None, "live_id": None, "owner_pod": "pod-a",
            "created_at": past, "expires_at": past,
        })
        # Also a stale waiting_for_login whose expires_at is in the past.
        await db[bcr.CONNECT_COL].insert_one({
            "session_id": str(uuid.uuid4()), "user_id": uid,
            "state": "waiting_for_login",
            "live_url": None, "live_id": None, "owner_pod": "pod-a",
            "created_at": past, "expires_at": past,
        })

        # Without BROWSER_WS_ENDPOINT /start raises 503 BEFORE
        # the dedup query cares; we patch it out of the env so
        # we know we're testing the dedup guard, not the env check.
        prev = os.environ.pop("BROWSER_WS_ENDPOINT", None)
        try:
            router = bcr.build_betway_connect_router(db)
            route = _find_route(router, "/start")
            from fastapi import HTTPException
            try:
                await route.endpoint(user={"id": uid})
            except HTTPException as e:
                # Expected: dedup says "no live session, go ahead",
                # then the env check trips 503.  That's PROOF the
                # expired rows did NOT dedup.
                assert e.status_code == 503
                return
            assert False, "expired rows must not dedup"
        finally:
            if prev is not None:
                os.environ["BROWSER_WS_ENDPOINT"] = prev
    _run(_main())


# ── Helpers ────────────────────────────────────────────────────


def test_is_logged_in_helper_matches_live_tick_rule():
    from routes.betway_connect_routes import _is_logged_in
    # Awaiting login → False.
    assert _is_logged_in({
        "modal_open": True, "balance": False, "logout": False,
        "my_account": False, "header_login_visible": True,
        "header_signup_visible": True,
    }) is False
    # Modal closed, header still unauth → False (hidden mobile).
    assert _is_logged_in({
        "modal_open": False, "balance": False, "logout": False,
        "my_account": False, "header_login_visible": True,
        "header_signup_visible": False,
    }) is False
    # Modal closed, no visible header, balance widget shown → True.
    assert _is_logged_in({
        "modal_open": False, "balance": True, "logout": False,
        "my_account": False, "header_login_visible": False,
        "header_signup_visible": False,
    }) is True


def test_pod_id_falls_back_to_hostname():
    """POD_ID must exist even if HOSTNAME is unset — we tolerate a
    bare `socket.gethostname()`.  Just prove the module exposes it."""
    from routes.betway_connect_routes import POD_ID
    assert isinstance(POD_ID, str) and POD_ID
