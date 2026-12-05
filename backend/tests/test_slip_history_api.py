"""2026-12-II — Slip History API regression.

Verifies:
  * ``GET /api/betway/parlays`` honours ``status`` / ``stage`` /
    ``before`` / ``limit`` filters, is user-scoped, and never
    includes ``screenshot_b64``.
  * ``GET /api/betway/parlays/{bet_id}/legs`` returns 404 for
    another user's slip and enriches each leg with ``kickoff_utc``
    + ``started`` from ``db.matches``.
  * ``GET /api/autopilot/parlay/{slip_id}/legs`` does the same for
    Autopilot slips.
  * Specifically covers a **failed 16-leg slip** where every leg
    is a Betway-ineligible lower-tier league (the production
    failure mode this feature was built for).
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


def _mk_leg(i: int, *, started: bool = False, failure: str | None = None):
    now = datetime.now(timezone.utc)
    ko = (now - timedelta(minutes=30)
           if started else now + timedelta(hours=4))
    leg = {
        "match_id": f"match-{i:02d}",
        "fixture_id": 100000 + i,
        "home_team": f"Home{i}",
        "away_team": f"Away{i}",
        "league": "Lower Tier League",
        "country": "Nowhereistan",
        "market_label": "1X2 Match Result",
        "pick": "Home",
        "odds": 1.90,
        "confidence": 65.0 + i,
        "kickoff_utc": ko.isoformat(),
    }
    if failure:
        leg["failure_reason"] = failure
    return leg


async def _seed_failed_16_leg_slip(db, user_id: str):
    """A realistic production failure: 16-leg accumulator where
    Betway refused every pick (lower-tier leagues not on the
    Canadian menu).  Stage = no_selections, status = failed."""
    legs = [_mk_leg(i) for i in range(1, 17)]   # 16 legs
    await db.betway_bets.insert_one({
        "id": "slip-failed-16",
        "user_id": user_id,
        "status": "failed",
        "stage": "no_selections",
        "message": "None of your 16 picks are on Betway for this region.",
        "stake": 5.0,
        "created_at": (datetime.now(timezone.utc) - timedelta(hours=2)).isoformat(),
        "placed_at": None,
        "placed_selections": legs,
        "screenshot_b64": "data:image/png;base64,FAKE_PAYLOAD_SHOULD_NEVER_LEAK",
        "slip_odds": {"combined_decimal": None},
    })
    # Match docs for the first half — the rest are intentionally
    # missing so we exercise the "match not in db" fallback.
    for i in range(1, 9):
        await db.matches.insert_one({
            "id": f"match-{i:02d}",
            "fixture_id": 100000 + i,
            "kickoff_utc": legs[i - 1]["kickoff_utc"],
            "date": legs[i - 1]["kickoff_utc"],
            "status": "NS",
        })


async def _call_route(route_fn, *args, **kwargs):
    """Invoke a FastAPI route function directly (Depends resolved
    by the caller) to keep the test independent of the full ASGI
    harness."""
    res = await route_fn(*args, **kwargs)
    return res


@_skip_no_mock
def test_list_parlays_user_scoped_and_filtered():
    async def _main():
        from routes.betway_routes import build_betway_router
        from fastapi import APIRouter
        # Grab the route handlers out of the router.  We don't call
        # the real factory (needs playwright etc.); the handlers are
        # defined as closures over db + user so we hit them by
        # reading them off the APIRouter.
        db = AsyncMongoMockClient().test_db
        # Build the router using the real factory — it just binds
        # closures, no browser init happens at import time.
        router = build_betway_router(db)
        # Find the two routes we need.
        route_list = next(r for r in router.routes
                            if r.path.endswith("/parlays")
                            and "GET" in r.methods)
        route_legs = next(r for r in router.routes
                            if r.path.endswith("/parlays/{bet_id}/legs"))
        await _seed_failed_16_leg_slip(db, user_id="user-A")
        # Different user has one placed slip that MUST NOT leak.
        await db.betway_bets.insert_one({
            "id": "slip-userB-placed",
            "user_id": "user-B",
            "status": "placed",
            "stage": "placed",
            "stake": 10.0,
            "created_at": datetime.now(timezone.utc).isoformat(),
            "placed_selections": [_mk_leg(50)],
            "screenshot_b64": "LEAK_MARKER",
        })

        # Default: user-A sees exactly 1 (their failed 16-leg slip).
        out = await route_list.endpoint(user={"id": "user-A"}, limit=20)
        assert len(out["bets"]) == 1
        assert out["bets"][0]["id"] == "slip-failed-16"
        # screenshot_b64 must never be in the response.
        assert "screenshot_b64" not in out["bets"][0]

        # status=failed includes failed/error/slip_verify_failed/slip_build_failed
        out_f = await route_list.endpoint(
            user={"id": "user-A"}, limit=20, status="failed",
        )
        assert len(out_f["bets"]) == 1

        # status=placed must NOT see user-B's slip (user-scoping).
        out_p = await route_list.endpoint(
            user={"id": "user-A"}, limit=20, status="placed",
        )
        assert out_p["bets"] == []

        # stage filter narrows further.
        out_s = await route_list.endpoint(
            user={"id": "user-A"}, limit=20, stage="no_selections",
        )
        assert len(out_s["bets"]) == 1

        # ``before`` cursor filter.
        future_iso = (datetime.now(timezone.utc)
                        + timedelta(days=30)).isoformat()
        past_iso = (datetime.now(timezone.utc)
                      - timedelta(days=30)).isoformat()
        out_b_future = await route_list.endpoint(
            user={"id": "user-A"}, limit=20, before=future_iso,
        )
        assert len(out_b_future["bets"]) == 1
        out_b_past = await route_list.endpoint(
            user={"id": "user-A"}, limit=20, before=past_iso,
        )
        assert out_b_past["bets"] == []

        # limit cap at 100 (no crash on huge values).
        out_cap = await route_list.endpoint(
            user={"id": "user-A"}, limit=99999,
        )
        assert len(out_cap["bets"]) == 1

        # ── /parlays/{bet_id}/legs ─────────────────────────────
        legs_out = await route_legs.endpoint(
            bet_id="slip-failed-16",
            user={"id": "user-A"},
        )
        assert legs_out["id"] == "slip-failed-16"
        assert legs_out["status"] == "failed"
        assert len(legs_out["legs"]) == 16

        # First 8 legs → matched in db, kickoff enriched.
        for leg in legs_out["legs"][:8]:
            assert leg["kickoff_utc"]
            assert leg["started"] is False
            assert leg["match_status"] == "NS"
        # Last 8 → fall back to the leg's own kickoff_utc, started
        # inferred strictly from kickoff > now.
        for leg in legs_out["legs"][8:]:
            assert leg["kickoff_utc"]
            assert leg["started"] is False

        # Cross-user access must be 404, not leak.
        from fastapi import HTTPException
        try:
            await route_legs.endpoint(
                bet_id="slip-userB-placed",
                user={"id": "user-A"},
            )
            assert False, "must have raised 404"
        except HTTPException as e:
            assert e.status_code == 404

    _run(_main())


@_skip_no_mock
def test_autopilot_parlay_legs_endpoint():
    """Autopilot legs endpoint enriches kickoff + started, honours
    user-scoping, and falls back from ``kickoff_utc`` to
    ``matches.kickoff_utc`` to ``matches.date``."""
    async def _main():
        from routes.autopilot_routes import build_autopilot_router
        db = AsyncMongoMockClient().test_db
        router = build_autopilot_router(db)
        route_legs = next(r for r in router.routes
                            if r.path.endswith("/parlay/{slip_id}/legs"))

        now = datetime.now(timezone.utc)
        kicked_off = (now - timedelta(minutes=10)).isoformat()
        upcoming = (now + timedelta(hours=3)).isoformat()

        await db.auto_parlay_slips.insert_one({
            "id": "ap-slip-1", "user_id": "user-A",
            "state": "placed", "stage": "placed",
            "stake": 2.0,
            "placed_at": now.isoformat(),
            "created_at": now.isoformat(),
            "legs": [
                {"match_id": "mid-live", "home_team": "A",
                 "away_team": "B", "league": "EPL",
                 "country": "England", "market_label": "1X2 Match Result",
                 "pick": "Home", "odds": 1.9,
                 "quantum_confidence": 72.0},   # no 'confidence' → fallback
                {"match_id": "mid-upcoming", "home_team": "C",
                 "away_team": "D", "league": "La Liga",
                 "country": "Spain", "market_label": "1X2 Match Result",
                 "pick": "Away", "odds": 2.4,
                 "confidence": 68.0,
                 "kickoff_utc": upcoming},
            ],
        })
        # Companion matches
        await db.matches.insert_many([
            {"id": "mid-live", "kickoff_utc": kicked_off,
             "status": "1H", "fixture_id": 500001},
            {"id": "mid-upcoming", "kickoff_utc": upcoming,
             "status": "NS", "fixture_id": 500002},
        ])

        out = await route_legs.endpoint(
            slip_id="ap-slip-1", user={"id": "user-A"},
        )
        assert out["id"] == "ap-slip-1"
        assert out["source"] == "autopilot"
        assert len(out["legs"]) == 2

        live_leg, upc_leg = out["legs"]
        assert live_leg["started"] is True
        assert live_leg["match_status"] == "1H"
        assert live_leg["confidence"] == 72.0, (
            "confidence must fall back to quantum_confidence"
        )
        assert live_leg["fixture_id"] == 500001

        assert upc_leg["started"] is False
        assert upc_leg["match_status"] == "NS"
        assert upc_leg["confidence"] == 68.0

        # Cross-user slip = 404.
        from fastapi import HTTPException
        try:
            await route_legs.endpoint(
                slip_id="ap-slip-1", user={"id": "user-B"},
            )
            assert False
        except HTTPException as e:
            assert e.status_code == 404

    _run(_main())
