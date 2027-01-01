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
from typing import Any, Dict, List, Optional, Tuple

from fastapi import APIRouter, BackgroundTasks, Body, Depends, HTTPException
from pydantic import BaseModel, Field

from auth import build_auth_deps
from auto_bet_engine import (
    AutoBetConfig,
    AutoBetState,
    bet_may_have_been_placed,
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


# Ticket 288530-NR — mirrors _is_name_review_candidate from the single
# worker.  Fire when at least one leg's `reason` is match_not_found /
# "couldn't locate …", carries candidate_games, and the earliest leg's
# kickoff is still in the future (2-min cushion).
def _is_parlay_name_review_candidate(result: Dict[str, Any], doc: Dict[str, Any]) -> bool:
    skipped = result.get("skipped_selections") or []
    hits = []
    for s in skipped:
        r = (s.get("reason") or "").lower()
        # 2026-11 reliability — also route to Name Review when the team
        # check failed INSIDE the event page (reason contains "different
        # team pair" / "confirm … in name review").  The old branch only
        # covered league-page misses.
        looks_like_name_miss = (
            r == "match_not_found"
            or "couldn't locate" in r
            or "name review" in r
            or "different team pair" in r
        )
        if looks_like_name_miss and (
            s.get("candidate_games") or s.get("candidate_url")
        ):
            hits.append(s)
    if not hits:
        return False

    now = datetime.now(timezone.utc)
    cushion = now + timedelta(minutes=2)
    legs = doc.get("legs") or []
    kos: List[datetime] = []
    for leg in legs:
        ko_iso = (leg.get("kickoff_utc") or leg.get("kickoff_iso") or "")
        if not ko_iso:
            continue
        try:
            if ko_iso.endswith("Z"):
                ko_iso = ko_iso.replace("Z", "+00:00")
            ko = datetime.fromisoformat(ko_iso)
            if ko.tzinfo is None:
                ko = ko.replace(tzinfo=timezone.utc)
            kos.append(ko)
        except Exception:
            continue
    if not kos:
        # No kickoff times at all — be conservative and don't park.
        return False
    earliest = min(kos)
    return earliest > cushion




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
    # Phase A C8 — carry country through so downstream historical filters
    # and audit logs can distinguish same-named teams across countries.
    country: Optional[str] = None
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
    # Phase A8 — fail-closed: the API now demands an explicit ``True``
    # from the caller.  Empty payloads, missing fields, and ``False``
    # all reject.  The previous ``True`` default silently accepted
    # callers that never confirmed the disclaimer.
    accepted_disclaimer: bool = False
    # Phase A4 — Betway parlay execution is all-or-nothing by default.
    # Callers who want the OLD "submit whatever landed on the slip"
    # behaviour must now opt in explicitly; Autopilot always sends
    # ``True`` and the API default now matches that posture.
    require_all_legs: bool = True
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
            # Phase A C8 — forward country metadata into the dataclass.
            country=leg.country,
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
async def _park_stuck_parlay_slip(db, slip_id: str, reason: str) -> None:
    """If a slip is still `placing` after the worker was interrupted, move it
    to needs_review (never failed: Place Bet may have been clicked, and
    failed would free the dedup slot and allow a second real bet)."""
    try:
        now = _iso_now()
        await db.auto_parlay_slips.update_one(
            {"id": slip_id, "state": AutoBetState.PLACING.value},
            {
                "$set": {
                    "state": AutoBetState.NEEDS_REVIEW.value,
                    "stage": "worker_interrupted",
                    "needs_review_at": now,
                    "message": (
                        "Placement was interrupted (" + reason + "). Place Bet "
                        "may have gone through on Betway - check My Bets before "
                        "retrying."
                    ),
                },
                "$push": {"timeline": {
                    "state": AutoBetState.NEEDS_REVIEW.value,
                    "note": "worker interrupted while placing; stopped to avoid double-stake",
                    "at": now,
                }},
            },
        )
    except BaseException as park_err:  # noqa: BLE001 - never mask the original error
        logger.warning(f"parlay worker: could not park slip {slip_id}: {park_err}")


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
        doc["placing_at"] = _iso_now()
        doc["placing_stage"] = "launching"
        doc["placing_stage_at"] = doc["placing_at"]
        doc["timeline"].append({"state": AutoBetState.PLACING.value, "note": "launching Betway automation", "at": doc["placing_at"]})
        await db.auto_parlay_slips.update_one({"id": slip_id}, {"$set": doc})

        from betway_automation import run_betway_parlay
        from placement_lock import placement_lock

        # 2026-11 (stuck-placing) — stage checkpoint callback so the
        # "placing" state in the UI always shows WHERE it is.  Writes
        # are fire-and-forget (we log and continue on failure).
        async def _on_stage(stage: Optional[str], detail: Optional[str]) -> None:
            if not stage:
                return
            try:
                await db.auto_parlay_slips.update_one(
                    {"id": slip_id},
                    {"$set": {
                        "placing_stage": stage,
                        "placing_stage_detail": detail or "",
                        "placing_stage_at": _iso_now(),
                    }},
                )
            except Exception as _e:
                logger.warning(f"[stage-checkpoint] slip={slip_id} write failed: {_e}")
        selections = doc.get("selections") or []
        require_all_legs = bool(doc.get("require_all_legs", False))
        # Phase A6 — forward the configured combined-odds band into the
        # Playwright worker so a parlay whose live Betway price falls
        # outside the user's tolerance is rejected in-flight (parallels
        # the single-bet worker at ``auto_bet_routes._place_worker``).
        _band_min, _band_max = await placement_odds_band(db, user_id, doc)
        # Support #335223 - Booking code only mode: guest slip + code, no login.
        _ab_doc = await db.auto_bet_config.find_one({"user_id": user_id}) or {}
        _parlay_action = "booking_code" if AutoBetConfig.from_dict(_ab_doc).placement_mode == "booking_code" else "place"
        if _parlay_action == "booking_code":
            doc["dry_run"] = True
            doc["placement_mode"] = "booking_code"
        # 2026-11 reliability — the 240 s placement budget starts AFTER
        # we hold the Mongo lock, not before: waiting on the lock does
        # not consume the slip's Betway budget, so a long queue on a
        # busy day no longer prematurely times out the next slip.
        timed_out = False
        crashed_exc: Optional[Exception] = None
        try:
            async with placement_lock(
                label=f"auto_parlay:{slip_id}",
                wait=True,
                wait_timeout_s=600.0,   # queue up to 10 min for the slot
            ):
                # Ticket 335223: a paired user whose companion is offline
                # (or has a stale heartbeat) pauses here; it never falls
                # back to the shared remote browser or a password login.
                try:
                    from routes.companion_routes import companion_route as _comp_route_fn
                    _comp_route, _ = await _comp_route_fn(doc.get("user_id"))
                except Exception:
                    _comp_route = None  # run_betway_parlay re-checks and fails closed
                _skip_comp = _comp_route == "offline"
                if _skip_comp:
                    timed_out = False
                    result = {
                        "success": False,
                        "stage":   "needs_reconnect",
                        "message": (
                            "Local Companion is offline. Autopilot paused. "
                            "Open the companion on your computer and click "
                            "Reconnect Betway."
                        ),
                        "needs_reconnect": True,
                    }
                if not _skip_comp:
                    try:
                        result = await asyncio.wait_for(
                            run_betway_parlay(
                                username=username,
                                password=password,
                                stake=float(doc["stake"]),
                                selections=selections,
                                betway_url=account.get("betway_url"),
                                action=_parlay_action,
                                require_all_legs=require_all_legs,
                                # Phase A6 — enforce the combined-odds band
                                # of whichever feature built the slip.
                                min_odds=_band_min,
                                max_odds=_band_max,
                                on_stage=_on_stage,
                                app_user_id=doc.get("user_id"),
                            ),
                            timeout=240,
                        )
                    except asyncio.TimeoutError:
                        timed_out = True
                        result = {
                            "success": False,
                            "stage": "timeout",
                            "message": "Betway automation timed out after 4 minutes",
                        }
                    except Exception as e:
                        crashed_exc = e
                        result = {
                            "success": False,
                            "stage": "crash",
                            "message": str(e),
                        }
        except Exception as lock_err:
            # Lock queue timed out or Mongo error — plain FAILED, no
            # chance a bet was placed because we never got the slot.
            logger.warning(f"parlay worker lock error slip={slip_id}: {lock_err}")
            doc["state"] = AutoBetState.FAILED.value
            doc["timeline"].append({"state": AutoBetState.FAILED.value,
                                    "note": f"placement lock: {lock_err}",
                                    "at": _iso_now()})
            doc["message"] = f"Could not acquire Betway placement lock: {lock_err}"
            await db.auto_parlay_slips.update_one({"id": slip_id}, {"$set": doc})
            return

        if timed_out or crashed_exc is not None:
            # Mirror the single-bet worker: when Betway may have accepted
            # the slip but we lost the confirmation (timeout / crash
            # after the place-bet click) park in NEEDS_REVIEW so a
            # retry can't double-stake the user.
            logger.exception("parlay placement %s", "timed out" if timed_out else "crashed")
            if bet_may_have_been_placed(result):
                doc["state"] = AutoBetState.NEEDS_REVIEW.value
                doc["timeline"].append({
                    "state": AutoBetState.NEEDS_REVIEW.value,
                    "note": f"betway stage={result.get('stage')} — "
                            f"may have placed; stopped to avoid double-stake",
                    "at": _iso_now(),
                })
                doc["message"] = (
                    "Place Bet may have gone through on Betway but no "
                    "confirmation was recorded (stage=" + str(result.get("stage")) +
                    "). Check My Bets before retrying. Last message: "
                    + str(result.get("message") or "")
                )
            else:
                doc["state"] = AutoBetState.FAILED.value
                doc["timeline"].append({
                    "state": AutoBetState.FAILED.value,
                    "note": f"betway stage={result.get('stage')}",
                    "at": _iso_now(),
                })
                doc["message"] = result.get("message") or "placement failed"
            doc["stage"] = result.get("stage")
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
        # Companion slip check failures: what Betway's slip showed.
        for _k in ("slip_state", "slip_text", "slip_legs"):
            if result.get(_k) is not None:
                doc[_k] = result[_k]
        # Capture live Betway balance so the Autopilot widget updates
        # in real time after a parlay slip is placed — mirrors the
        # single-bet path in auto_bet_routes.
        try:
            from balance_capture import capture_balance_from_result
            await capture_balance_from_result(
                db, user_id, result,
                source="auto_parlay_placement", last_bet_id=slip_id,
            )
        except Exception as bal_err:
            logger.warning(f"parlay worker: balance capture failed: {bal_err}")
        if success:
            doc["placed_at"] = _iso_now()
            doc["state"] = AutoBetState.PLACED.value
            doc["timeline"].append({"state": AutoBetState.PLACED.value, "note": f"betway stage={result.get('stage')}", "at": _iso_now()})
        elif bet_may_have_been_placed(result):
            # 2026-11 safety: run returned success=False but Betway may
            # have accepted the slip (no_confirmation / place_bet after
            # click / unknown).  Park in NEEDS_REVIEW so an auto-retry
            # cannot double-stake the user.
            doc["state"] = AutoBetState.NEEDS_REVIEW.value
            doc["timeline"].append({
                "state": AutoBetState.NEEDS_REVIEW.value,
                "note": f"betway stage={result.get('stage')} — "
                        f"may have placed; stopped to avoid double-stake",
                "at": _iso_now(),
            })
            doc["message"] = (
                "Place Bet may have gone through on Betway but no "
                "confirmation was recorded (stage=" + str(result.get("stage")) +
                "). Check My Bets before retrying. Last message: "
                + str(result.get("message") or "")
            )
        elif _is_parlay_name_review_candidate(result, doc):
            # Ticket 288530-NR — at least one leg couldn't be located on
            # Betway AND the earliest kickoff is still in the future.
            # Park the slip in NAME_REVIEW instead of FAILED so the user
            # can confirm the Betway-side names and retry the whole slip
            # once.
            cg_entries = [
                s for s in (result.get("skipped_selections") or [])
                if (s.get("candidate_games") or s.get("candidate_url"))
            ]
            doc["name_review_legs"] = [
                {
                    "home_team": s.get("home_team"),
                    "away_team": s.get("away_team"),
                    "market_label": s.get("market_label"),
                    "pick": s.get("pick"),
                    "candidate_games": s.get("candidate_games") or [],
                    "candidate_url": s.get("candidate_url"),
                }
                for s in cg_entries
            ]
            doc["state"] = AutoBetState.NAME_REVIEW.value
            doc["timeline"].append({
                "state": AutoBetState.NAME_REVIEW.value,
                "note": f"betway stage={result.get('stage')} — {len(cg_entries)} leg(s) need name review",
                "at": _iso_now(),
            })
            doc["message"] = (
                f"Betway couldn't find {len(cg_entries)} leg(s) — confirm the "
                f"Betway-side team names to retry the slip."
            )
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
        # 2026-11 — persist failed (game, market, pick, line) tuples so
        # the next autopilot tick doesn't pick them again today.  Fires
        # on FAILED and NAME_REVIEW alike — a leg Betway can't find is
        # just as unselectable in the next hour as one that got slip-
        # rejected on price.
        try:
            from daily_leg_blacklist import record_from_result
            n = await record_from_result(db, user_id, result)
            if n:
                logger.info(
                    f"parlay slip {slip_id}: blacklisted {n} leg(s) "
                    f"for the rest of today"
                )
        except Exception as bl_err:
            logger.warning(f"parlay worker: daily blacklist write failed: {bl_err}")

        # 2026-11 (EFL Trophy fix) — when the Betway run complains
        # about `league_not_found` or `country_not_found`, bump the
        # per-league failure counter: 2 consecutive failures within
        # 24 h flip the league into `betway_league_blacklist` for 24 h,
        # so the autopilot stops offering legs from it until it's
        # confirmed back on Betway's menu.
        try:
            from betway_league_blacklist import record_failure as _lbl_fail
            # Build a (home,away) → league lookup from the slip legs so
            # we can resolve the league even when `skipped_selections`
            # entries don't carry it (the Playwright worker only
            # populates team names + market + reason).
            leg_lookup: Dict[tuple, str] = {}
            for lg in (doc.get("legs") or []):
                h = (lg.get("home_team") or "").strip().lower()
                a = (lg.get("away_team") or "").strip().lower()
                lgn = (lg.get("league") or "").strip()
                if h and a and lgn:
                    leg_lookup[(h, a)] = lgn
            seen_leagues: set = set()
            for s in (result.get("skipped_selections") or []):
                reason = (s.get("reason") or "").strip().lower()
                if not reason:
                    continue
                if not any(k in reason for k in
                           ("league_not_found", "country_not_found",
                            "league_404")):
                    continue
                h = (s.get("home_team") or "").strip().lower()
                a = (s.get("away_team") or "").strip().lower()
                lg = (s.get("league") or leg_lookup.get((h, a)) or "").strip()
                if not lg or lg.lower() in seen_leagues:
                    continue
                seen_leagues.add(lg.lower())
                await _lbl_fail(
                    db, lg, stage=reason,
                    home_team=s.get("home_team"),
                    away_team=s.get("away_team"),
                )
                logger.info(
                    f"parlay slip {slip_id}: recorded league failure "
                    f"{lg!r} (reason={reason}) — may auto-blacklist 24 h"
                )
        except Exception as lb_err:
            logger.warning(
                f"parlay worker: league blacklist write failed: {lb_err}"
            )
        await db.auto_parlay_slips.update_one({"id": slip_id}, {"$set": doc})

    except asyncio.CancelledError:
        # App restart / redeploy cancelled the task mid-placement.  Betway may
        # already have accepted the slip, so park it for review, then re-raise.
        await _park_stuck_parlay_slip(
            db, slip_id, "worker cancelled (app restart or shutdown) while placing"
        )
        raise
    except Exception as e:
        logger.exception(f"parlay worker unexpected failure: {e}")
        await _park_stuck_parlay_slip(db, slip_id, f"unexpected error: {e}")


# ─────────────────────────────────────────────────────────────
# Router factory
# ─────────────────────────────────────────────────────────────
async def placement_odds_band(db, user_id: str, doc: Dict[str, Any]) -> Tuple[Optional[float], Optional[float]]:
    """Combined-odds (min, max) enforced at Betway for this slip.

    Autopilot slips use the user's Autopilot settings (fixed-leg mode has no
    minimum; the max ceiling always applies).  Standalone parlays keep the
    parlay page's own min/max."""
    if doc.get("source") == "autopilot":
        from autopilot_engine import AutopilotConfig
        ap = AutopilotConfig.from_dict(
            await db.autopilot_config.find_one({"user_id": user_id}, {"_id": 0}) or {})
        min_odds = None if ap.parlay_fixed_legs else ap.parlay_target_odds
        return min_odds, ap.parlay_max_odds
    from parlay_engine import ParlayConfig
    cfg = ParlayConfig.from_dict(await db.auto_parlay_config.find_one({"user_id": user_id}) or {})
    return cfg.min_combined_odds, cfg.max_combined_odds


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
            # Phase A4 — persist the caller's all-or-nothing intent so
            # the background worker enforces it when it runs the slip.
            "require_all_legs": bool(payload.require_all_legs),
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
