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
    # 2026-02 — "Pick from" source: "saved_list" (default) or "live_schedule"
    pick_from: Optional[str] = Field(
        default=None, pattern=r"^(saved_list|live_schedule)$",
    )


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
        from x5_rollover_scheduler import _user_now_and_date  # type: ignore
        user_id = _uid(user)
        cfg = await _load_cfg(user_id)
        cycle = await db[CYCLES_COL].find_one(
            {"user_id": user_id, "status": "active"}, {"_id": 0},
        )
        # Iter 94 (ticket #288530) — the scheduler records/looks up each
        # day under the user's configured LOCAL date (daily_run_timezone,
        # default America/Toronto), not UTC. Looking this up by UTC date
        # instead desyncs once local time crosses midnight UTC (e.g. 8pm
        # Toronto): today's placed/needs_review day goes "missing" here
        # even though it's correctly recorded, and a user re-checking
        # around then sees no record for "today" at all.
        _, _, today = _user_now_and_date(cfg)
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
        # Display-only enrichment: tag each leg + rollover day with
        # hit tracker fields (hit/miss/live/pending/void + live score).
        from parlay_tracker import enrich_slip, enrich_slips
        if today_doc:
            today_doc = await enrich_slip(db, today_doc)
        recent = await enrich_slips(db, recent)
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
        from x5_rollover_scheduler import run_x5_day, _user_now_and_date  # type: ignore
        user_id = _uid(user)
        cfg = await _load_cfg(user_id)
        # Iter 94 (ticket #288530) — without an explicit date_str this fell
        # back to today_utc_str() inside run_x5_day, which can be a
        # different calendar day than the scheduler's own Toronto-based
        # bookkeeping once local time crosses midnight UTC. Pass the same
        # local date the automated scheduler uses so manual and automatic
        # runs always agree on what "today" means.
        _, _, local_date = _user_now_and_date(cfg)
        env = await run_x5_day(db, user_id, trigger="manual_dry", dry_run=True, date_str=local_date)
        return env

    @router.post("/tick")
    async def manual_tick(user=Depends(get_current_user)):
        """Manually fire today's X5 rollover slip (ignores the once-per-
        day gate only if today isn't already placed/settled)."""
        from x5_rollover_scheduler import run_x5_day, _user_now_and_date  # type: ignore
        user_id = _uid(user)
        cfg = await _load_cfg(user_id)
        # Iter 94 (ticket #288530) — see dry_run() above: must agree with
        # the scheduler's Toronto-based "today", not the UTC fallback, or
        # a manual tick near midnight UTC can target a day the scheduler
        # already placed/needs-reviewed under its own (correct) local date
        # — producing a second real-money bet for what is still "today"
        # locally.
        _, _, local_date = _user_now_and_date(cfg)
        env = await run_x5_day(db, user_id, trigger="manual_tick", dry_run=False, date_str=local_date)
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

    @router.post("/days/{day_id}/resolve-review")
    async def resolve_review(day_id: str,
                             payload: Dict[str, Any] = Body(default={}),
                             user=Depends(get_current_user)):
        """Resolve a 'needs_review' X5 Rollover day.

        Body: {"outcome": "placed" | "not_placed"}
          - "placed":     mark the day placed so settlement runs normally.
          - "not_placed": mark the day skipped and clear scheduler caches
                          so X5 Rollover can retry the day.
        """
        outcome = (payload or {}).get("outcome", "").lower()
        if outcome not in ("placed", "not_placed"):
            raise HTTPException(400, "outcome must be 'placed' or 'not_placed'")
        user_id = _uid(user)
        doc = await db[DAYS_COL].find_one({
            "user_id": user_id, "day_id": day_id, "state": "needs_review",
        })
        if not doc:
            raise HTTPException(404, "Needs-review X5 day not found")
        if outcome == "not_placed":
            # Never free the day on the user's word alone - a second real
            # stake is the cost of being wrong.
            from betway_bet_check import verify_not_placed
            ok, why = await verify_not_placed(db, user_id, doc)
            if not ok:
                raise HTTPException(409, why)
        now = _iso_now()
        if outcome == "placed":
            update = {
                "state": "placed",
                "placed_at": doc.get("placed_at") or now,
                "message": "Confirmed placed by user from Needs review.",
                "user_review_outcome": "placed",
                "user_reviewed_at": now,
            }
        else:
            update = {
                "state": "skipped",
                "skip_reason": "user_marked_not_placed",
                "message": (
                    "User confirmed NOT placed from Needs review — day "
                    "freed; X5 Rollover can retry today."
                ),
                "user_review_outcome": "not_placed",
                "user_reviewed_at": now,
            }
        await db[DAYS_COL].update_one({"_id": doc["_id"]}, {"$set": update})
        if outcome == "not_placed":
            # Clear in-memory scheduler caches so the retry loop will fire
            # again today instead of short-circuiting on the terminal
            # "needs_review" cache.
            try:
                from x5_rollover_scheduler import (
                    _DAY_DONE as _DD, _LAST_ATTEMPT_AT as _LA,
                    _LAST_TICK_DAY as _LT,
                )
                _DD.pop(user_id, None)
                _LA.pop(user_id, None)
                _LT.pop(user_id, None)
            except Exception:
                pass
        return {"ok": True, "day_id": day_id, "state": update["state"]}

    return router
