"""Iter 90 — Phase G: Parlay auto-bet routes.

Endpoints (JWT-protected, prefix /api/auto-parlay):
    GET   /config                 — read ParlayConfig
    POST  /config                 — update config
    POST  /config/enable          — toggle master switch
    POST  /preview                — dry evaluation, no persist
    POST  /single                 — evaluate + queue a parlay for placement
    GET   /positions              — list recent parlay slips
    GET   /positions/{slip_id}    — single-slip detail
    POST  /positions/{slip_id}/settle  — admin manual settle

The underlying Playwright worker is `run_betway_parlay` (already handles
a list of selections). Slips are stored in `auto_parlay_slips` (shape
parallels `auto_bet_tickets`).
"""
from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, BackgroundTasks, Body, Depends, HTTPException
from pydantic import BaseModel, Field

from auth import build_auth_deps
from auto_bet_engine import (
    AutoBetConfig,
    AutoBetState,
    can_transition,
    new_bet_id,
)
from parlay_engine import (
    LegVerdict,
    ParlayConfig,
    ParlayLeg,
    ParlayRequest,
    ParlayVerdict,
    evaluate_parlay,
    new_slip_id,
    parlay_dedup_key,
    to_betway_selections,
)
from security_utils import decrypt_pair

logger = logging.getLogger(__name__)


def _iso_now() -> str:
    return datetime.now(timezone.utc).isoformat()


# ─────────────────────────────────────────────────────────────
# Pydantic payloads
# ─────────────────────────────────────────────────────────────
class ParlayConfigIn(BaseModel):
    enabled: Optional[bool] = None
    min_legs: Optional[int] = Field(default=None, ge=2, le=20)
    max_legs: Optional[int] = Field(default=None, ge=2, le=20)
    min_combined_odds: Optional[float] = Field(default=None, ge=1.01, le=10000)
    max_combined_odds: Optional[float] = Field(default=None, ge=1.01, le=10000)
    min_leg_confidence: Optional[float] = Field(default=None, ge=0, le=100)
    min_slip_confidence: Optional[float] = Field(default=None, ge=0, le=100)
    max_stake_per_slip: Optional[float] = Field(default=None, gt=0, le=10000)
    daily_slip_loss_stop: Optional[float] = Field(default=None, ge=0, le=1_000_000)
    duplicate_window_hours: Optional[int] = Field(default=None, ge=1, le=168)
    allow_same_fixture_legs: Optional[bool] = None


class ParlayLegIn(BaseModel):
    match_id: str = Field(min_length=1, max_length=128)
    home_team: str = Field(min_length=1, max_length=128)
    away_team: str = Field(min_length=1, max_length=128)
    league: Optional[str] = None
    market_label: str = Field(min_length=1, max_length=128)
    pick: str = Field(min_length=1, max_length=128)
    odds: float = Field(gt=1.0, le=1000)
    quantum_confidence: Optional[float] = Field(default=None, ge=0, le=100)
    event_match_confidence: Optional[float] = Field(default=None, ge=0, le=1)
    kickoff_utc: Optional[str] = None
    is_live: bool = False
    note: Optional[str] = None


class ParlayIn(BaseModel):
    legs: List[ParlayLegIn] = Field(min_length=2, max_length=20)
    stake: float = Field(gt=0, le=10000)
    accepted_disclaimer: bool = True
    note: Optional[str] = None


# ─────────────────────────────────────────────────────────────
# Helpers
# ─────────────────────────────────────────────────────────────
def _parse_iso(s: Optional[str]) -> Optional[datetime]:
    if not s:
        return None
    try:
        d = datetime.fromisoformat(str(s).replace("Z", "+00:00"))
        if d.tzinfo is None:
            d = d.replace(tzinfo=timezone.utc)
        return d
    except Exception:
        return None


async def _load_parlay_config(db, user_id: str) -> ParlayConfig:
    doc = await db.auto_parlay_config.find_one({"user_id": user_id}, {"_id": 0})
    return ParlayConfig.from_dict(doc)


async def _save_parlay_config(db, user_id: str, cfg: ParlayConfig) -> None:
    await db.auto_parlay_config.update_one(
        {"user_id": user_id},
        {"$set": {**cfg.to_dict(), "user_id": user_id, "updated_at": _iso_now()}},
        upsert=True,
    )


async def _load_autobet_config(db, user_id: str) -> AutoBetConfig:
    doc = await db.auto_bet_config.find_one({"user_id": user_id}, {"_id": 0})
    return AutoBetConfig.from_dict(doc)


async def _daily_slip_loss(db, user_id: str) -> float:
    cutoff = (datetime.now(timezone.utc) - timedelta(hours=24)).isoformat()
    total = 0.0
    cursor = db.auto_parlay_slips.find(
        {
            "user_id": user_id,
            "state": AutoBetState.SETTLED.value,
            "settlement.verdict": "lost",
            "placed_at": {"$gte": cutoff},
        },
        {"_id": 0, "stake": 1},
    )
    async for d in cursor:
        total += float(d.get("stake") or 0)
    return total


async def _duplicate_slip_exists(db, user_id: str, dkey: str, window_hours: int) -> bool:
    cutoff = (datetime.now(timezone.utc) - timedelta(hours=window_hours)).isoformat()
    doc = await db.auto_parlay_slips.find_one(
        {
            "user_id": user_id,
            "dedup_key": dkey,
            "created_at": {"$gte": cutoff},
            "state": {"$nin": [AutoBetState.REJECTED.value]},
        },
        {"_id": 0, "id": 1},
    )
    return doc is not None


def _public(doc: Dict[str, Any]) -> Dict[str, Any]:
    out = dict(doc)
    out.pop("_id", None)
    out.pop("screenshot_b64", None)
    return out


def _request_to_parlay(payload: ParlayIn) -> ParlayRequest:
    legs: List[ParlayLeg] = []
    for leg in payload.legs:
        legs.append(ParlayLeg(
            match_id=leg.match_id,
            home_team=leg.home_team,
            away_team=leg.away_team,
            league=leg.league,
            market_label=leg.market_label,
            pick=leg.pick,
            odds=leg.odds,
            quantum_confidence=leg.quantum_confidence,
            event_match_confidence=leg.event_match_confidence,
            kickoff_utc=_parse_iso(leg.kickoff_utc),
            is_live=leg.is_live,
            note=leg.note,
        ))
    return ParlayRequest(legs=legs, stake=payload.stake, note=payload.note)


# ─────────────────────────────────────────────────────────────
# Background placement worker (parallels auto_bet_routes._place_worker)
# ─────────────────────────────────────────────────────────────
async def _parlay_worker(db, slip_id: str, user_id: str) -> None:
    try:
        doc = await db.auto_parlay_slips.find_one({"id": slip_id, "user_id": user_id}, {"_id": 0})
        if not doc:
            logger.error(f"parlay worker: slip {slip_id} vanished")
            return
        account = await db.betway_accounts.find_one({"user_id": user_id}, {"_id": 0})
        if not account:
            doc["state"] = AutoBetState.REJECTED.value
            doc["timeline"].append({"state": AutoBetState.REJECTED.value, "note": "no linked Betway account", "at": _iso_now()})
            doc["message"] = "No Betway account linked"
            await db.auto_parlay_slips.update_one({"id": slip_id}, {"$set": doc})
            return
        try:
            username, password = decrypt_pair(account["enc_username"], account["enc_password"])
        except Exception as e:
            doc["state"] = AutoBetState.FAILED.value
            doc["timeline"].append({"state": AutoBetState.FAILED.value, "note": f"decrypt failed: {e}", "at": _iso_now()})
            await db.auto_parlay_slips.update_one({"id": slip_id}, {"$set": doc})
            return

        doc["state"] = AutoBetState.PLACING.value
        doc["timeline"].append({"state": AutoBetState.PLACING.value, "note": "launching Betway automation", "at": _iso_now()})
        await db.auto_parlay_slips.update_one({"id": slip_id}, {"$set": doc})

        from betway_automation import run_betway_parlay
        selections = doc.get("selections") or []
        require_all_legs = bool(doc.get("require_all_legs", False))
        try:
            result = await asyncio.wait_for(
                run_betway_parlay(
                    username=username,
                    password=password,
                    stake=float(doc["stake"]),
                    selections=selections,
                    betway_url=account.get("betway_url"),
                    action="place",
                    require_all_legs=require_all_legs,
                ),
                timeout=240,
            )
        except asyncio.TimeoutError:
            doc["state"] = AutoBetState.FAILED.value
            doc["timeline"].append({"state": AutoBetState.FAILED.value, "note": "Betway timed out after 4m", "at": _iso_now()})
            doc["message"] = "Betway automation timed out after 4 minutes"
            await db.auto_parlay_slips.update_one({"id": slip_id}, {"$set": doc})
            return
        except Exception as e:
            logger.exception("parlay placement crashed")
            doc["state"] = AutoBetState.FAILED.value
            doc["timeline"].append({"state": AutoBetState.FAILED.value, "note": f"crash: {e}", "at": _iso_now()})
            doc["message"] = str(e)
            await db.auto_parlay_slips.update_one({"id": slip_id}, {"$set": doc})
            return

        success = bool(result.get("success"))
        doc["betway_bet_id"] = result.get("bet_id")
        doc["booking_code"] = result.get("booking_code")
        doc["screenshot_b64"] = result.get("screenshot_b64") or ""
        doc["stage"] = result.get("stage")
        doc["message"] = result.get("message", "")
        # Iter 242 — expose which leg(s) couldn't be found so the
        # autopilot UI / logs can show "slip skipped because leg #X
        # (<home> vs <away>, market=<..>, pick=<..>) failed with
        # <reason>".
        doc["skipped_selections"] = result.get("skipped_selections") or []
        if success:
            doc["placed_at"] = _iso_now()
            doc["state"] = AutoBetState.PLACED.value
            doc["timeline"].append({"state": AutoBetState.PLACED.value, "note": f"betway stage={result.get('stage')}", "at": _iso_now()})
        else:
            doc["state"] = AutoBetState.FAILED.value
            doc["timeline"].append({"state": AutoBetState.FAILED.value, "note": f"betway stage={result.get('stage')}", "at": _iso_now()})
            # Iter 242 — Log the failing leg(s) explicitly so parlay-mode
            # skips are easy to diagnose from the server logs.
            for s in (result.get("skipped_selections") or []):
                logger.warning(
                    f"parlay slip {slip_id} skipped: leg "
                    f"{s.get('home_team')!r} vs {s.get('away_team')!r} "
                    f"market={s.get('market_label')!r} pick={s.get('pick')!r} "
                    f"reason={s.get('reason')!r}"
                )
        await db.auto_parlay_slips.update_one({"id": slip_id}, {"$set": doc})

    except Exception as e:
        logger.exception(f"parlay worker unexpected failure: {e}")


# ─────────────────────────────────────────────────────────────
# Router factory
# ─────────────────────────────────────────────────────────────
def build_auto_parlay_router(db) -> APIRouter:
    router = APIRouter(prefix="/auto-parlay", tags=["auto-parlay"])
    get_current_user = build_auth_deps(db)

    @router.get("/config")
    async def get_config(user=Depends(get_current_user)):
        cfg = await _load_parlay_config(db, user["id"])
        return cfg.to_dict()

    @router.post("/config")
    async def update_config(payload: ParlayConfigIn, user=Depends(get_current_user)):
        cur = await _load_parlay_config(db, user["id"])
        d = cur.to_dict()
        for k, v in payload.model_dump(exclude_unset=True).items():
            if v is not None:
                d[k] = v
        if d["min_legs"] > d["max_legs"]:
            raise HTTPException(400, "min_legs must be ≤ max_legs")
        if d["min_combined_odds"] >= d["max_combined_odds"]:
            raise HTTPException(400, "min_combined_odds must be < max_combined_odds")
        cfg = ParlayConfig.from_dict(d)
        await _save_parlay_config(db, user["id"], cfg)
        return cfg.to_dict()

    @router.post("/config/enable")
    async def enable_config(payload: Dict[str, bool] = Body(...), user=Depends(get_current_user)):
        cur = await _load_parlay_config(db, user["id"])
        cur.enabled = bool(payload.get("enabled", False))
        await _save_parlay_config(db, user["id"], cur)
        return cur.to_dict()

    @router.post("/preview")
    async def preview(payload: ParlayIn, user=Depends(get_current_user)):
        parlay_cfg = await _load_parlay_config(db, user["id"])
        autobet_cfg = await _load_autobet_config(db, user["id"])
        req = _request_to_parlay(payload)
        daily_loss = await _daily_slip_loss(db, user["id"])
        verdict = evaluate_parlay(
            req, parlay_cfg, autobet_cfg,
            daily_slip_loss=daily_loss,
            duplicate_slip_exists=False,  # preview ignores
        )
        return {
            "ok": verdict.ok,
            "reasons": verdict.reasons,
            "combined_odds": verdict.combined_odds,
            "slip_confidence_pct": verdict.slip_confidence_pct,
            "leg_verdicts": [
                {"ok": lv.ok, "reasons": lv.reasons,
                 "canonical_market_key": lv.canonical_market_key,
                 "canonical_side": lv.canonical_side}
                for lv in verdict.leg_verdicts
            ],
            "config": parlay_cfg.to_dict(),
            "potential_return": round(req.stake * verdict.combined_odds, 2) if verdict.ok else None,
        }

    @router.post("/single")
    async def place_slip(payload: ParlayIn, bg: BackgroundTasks, user=Depends(get_current_user)):
        if not payload.accepted_disclaimer:
            raise HTTPException(400, "Disclaimer must be accepted")
        parlay_cfg = await _load_parlay_config(db, user["id"])
        autobet_cfg = await _load_autobet_config(db, user["id"])
        req = _request_to_parlay(payload)
        daily_loss = await _daily_slip_loss(db, user["id"])

        pre_verdict = evaluate_parlay(
            req, parlay_cfg, autobet_cfg,
            daily_slip_loss=daily_loss, duplicate_slip_exists=False,
        )
        dkey = parlay_dedup_key(req.legs, pre_verdict.leg_verdicts)
        dup = await _duplicate_slip_exists(db, user["id"], dkey, parlay_cfg.duplicate_window_hours)
        verdict = evaluate_parlay(
            req, parlay_cfg, autobet_cfg,
            daily_slip_loss=daily_loss, duplicate_slip_exists=dup,
        )

        slip_id = new_slip_id()
        now = _iso_now()
        doc: Dict[str, Any] = {
            "id": slip_id,
            "user_id": user["id"],
            "state": AutoBetState.DRAFT.value,
            "timeline": [{"state": AutoBetState.DRAFT.value, "at": now, "note": "created"}],
            "legs": [leg.to_dict() for leg in req.legs],
            "leg_verdicts": [
                {"ok": lv.ok, "reasons": lv.reasons,
                 "canonical_market_key": lv.canonical_market_key,
                 "canonical_side": lv.canonical_side}
                for lv in verdict.leg_verdicts
            ],
            "selections": to_betway_selections(req),
            "dedup_key": dkey,
            "stake": req.stake,
            "combined_odds": verdict.combined_odds,
            "slip_confidence_pct": verdict.slip_confidence_pct,
            "guard_reasons": verdict.reasons,
            "betway_bet_id": None,
            "settlement": None,
            "created_at": now,
            "updated_at": now,
            "placed_at": None,
            "note": payload.note,
        }

        if not verdict.ok:
            doc["state"] = AutoBetState.REJECTED.value
            doc["timeline"].append({"state": AutoBetState.REJECTED.value, "note": "risk gates failed", "at": now})
            doc["message"] = "; ".join(verdict.reasons) or "rejected"
            await db.auto_parlay_slips.insert_one(doc)
            return _public(doc)

        doc["state"] = AutoBetState.VALIDATED.value
        doc["timeline"].append({"state": AutoBetState.VALIDATED.value, "note": "risk gates passed", "at": now})
        doc["timeline"].append({"state": AutoBetState.QUEUED.value, "note": "queued for Betway placement", "at": now})
        doc["state"] = AutoBetState.QUEUED.value
        await db.auto_parlay_slips.insert_one(doc)
        bg.add_task(_parlay_worker, db, slip_id, user["id"])
        return _public(doc)

    @router.get("/positions")
    async def list_positions(limit: int = 50, state: Optional[str] = None,
                             user=Depends(get_current_user)):
        q: Dict[str, Any] = {"user_id": user["id"]}
        if state:
            q["state"] = state
        cursor = db.auto_parlay_slips.find(q, {"_id": 0}).sort("created_at", -1).limit(min(max(1, limit), 200))
        items = [_public(d) async for d in cursor]
        return {"items": items, "count": len(items)}

    @router.get("/positions/{slip_id}")
    async def get_position(slip_id: str, user=Depends(get_current_user)):
        doc = await db.auto_parlay_slips.find_one({"id": slip_id, "user_id": user["id"]}, {"_id": 0})
        if not doc:
            raise HTTPException(404, "Not found")
        return _public(doc)

    @router.post("/positions/{slip_id}/settle")
    async def settle(slip_id: str, payload: Dict[str, Any] = Body(...), user=Depends(get_current_user)):
        verdict = (payload.get("verdict") or "").lower()
        if verdict not in ("won", "lost", "void"):
            raise HTTPException(400, "verdict must be won|lost|void")
        doc = await db.auto_parlay_slips.find_one({"id": slip_id, "user_id": user["id"]}, {"_id": 0})
        if not doc:
            raise HTTPException(404, "Not found")
        if doc.get("state") != AutoBetState.PLACED.value:
            raise HTTPException(409, f"Slip must be PLACED to settle (got {doc.get('state')})")
        stake = float(doc.get("stake") or 0)
        odds = float(doc.get("combined_odds") or 0)
        payout = 0.0
        if verdict == "won":
            payout = round(stake * odds, 2)
        elif verdict == "void":
            payout = round(stake, 2)
        doc["settlement"] = {"verdict": verdict, "payout": payout, "settled_at": _iso_now(), "manual": True}
        doc["state"] = AutoBetState.SETTLED.value
        doc["timeline"].append({"state": AutoBetState.SETTLED.value, "note": f"manual settle: {verdict}", "at": _iso_now()})
        await db.auto_parlay_slips.update_one({"id": slip_id}, {"$set": doc})
        return _public(doc)

    return router
