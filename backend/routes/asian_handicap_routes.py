"""
Iter 204a — Asian Handicap Value Engine routes.

Mounted at ``/api/asian-handicap/*``.

Endpoints
---------

* ``POST /asian-handicap/analyze`` — analyse a single fixture.
* ``POST /asian-handicap/bet`` — record a recommended bet for tracking.
* ``GET  /asian-handicap/bets`` — list the current user's open bets.
* ``POST /asian-handicap/settle/{bet_id}`` — manually settle (or auto).
* ``GET  /asian-handicap/performance`` — hit rate / ROI / CLV / league.
* ``GET  /asian-handicap/calibration`` — confidence vs hit rate bins.
* ``GET  /asian-handicap/today`` — top value bets across today's fixtures.
* ``GET  /asian-handicap/health`` — engine probe.

Tracking lives in the ``ah_value_history`` collection so the existing
``betway_coach_history`` ledger isn't polluted with single-leg AH bets.
"""
from __future__ import annotations

import logging
import math
import uuid
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, Body, Depends, HTTPException, Query
from pydantic import BaseModel, Field

from asian_handicap_value_engine import (
    AsianHandicapValueEngine, AH_LINES, settle_ah_bet,
)

logger = logging.getLogger(__name__)

AH_HISTORY_COL = "ah_value_history"
AH_OPEN_COL = "ah_value_open"


# ── Pydantic models ─────────────────────────────────────────────────────

class _MarketLine(BaseModel):
    home_odds: float = Field(gt=1.0)
    away_odds: float = Field(gt=1.0)


class AnalyzeIn(BaseModel):
    home_team: str
    away_team: str
    league: str
    lambda_home: float = Field(gt=0.0, le=6.0)
    lambda_away: float = Field(gt=0.0, le=6.0)
    rho: float = Field(default=0.10, ge=0.0, le=0.6)
    market_lines: Optional[Dict[float, _MarketLine]] = None
    mc_iterations: int = Field(default=50_000, ge=500, le=200_000)
    # Iter 208 — when fixture_id is supplied and market_lines is empty,
    # the endpoint auto-fetches Asian Handicap odds from API-Sports
    # (BetsAPI fallback wired through `odds_fetcher.fetch_ah_lines*`).
    fixture_id: Optional[int] = None


class RecordBetIn(BaseModel):
    fixture_id: Optional[int] = None
    home_team: str
    away_team: str
    league: str
    line: float
    side: str = Field(pattern="^(home|away)$")
    market_odds: float = Field(gt=1.0)
    stake: float = Field(gt=0.0)
    cover_probability: float = Field(ge=0.0, le=1.0)
    edge_pct: float
    risk_tier: str
    confidence_pct: float
    expected_roi_pct: float
    notes: Optional[str] = None


class SettleIn(BaseModel):
    actual_home_goals: int = Field(ge=0)
    actual_away_goals: int = Field(ge=0)
    closing_market_odds: Optional[float] = None


# ── Helpers ─────────────────────────────────────────────────────────────

def _now() -> datetime:
    return datetime.now(timezone.utc)


def _compute_clv(opening_odds: float, closing_odds: Optional[float]) -> Optional[float]:
    """Closing Line Value (CLV).  Positive ⇒ we beat the closing line.
    Returns percentage."""
    if closing_odds is None or closing_odds <= 1.0:
        return None
    return (opening_odds / closing_odds - 1.0) * 100.0


def _safe_market_lines(raw: Optional[Dict]) -> Optional[Dict[float, Dict[str, float]]]:
    if not raw:
        return None
    out: Dict[float, Dict[str, float]] = {}
    for k, v in raw.items():
        try:
            line = float(k)
        except (TypeError, ValueError):
            continue
        if isinstance(v, _MarketLine):
            out[line] = {"home_odds": v.home_odds, "away_odds": v.away_odds}
        elif isinstance(v, dict):
            out[line] = {
                "home_odds": float(v.get("home_odds", 0)),
                "away_odds": float(v.get("away_odds", 0)),
            }
    return out


# ── Router factory ──────────────────────────────────────────────────────

def build_asian_handicap_router(db, get_current_user) -> APIRouter:
    router = APIRouter(prefix="/asian-handicap", tags=["asian-handicap"])

    @router.get("/health")
    async def health() -> Dict[str, Any]:
        return {"ok": True, "engine_version": "ah-value-v1.0.0",
                "supported_lines": list(AH_LINES)}

    @router.post("/analyze")
    async def analyze(body: AnalyzeIn) -> Dict[str, Any]:
        # Iter 208 — auto-fetch AH odds from API-Sports → BetsAPI when
        # the user didn't paste them manually.  Removes the "No market
        # odds supplied — cannot score edge." dead-end.
        market_lines = _safe_market_lines(body.market_lines)
        odds_source = "manual" if market_lines else None
        if not market_lines and body.fixture_id:
            try:
                import os
                import asyncio as _aio
                from odds_fetcher import fetch_ah_lines, fetch_ah_lines_betsapi
                api_key = os.environ.get("RAPIDAPI_KEY")
                lines = await _aio.to_thread(fetch_ah_lines, api_key, body.fixture_id) if api_key else None
                if lines:
                    odds_source = "api-sports"
                else:
                    lines = await _aio.to_thread(
                        fetch_ah_lines_betsapi, body.home_team, body.away_team,
                    )
                    if lines:
                        odds_source = "betsapi"
                market_lines = lines
            except Exception as e:
                # Never crash — engine still runs without odds (returns NO BET).
                import logging
                logging.getLogger(__name__).debug(f"AH auto-fetch failed: {e}")
        engine = AsianHandicapValueEngine(mc_iterations=body.mc_iterations,
                                          rng_seed=None)
        result = engine.analyse(
            home_team=body.home_team, away_team=body.away_team,
            league=body.league, lambda_home=body.lambda_home,
            lambda_away=body.lambda_away, rho=body.rho,
            market_lines=market_lines,
        )
        payload = result.to_dict()
        payload["odds_source"] = odds_source  # "api-sports" / "betsapi" / "manual" / None
        return payload

    @router.post("/bet")
    async def record_bet(body: RecordBetIn,
                         user: Dict[str, Any] = Depends(get_current_user)) -> Dict[str, Any]:
        bet_id = str(uuid.uuid4())
        doc = {
            "id": bet_id,
            "user_id": user["id"],
            "fixture_id": body.fixture_id,
            "home_team": body.home_team,
            "away_team": body.away_team,
            "league": body.league,
            "line": body.line,
            "side": body.side,
            "opening_market_odds": body.market_odds,
            "stake": body.stake,
            "cover_probability": body.cover_probability,
            "edge_pct": body.edge_pct,
            "risk_tier": body.risk_tier,
            "confidence_pct": body.confidence_pct,
            "expected_roi_pct": body.expected_roi_pct,
            "notes": body.notes,
            "status": "open",
            "placed_at": _now(),
            "created_at": _now(),
        }
        await db[AH_OPEN_COL].insert_one(doc)
        return {"ok": True, "id": bet_id}

    @router.get("/bets")
    async def list_open_bets(
            user: Dict[str, Any] = Depends(get_current_user),
            limit: int = Query(50, ge=1, le=200)) -> Dict[str, Any]:
        cursor = db[AH_OPEN_COL].find(
            {"user_id": user["id"], "status": "open"},
            {"_id": 0}).sort("placed_at", -1).limit(limit)
        rows = [r async for r in cursor]
        return {"count": len(rows), "bets": rows}

    @router.post("/settle/{bet_id}")
    async def settle_bet(bet_id: str, body: SettleIn,
                         user: Dict[str, Any] = Depends(get_current_user)) -> Dict[str, Any]:
        bet = await db[AH_OPEN_COL].find_one(
            {"id": bet_id, "user_id": user["id"]}, {"_id": 0})
        if not bet:
            raise HTTPException(status_code=404, detail="Bet not found.")
        outcome = settle_ah_bet(
            body.actual_home_goals, body.actual_away_goals,
            float(bet["line"]), bet["side"],
        )
        stake = float(bet["stake"])
        odds = float(bet["opening_market_odds"])
        # Calculate gross payout including stake refund + winning fraction.
        if outcome["status"] == "won":
            payout = stake * odds
            pnl = payout - stake
        elif outcome["status"] == "half_won":
            payout = stake * 0.5 * odds + stake * 0.5
            pnl = payout - stake
        elif outcome["status"] == "push":
            payout = stake
            pnl = 0.0
        elif outcome["status"] == "half_lost":
            payout = stake * 0.5
            pnl = -stake * 0.5
        else:  # lost
            payout = 0.0
            pnl = -stake
        clv = _compute_clv(odds, body.closing_market_odds)
        history_doc = {
            **bet,
            "actual_home_goals": body.actual_home_goals,
            "actual_away_goals": body.actual_away_goals,
            "outcome_status": outcome["status"],
            "payout": round(payout, 2),
            "pnl": round(pnl, 2),
            "closing_market_odds": body.closing_market_odds,
            "clv_pct": round(clv, 3) if clv is not None else None,
            "status": "settled",
            "settled_at": _now(),
        }
        await db[AH_HISTORY_COL].update_one(
            {"id": bet_id}, {"$set": history_doc}, upsert=True)
        await db[AH_OPEN_COL].delete_one({"id": bet_id, "user_id": user["id"]})
        return {"ok": True, "outcome": outcome["status"],
                "payout": history_doc["payout"], "pnl": history_doc["pnl"],
                "clv_pct": history_doc["clv_pct"]}

    @router.get("/performance")
    async def performance(
            user: Dict[str, Any] = Depends(get_current_user),
            range_days: int = Query(default=0, ge=0, le=3650,
                                    description="0 = lifetime")) -> Dict[str, Any]:
        match: Dict[str, Any] = {"user_id": user["id"], "status": "settled"}
        if range_days:
            since = _now()
            from datetime import timedelta
            match["settled_at"] = {"$gte": since - timedelta(days=range_days)}
        rows = [r async for r in db[AH_HISTORY_COL].find(match, {"_id": 0})]
        total_bets = len(rows)
        won = sum(1 for r in rows if r["outcome_status"] in ("won", "half_won"))
        lost = sum(1 for r in rows if r["outcome_status"] in ("lost", "half_lost"))
        push = sum(1 for r in rows if r["outcome_status"] == "push")
        gross_stake = sum(float(r.get("stake", 0)) for r in rows)
        gross_pnl = sum(float(r.get("pnl", 0)) for r in rows)
        roi_pct = (gross_pnl / gross_stake * 100.0) if gross_stake > 0 else 0.0
        clv_vals = [float(r["clv_pct"]) for r in rows if r.get("clv_pct") is not None]
        avg_clv = sum(clv_vals) / len(clv_vals) if clv_vals else None
        # Per-league rollup.
        by_league: Dict[str, Dict[str, Any]] = {}
        for r in rows:
            lg = r.get("league", "Unknown") or "Unknown"
            slot = by_league.setdefault(lg, {"bets": 0, "won": 0, "lost": 0, "pnl": 0.0, "stake": 0.0})
            slot["bets"] += 1
            slot["won"] += 1 if r["outcome_status"] in ("won", "half_won") else 0
            slot["lost"] += 1 if r["outcome_status"] in ("lost", "half_lost") else 0
            slot["pnl"] += float(r.get("pnl", 0))
            slot["stake"] += float(r.get("stake", 0))
        for lg, slot in by_league.items():
            slot["roi_pct"] = (slot["pnl"] / slot["stake"] * 100.0) if slot["stake"] > 0 else 0.0
            slot["hit_rate_pct"] = (slot["won"] / slot["bets"] * 100.0) if slot["bets"] else 0.0

        # Per-tier rollup.
        by_tier: Dict[str, Dict[str, Any]] = {}
        for r in rows:
            t = r.get("risk_tier", "C") or "C"
            slot = by_tier.setdefault(t, {"bets": 0, "won": 0, "pnl": 0.0, "stake": 0.0})
            slot["bets"] += 1
            slot["won"] += 1 if r["outcome_status"] in ("won", "half_won") else 0
            slot["pnl"] += float(r.get("pnl", 0))
            slot["stake"] += float(r.get("stake", 0))
        for t, slot in by_tier.items():
            slot["roi_pct"] = (slot["pnl"] / slot["stake"] * 100.0) if slot["stake"] > 0 else 0.0
            slot["hit_rate_pct"] = (slot["won"] / slot["bets"] * 100.0) if slot["bets"] else 0.0

        recent = sorted(rows, key=lambda r: r.get("settled_at") or 0, reverse=True)[:20]
        # Trim _id-style fields out of recent rows.
        return {
            "summary": {
                "total_settled_bets": total_bets,
                "won": won, "lost": lost, "push": push,
                "hit_rate_pct": round(won / total_bets * 100.0, 2) if total_bets else 0.0,
                "gross_stake": round(gross_stake, 2),
                "gross_pnl": round(gross_pnl, 2),
                "roi_pct": round(roi_pct, 2),
                "avg_clv_pct": round(avg_clv, 3) if avg_clv is not None else None,
            },
            "by_league": by_league,
            "by_tier": by_tier,
            "recent": recent,
        }

    @router.get("/calibration")
    async def calibration(
            user: Dict[str, Any] = Depends(get_current_user)) -> Dict[str, Any]:
        """Bin model confidence into 10-pct buckets and compare to actual
        hit rate.  A perfectly calibrated engine has hit_rate ≈ midpoint
        of each bucket."""
        rows = [r async for r in db[AH_HISTORY_COL].find(
            {"user_id": user["id"], "status": "settled"}, {"_id": 0})]
        bins: Dict[str, Dict[str, int]] = {}
        for r in rows:
            c = float(r.get("cover_probability", 0)) * 100.0
            lower = int(c // 10) * 10
            label = f"{lower:02d}-{lower + 10:02d}"
            slot = bins.setdefault(label, {"bets": 0, "won": 0})
            slot["bets"] += 1
            if r["outcome_status"] in ("won", "half_won"):
                slot["won"] += 1
        for label, slot in bins.items():
            slot["hit_rate_pct"] = round(slot["won"] / slot["bets"] * 100.0, 2) if slot["bets"] else 0.0
            slot["expected_pct"] = float(label.split("-")[0]) + 5.0
            slot["calibration_error_pct"] = round(slot["hit_rate_pct"] - slot["expected_pct"], 2)
        return {"bins": dict(sorted(bins.items()))}

    @router.get("/today")
    async def today_value_bets(
            league: Optional[str] = None,
            min_edge: float = Query(default=3.0, ge=0.0, le=50.0),
            limit: int = Query(default=25, ge=1, le=100)) -> Dict[str, Any]:
        """Top AH value bets across today's compiled predictions.

        Reads from the existing daily prediction stream (each match's
        Poisson rates are already computed by the compiler) and runs the
        AH value engine against any market-line snapshots stored on the
        prediction document.
        """
        match: Dict[str, Any] = {
            "kickoff": {"$gte": _now().replace(hour=0, minute=0, second=0, microsecond=0)},
        }
        if league:
            match["league"] = league
        # Best-effort — only compiled predictions with lambdas + odds.
        match["lambda_home"] = {"$exists": True}
        match["lambda_away"] = {"$exists": True}
        cursor = db["predictions"].find(match, {"_id": 0}).limit(limit * 4)
        engine = AsianHandicapValueEngine(mc_iterations=2000)
        bets: List[Dict[str, Any]] = []
        async for fx in cursor:
            ml = (fx.get("market_lines_ah") or {})
            if not ml:
                continue
            try:
                a = engine.analyse(
                    home_team=fx.get("home_team", ""),
                    away_team=fx.get("away_team", ""),
                    league=fx.get("league", "") or "Unknown",
                    lambda_home=float(fx["lambda_home"]),
                    lambda_away=float(fx["lambda_away"]),
                    rho=float(fx.get("rho", 0.10)),
                    market_lines=_safe_market_lines(ml),
                )
            except Exception as e:
                logger.debug(f"AH today skip {fx.get('fixture_id')}: {e}")
                continue
            if a.best_bet and a.best_bet["edge_pct"] >= min_edge:
                bets.append({
                    "fixture_id": fx.get("fixture_id"),
                    "kickoff": fx.get("kickoff"),
                    "league": a.league,
                    "home_team": a.home_team,
                    "away_team": a.away_team,
                    "lambda_home": a.lambda_home,
                    "lambda_away": a.lambda_away,
                    "expected_goal_difference": a.expected_goal_difference,
                    "most_likely_margin": a.most_likely_margin,
                    "fair_handicap_line": a.fair_handicap_line,
                    "best_bet": a.best_bet,
                    "confidence_pct": a.confidence_pct,
                    "expected_roi_pct": a.expected_roi_pct,
                    "risk_tier": a.risk_tier,
                })
        # Sort by edge × confidence (composite).
        bets.sort(key=lambda b: b["best_bet"]["edge_pct"] * (b["confidence_pct"] / 100), reverse=True)
        return {"count": len(bets[:limit]), "bets": bets[:limit]}

    # ── Iter 204d — Daily 25 + week strip + week pre-compile ───────────
    @router.get("/daily")
    async def daily_slate(date: Optional[str] = None,
                          force: bool = Query(default=False)) -> Dict[str, Any]:
        from markets_value_compiler import get_ah_daily
        return await get_ah_daily(db, date, force=force)

    @router.get("/day/{date_str}")
    async def daily_slate_for(date_str: str,
                              force: bool = Query(default=False)) -> Dict[str, Any]:
        from markets_value_compiler import get_ah_daily
        return await get_ah_daily(db, date_str, force=force)

    @router.get("/week")
    async def week_strip(days: int = Query(default=7, ge=1, le=14)) -> Dict[str, Any]:
        from markets_value_compiler import get_ah_week
        return await get_ah_week(db, days)

    @router.post("/admin/precompile-week")
    async def admin_precompile_week(
            days: int = Query(default=7, ge=1, le=14),
            user: Dict[str, Any] = Depends(get_current_user)) -> Dict[str, Any]:
        from markets_value_compiler import compile_ah_daily
        from datetime import date as _date, timedelta
        today = _date.today()
        compiled = []
        for delta in range(days):
            d = (today + timedelta(days=delta)).isoformat()
            doc = await compile_ah_daily(db, d)
            compiled.append({"date": d, "n_picks": doc.get("n_picks", 0)})
        return {"days": days, "compiled": compiled}

    # ── Iter 204e — Hit tracking + accuracy + self-calibration ─────────
    @router.get("/accuracy")
    async def accuracy(days: int = Query(default=0, ge=0, le=3650)) -> Dict[str, Any]:
        """Lifetime (days=0) or rolling N-day AH slate hit-rate, by-tier
        + by-league breakdown."""
        from markets_value_compiler import get_ah_accuracy
        return await get_ah_accuracy(db, days=days)

    @router.post("/admin/settle")
    async def admin_settle(
            date: Optional[str] = Query(default=None),
            lookback_days: int = Query(default=2, ge=1, le=30),
            user: Dict[str, Any] = Depends(get_current_user)) -> Dict[str, Any]:
        """Manual trigger to grade today + lookback days of AH slates."""
        from markets_value_compiler import settle_ah_slate_for_date
        from datetime import date as _date, timedelta
        targets: List[str] = [date] if date else [
            (_date.today() - timedelta(days=i)).isoformat()
            for i in range(lookback_days + 1)
        ]
        out: Dict[str, Any] = {}
        for d in targets:
            try:
                out[d] = await settle_ah_slate_for_date(db, d)
            except Exception as e:
                out[d] = {"updated": False, "error": str(e)[:200]}
        return {"results": out}

    @router.post("/admin/recalibrate")
    async def admin_recalibrate(
            days: int = Query(default=90, ge=14, le=365),
            user: Dict[str, Any] = Depends(get_current_user)) -> Dict[str, Any]:
        from markets_value_compiler import recalibrate_market_tiers
        out = await recalibrate_market_tiers(db, days=days)
        return {
            "ok": True,
            "ah_changes": out["ah"]["changes"],
            "gt_changes": out["gt"]["changes"],
            "ah_by_league_changes": out["ah_by_league"]["changes"],
            "gt_by_league_changes": out["gt_by_league"]["changes"],
            "ah_leagues_tuned": out["ah_by_league"]["leagues_tuned"],
            "gt_leagues_tuned": out["gt_by_league"]["leagues_tuned"],
            "ran_at": out["updated_at"],
        }

    @router.get("/admin/thresholds")
    async def admin_thresholds(
            user: Dict[str, Any] = Depends(get_current_user)) -> Dict[str, Any]:
        """Inspect the currently-applied calibration thresholds
        (global + per-league overrides)."""
        from markets_value_compiler import _load_thresholds
        return await _load_thresholds(db)

    return router
