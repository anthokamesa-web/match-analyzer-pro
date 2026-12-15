"""Iter 88 — Autonomous Betting routes (Phase F: single-bet real execution).

Endpoints (all JWT-protected; same auth stack as /api/betway):

    GET    /api/auto-bet/config               # current per-user guardrails
    POST   /api/auto-bet/config               # update guardrails
    POST   /api/auto-bet/config/enable        # master kill switch on/off
    POST   /api/auto-bet/single/preview       # dry evaluation — never places
    POST   /api/auto-bet/single               # evaluate + queue placement
    GET    /api/auto-bet/positions            # open + recent bets
    GET    /api/auto-bet/positions/{bet_id}   # single bet detail
    GET    /api/auto-bet/ledger               # aggregated P&L
    POST   /api/auto-bet/positions/{bet_id}/settle   # admin: manual settle

Collections:
    auto_bet_tickets  { id, user_id, state, timeline, canonical, request,
                        betway_bet_id, settlement, created_at, updated_at }
    auto_bet_config   { user_id, ...guardrails..., updated_at }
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
    LedgerSnapshot,
    RiskVerdict,
    SingleBetRequest,
    bet_may_have_been_placed,
    build_canonical_envelope,
    can_transition,
    compute_ledger_snapshot,
    dedup_key,
    evaluate_risk_gates,
    new_bet_id,
)
from security_utils import decrypt_pair

logger = logging.getLogger(__name__)


def _iso_now() -> str:
    return datetime.now(timezone.utc).isoformat()


# ────────────────────────────────────────────────────────────
# Pydantic payloads
# ────────────────────────────────────────────────────────────
class AutoBetConfigIn(BaseModel):
    enabled: Optional[bool] = None
    max_stake_per_bet: Optional[float] = Field(default=None, gt=0, le=10000)
    daily_loss_stop: Optional[float] = Field(default=None, ge=0, le=1_000_000)
    min_odds: Optional[float] = Field(default=None, ge=1.01, le=100)
    max_odds: Optional[float] = Field(default=None, ge=1.01, le=1000)
    max_open_positions: Optional[int] = Field(default=None, ge=1, le=200)
    min_quantum_confidence: Optional[float] = Field(default=None, ge=0, le=100)
    min_event_match_confidence: Optional[float] = Field(default=None, ge=0, le=1)
    allowed_markets: Optional[List[str]] = None
    duplicate_window_hours: Optional[int] = Field(default=None, ge=1, le=168)
    dry_run_first_n: Optional[int] = Field(default=None, ge=0, le=100)
    placement_mode: Optional[str] = Field(default=None, pattern="^(auto|booking_code)$")


class SingleBetIn(BaseModel):
    match_id: str = Field(min_length=1, max_length=128)
    home_team: str = Field(min_length=1, max_length=128)
    away_team: str = Field(min_length=1, max_length=128)
    league: Optional[str] = None
    market_label: str = Field(min_length=1, max_length=128)
    pick: str = Field(min_length=1, max_length=128)
    odds: float = Field(gt=1.0, le=1000)
    stake: float = Field(gt=0, le=10000)
    quantum_confidence: Optional[float] = Field(default=None, ge=0, le=100)
    event_match_confidence: Optional[float] = Field(default=None, ge=0, le=1)
    kickoff_utc: Optional[str] = None
    is_live: bool = False
    # Phase A8 — fail-closed: callers must explicitly confirm the
    # disclaimer.  Omitted field or ``False`` now rejects.
    accepted_disclaimer: bool = False
    note: Optional[str] = None
    country: Optional[str] = None


# ────────────────────────────────────────────────────────────
# Helpers
# ────────────────────────────────────────────────────────────
async def _load_config(db, user_id: str) -> AutoBetConfig:
    doc = await db.auto_bet_config.find_one({"user_id": user_id}, {"_id": 0})
    return AutoBetConfig.from_dict(doc)


async def _save_config(db, user_id: str, cfg: AutoBetConfig) -> None:
    await db.auto_bet_config.update_one(
        {"user_id": user_id},
        {"$set": {**cfg.to_dict(), "user_id": user_id, "updated_at": _iso_now()}},
        upsert=True,
    )


async def _count_open_positions(db, user_id: str) -> int:
    return await db.auto_bet_tickets.count_documents(
        {"user_id": user_id, "state": {"$in": [
            AutoBetState.VALIDATED.value,
            AutoBetState.QUEUED.value,
            AutoBetState.PLACING.value,
            AutoBetState.PLACED.value,
        ]}},
    )


async def _daily_realised_loss(db, user_id: str) -> float:
    cutoff = (datetime.now(timezone.utc) - timedelta(hours=24)).isoformat()
    total = 0.0
    cursor = db.auto_bet_tickets.find(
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


async def _placed_count(db, user_id: str) -> int:
    return await db.auto_bet_tickets.count_documents(
        {"user_id": user_id, "state": {"$in": [
            AutoBetState.PLACED.value,
            AutoBetState.SETTLED.value,
        ]}},
    )


async def _duplicate_exists(db, user_id: str, key: str, window_hours: int) -> bool:
    cutoff = (datetime.now(timezone.utc) - timedelta(hours=window_hours)).isoformat()
    doc = await db.auto_bet_tickets.find_one(
        {
            "user_id": user_id,
            "dedup_key": key,
            "created_at": {"$gte": cutoff},
            "state": {"$nin": [
                AutoBetState.REJECTED.value,
                AutoBetState.FAILED.value,
            ]},
        },
        {"_id": 0, "id": 1},
    )
    return doc is not None


def _transition(doc: Dict[str, Any], new_state: AutoBetState, note: str = "") -> Dict[str, Any]:
    """Update dict in-place with a timeline entry.  Caller persists."""
    current = AutoBetState(doc.get("state", AutoBetState.DRAFT.value))
    if not can_transition(current, new_state):
        raise HTTPException(
            status_code=409,
            detail=f"Illegal transition {current.value} → {new_state.value}",
        )
    now = _iso_now()
    doc["state"] = new_state.value
    doc.setdefault("timeline", []).append(
        {"state": new_state.value, "note": note, "at": now}
    )
    doc["updated_at"] = now
    return doc


# Ticket 288530-NR — detect the "team-not-found but game still ahead"
# case so the worker can transition to NAME_REVIEW instead of FAILED.
def _is_name_review_candidate(result: Dict[str, Any], doc: Dict[str, Any]) -> bool:
    skipped = result.get("skipped_selections") or []
    stage = (result.get("stage") or "").lower()
    msg_lc = (result.get("message") or "").lower()

    # Any skipped leg must report "match_not_found" (hard enum) or the
    # specific "Couldn't locate … on Betway's live calendar" soft message.
    hit = False
    for s in skipped:
        r = (s.get("reason") or "").lower()
        if r == "match_not_found" or "couldn't locate" in r:
            hit = True
            break
    if not hit and (stage == "no_selections" or "couldn't locate" in msg_lc):
        hit = True
    if not hit:
        return False

    # Need at least one candidate_game to show the user — otherwise
    # there's nothing to review and FAILED is more honest.
    has_games = any((s.get("candidate_games") or []) for s in skipped)
    if not has_games:
        return False

    # Kickoff must still be in the future and respect a 2-min cushion
    # (even if the user hasn't configured a bigger lead) so we don't
    # park the ticket on a game that's about to kick off.
    req = doc.get("request") or {}
    ko_iso = req.get("kickoff_utc") or ""
    if not ko_iso:
        return False
    try:
        if ko_iso.endswith("Z"):
            ko_iso = ko_iso.replace("Z", "+00:00")
        ko = datetime.fromisoformat(ko_iso)
        if ko.tzinfo is None:
            ko = ko.replace(tzinfo=timezone.utc)
    except Exception:
        return False
    return ko > datetime.now(timezone.utc) + timedelta(minutes=2)



# ────────────────────────────────────────────────────────────
# Router factory
# ────────────────────────────────────────────────────────────
def build_auto_bet_router(db) -> APIRouter:
    router = APIRouter(prefix="/auto-bet", tags=["auto-bet"])
    get_current_user = build_auth_deps(db)

    # ---------- config ----------
    @router.get("/config")
    async def get_config(user=Depends(get_current_user)):
        cfg = await _load_config(db, user["id"])
        return cfg.to_dict()

    @router.post("/config")
    async def update_config(payload: AutoBetConfigIn, user=Depends(get_current_user)):
        cur = await _load_config(db, user["id"])
        d = cur.to_dict()
        for k, v in payload.model_dump(exclude_unset=True).items():
            if v is not None:
                d[k] = v
        # Guard against degenerate band
        if d["min_odds"] >= d["max_odds"]:
            raise HTTPException(400, "min_odds must be < max_odds")
        cfg = AutoBetConfig.from_dict(d)
        await _save_config(db, user["id"], cfg)
        return cfg.to_dict()

    @router.post("/config/enable")
    async def enable_config(payload: Dict[str, bool] = Body(...), user=Depends(get_current_user)):
        cur = await _load_config(db, user["id"])
        cur.enabled = bool(payload.get("enabled", False))
        await _save_config(db, user["id"], cur)
        return cur.to_dict()

    # ---------- preview ----------
    @router.post("/single/preview")
    async def preview_single(payload: SingleBetIn, user=Depends(get_current_user)):
        """Evaluate risk gates WITHOUT persisting or placing."""
        cfg = await _load_config(db, user["id"])
        req = SingleBetRequest(
            match_id=payload.match_id,
            home_team=payload.home_team,
            away_team=payload.away_team,
            league=payload.league,
            market_label=payload.market_label,
            pick=payload.pick,
            odds=payload.odds,
            stake=payload.stake,
            quantum_confidence=payload.quantum_confidence,
            event_match_confidence=payload.event_match_confidence,
            kickoff_utc=_parse_iso(payload.kickoff_utc),
            is_live=payload.is_live,
            note=payload.note,
            country=payload.country,
        )
        open_pos = await _count_open_positions(db, user["id"])
        daily_loss = await _daily_realised_loss(db, user["id"])
        placed_n = await _placed_count(db, user["id"])
        verdict = evaluate_risk_gates(
            req, cfg,
            open_positions=open_pos,
            daily_realised_loss=daily_loss,
            placed_bets_count=placed_n,
            duplicate_exists=False,  # preview ignores duplicate guard
        )
        return {
            "ok": verdict.ok,
            "reasons": verdict.reasons,
            "canonical_market_key": verdict.canonical_market_key,
            "canonical_side": verdict.canonical_side,
            "dry_run": verdict.dry_run,
            "config": cfg.to_dict(),
            "runtime": {
                "open_positions": open_pos,
                "daily_realised_loss": round(daily_loss, 2),
                "placed_count": placed_n,
            },
        }

    # ---------- place single ----------
    @router.post("/single")
    async def place_single(
        payload: SingleBetIn, bg: BackgroundTasks, user=Depends(get_current_user)
    ):
        if not payload.accepted_disclaimer:
            raise HTTPException(400, "Betting disclaimer must be accepted")

        cfg = await _load_config(db, user["id"])
        req = SingleBetRequest(
            match_id=payload.match_id,
            home_team=payload.home_team,
            away_team=payload.away_team,
            league=payload.league,
            market_label=payload.market_label,
            pick=payload.pick,
            odds=payload.odds,
            stake=payload.stake,
            quantum_confidence=payload.quantum_confidence,
            event_match_confidence=payload.event_match_confidence,
            kickoff_utc=_parse_iso(payload.kickoff_utc),
            is_live=payload.is_live,
            note=payload.note,
            country=payload.country,
        )

        open_pos = await _count_open_positions(db, user["id"])
        daily_loss = await _daily_realised_loss(db, user["id"])
        placed_n = await _placed_count(db, user["id"])

        # Pre-check canonical first so we can build the dedup key
        pre_verdict = evaluate_risk_gates(
            req, cfg,
            open_positions=open_pos,
            daily_realised_loss=daily_loss,
            placed_bets_count=placed_n,
            duplicate_exists=False,
        )
        dkey = dedup_key(req.match_id, pre_verdict.canonical_market_key, pre_verdict.canonical_side)
        duplicate = await _duplicate_exists(db, user["id"], dkey, cfg.duplicate_window_hours)

        verdict = evaluate_risk_gates(
            req, cfg,
            open_positions=open_pos,
            daily_realised_loss=daily_loss,
            placed_bets_count=placed_n,
            duplicate_exists=duplicate,
        )

        bet_id = new_bet_id()
        now = _iso_now()
        doc: Dict[str, Any] = {
            "id": bet_id,
            "user_id": user["id"],
            "state": AutoBetState.DRAFT.value,
            "timeline": [{"state": AutoBetState.DRAFT.value, "at": now, "note": "created"}],
            "request": payload.model_dump(),
            "canonical": build_canonical_envelope(req, verdict),
            "dedup_key": dkey,
            "stake": req.stake,
            "odds": req.odds,
            "dry_run": verdict.dry_run,
            "guard_reasons": verdict.reasons,
            "betway_bet_id": None,
            "settlement": None,
            "created_at": now,
            "updated_at": now,
            "placed_at": None,
        }

        if not verdict.ok:
            _transition(doc, AutoBetState.REJECTED, note="risk gates failed")
            doc["message"] = "; ".join(verdict.reasons) or "rejected"
            await db.auto_bet_tickets.insert_one(doc)
            return _public(doc)

        _transition(doc, AutoBetState.VALIDATED, note="risk gates passed")
        _transition(doc, AutoBetState.QUEUED, note="queued for Betway placement")
        await db.auto_bet_tickets.insert_one(doc)

        bg.add_task(_place_worker, db, bet_id, user["id"], cfg.dry_run_first_n)
        return _public(doc)

    # ---------- positions & detail ----------
    @router.get("/positions")
    async def list_positions(
        limit: int = 50,
        state: Optional[str] = None,
        user=Depends(get_current_user),
    ):
        q: Dict[str, Any] = {"user_id": user["id"]}
        if state:
            q["state"] = state
        cursor = db.auto_bet_tickets.find(q, {"_id": 0}).sort("created_at", -1).limit(min(max(1, limit), 200))
        items = [_public(d) async for d in cursor]
        return {"items": items, "count": len(items)}

    @router.get("/positions/{bet_id}")
    async def get_position(bet_id: str, user=Depends(get_current_user)):
        doc = await db.auto_bet_tickets.find_one(
            {"id": bet_id, "user_id": user["id"]}, {"_id": 0}
        )
        if not doc:
            raise HTTPException(404, "Not found")
        return _public(doc)

    @router.get("/ledger")
    async def ledger(user=Depends(get_current_user)):
        cursor = db.auto_bet_tickets.find(
            {"user_id": user["id"]}, {"_id": 0}
        )
        bets = [d async for d in cursor]
        snap = compute_ledger_snapshot(bets)
        return {
            "total_bets": snap.total_bets,
            "open_positions": snap.open_positions,
            "settled_wins": snap.settled_wins,
            "settled_losses": snap.settled_losses,
            "settled_voids": snap.settled_voids,
            "total_staked": snap.total_staked,
            "total_returned": snap.total_returned,
            "realised_pnl": snap.realised_pnl,
            "daily_realised_loss": snap.daily_realised_loss,
            "hit_rate_pct": snap.hit_rate,
            "roi_pct": snap.roi_pct,
        }

    # ---------- settlement (admin-light; manual mark won/lost/void) ----------
    @router.post("/positions/{bet_id}/settle")
    async def settle(
        bet_id: str, payload: Dict[str, Any] = Body(...), user=Depends(get_current_user)
    ):
        verdict = (payload.get("verdict") or "").lower()
        if verdict not in ("won", "lost", "void"):
            raise HTTPException(400, "verdict must be won|lost|void")
        doc = await db.auto_bet_tickets.find_one(
            {"id": bet_id, "user_id": user["id"]}, {"_id": 0}
        )
        if not doc:
            raise HTTPException(404, "Not found")
        if doc.get("state") != AutoBetState.PLACED.value:
            raise HTTPException(409, f"Bet must be PLACED to settle (got {doc.get('state')})")
        stake = float(doc.get("stake") or 0)
        odds = float(doc.get("odds") or 0)
        payout = 0.0
        if verdict == "won":
            payout = round(stake * odds, 2)
        elif verdict == "void":
            payout = round(stake, 2)
        doc["settlement"] = {
            "verdict": verdict,
            "payout": payout,
            "settled_at": _iso_now(),
            "manual": True,
        }
        _transition(doc, AutoBetState.SETTLED, note=f"manual settle: {verdict}")
        await db.auto_bet_tickets.update_one({"id": bet_id}, {"$set": doc})
        return _public(doc)

    return router


# ────────────────────────────────────────────────────────────
# Background placement worker
# ────────────────────────────────────────────────────────────
async def _place_worker(db, bet_id: str, user_id: str, dry_run_first_n: int) -> None:
    """Pulls creds, converts the ticket into a Betway `single` parlay
    (N=1), and runs Playwright.  Uses booking_code action during the
    dry-run window so no real money is placed."""
    try:
        doc = await db.auto_bet_tickets.find_one({"id": bet_id, "user_id": user_id}, {"_id": 0})
        if not doc:
            logger.error(f"auto-bet worker: ticket {bet_id} vanished")
            return

        account = await db.betway_accounts.find_one({"user_id": user_id}, {"_id": 0})
        if not account:
            _transition(doc, AutoBetState.REJECTED, note="no linked Betway account")
            doc["message"] = "No Betway account linked"
            await db.auto_bet_tickets.update_one({"id": bet_id}, {"$set": doc})
            return

        try:
            username, password = decrypt_pair(account["enc_username"], account["enc_password"])
        except Exception as e:
            _transition(doc, AutoBetState.FAILED, note=f"decrypt failed: {e}")
            await db.auto_bet_tickets.update_one({"id": bet_id}, {"$set": doc})
            return

        _transition(doc, AutoBetState.PLACING, note="launching Betway automation")
        await db.auto_bet_tickets.update_one({"id": bet_id}, {"$set": doc})

        # Support #335223 - Booking code only mode: never log in / place.
        _pm_doc = await db.auto_bet_config.find_one({"user_id": user_id}) or {}
        if AutoBetConfig.from_dict(_pm_doc).placement_mode == "booking_code":
            doc["dry_run"] = True
            doc["placement_mode"] = "booking_code"
        action = "booking_code" if doc.get("dry_run") else "place"
        req = doc["request"]
        selections = [{
            "match_id": req.get("match_id"),
            "home_team": req.get("home_team"),
            "away_team": req.get("away_team"),
            "league": req.get("league"),
            "country": req.get("country"),
            "market_label": req.get("market_label"),
            "pick": req.get("pick"),
            "odds": req.get("odds"),
            "confidence": req.get("quantum_confidence"),
            "is_live": bool(req.get("is_live", False)),
            # Phase A9 — propagate kickoff_utc into the Betway worker
            # so fixture matching can use the timestamp rather than
            # only team-name heuristics (the automation already honours
            # this field when present).
            "kickoff_utc": req.get("kickoff_utc"),
        }]

        from betway_automation import run_betway_parlay

        # Iter 237 — Pull min/max odds from the user's auto-bet config
        # so the Playwright worker can reject the bet in-flight if the
        # live Betway slip prices the market outside the user's
        # tolerance band.  Loading the config here is cheap.
        _cfg_doc = await db.auto_bet_config.find_one({"user_id": user_id}) or {}
        _cfg = AutoBetConfig.from_dict(_cfg_doc)

        try:
            result = await asyncio.wait_for(
                run_betway_parlay(
                    username=username,
                    password=password,
                    stake=float(doc["stake"]),
                    selections=selections,
                    betway_url=account.get("betway_url"),
                    action=action,
                    min_odds=_cfg.min_odds,
                    max_odds=_cfg.max_odds,
                    app_user_id=user_id,
                ),
                timeout=180,
            )
        except asyncio.TimeoutError:
            # Iter: a hard timeout means we lost visibility mid-click —
            # Betway may have registered the bet before the browser/CDP
            # connection died. Treat it the same as the no-confirmation
            # case below rather than FAILED, so the next tick doesn't
            # place a duplicate real-money bet on top of it (ticket #288530).
            doc["message"] = (
                "Place Bet may have gone through on Betway but the automation "
                "timed out after 3 minutes before confirming. Stopped to avoid "
                "a second bet - check My Bets on Betway."
            )
            _transition(doc, AutoBetState.NEEDS_REVIEW, note="betway stage=timeout")
            await db.auto_bet_tickets.update_one({"id": bet_id}, {"$set": doc})
            return
        except Exception as e:
            logger.exception("auto-bet placement crashed")
            _transition(doc, AutoBetState.FAILED, note=f"crash: {e}")
            doc["message"] = str(e)
            await db.auto_bet_tickets.update_one({"id": bet_id}, {"$set": doc})
            return

        success = bool(result.get("success"))
        doc["betway_bet_id"] = result.get("bet_id")
        doc["booking_code"] = result.get("booking_code")
        doc["screenshot_b64"] = result.get("screenshot_b64") or ""
        doc["stage"] = result.get("stage")
        doc["message"] = result.get("message", "")
        # Iter 237 — persist the live Betway slip odds on the ticket so
        # the ledger reflects what the user was actually priced at.
        if result.get("slip_odds") is not None:
            doc["slip_odds"] = result.get("slip_odds")
        if result.get("skipped_selections"):
            doc["skipped_selections"] = result["skipped_selections"]
            doc["skip_reason"] = result.get("skip_reason")
            logger.warning(
                f"auto-bet {bet_id}: skipped {result['skipped_selections']}"
            )
        if success:
            doc["placed_at"] = _iso_now()
            _transition(doc, AutoBetState.PLACED, note=f"betway stage={result.get('stage')}")
        elif bet_may_have_been_placed(result):
            # Iter 94 (ticket #288530) — mirrors the X5 Rollover fix: Betway
            # may have accepted this bet even though we saw no confirmation
            # (no_confirmation / timeout / crash after the click). Marking
            # it plain FAILED let the next autopilot tick place a different
            # bet instead, silently leaving a real Betway stake unrecorded
            # in the user's ledger. NEEDS_REVIEW stops here — no retry —
            # until the user confirms via My Bets on Betway.
            doc["message"] = (
                "Place Bet may have gone through on Betway but no confirmation was "
                "recorded. Stopped to avoid a second bet - check My Bets on Betway. "
                "Last result: " + str(result.get("message") or result.get("stage"))
            )
            _transition(doc, AutoBetState.NEEDS_REVIEW, note=f"betway stage={result.get('stage')}")
        elif _is_name_review_candidate(result, doc):
            # Ticket 288530-NR — Betway's event-card finder failed
            # ("match_not_found" / "Couldn't locate …") AND the fixture
            # hasn't kicked off yet.  Instead of marking FAILED and
            # moving on, surface the Betway-side team names from that
            # league page so the user can confirm the correct aliases
            # and retry.
            cg_entry = next(
                (s for s in (result.get("skipped_selections") or [])
                 if (s.get("candidate_games") or s.get("candidate_url"))),
                None,
            )
            doc["candidate_games"] = (cg_entry or {}).get("candidate_games") or []
            doc["candidate_url"] = (cg_entry or {}).get("candidate_url")
            doc["message"] = (
                f"Betway couldn't find {doc['request'].get('home_team')} vs "
                f"{doc['request'].get('away_team')} on its league page — "
                f"confirm the Betway-side team names to retry."
            )
            _transition(doc, AutoBetState.NAME_REVIEW, note=f"betway stage={result.get('stage')}")
        else:
            _transition(doc, AutoBetState.FAILED, note=f"betway stage={result.get('stage')}")

        await db.auto_bet_tickets.update_one({"id": bet_id}, {"$set": doc})

        # Iter 251 — Capture live Betway balance after each placement so
        # the Autopilot balance widget updates in real time.
        try:
            acct_bal = result.get("account_balance")
            if acct_bal and isinstance(acct_bal, dict) and acct_bal.get("balance") is not None:
                await db.betway_balance.update_one(
                    {"user_id": user_id},
                    {"$set": {
                        "user_id": user_id,
                        "balance": acct_bal["balance"],
                        "currency": acct_bal.get("currency") or "CAD",
                        "raw": acct_bal.get("raw"),
                        "updated_at": _iso_now(),
                        "source": "auto_bet_placement",
                        "last_bet_id": bet_id,
                    }},
                    upsert=True,
                )
        except Exception as bal_err:
            logger.warning(f"auto-bet worker: balance capture failed: {bal_err}")

        # Iter 90b — Auto-learn Betway coverage: record success / failure
        # per league so the autopilot can skip leagues that keep failing
        # with proven coverage markers. Only HARD evidence counts:
        #   • stage == "league_404" / "league_not_found" — the league URL
        #     itself returns 404
        #   • stage == "country_not_found" — the country row is absent
        #     from Betway's own Soccer menu, a structural coverage gap,
        #     not a transient UI miss (ticket #288530)
        #   • message contains "Not Found" + "Could not find requested
        #     resource" — Betway's actual error page
        # Soft "no_selections" and "match_not_found" alone are NOT enough —
        # those can happen when the match card finder misses a card that
        # IS on the page (transient UI issue), or a fixture just hasn't
        # been listed yet. Fire-and-forget — never raise out of the worker.
        try:
            from betway_league_blacklist import record_failure, record_success
            req = doc.get("request") or {}
            league_name = req.get("league") or ""
            stage = result.get("stage") or ""
            msg_lc = (result.get("message") or "").lower()
            if league_name:
                if success:
                    await record_success(db, league_name)
                else:
                    hard_404_stages = {"league_404", "league_not_found", "country_not_found"}
                    hard_404_markers = (
                        "could not find requested resource" in msg_lc
                        or "league page returned 404" in msg_lc
                    )
                    if stage in hard_404_stages or hard_404_markers:
                        await record_failure(
                            db, league_name, stage,
                            home_team=req.get("home_team"),
                            away_team=req.get("away_team"),
                        )
        except Exception as blk:
            logger.warning(f"auto-bet worker: blacklist bookkeeping failed: {blk}")

    except Exception as e:  # pragma: no cover
        logger.exception(f"auto-bet worker unexpected failure: {e}")


# ────────────────────────────────────────────────────────────
# Serialisation
# ────────────────────────────────────────────────────────────
def _public(doc: Dict[str, Any]) -> Dict[str, Any]:
    """Trim large/sensitive fields for API responses."""
    out = dict(doc)
    out.pop("_id", None)             # strip pymongo ObjectId (insert_one mutates the dict)
    out.pop("screenshot_b64", None)  # keep responses small; served separately
    return out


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
