"""Iter 248 — X5 Rollover (DC + HT) routes.

Mounted at ``/api/x5-rollover/*``.  All endpoints are JWT-protected
and scoped to the caller's ``user_id`` (never touches another user's
cycle).  The scheduler lives in ``x5_rollover_scheduler.py``.
"""
from __future__ import annotations

import logging
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, Body, Depends, HTTPException, Query
from pydantic import BaseModel, Field

from auth import build_auth_deps
from x5_rollover_engine import (
    CONFIG_COL,
    CYCLES_COL,
    DAYS_COL,
    default_config,
    today_utc_str,
)

logger = logging.getLogger(__name__)


def _iso_now() -> str:
    return datetime.now(timezone.utc).isoformat()


class X5ConfigIn(BaseModel):
    starting_stake: Optional[float] = Field(default=None, gt=0, le=10_000)
    max_stake: Optional[float] = Field(default=None, gt=0, le=100_000)
    kickoff_lead_min: Optional[int] = Field(default=None, ge=0, le=240)
    min_combined_odds: Optional[float] = Field(default=None, ge=1.01, le=100.0)
    max_combined_odds: Optional[float] = Field(default=None, ge=1.01, le=100.0)
    max_legs: Optional[int] = Field(default=None, ge=2, le=5)
    min_legs: Optional[int] = Field(default=None, ge=2, le=5)
    # 2026-10-23 — Daily run clock + retry window
    daily_run_time: Optional[str] = Field(
        default=None, pattern=r"^([01]\d|2[0-3]):[0-5]\d$",
        description="HH:MM in daily_run_timezone (24h)",
    )
    daily_run_timezone: Optional[str] = Field(
        default=None, min_length=3, max_length=48,
        description="IANA tz, e.g. America/Toronto",
    )
    retry_interval_min: Optional[int] = Field(default=None, ge=1, le=120)
    cutoff_before_last_kickoff_min: Optional[int] = Field(default=None, ge=0, le=360)


class X5ToggleIn(BaseModel):
    enabled: bool


def build_x5_rollover_router(db) -> APIRouter:
    router = APIRouter(prefix="/x5-rollover", tags=["x5-rollover"])
    get_current_user = build_auth_deps(db)

    def _uid(user) -> str:
        return user["id"] if isinstance(user, dict) else user.id

    async def _load_cfg(user_id: str) -> Dict[str, Any]:
        doc = await db[CONFIG_COL].find_one({"user_id": user_id}, {"_id": 0})
        if not doc:
            return default_config(user_id)
        return doc

    @router.get("/config")
    async def get_config(user=Depends(get_current_user)):
        return await _load_cfg(_uid(user))

    @router.post("/config")
    async def update_config(payload: X5ConfigIn, user=Depends(get_current_user)):
        user_id = _uid(user)
        cur = await _load_cfg(user_id)
        for k, v in payload.model_dump(exclude_unset=True).items():
            if v is not None:
                cur[k] = v
        if cur.get("min_combined_odds", 0) >= cur.get("max_combined_odds", 0):
            raise HTTPException(400, "min_combined_odds must be < max_combined_odds")
        if cur.get("min_legs", 2) > cur.get("max_legs", 5):
            raise HTTPException(400, "min_legs must be ≤ max_legs")
        if cur.get("starting_stake", 0) > cur.get("max_stake", 0):
            raise HTTPException(400, "starting_stake must be ≤ max_stake")
        cur["user_id"] = user_id
        cur["updated_at"] = _iso_now()
        await db[CONFIG_COL].update_one(
            {"user_id": user_id}, {"$set": cur}, upsert=True,
        )
        cur.pop("_id", None)
        return cur

    @router.post("/cycle/start")
    async def start_cycle(user=Depends(get_current_user)):
        """Start a fresh active cycle at ``starting_stake``.  Ends any
        currently-active cycle first (user is explicitly resetting)."""
        user_id = _uid(user)
        cfg = await _load_cfg(user_id)
        starting_stake = float(cfg.get("starting_stake") or 10.0)
        # Close any still-active cycle
        await db[CYCLES_COL].update_many(
            {"user_id": user_id, "status": "active"},
            {"$set": {"status": "ended",
                      "ended_at": _iso_now(),
                      "ended_reason": "user_restart"}},
        )
        from x5_rollover_scheduler import _get_or_create_active_cycle  # type: ignore
        cycle = await _get_or_create_active_cycle(db, user_id, starting_stake)
        await db[CONFIG_COL].update_one(
            {"user_id": user_id},
            {"$set": {"enabled": True,
                      "current_cycle_id": cycle["cycle_id"],
                      "current_stake": starting_stake,
                      "updated_at": _iso_now()}},
            upsert=True,
        )
        return {"ok": True, "cycle": cycle}

    @router.post("/cycle/stop")
    async def stop_cycle(user=Depends(get_current_user)):
        """Flip ``enabled`` OFF and mark the active cycle as ended by
        the user.  Any already-placed day keeps settling normally."""
        user_id = _uid(user)
        await db[CYCLES_COL].update_many(
            {"user_id": user_id, "status": "active"},
            {"$set": {"status": "ended",
                      "ended_at": _iso_now(),
                      "ended_reason": "user_stop"}},
        )
        await db[CONFIG_COL].update_one(
            {"user_id": user_id},
            {"$set": {"enabled": False,
                      "current_cycle_id": None,
                      "updated_at": _iso_now()}},
            upsert=True,
        )
        return {"ok": True}

    @router.post("/enable")
    async def toggle_enable(payload: X5ToggleIn, user=Depends(get_current_user)):
        """Pause / resume without ending the cycle (unlike /cycle/stop)."""
        user_id = _uid(user)
        await db[CONFIG_COL].update_one(
            {"user_id": user_id},
            {"$set": {"enabled": bool(payload.enabled),
                      "updated_at": _iso_now()}},
            upsert=True,
        )
        return await _load_cfg(user_id)

    @router.get("/status")
    async def status(user=Depends(get_current_user)):
        """Current config, active cycle, today's day doc, recent days."""
        user_id = _uid(user)
        cfg = await _load_cfg(user_id)
        cycle = await db[CYCLES_COL].find_one(
            {"user_id": user_id, "status": "active"}, {"_id": 0},
        )
        today = today_utc_str()
        today_doc = None
        if cycle:
            today_doc = await db[DAYS_COL].find_one(
                {"user_id": user_id, "cycle_id": cycle["cycle_id"], "date": today},
                {"_id": 0},
            )
        # Recent 20 days across any cycle
        recent: List[Dict[str, Any]] = []
        async for d in db[DAYS_COL].find(
            {"user_id": user_id}, {"_id": 0},
        ).sort("date", -1).limit(20):
            recent.append(d)
        return {
            "config": cfg,
            "cycle": cycle,
            "today": today,
            "today_day": today_doc,
            "recent_days": recent,
        }

    @router.post("/dry-run")
    async def dry_run(user=Depends(get_current_user)):
        """Build the plan the scheduler would execute RIGHT NOW without
        logging in to Betway.  Safe to click repeatedly."""
        from x5_rollover_scheduler import run_x5_day  # type: ignore
        user_id = _uid(user)
        env = await run_x5_day(db, user_id, trigger="manual_dry", dry_run=True)
        return env

    @router.post("/tick")
    async def manual_tick(user=Depends(get_current_user)):
        """Manually fire today's X5 rollover slip (ignores the once-per-
        day gate only if today isn't already placed/settled)."""
        from x5_rollover_scheduler import run_x5_day  # type: ignore
        user_id = _uid(user)
        env = await run_x5_day(db, user_id, trigger="manual_tick", dry_run=False)
        return env

    @router.get("/days")
    async def list_days(limit: int = Query(60, ge=1, le=500),
                        user=Depends(get_current_user)):
        user_id = _uid(user)
        out: List[Dict[str, Any]] = []
        async for d in db[DAYS_COL].find(
            {"user_id": user_id}, {"_id": 0},
        ).sort("date", -1).limit(limit):
            out.append(d)
        return {"items": out, "count": len(out)}

    @router.get("/cycles")
    async def list_cycles(limit: int = Query(20, ge=1, le=200),
                          user=Depends(get_current_user)):
        user_id = _uid(user)
        out: List[Dict[str, Any]] = []
        async for c in db[CYCLES_COL].find(
            {"user_id": user_id}, {"_id": 0},
        ).sort("started_at", -1).limit(limit):
            out.append(c)
        return {"items": out, "count": len(out)}

    return router
