"""2026-12-II — Admin-only Autopilot slip explorer regression.

Verifies:
  * ``build_admin_dep`` gates every route — a non-admin receives 403.
  * An admin sees slips from multiple users joined with their email.
  * Summary totals and per-user tallies are correct.
  * Filters work: ``user`` (email substring), ``state``, ``min_legs``.
  * ``screenshot_b64`` is never returned.
  * The detail endpoint enriches legs with ``kickoff_utc`` + ``started``.
"""
from __future__ import annotations

import os
import pathlib
import sys
from datetime import datetime, timezone, timedelta

os.environ.setdefault("FERNET_KEY", "hcLrvIvJjGJNpbO9fRfu9mda-PtxsduDBpHWedmYhTQ=")

BACKEND = pathlib.Path(__file__).resolve().parents[1]
if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))

import asyncio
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


def _today_utc() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d")


async def _seed_users(db):
    """Two regular users + one admin."""
    await db.users.insert_many([
        {"id": "user-alice",  "email": "alice@example.com",
         "name": "Alice",   "is_admin": False},
        {"id": "user-bob",    "email": "bob@example.com",
         "name": "Bob",     "is_admin": False},
        {"id": "user-admin",  "email": "admin@example.com",
         "name": "Admin",   "is_admin": True},
    ])


async def _seed_slips(db):
    """Alice has 3 slips today (2 placed, 1 failed 16-leg).
    Bob has 1 placed slip today.  A stray slip lives in yesterday's
    bucket to prove the date filter actually trims.
    """
    now = datetime.now(timezone.utc)
    yesterday = now - timedelta(days=1)
    rows = [
        # Alice — placed 5-leg
        {"id": "slip-a1", "user_id": "user-alice",
         "state": "placed", "stage": "placed",
         "stake": 4.0,
         "slip_odds": {"combined_decimal": 12.5},
         "created_at": now.isoformat(),
         "placed_at": now.isoformat(),
         "legs": [{"match_id": f"m-a1-{i}", "pick": "Home", "odds": 1.8}
                   for i in range(5)]},
        # Alice — placed 3-leg
        {"id": "slip-a2", "user_id": "user-alice",
         "state": "placed", "stage": "placed",
         "stake": 2.0,
         "slip_odds": {"combined_decimal": 6.5},
         "created_at": (now - timedelta(minutes=30)).isoformat(),
         "legs": [{"match_id": f"m-a2-{i}", "pick": "Away", "odds": 1.9}
                   for i in range(3)]},
        # Alice — failed 16-leg
        {"id": "slip-a3-failed-16", "user_id": "user-alice",
         "state": "failed", "stage": "no_selections",
         "message": "none of your 16 picks are on Betway",
         "stake": 5.0,
         "created_at": (now - timedelta(hours=1)).isoformat(),
         "screenshot_b64": "LEAK_MARKER_MUST_NOT_SHOW",
         "legs": [{"match_id": f"m-a3-{i}", "pick": "Home", "odds": 1.9,
                    "home_team": f"H{i}", "away_team": f"A{i}",
                    "league": "Lower", "country": "X",
                    "market_label": "1X2 Match Result",
                    "kickoff_utc": (now + timedelta(hours=4)).isoformat(),
                    "confidence": 60 + i,
                    "failure_reason": "not_on_betway"}
                    for i in range(16)]},
        # Bob — placed 4-leg
        {"id": "slip-b1", "user_id": "user-bob",
         "state": "placed", "stage": "placed",
         "stake": 3.0,
         "slip_odds": {"combined_decimal": 7.2},
         "created_at": (now - timedelta(minutes=15)).isoformat(),
         "legs": [{"match_id": f"m-b1-{i}", "pick": "Home", "odds": 1.7}
                   for i in range(4)]},
        # Yesterday — must NOT appear in today's bucket.
        {"id": "slip-y", "user_id": "user-alice",
         "state": "placed", "stage": "placed",
         "stake": 1.0,
         "created_at": yesterday.isoformat(),
         "legs": [{"match_id": "m-y"}]},
    ]
    await db.auto_parlay_slips.insert_many(rows)


def _find_route(router, path_suffix: str):
    return next(r for r in router.routes if r.path.endswith(path_suffix))


@_skip_no_mock
def test_non_admin_receives_403():
    async def _main():
        from routes.admin_autopilot_slips_routes import (
            build_admin_autopilot_slips_router,
        )
        from fastapi import HTTPException
        from auth import build_admin_dep

        db = AsyncMongoMockClient().test_db
        await _seed_users(db)
        await _seed_slips(db)

        router = build_admin_autopilot_slips_router(db)
        route_list = _find_route(router, "/slips")

        require_admin = build_admin_dep(db)

        # Non-admin → 403.
        non_admin = {"id": "user-alice", "email": "alice@example.com",
                      "is_admin": False}
        try:
            await require_admin(user=non_admin)
            assert False, "non-admin must be rejected"
        except HTTPException as e:
            assert e.status_code == 403

        # Admin passes the dep.
        admin = {"id": "user-admin", "email": "admin@example.com",
                  "is_admin": True}
        passed = await require_admin(user=admin)
        assert passed["id"] == "user-admin"

        # Route endpoint runs when invoked with the admin dep resolved.
        out = await route_list.endpoint(
            date=_today_utc(),
            user=None, state=None, stage=None,
            min_legs=0, limit=50, cursor=None,
            _admin=admin,
        )
        assert out["summary"]["total"] == 4   # today-only

    _run(_main())


@_skip_no_mock
def test_admin_sees_slips_from_two_users():
    async def _main():
        from routes.admin_autopilot_slips_routes import (
            build_admin_autopilot_slips_router,
        )

        db = AsyncMongoMockClient().test_db
        await _seed_users(db)
        await _seed_slips(db)
        router = build_admin_autopilot_slips_router(db)
        route_list = _find_route(router, "/slips")
        route_detail = _find_route(router, "/slips/{slip_id}")

        admin = {"id": "user-admin", "email": "admin@example.com",
                  "is_admin": True}

        # Default (today UTC) — Alice's 3 + Bob's 1 = 4 total,
        # yesterday's slip must be excluded.
        out = await route_list.endpoint(
            date=None,                 # default → today
            user=None, state=None, stage=None,
            min_legs=0, limit=50, cursor=None,
            _admin=admin,
        )
        assert out["summary"]["total"] == 4
        assert out["summary"]["placed"] == 3
        assert out["summary"]["failed"] == 1

        # Two distinct users in by_user.
        users_in_summary = {b["user_id"] for b in out["summary"]["by_user"]}
        assert users_in_summary == {"user-alice", "user-bob"}

        # Email join present on every row.
        assert all(s.get("user_email") for s in out["slips"])

        # screenshot_b64 never leaks.
        for s in out["slips"]:
            assert "screenshot_b64" not in s
        for b in out["summary"]["by_user"]:
            assert "screenshot_b64" not in b

        # Filter: user substring.
        out_alice = await route_list.endpoint(
            date=None, user="alice", state=None, stage=None,
            min_legs=0, limit=50, cursor=None, _admin=admin,
        )
        assert {s["user_id"] for s in out_alice["slips"]} == {"user-alice"}
        assert out_alice["summary"]["total"] == 3

        # Filter: state=failed → the 16-leg slip.
        out_failed = await route_list.endpoint(
            date=None, user=None, state="failed", stage=None,
            min_legs=0, limit=50, cursor=None, _admin=admin,
        )
        assert len(out_failed["slips"]) == 1
        assert out_failed["slips"][0]["id"] == "slip-a3-failed-16"
        assert out_failed["slips"][0]["legs_count"] == 16

        # Filter: min_legs=10 → only the 16-leg one.
        out_big = await route_list.endpoint(
            date=None, user=None, state=None, stage=None,
            min_legs=10, limit=50, cursor=None, _admin=admin,
        )
        assert [s["id"] for s in out_big["slips"]] == ["slip-a3-failed-16"]

        # Detail endpoint — returns the full leg list and the
        # joined user, and screenshot_b64 is scrubbed.
        detail = await route_detail.endpoint(
            slip_id="slip-a3-failed-16", _admin=admin,
        )
        assert detail["id"] == "slip-a3-failed-16"
        assert detail["user"]["email"] == "alice@example.com"
        assert len(detail["legs"]) == 16
        assert "screenshot_b64" not in detail
        # Legs carry kickoff + started flag computed fresh.
        for lg in detail["legs"]:
            assert "started" in lg
            assert lg["started"] is False   # all 4h in the future
            assert lg["failure_reason"] == "not_on_betway"

        # 404 on an unknown slip.
        from fastapi import HTTPException
        try:
            await route_detail.endpoint(
                slip_id="nope", _admin=admin,
            )
            assert False
        except HTTPException as e:
            assert e.status_code == 404

    _run(_main())
