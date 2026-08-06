"""
Progressive Daily Auto-Betting Strategy — API endpoints.

All routes are JWT-protected (build_auth_deps).

  GET    /api/strategy/config            — fetch user's config
  PUT    /api/strategy/config            — patch user's config
  POST   /api/strategy/preview           — dry-run today's parlay (no placement)
  POST   /api/strategy/execute           — manually trigger today's run now
  GET    /api/strategy/runs              — list recent strategy runs
  GET    /api/strategy/review            — last-7-days roll-up
"""
from __future__ import annotations

import logging
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, Body, Depends, HTTPException
from pydantic import BaseModel, Field

from auth import build_auth_deps
import progressive_strategy as ps

logger = logging.getLogger(__name__)


class StrategyConfigIn(BaseModel):
    enabled: Optional[bool] = None
    stake_mode: Optional[str] = Field(
        default=None, pattern="^(fixed|percent_balance|multiplier)$"
    )
    stake_value: Optional[float] = Field(default=None, ge=0, le=10000)
    max_daily_stake: Optional[float] = Field(default=None, gt=0, le=10000)
    min_confidence: Optional[float] = Field(default=None, ge=0, le=100)
    markets: Optional[List[str]] = None
    max_legs: Optional[int] = Field(default=None, ge=1, le=8)
    stop_loss_threshold: Optional[int] = Field(default=None, ge=0, le=20)
    auto_place: Optional[bool] = None


def build_strategy_router(db) -> APIRouter:
    router = APIRouter(prefix="/strategy", tags=["strategy"])
    get_current_user = build_auth_deps(db)

    @router.get("/config")
    async def get_config(user=Depends(get_current_user)) -> Dict[str, Any]:
        return await ps.get_user_config(db, user["id"])

    @router.put("/config")
    async def update_config(
        payload: StrategyConfigIn = Body(...),
        user=Depends(get_current_user),
    ) -> Dict[str, Any]:
        patch = payload.model_dump(exclude_none=True)
        if not patch:
            raise HTTPException(status_code=400, detail="No fields to update")
        return await ps.save_user_config(db, user["id"], patch)

    @router.post("/preview")
    async def preview_today(user=Depends(get_current_user)) -> Dict[str, Any]:
        # dry_run=True forces no placement even if auto_place=True
        return await ps.execute_strategy_for_user(db, user["id"], dry_run=True)

    @router.post("/execute")
    async def execute_now(user=Depends(get_current_user)) -> Dict[str, Any]:
        cfg = await ps.get_user_config(db, user["id"])
        if not cfg.get("enabled"):
            raise HTTPException(
                status_code=400,
                detail="Strategy disabled — flip 'enabled=true' in /strategy/config first",
            )
        return await ps.execute_strategy_for_user(db, user["id"], dry_run=False)

    @router.get("/runs")
    async def list_runs(
        limit: int = 20, user=Depends(get_current_user)
    ) -> Dict[str, Any]:
        limit = max(1, min(limit, 100))
        cur = db.progressive_strategy_runs.find(
            {"user_id": user["id"]}, {"_id": 0}
        ).sort("created_at", -1).limit(limit)
        return {"runs": [d async for d in cur]}

    @router.post("/settle")
    async def trigger_settler(
        user=Depends(get_current_user),
        lookback_days: int = 14,
    ) -> Dict[str, Any]:
        """Manually run the settler over recent placed bets — useful
        after a result trickles in and the user wants the ROI card
        refreshed without waiting for the 30-min cron tick."""
        from strategy_settler import settle_betway_and_strategy
        return await settle_betway_and_strategy(
            db, lookback_days=lookback_days, max_per_run=100,
        )

    @router.get("/review")
    async def weekly_review(user=Depends(get_current_user)) -> Dict[str, Any]:
        return await ps.weekly_review_for_user(db, user["id"])

    return router
