"""
Iter 204b — Goal Timing & Quarter Analysis routes.

Mounted at ``/api/goal-timing/*``.  Mirrors the Asian Handicap engine's
shape so the UI can re-use the dashboard / inline-card structure.

Endpoints
---------

* POST ``/goal-timing/analyze``     — analyse a fixture from λ + styles.
* POST ``/goal-timing/bet``         — record a value bet for tracking.
* GET  ``/goal-timing/bets``        — list user's open bets.
* POST ``/goal-timing/settle/{id}`` — settle a bet from HT + FT scores
                                       (+ optional goal_events list).
* GET  ``/goal-timing/performance`` — hit rate / ROI / CLV / by-league
                                       / by-tier / by-market rollups.
* GET  ``/goal-timing/calibration`` — fair-probability bucket vs hit
                                       rate.
* GET  ``/goal-timing/today``       — top value bets across today's
                                       compiled predictions.
* GET  ``/goal-timing/health``      — engine probe.

Tracking is persisted to ``goal_timing_history`` (and ``goal_timing_open``
for in-flight bets) so it doesn't pollute Coach / AH ledgers.
"""
from __future__ import annotations

import logging
import uuid
from datetime import datetime, timezone, timedelta
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field

from goal_timing_engine import (
    GoalTimingEngine, STYLE_WEIGHT_OVERRIDES, settle_goal_timing_bet,
)

logger = logging.getLogger(__name__)

GT_HISTORY_COL = "goal_timing_history"
GT_OPEN_COL = "goal_timing_open"


# ── Pydantic ───────────────────────────────────────────────────────────

class _MarketOdds(BaseModel):
    odds: float = Field(gt=1.0)


class AnalyzeIn(BaseModel):
    home_team: str
    away_team: str
    league: str
    lambda_home: float = Field(gt=0.0, le=6.0)
    lambda_away: float = Field(gt=0.0, le=6.0)
    home_style: str = "balanced"
    away_style: str = "balanced"
    # Key format: "Market|Selection", e.g. "Over 1.5 HT|Over".
    market_lines: Optional[Dict[str, _MarketOdds]] = None
    mc_iterations: int = Field(default=50_000, ge=500, le=200_000)
    # Iter 208 — auto-fetch HT/SH O/U + BTTS odds from API-Sports when
    # fixture_id is supplied and market_lines is empty.
    fixture_id: Optional[int] = None


class RecordBetIn(BaseModel):
    fixture_id: Optional[int] = None
    home_team: str
    away_team: str
    league: str
    market: str
    selection: str
    market_odds: float = Field(gt=1.0)
    stake: float = Field(gt=0.0)
    fair_probability: float = Field(ge=0.0, le=1.0)
    edge_pct: float
    risk_tier: str
    confidence_pct: float
    expected_roi_pct: float
    notes: Optional[str] = None


class _GoalEvent(BaseModel):
    minute: int = Field(ge=0, le=130)
    team: str = Field(pattern="^(home|away)$")


class SettleIn(BaseModel):
    ht_goals_home: int = Field(ge=0)
    ht_goals_away: int = Field(ge=0)
    ft_goals_home: int = Field(ge=0)
    ft_goals_away: int = Field(ge=0)
    goal_events: List[_GoalEvent] = Field(default_factory=list)
    closing_market_odds: Optional[float] = None


# ── Helpers ────────────────────────────────────────────────────────────

def _now() -> datetime:
    return datetime.now(timezone.utc)


def _clv(open_odds: float, closing: Optional[float]) -> Optional[float]:
    if closing is None or closing <= 1.0:
        return None
    return round((open_odds / closing - 1.0) * 100.0, 3)


def _safe_market_lines(raw):
    if not raw:
        return None
    out: Dict[str, Dict[str, float]] = {}
    for k, v in raw.items():
        if isinstance(v, _MarketOdds):
            out[k] = {"odds": float(v.odds)}
        elif isinstance(v, dict):
            out[k] = {"odds": float(v.get("odds") or 0)}
    return out


# ── Router factory ─────────────────────────────────────────────────────

def build_goal_timing_router(db, get_current_user) -> APIRouter:
    router = APIRouter(prefix="/goal-timing", tags=["goal-timing"])

    @router.get("/health")
    async def health() -> Dict[str, Any]:
        return {
            "ok": True, "engine_version": "goal-timing-v1.0.0",
            "supported_styles": list(STYLE_WEIGHT_OVERRIDES.keys()) + ["balanced"],
        }

    @router.post("/analyze")
    async def analyze(body: AnalyzeIn) -> Dict[str, Any]:
        # Iter 208 — auto-fetch goal-timing market odds from API-Sports
        # when fixture_id is provided and the caller didn't paste any.
        market_lines = _safe_market_lines(body.market_lines)
        odds_source = "manual" if market_lines else None
        if not market_lines and body.fixture_id:
            try:
                import os
                import asyncio as _aio
                from odds_fetcher import fetch_goal_timing_lines
                api_key = os.environ.get("RAPIDAPI_KEY")
                lines = await _aio.to_thread(fetch_goal_timing_lines, api_key, body.fixture_id) if api_key else None
                if lines:
                    market_lines = lines
                    odds_source = "api-sports"
            except Exception as e:
                import logging
                logging.getLogger(__name__).debug(f"Goal-timing auto-fetch failed: {e}")
        engine = GoalTimingEngine(mc_iterations=body.mc_iterations)
        result = engine.analyse(
            home_team=body.home_team, away_team=body.away_team,
            league=body.league, lambda_home=body.lambda_home,
            lambda_away=body.lambda_away,
            home_style=body.home_style, away_style=body.away_style,
            market_lines=market_lines,
        )
        payload = result.to_dict()
        payload["odds_source"] = odds_source
        return payload

    @router.post("/bet")
    async def record_bet(body: RecordBetIn,
                         user: Dict[str, Any] = Depends(get_current_user)
                         ) -> Dict[str, Any]:
        bet_id = str(uuid.uuid4())
        await db[GT_OPEN_COL].insert_one({
            "id": bet_id, "user_id": user["id"],
            "fixture_id": body.fixture_id,
            "home_team": body.home_team, "away_team": body.away_team,
            "league": body.league, "market": body.market,
            "selection": body.selection,
            "opening_market_odds": body.market_odds,
            "stake": body.stake,
            "fair_probability": body.fair_probability,
            "edge_pct": body.edge_pct,
            "risk_tier": body.risk_tier,
            "confidence_pct": body.confidence_pct,
            "expected_roi_pct": body.expected_roi_pct,
            "notes": body.notes,
            "status": "open",
            "placed_at": _now(), "created_at": _now(),
        })
        return {"ok": True, "id": bet_id}

    @router.get("/bets")
    async def list_open(
            user: Dict[str, Any] = Depends(get_current_user),
            limit: int = Query(50, ge=1, le=200)) -> Dict[str, Any]:
        cursor = db[GT_OPEN_COL].find(
            {"user_id": user["id"], "status": "open"},
            {"_id": 0}).sort("placed_at", -1).limit(limit)
        rows = [r async for r in cursor]
        return {"count": len(rows), "bets": rows}

    @router.post("/settle/{bet_id}")
    async def settle(bet_id: str, body: SettleIn,
                     user: Dict[str, Any] = Depends(get_current_user)
                     ) -> Dict[str, Any]:
        bet = await db[GT_OPEN_COL].find_one(
            {"id": bet_id, "user_id": user["id"]}, {"_id": 0})
        if not bet:
            raise HTTPException(status_code=404, detail="Bet not found.")
        try:
            outcome = settle_goal_timing_bet(
                market=bet["market"], selection=bet["selection"],
                goal_events=[g.model_dump() for g in body.goal_events],
                ht_goals_home=body.ht_goals_home, ht_goals_away=body.ht_goals_away,
                ft_goals_home=body.ft_goals_home, ft_goals_away=body.ft_goals_away,
            )
        except ValueError as e:
            raise HTTPException(status_code=400, detail=str(e))
        stake = float(bet["stake"])
        odds = float(bet["opening_market_odds"])
        if outcome == "won":
            payout = stake * odds
            pnl = payout - stake
        else:
            payout = 0.0
            pnl = -stake
        doc = {
            **bet,
            "ht_score": {"home": body.ht_goals_home, "away": body.ht_goals_away},
            "ft_score": {"home": body.ft_goals_home, "away": body.ft_goals_away},
            "goal_events": [g.model_dump() for g in body.goal_events],
            "outcome_status": outcome,
            "payout": round(payout, 2), "pnl": round(pnl, 2),
            "closing_market_odds": body.closing_market_odds,
            "clv_pct": _clv(odds, body.closing_market_odds),
            "status": "settled", "settled_at": _now(),
        }
        await db[GT_HISTORY_COL].update_one(
            {"id": bet_id}, {"$set": doc}, upsert=True)
        await db[GT_OPEN_COL].delete_one(
            {"id": bet_id, "user_id": user["id"]})
        return {"ok": True, "outcome": outcome,
                "pnl": doc["pnl"], "payout": doc["payout"],
                "clv_pct": doc["clv_pct"]}

    @router.get("/performance")
    async def performance(
            user: Dict[str, Any] = Depends(get_current_user),
            range_days: int = Query(default=0, ge=0, le=3650)) -> Dict[str, Any]:
        match: Dict[str, Any] = {"user_id": user["id"], "status": "settled"}
        if range_days:
            match["settled_at"] = {"$gte": _now() - timedelta(days=range_days)}
        rows = [r async for r in db[GT_HISTORY_COL].find(match, {"_id": 0})]
        total = len(rows)
        won = sum(1 for r in rows if r["outcome_status"] == "won")
        lost = total - won
        gross_stake = sum(float(r.get("stake", 0)) for r in rows)
        gross_pnl = sum(float(r.get("pnl", 0)) for r in rows)
        roi = (gross_pnl / gross_stake * 100.0) if gross_stake else 0.0
        clv_vals = [float(r["clv_pct"]) for r in rows if r.get("clv_pct") is not None]
        avg_clv = sum(clv_vals) / len(clv_vals) if clv_vals else None
        by_league = _rollup(rows, "league")
        by_tier = _rollup(rows, "risk_tier")
        by_market = _rollup(rows, "market")
        recent = sorted(rows, key=lambda r: r.get("settled_at") or 0, reverse=True)[:20]
        return {
            "summary": {
                "total_settled_bets": total, "won": won, "lost": lost,
                "hit_rate_pct": round(won / total * 100.0, 2) if total else 0.0,
                "gross_stake": round(gross_stake, 2),
                "gross_pnl": round(gross_pnl, 2),
                "roi_pct": round(roi, 2),
                "avg_clv_pct": round(avg_clv, 3) if avg_clv is not None else None,
            },
            "by_league": by_league,
            "by_tier": by_tier,
            "by_market": by_market,
            "recent": recent,
        }

    @router.get("/calibration")
    async def calibration(
            user: Dict[str, Any] = Depends(get_current_user)) -> Dict[str, Any]:
        rows = [r async for r in db[GT_HISTORY_COL].find(
            {"user_id": user["id"], "status": "settled"}, {"_id": 0})]
        bins: Dict[str, Dict[str, Any]] = {}
        for r in rows:
            p = float(r.get("fair_probability", 0)) * 100.0
            lower = int(p // 10) * 10
            label = f"{lower:02d}-{lower + 10:02d}"
            slot = bins.setdefault(label, {"bets": 0, "won": 0})
            slot["bets"] += 1
            if r["outcome_status"] == "won":
                slot["won"] += 1
        for label, slot in bins.items():
            slot["hit_rate_pct"] = round(slot["won"] / slot["bets"] * 100.0, 2) if slot["bets"] else 0.0
            slot["expected_pct"] = float(label.split("-")[0]) + 5.0
            slot["calibration_error_pct"] = round(slot["hit_rate_pct"] - slot["expected_pct"], 2)
        return {"bins": dict(sorted(bins.items()))}

    @router.get("/today")
    async def today(
            league: Optional[str] = None,
            min_edge: float = Query(default=3.0, ge=0.0, le=50.0),
            limit: int = Query(default=25, ge=1, le=100)) -> Dict[str, Any]:
        match: Dict[str, Any] = {
            "kickoff": {"$gte": _now().replace(hour=0, minute=0, second=0, microsecond=0)},
            "lambda_home": {"$exists": True},
            "lambda_away": {"$exists": True},
        }
        if league:
            match["league"] = league
        cursor = db["predictions"].find(match, {"_id": 0}).limit(limit * 4)
        engine = GoalTimingEngine(mc_iterations=2000)
        bets: List[Dict[str, Any]] = []
        async for fx in cursor:
            ml = fx.get("market_lines_goal_timing") or {}
            if not ml:
                continue
            try:
                a = engine.analyse(
                    home_team=fx.get("home_team", ""),
                    away_team=fx.get("away_team", ""),
                    league=fx.get("league", "") or "Unknown",
                    lambda_home=float(fx["lambda_home"]),
                    lambda_away=float(fx["lambda_away"]),
                    home_style=fx.get("home_style", "balanced"),
                    away_style=fx.get("away_style", "balanced"),
                    market_lines=_safe_market_lines(ml),
                )
            except Exception as e:
                logger.debug(f"GT today skip {fx.get('fixture_id')}: {e}")
                continue
            if a.best_timing_market and a.best_timing_market.get("edge_pct", 0) >= min_edge:
                bets.append({
                    "fixture_id": fx.get("fixture_id"),
                    "kickoff": fx.get("kickoff"),
                    "league": a.league,
                    "home_team": a.home_team,
                    "away_team": a.away_team,
                    "quarter_ranking": a.quarter_ranking,
                    "best_timing_market": a.best_timing_market,
                    "confidence_pct": a.confidence_pct,
                    "expected_roi_pct": a.expected_roi_pct,
                    "risk_tier": a.risk_tier,
                })
        bets.sort(key=lambda b: b["best_timing_market"]["edge_pct"] * (b["confidence_pct"] / 100), reverse=True)
        return {"count": len(bets[:limit]), "bets": bets[:limit]}

    # ── Iter 204d — Daily 25 + week strip + week pre-compile ───────────
    @router.get("/daily")
    async def daily_slate(date: Optional[str] = None,
                          force: bool = Query(default=False)) -> Dict[str, Any]:
        from markets_value_compiler import get_goal_timing_daily
        return await get_goal_timing_daily(db, date, force=force)

    @router.get("/day/{date_str}")
    async def daily_slate_for(date_str: str,
                              force: bool = Query(default=False)) -> Dict[str, Any]:
        from markets_value_compiler import get_goal_timing_daily
        return await get_goal_timing_daily(db, date_str, force=force)

    @router.get("/week")
    async def week_strip(days: int = Query(default=7, ge=1, le=14)) -> Dict[str, Any]:
        from markets_value_compiler import get_goal_timing_week
        return await get_goal_timing_week(db, days)

    @router.post("/admin/precompile-week")
    async def admin_precompile_week(
            days: int = Query(default=7, ge=1, le=14),
            user: Dict[str, Any] = Depends(get_current_user)) -> Dict[str, Any]:
        from markets_value_compiler import compile_goal_timing_daily
        from datetime import date as _date, timedelta
        today = _date.today()
        compiled = []
        for delta in range(days):
            d = (today + timedelta(days=delta)).isoformat()
            doc = await compile_goal_timing_daily(db, d)
            compiled.append({"date": d, "n_picks": doc.get("n_picks", 0)})
        return {"days": days, "compiled": compiled}

    # ── Iter 204e — Hit tracking + accuracy ────────────────────────────
    @router.get("/accuracy")
    async def accuracy(days: int = Query(default=0, ge=0, le=3650)) -> Dict[str, Any]:
        from markets_value_compiler import get_goal_timing_accuracy
        return await get_goal_timing_accuracy(db, days=days)

    @router.post("/admin/settle")
    async def admin_settle(
            date: Optional[str] = Query(default=None),
            lookback_days: int = Query(default=2, ge=1, le=30),
            user: Dict[str, Any] = Depends(get_current_user)) -> Dict[str, Any]:
        from markets_value_compiler import settle_goal_timing_slate_for_date
        from datetime import date as _date, timedelta
        targets: List[str] = [date] if date else [
            (_date.today() - timedelta(days=i)).isoformat()
            for i in range(lookback_days + 1)
        ]
        out: Dict[str, Any] = {}
        for d in targets:
            try:
                out[d] = await settle_goal_timing_slate_for_date(db, d)
            except Exception as e:
                out[d] = {"updated": False, "error": str(e)[:200]}
        return {"results": out}

    return router


def _rollup(rows: List[Dict[str, Any]], key: str) -> Dict[str, Dict[str, Any]]:
    out: Dict[str, Dict[str, Any]] = {}
    for r in rows:
        k = r.get(key, "Unknown") or "Unknown"
        slot = out.setdefault(k, {"bets": 0, "won": 0, "pnl": 0.0, "stake": 0.0})
        slot["bets"] += 1
        if r["outcome_status"] == "won":
            slot["won"] += 1
        slot["pnl"] += float(r.get("pnl", 0))
        slot["stake"] += float(r.get("stake", 0))
    for k, s in out.items():
        s["roi_pct"] = (s["pnl"] / s["stake"] * 100.0) if s["stake"] else 0.0
        s["hit_rate_pct"] = (s["won"] / s["bets"] * 100.0) if s["bets"] else 0.0
    return out

    out: Dict[str, Dict[str, Any]] = {}
    for r in rows:
        k = r.get(key, "Unknown") or "Unknown"
        slot = out.setdefault(k, {"bets": 0, "won": 0, "pnl": 0.0, "stake": 0.0})
        slot["bets"] += 1
        if r["outcome_status"] == "won":
            slot["won"] += 1
        slot["pnl"] += float(r.get("pnl", 0))
        slot["stake"] += float(r.get("stake", 0))
    for k, s in out.items():
        s["roi_pct"] = (s["pnl"] / s["stake"] * 100.0) if s["stake"] else 0.0
        s["hit_rate_pct"] = (s["won"] / s["bets"] * 100.0) if s["bets"] else 0.0
    return out
