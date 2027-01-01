"""
Betway integration routes.

Collections:
  - betway_accounts { id, user_id, enc_username, enc_password, created_at, updated_at }
  - betway_bets     { id, user_id, status, stake, bet_type, selections,
                      stage, message, bet_id, screenshot_b64, created_at, updated_at }

Endpoints (all JWT-protected):
  POST   /api/betway/account          save/replace encrypted Betway creds
  GET    /api/betway/account          { linked: bool, username_masked?: str }
  DELETE /api/betway/account          remove stored creds
  POST   /api/betway/parlay           submit a parlay (background) -> { bet_id }
  GET    /api/betway/parlay/{bet_id}  poll status
  GET    /api/betway/parlays          list recent parlays for this user

A "selection" is just a dict of:
  { match_id, home_team, away_team, market_label, pick, odds?, confidence? }
"""
from __future__ import annotations

import asyncio
import logging
import uuid
from datetime import datetime, timezone
from typing import Dict, Any, List, Optional

from fastapi import APIRouter, BackgroundTasks, Body, Depends, HTTPException
from pydantic import BaseModel, Field

from auth import build_auth_deps
from security_utils import decrypt_pair, encrypt_pair

logger = logging.getLogger(__name__)


# ---------- request / response models ----------------------------------------
class BetwayCredsIn(BaseModel):
    username: str = Field(min_length=2, max_length=128)
    password: str = Field(min_length=4, max_length=256)
    betway_url: Optional[str] = Field(default=None, max_length=256)


class BetwaySelection(BaseModel):
    match_id: Optional[str] = None
    # Carried through to placed_selections so history can find the match.
    fixture_id: Optional[int] = None
    kickoff_utc: Optional[str] = None
    home_team: str
    away_team: str
    market_label: str
    pick: str
    odds: Optional[float] = None
    confidence: Optional[float] = None
    league: Optional[str] = None
    country: Optional[str] = None
    # True when this leg refers to a match that has already kicked off
    # and the user is betting on the in-play market.  The placement bot
    # jumps to Betway's IN-PLAY page rather than the pre-match hub.
    is_live: bool = False
    # Iter 304 — explicit identity fields used for one-to-one slip
    # matching.  None means "use the market_label / pick defaults";
    # the planner normalises everything before comparison, so legacy
    # clients that don't set these keep working.
    #   * market_period: "fulltime" (default) | "firsthalf" | "secondhalf" | custom
    #   * line:          over/under / handicap line (e.g. 2.5, -1.5)
    #   * outcome_tag:   canonical outcome identity (e.g. "over", "yes",
    #                    "home") — if omitted the planner derives it
    #                    from ``pick`` via the same alias table.
    market_period: Optional[str] = None
    line: Optional[float] = None
    outcome_tag: Optional[str] = None


class BetwayParlayIn(BaseModel):
    stake: float = Field(gt=0, le=10000)
    bet_type: str = Field(default="accumulator", pattern="^(single|accumulator|parlay)$")
    # Iter 292 — raise cap to 30 legs so the 20-leg Betway hard cap
    # sits comfortably inside with headroom.  Also matches the
    # eligibility/odds routes (50 / 200).
    selections: List[BetwaySelection] = Field(min_length=1, max_length=30)
    accepted_disclaimer: bool
    action: str = Field(default="place", pattern="^(place|booking_code|verify_only|preview)$")
    # True iff every selection in this parlay is live.  Mixed slips are
    # split client-side into two parallel requests (one pre-match, one
    # live) because Betway regulates them into separate parlays.
    is_live: bool = False
    # Iter 288 — client-generated idempotency key (UUID).  A retried
    # POST with the same ``submission_id`` returns the ORIGINAL bet
    # (duplicate protection).  Reusing the same submission_id with
    # different stake or selection set is rejected with 409.
    submission_id: Optional[str] = Field(default=None, max_length=64)
    # Iter 288 — "all-or-nothing" slip: if ANY leg fails to be added
    # or verified, the slip is rejected.  Default True for Bet Slip
    # submissions so a smaller-than-requested slip is never placed.
    require_all_legs: bool = True
    # Iter 315 — large-slip reliability.  When True, the pre-flight
    # leg-availability filter DROPS unavailable legs (fixture not on
    # Betway, league not supported, HT sub-tab historically missing)
    # instead of rejecting the slip.  The slip is still rejected if
    # the remaining leg count falls below ``min_legs`` (or 1 when
    # ``min_legs`` is omitted).  Mutually complementary with
    # ``require_all_legs``: when ``allow_shorter_slip`` is True the
    # all-or-nothing block never fires on availability failures.
    allow_shorter_slip: bool = False
    min_legs: Optional[int] = Field(default=None, ge=1, le=30)


class AvailabilityQuery(BaseModel):
    matches: List[Dict[str, Optional[str]]] = Field(
        default_factory=list, max_length=200,
        description="List of {home_team, away_team, league} objects",
    )


class EligibilityQuery(BaseModel):
    """Iter 289 — payload for /betway/eligibility (5-state verdict)."""
    selections: List[BetwaySelection] = Field(min_length=1, max_length=50)


class AliasConfirm(BaseModel):
    source_name: str = Field(min_length=1, max_length=128)
    betway_name: str = Field(min_length=1, max_length=128)
    same: bool


class BackfillIn(BaseModel):
    auto_confirm_threshold: float = Field(default=0.95, ge=0.5, le=1.0)
    min_review_score: float = Field(default=0.55, ge=0.0, le=1.0)
    dry_run: bool = Field(default=False)


def _mask(s: str) -> str:
    s = s or ""
    if len(s) <= 3:
        return "***"
    return s[0] + "*" * (len(s) - 2) + s[-1]


def _iso_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _canonical_selection_hash(stake: float, selections: List[Any],
                              action: str, is_live: bool) -> str:
    """Iter 288 — stable fingerprint of a parlay submission used for
    idempotency.  Stake, action, live-flag and every leg's
    (match_id, market_label, pick) tuple are hashed in order.  A
    client retry sending the same payload produces the same hash; a
    client reusing the same ``submission_id`` with different content
    will produce a DIFFERENT hash → 409.
    """
    import hashlib
    import json as _json

    parts: List[Any] = [round(float(stake), 2), str(action), bool(is_live)]
    for sel in selections:
        sdict = sel.model_dump() if hasattr(sel, "model_dump") else dict(sel)
        parts.append([
            str(sdict.get("match_id") or ""),
            str(sdict.get("home_team") or ""),
            str(sdict.get("away_team") or ""),
            str(sdict.get("market_label") or ""),
            str(sdict.get("pick") or ""),
            bool(sdict.get("is_live")),
            # Iter 304b — identity fields.  Two submissions that
            # differ ONLY on market_period / line / outcome_tag are
            # genuinely different parlays and must hash differently
            # so the same submission_id can't be reused to place a
            # distinct slip by accident.
            str(sdict.get("market_period") or ""),
            "" if sdict.get("line") is None else f"{float(sdict['line']):.4f}",
            str(sdict.get("outcome_tag") or ""),
        ])
    raw = _json.dumps(parts, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def _norm_key(*parts: Any) -> tuple:
    return tuple(str(p or "").strip().lower() for p in parts)


def _find_source_selection(leg: Dict[str, Any], doc: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """Find the requested selection a placed leg came from (by idx, then by teams+market+pick)."""
    kept = doc.get("kept_selections") or []
    requested = doc.get("selections") or []
    key = _norm_key(leg.get("home_team"), leg.get("away_team"), leg.get("market_label"), leg.get("pick"))
    idx = leg.get("idx")
    if isinstance(idx, int) and idx >= 0:
        # The worker indexes into the kept subset when pre-flight trimmed the slip.
        for pool in (kept, requested):
            if idx < len(pool):
                cand = pool[idx]
                same_teams = _norm_key(cand.get("home_team"), cand.get("away_team")) == key[:2]
                if same_teams or not any(key[:2]):
                    return cand
    for pool in (kept, requested):
        for cand in pool:
            if _norm_key(cand.get("home_team"), cand.get("away_team"),
                         cand.get("market_label"), cand.get("pick")) == key:
                return cand
    return None


def _normalise_slip_legs(doc: Dict[str, Any]) -> List[Dict[str, Any]]:
    legs = (doc.get("placed_selections") or []) or (doc.get("selections") or [])
    out = []
    for lg in legs:
        src = _find_source_selection(lg, doc) or {}
        match_id = lg.get("match_id") or src.get("match_id")
        fixture_id = lg.get("fixture_id") or src.get("fixture_id")
        if fixture_id is None and isinstance(match_id, str) and match_id.strip().isdigit():
            fixture_id = int(match_id.strip())
        out.append({
            "match_id": match_id,
            "fixture_id": fixture_id,
            "home_team": lg.get("home_team") or src.get("home_team"),
            "away_team": lg.get("away_team") or src.get("away_team"),
            "league": lg.get("league") or src.get("league"),
            "country": lg.get("country") or src.get("country"),
            "market_label": lg.get("market_label") or src.get("market_label"),
            "pick": lg.get("pick") or src.get("pick"),
            "odds": lg.get("odds") or lg.get("clicked_button_odds") or src.get("odds"),
            "kickoff_utc": lg.get("kickoff_utc") or src.get("kickoff_utc"),
        })
    return out


def build_betway_router(db) -> APIRouter:
    router = APIRouter(prefix="/betway", tags=["betway"])
    get_current_user = build_auth_deps(db)

    # Iter 288 — unique index on (user_id, submission_id) so a
    # concurrent retry hitting the race between the find_one and the
    # insert cannot create two jobs.  ``sparse=True`` because legacy
    # bets have no submission_id.  We register BOTH an eager attempt
    # (if an event loop is already running when the router is built)
    # AND a startup hook (for the common case where the loop starts
    # right after).  Idempotent — repeated create_index calls are ok.
    async def _ensure_submission_index():
        try:
            await db.betway_bets.create_index(
                [("user_id", 1), ("submission_id", 1)],
                unique=True,
                partialFilterExpression={"submission_id": {"$type": "string"}},
                name="betway_bets_submission_uq",
            )
            logger.info("[betway] submission_id unique index ensured")
        except Exception as e:
            logger.warning(f"[betway] submission_id index err: {e}")

    try:
        import asyncio as _aio
        _loop = _aio.get_running_loop()
        _loop.create_task(_ensure_submission_index())
    except RuntimeError:
        # No running loop yet; wire a startup event instead.
        try:
            from server import app as _app  # local import to avoid cycles
            @_app.on_event("startup")
            async def _idx_startup():
                await _ensure_submission_index()
        except Exception as e:
            logger.warning(f"[betway] index startup wire failed: {e}")

    # Iter 292 — stale-slip reaper.  A bet stuck in ``pending`` /
    # ``running`` / ``waiting_for_slot`` / ``acquiring_slot`` /
    # ``starting`` for more than 20 min is almost certainly an
    # orphaned runner (worker died, pod restart without the shutdown
    # hook firing, etc.).  Flip it to ``uncertain`` so the client can
    # NEVER auto-retry and the user is told to check Betway.  Runs at
    # startup and every 5 min thereafter.
    STALE_AFTER_SECS = 20 * 60

    # Iter 288 fix — track in-flight parlay worker tasks so we can
    # cancel them on FastAPI shutdown instead of blocking uvicorn for
    # 30s (the default stopwaitsecs).  Workers' ``finally`` blocks
    # still fire so the bet doc is marked ``uncertain`` with a
    # ``server_shutdown`` stage, not left running forever.
    _inflight_parlay_tasks: "set[asyncio.Task]" = set()

    async def _reap_stale_bets():
        from datetime import datetime, timezone, timedelta
        cutoff = (datetime.now(timezone.utc) - timedelta(seconds=STALE_AFTER_SECS)).isoformat()
        try:
            res = await db.betway_bets.update_many(
                {
                    "status": {"$in": ["pending", "running"]},
                    "stage": {"$in": [
                        "queued", "waiting_for_slot", "acquiring_slot",
                        "starting", "login", "placing",
                    ]},
                    "created_at": {"$lt": cutoff},
                },
                {"$set": {
                    "status": "uncertain",
                    "stage": "orphaned_runner",
                    "message": (
                        "This slip exceeded the 20-minute placement budget "
                        "with no response — treat as uncertain and check "
                        "your Betway account before resubmitting."
                    ),
                    "progress": {
                        "phase": "orphaned_runner",
                        "detail": "Stale slip reaper marked this as uncertain.",
                    },
                    "settled_at": datetime.now(timezone.utc).isoformat(),
                    "updated_at": datetime.now(timezone.utc).isoformat(),
                }},
            )
            n = getattr(res, "modified_count", 0)
            if n:
                logger.info(f"[betway] stale-slip reaper flipped {n} bet(s) to uncertain")
        except Exception as e:
            logger.warning(f"[betway] stale-slip reaper err: {e}")

    async def _reaper_loop():
        while True:
            await _reap_stale_bets()
            await asyncio.sleep(300)  # every 5 min

    try:
        from server import app as _app_reap
        @_app_reap.on_event("startup")
        async def _spawn_reaper():
            asyncio.create_task(_reaper_loop())
    except Exception as e:
        logger.warning(f"[betway] reaper startup wire failed: {e}")


    try:
        from server import app as _app_sd  # local import to avoid cycles
        @_app_sd.on_event("shutdown")
        async def _cancel_parlay_tasks():
            for t in list(_inflight_parlay_tasks):
                if not t.done():
                    t.cancel()
            if _inflight_parlay_tasks:
                try:
                    await asyncio.wait(
                        list(_inflight_parlay_tasks), timeout=5.0
                    )
                except Exception:
                    pass
    except Exception as e:
        logger.warning(f"[betway] shutdown hook wire failed: {e}")

    # ---- credentials --------------------------------------------------------
    @router.post("/account")
    async def save_account(payload: BetwayCredsIn, user=Depends(get_current_user)):
        enc_u, enc_p = encrypt_pair(payload.username, payload.password)
        now = _iso_now()
        url_clean = (payload.betway_url or "").strip() or None
        if url_clean and not url_clean.startswith(("http://", "https://")):
            url_clean = "https://" + url_clean
        existing = await db.betway_accounts.find_one({"user_id": user["id"]}, {"_id": 0, "id": 1})
        update = {
            "enc_username": enc_u,
            "enc_password": enc_p,
            "betway_url": url_clean,
            "updated_at": now,
        }
        if existing:
            await db.betway_accounts.update_one(
                {"user_id": user["id"]},
                {"$set": update},
            )
            return {"linked": True, "username_masked": _mask(payload.username), "betway_url": url_clean}
        doc = {
            "id": str(uuid.uuid4()),
            "user_id": user["id"],
            "created_at": now,
            **update,
        }
        await db.betway_accounts.insert_one(doc)
        return {"linked": True, "username_masked": _mask(payload.username), "betway_url": url_clean}

    @router.get("/account")
    async def get_account(user=Depends(get_current_user)):
        doc = await db.betway_accounts.find_one({"user_id": user["id"]}, {"_id": 0})
        if not doc:
            return {"linked": False}
        try:
            u, _ = decrypt_pair(doc["enc_username"], doc["enc_password"])
            return {
                "linked": True,
                "username_masked": _mask(u),
                "betway_url": doc.get("betway_url"),
                "updated_at": doc.get("updated_at"),
            }
        except Exception:
            return {
                "linked": True,
                "username_masked": "***",
                "betway_url": doc.get("betway_url"),
                "updated_at": doc.get("updated_at"),
            }

    @router.get("/capabilities")
    async def get_capabilities(user=Depends(get_current_user)):
        """Ticket 335223 - what the user's Betway site supports, so the UI
        can grey out Booking code only where codes don't exist."""
        from betway_automation import booking_codes_supported
        doc = await db.betway_accounts.find_one(
            {"user_id": user["id"]}, {"_id": 0, "betway_url": 1},
        ) or {}
        return {"booking_codes": booking_codes_supported(doc.get("betway_url"))}

    @router.delete("/account")
    async def delete_account(user=Depends(get_current_user)):
        res = await db.betway_accounts.delete_one({"user_id": user["id"]})
        return {"deleted": res.deleted_count > 0}

    # ---- parlay placement ---------------------------------------------------
    @router.post("/parlay")
    async def place_parlay(
        payload: BetwayParlayIn,
        bg: BackgroundTasks,
        user=Depends(get_current_user),
    ):
        if not payload.accepted_disclaimer:
            raise HTTPException(status_code=400, detail="You must accept the betting disclaimer")

        account = await db.betway_accounts.find_one({"user_id": user["id"]}, {"_id": 0})
        if not account:
            raise HTTPException(
                status_code=400,
                detail="No Betway account linked. Save credentials under Settings first.",
            )

        # Iter 288 — server-enforced idempotency via submission_id.
        # A retried POST with the same submission_id MUST return the
        # original bet.  A reuse with different content → 409.
        payload_hash = _canonical_selection_hash(
            payload.stake, payload.selections, payload.action, payload.is_live
        )
        if payload.submission_id:
            existing = await db.betway_bets.find_one(
                {"user_id": user["id"], "submission_id": payload.submission_id},
                {"_id": 0},
            )
            if existing:
                if existing.get("payload_hash") != payload_hash:
                    raise HTTPException(
                        status_code=409,
                        detail=(
                            "submission_id already used with different "
                            "stake or selections. Use a new submission_id."
                        ),
                    )
                # Same payload → idempotent return of the original job.
                return {
                    "bet_id": existing["id"],
                    "status": existing.get("status", "pending"),
                    "action": existing.get("action", payload.action),
                    "idempotent": True,
                }

        # Iter 289 — server-side pre-placement eligibility gate.  Every
        # selection runs through the same ``verdict`` autopilot uses,
        # plus a fixture-listed + (when 1X2) pick-level odds check.
        # We NEVER silently drop rejected legs — ``require_all_legs``
        # Bet Slip submissions get a 422 listing each failed leg with
        # its machine reason so the UI can explain what's wrong.
        from betway_eligibility import (
            check_many, is_placeable, preflight_selections,
        )

        # Iter 304 — reject unsupported combinations synchronously
        # so the client sees the precise reason BEFORE the background
        # worker spins up a Browserless session.  Matching behaviour
        # in the worker guarantees defence in depth (duplicate
        # outcomes / mutually-exclusive legs would be rejected
        # again at _run entry), but this early rejection keeps the
        # UX snappy on obviously-invalid slips.
        try:
            from betway_slip_plan import (
                build_slip_plan,
                UnsupportedCombinationError,
            )
            _preview_plan = build_slip_plan(
                [s.model_dump() for s in payload.selections]
            )
        except UnsupportedCombinationError as _plan_exc:
            raise HTTPException(
                status_code=422,
                detail={
                    "message": str(_plan_exc),
                    "skip_reason": "unsupported_combination",
                    "slip_plan_error": _plan_exc.details,
                },
            )

        # Iter 315 — pre-flight leg-availability filter.
        #   • Always drops explicitly-unavailable legs.
        #   • Drops HT legs whose league has recently failed the
        #     "1st Half" sub-tab check (memoised from past
        #     ``betway_bets.skipped_selections``).
        #   • ``allow_shorter_slip`` + ``min_legs`` govern whether
        #     the caller proceeds with the kept legs or fails.
        preflight = await preflight_selections(
            db,
            [s.model_dump() for s in payload.selections],
            allow_shorter_slip=bool(payload.allow_shorter_slip),
            min_legs=payload.min_legs,
        )
        if not preflight["proceed"]:
            # Iter 315 — the response carries BOTH ``skipped_legs``
            # (new, per-leg reason + fixture label + market_label)
            # AND ``failed_legs`` (legacy shape kept in sync with
            # existing iter-289/291 clients).  Future callers should
            # prefer ``skipped_legs``.
            raise HTTPException(
                status_code=422,
                detail={
                    "message": (
                        f"{len(preflight['skipped'])} selection(s) failed "
                        "pre-placement availability check — no bet placed."
                    ),
                    "skipped_legs": preflight["skipped"],
                    "failed_legs": preflight["skipped"],
                    "kept_count": len(preflight["kept"]),
                    "min_legs": preflight["min_legs"],
                    "allow_shorter_slip": preflight["allow_shorter_slip"],
                },
            )
        # Replace the payload's selections with the kept subset so
        # the worker only sees legs the pre-flight cleared.
        _kept_selections = [
            payload.selections[i] for i in preflight["kept_indices"]
        ]
        _preflight_skipped = preflight["skipped"]

        # Belt-and-suspenders: the legacy ``require_all_legs`` gate
        # still fires on any remaining ``unavailable`` state from
        # ``check_many``.  With the pre-flight above, this is now
        # a no-op when ``allow_shorter_slip`` is False (the
        # pre-flight already failed) and when True the kept legs
        # have already been cleared.  Kept for defence in depth.
        eligibility_results = await check_many(
            db, [s.model_dump() for s in _kept_selections]
        )
        if payload.require_all_legs and not payload.allow_shorter_slip:
            blocked = [
                {"index": i, **v}
                for i, v in enumerate(eligibility_results)
                if not is_placeable(v)
            ]
            if blocked:
                raise HTTPException(
                    status_code=422,
                    detail={
                        "message": (
                            f"{len(blocked)} selection(s) failed pre-placement "
                            "eligibility — no bet placed."
                        ),
                        "failed_legs": blocked,
                    },
                )

        # Persist the bet in "pending" state immediately
        bet_id = str(uuid.uuid4())
        now = _iso_now()
        doc = {
            "id": bet_id,
            "user_id": user["id"],
            "status": "pending",
            "stake": float(payload.stake),
            "bet_type": payload.bet_type,
            "action": payload.action,  # "place" | "booking_code" | "verify_only" | "preview"
            "is_live": bool(payload.is_live),
            "require_all_legs": bool(payload.require_all_legs),
            "allow_shorter_slip": bool(payload.allow_shorter_slip),
            "min_legs": payload.min_legs,
            "submission_id": payload.submission_id,
            "payload_hash": payload_hash,
            # Iter 315 — persist BOTH the original selections (for
            # audit / idempotency) and the kept subset (used by the
            # worker).  ``preflight_skipped`` lets the UI explain the
            # dropped legs without re-running the filter.
            "selections": [s.model_dump() for s in payload.selections],
            "kept_selections": [s.model_dump() for s in _kept_selections],
            "preflight_skipped": _preflight_skipped,
            "stage": "queued",
            "progress": {"phase": "queued", "detail": "Awaiting browser slot"},
            "queued_at": now,
            "lock_acquired_at": None,
            "message": "Bet queued for placement" if payload.action == "place" else "Building bet slip for booking code",
            "bet_id_betway": None,
            "booking_code": None,
            "screenshot_b64": "",
            "created_at": now,
            "updated_at": now,
        }
        # Iter 288 — race-safe insert.  Under concurrent retries two
        # callers can both miss the find_one above; only one wins the
        # unique-index race.  The loser catches DuplicateKeyError and
        # resolves to the winner's bet instead of creating a dupe.
        try:
            await db.betway_bets.insert_one(doc)
        except Exception as e:
            # motor exposes DuplicateKeyError via pymongo.errors.
            if "duplicate key" not in str(e).lower() and "E11000" not in str(e):
                raise
            if not payload.submission_id:
                raise
            winner = await db.betway_bets.find_one(
                {"user_id": user["id"], "submission_id": payload.submission_id},
                {"_id": 0},
            )
            if not winner:
                # Unlikely, but if the winner vanished re-raise.
                raise
            if winner.get("payload_hash") != payload_hash:
                raise HTTPException(
                    status_code=409,
                    detail=(
                        "submission_id already used with different "
                        "stake or selections. Use a new submission_id."
                    ),
                )
            return {
                "bet_id": winner["id"],
                "status": winner.get("status", "pending"),
                "action": winner.get("action", payload.action),
                "submission_id": payload.submission_id,
                "idempotent": True,
            }
        # Kick off in background
        async def _worker(bet_id_: str, account_doc: Dict[str, Any], payload_: BetwayParlayIn):
            from betway_automation import run_betway_parlay
            from placement_lock import placement_lock, is_placement_in_progress_async

            try:
                username, password = decrypt_pair(
                    account_doc["enc_username"], account_doc["enc_password"]
                )
            except Exception as e:
                await db.betway_bets.update_one(
                    {"id": bet_id_},
                    {"$set": {
                        "status": "failed",
                        "stage": "decrypt",
                        "message": f"Could not decrypt stored credentials: {e}",
                        "updated_at": _iso_now(),
                    }},
                )
                return

            # Iter 288 — PHASE 1: wait for the Browserless slot WITHOUT
            # consuming any placement budget.  Report real queue state
            # ("waiting_for_slot") to the client so the UI shows actual
            # progress instead of a false "placing" the moment the POST
            # returns.  The timeout starts only AFTER the lock is held.
            async def _emit_queue_ping():
                try:
                    busy = await is_placement_in_progress_async()
                    await db.betway_bets.update_one(
                        {"id": bet_id_},
                        {"$set": {
                            "stage": "waiting_for_slot" if busy else "acquiring_slot",
                            "progress": {
                                "phase": "waiting_for_slot" if busy else "acquiring_slot",
                                "detail": (
                                    "Another placement is in progress; waiting for the shared browser slot"
                                    if busy else "Acquiring the browser slot"
                                ),
                            },
                            "updated_at": _iso_now(),
                        }},
                    )
                except Exception as e:
                    logger.warning(f"[betway-parlay] queue ping err: {e}")

            # Prime the first queue ping synchronously.
            await _emit_queue_ping()

            # Spawn a background pinger that refreshes the queue state
            # every 4s until the slot is acquired, so the UI never
            # shows a stale status while we wait.
            _queue_stop = asyncio.Event()

            async def _queue_loop():
                while not _queue_stop.is_set():
                    try:
                        await asyncio.wait_for(_queue_stop.wait(), timeout=4.0)
                        return
                    except asyncio.TimeoutError:
                        await _emit_queue_ping()

            queue_task = asyncio.create_task(_queue_loop())

            # Progress callback that the placement bot invokes as it
            # moves through its own internal stages (login → odds →
            # place).  We persist each call so the client's poll sees
            # real-time progress rather than a single "placing" blob.
            async def _on_stage(stage: str, detail: Optional[str]):
                try:
                    await db.betway_bets.update_one(
                        {"id": bet_id_},
                        {"$set": {
                            "stage": str(stage or "placing"),
                            "progress": {
                                "phase": str(stage or "placing"),
                                "detail": (detail or "")[:200],
                            },
                            "message": (detail or "")[:200],
                            "updated_at": _iso_now(),
                        }},
                    )
                except Exception as _e:
                    logger.warning(f"[betway-parlay] on_stage persist err: {_e}")

            # Iter 315 — budget scaled to match live timings.
            # Formula: ``60 + leg_count * 50`` seconds.  Examples:
            # 1 leg = 110s, 5 legs = 310s, 10 legs = 560s,
            # 15 legs = 810s.  No upper cap — the whole slip must
            # fit inside ``SLOT_WAIT_HARD_CAP_S + timeout_s``.
            # The background worker is spawned via asyncio.create_task
            # (not FastAPI BackgroundTasks) so there is no implicit
            # 20-min ceiling; the only ceiling is uvicorn's graceful-
            # shutdown window which is already handled by the
            # ``_inflight_parlay_tasks`` cancel path.
            # Use the pre-flight-kept count (which is what the worker
            # actually places) rather than the submitted count.
            _worker_selections = [
                s.model_dump() for s in _kept_selections
            ] if _kept_selections else [
                s.model_dump() for s in payload_.selections
            ]
            leg_count = max(1, len(_worker_selections))
            # Ticket 347646 — a Session Bridge run drives the customer's own
            # Betway tab (search box + hub-scan fallback when a match isn't
            # cache-hit), which is slower per leg than the hosted Browserless
            # session the 50s/leg budget above was timed against. Detect
            # bridge mode up front and give those runs more room per leg so a
            # hard-to-find leg doesn't eat the whole budget and time out
            # before the slip is even built (manual Bet Slip never surfaced
            # bridge timings before — Autopilot/Progressive/Rollover already
            # ran through bridge via companion_routes.py, just with this same
            # tight budget baked into their own callers too).
            _per_leg_s = 50
            try:
                import routes.companion_routes as _cr_mode
                if await _cr_mode.companion_mode(user["id"]) == "bridge":
                    _per_leg_s = 90
            except Exception as _mode_err:
                logger.warning(f"[betway-parlay] companion mode lookup failed — {_mode_err}")
            timeout_s = 60 + (leg_count * _per_leg_s)

            # Iter 315 — ``preview`` is a client-friendly alias for
            # ``verify_only``: the worker logs in, verifies every
            # leg can be added to the slip and reports expected
            # payout, but NEVER clicks Place Bet.  Both aliases are
            # accepted at the HTTP layer; the inner worker only
            # sees ``verify_only``.
            _worker_action = (
                "verify_only" if payload_.action in ("preview", "verify_only")
                else payload_.action
            )

            try:
                # PHASE 1: Acquire the Browserless slot — bounded by a
                # hard cap so BackgroundTasks never stall uvicorn
                # reloads/shutdowns indefinitely.  10 min is already
                # longer than any sane placement run so legitimate
                # queue waits always resolve in time.
                SLOT_WAIT_HARD_CAP_S = 600
                async def _acquire_slot():
                    async with placement_lock(label=f"bet_slip_parlay:{_worker_action}"):
                        _queue_stop.set()
                        await db.betway_bets.update_one(
                            {"id": bet_id_},
                            {"$set": {
                                "status": "running",
                                "stage": "starting",
                                "progress": {
                                    "phase": "starting",
                                    "detail": f"Browser slot acquired; launching ({leg_count}-leg parlay, "
                                              f"{timeout_s}s budget).",
                                },
                                "lock_acquired_at": _iso_now(),
                                "message": "Launching browser...",
                                "updated_at": _iso_now(),
                            }},
                        )
                        # PHASE 2: Actual placement — the timeout starts NOW.
                        return await asyncio.wait_for(
                            run_betway_parlay(
                                username=username,
                                password=password,
                                stake=float(payload_.stake),
                                selections=_worker_selections,
                                betway_url=account_doc.get("betway_url"),
                                action=_worker_action,
                                require_all_legs=bool(payload_.require_all_legs),
                                on_stage=_on_stage,
                                app_user_id=user["id"],
                            ),
                            timeout=timeout_s,
                        )

                try:
                    result = await asyncio.wait_for(
                        _acquire_slot(), timeout=SLOT_WAIT_HARD_CAP_S + timeout_s
                    )
                except asyncio.CancelledError:
                    # Iter 288 fix — server shutting down.  Mark the
                    # bet as uncertain and re-raise so the task
                    # actually terminates.
                    try:
                        await db.betway_bets.update_one(
                            {"id": bet_id_},
                            {"$set": {
                                "status": "uncertain",
                                "stage": "server_shutdown",
                                "progress": {
                                    "phase": "server_shutdown",
                                    "detail": "Server shut down mid-placement; check Betway before resubmitting.",
                                },
                                "message": "Server shut down mid-placement.  Check Betway account before resubmitting.",
                                "updated_at": _iso_now(),
                            }},
                        )
                    except Exception:
                        pass
                    raise
                except asyncio.TimeoutError:
                    minutes = timeout_s // 60
                    seconds = timeout_s % 60
                    human = f"{minutes}m {seconds}s" if seconds else f"{minutes} minutes"
                    # Iter 288 — uncertain, NOT failed.  We don't
                    # know whether Betway recorded the slip; the
                    # client must poll + the user manually checks
                    # the Betway account.  No automatic retry.
                    result = {
                        "success": False, "uncertain": True,
                        "stage": "timeout",
                        "message": f"Betway automation timed out after {human} ({leg_count}-leg parlay). "
                                   "The bet may or may not have been placed — do NOT re-submit; check Betway.",
                        "bet_id": None, "booking_code": None, "screenshot_b64": "",
                    }
                except Exception as e:
                    logger.exception("betway worker crashed")
                    result = {
                        "success": False, "uncertain": True,
                        "stage": "worker_crash",
                        "message": str(e),
                        "bet_id": None, "booking_code": None, "screenshot_b64": "",
                    }
            finally:
                _queue_stop.set()
                try:
                    await queue_task
                except Exception:
                    pass

            status = (
                "placed" if result.get("success")
                else "uncertain" if result.get("uncertain")
                else "failed"
            )
            await db.betway_bets.update_one(
                {"id": bet_id_},
                {"$set": {
                    "status": status,
                    "stage": result.get("stage", "unknown"),
                    "progress": {
                        "phase": result.get("stage", "unknown"),
                        "detail": (result.get("message") or "")[:200],
                    },
                    "message": result.get("message", ""),
                    "bet_id_betway": result.get("bet_id"),
                    "booking_code": result.get("booking_code"),
                    "screenshot_b64": result.get("screenshot_b64", "") or "",
                    "skipped_selections": result.get("skipped_selections", []) or [],
                    "placed_selections": result.get("placed_selections", []) or [],
                    "settled_at": _iso_now(),
                    "updated_at": _iso_now(),
                    # Companion slip check failures: what Betway's slip showed.
                    **{k: result[k] for k in ("slip_state", "slip_text", "slip_legs")
                       if result.get(k) is not None},
                }},
            )
            try:
                from balance_capture import capture_balance_from_result
                await capture_balance_from_result(db, user["id"], result, source="bet_slip_placement",
                                                  last_bet_id=bet_id_)
            except Exception as bal_err:  # noqa: BLE001 — never affects the bet record
                logger.warning(f"bet slip: balance capture failed: {bal_err}")

        # Iter 288 fix — spawn the worker as a tracked task so the
        # shutdown hook can cancel it (uvicorn no longer waits 30s on
        # BackgroundTasks).  The worker's ``finally`` still writes an
        # ``uncertain`` state to the bet doc on cancellation.
        task = asyncio.create_task(_worker(bet_id, account, payload))
        _inflight_parlay_tasks.add(task)
        task.add_done_callback(_inflight_parlay_tasks.discard)
        return {
            "bet_id": bet_id,
            "status": "pending",
            "action": payload.action,
            "submission_id": payload.submission_id,
            "idempotent": False,
        }

    @router.get("/parlay/{bet_id}")
    async def get_parlay(bet_id: str, user=Depends(get_current_user)):
        doc = await db.betway_bets.find_one(
            {"id": bet_id, "user_id": user["id"]},
            {"_id": 0},
        )
        if not doc:
            raise HTTPException(status_code=404, detail="Bet not found")
        return doc

    @router.get("/parlay/{bet_id}/card.png")
    async def get_parlay_card(bet_id: str, user=Depends(get_current_user)):
        """Render the social-proof PNG for a parlay.

        - Immediately available after Place Bet (shows PENDING badge).
        - Auto-regenerates with a "WON" badge when the settlement job
          flips `settlement.verdict=won`.
        - Lost parlays return 410 Gone (frontend hides the share button).
        """
        from fastapi.responses import Response
        from parlay_card import render_parlay_card

        doc = await db.betway_bets.find_one(
            {"id": bet_id, "user_id": user["id"]}, {"_id": 0}
        )
        if not doc:
            raise HTTPException(status_code=404, detail="Bet not found")
        if doc.get("status") not in ("placed", "running"):
            raise HTTPException(
                status_code=409,
                detail=f"Parlay status='{doc.get('status')}' is not shareable",
            )
        try:
            png = render_parlay_card(doc, user_handle=user.get("email") or "")
        except ValueError:
            # Lost parlay — respectful silence (loss asymmetry)
            raise HTTPException(status_code=410, detail="Parlay settled as a loss — no card rendered")
        except Exception as e:
            logger.exception(f"card render failed for bet {bet_id}: {e}")
            raise HTTPException(status_code=500, detail="Card render failed")

        return Response(
            content=png,
            media_type="image/png",
            headers={
                "Cache-Control": "public, max-age=60, s-maxage=60",
                "Content-Disposition": f'inline; filename="ndakubet-parlay-{bet_id[:8]}.png"',
            },
        )

    @router.get("/parlay/{bet_id}/share")
    async def get_parlay_share_links(bet_id: str, user=Depends(get_current_user), request=None):
        """Return pre-composed share links (WhatsApp / Telegram / Twitter / native)."""
        doc = await db.betway_bets.find_one(
            {"id": bet_id, "user_id": user["id"]}, {"_id": 0}
        )
        if not doc:
            raise HTTPException(status_code=404, detail="Bet not found")
        if doc.get("status") not in ("placed", "running"):
            raise HTTPException(status_code=409, detail="Not shareable in this state")

        settlement = doc.get("settlement") or {}
        if (settlement.get("verdict") or "").lower() == "lost":
            raise HTTPException(status_code=410, detail="Lost — no share link")

        stake = float(doc.get("stake") or 0)
        legs = doc.get("selections") or []
        combined = 1.0
        for s in legs:
            o = s.get("odds")
            if isinstance(o, (int, float)) and o > 0:
                combined *= float(o)
        verdict = (settlement.get("verdict") or "").lower()
        if verdict == "won":
            headline = f"Just hit a {len(legs)}-leg parlay on NDAKUBET — won ${settlement.get('payout', stake*combined):.2f} off ${stake:.2f} 🏆"
        else:
            headline = f"Riding NDAKUBET's top-{len(legs)} parlay @ {combined:.2f}x — ${stake:.2f} to win ${stake*combined:.2f} 🎯"

        # Public card URL that social crawlers can fetch (no auth)
        import os as _os
        public_base = _os.environ.get("PUBLIC_BASE_URL", "").rstrip("/")
        card_url = f"{public_base}/api/betway/public/card/{bet_id}.png" if public_base else None

        body = headline + " ndakubet.com"
        import urllib.parse as _u
        q = _u.quote(body)
        return {
            "headline": headline,
            "card_url": card_url,
            "links": {
                "whatsapp": f"https://wa.me/?text={q}",
                "telegram": f"https://t.me/share/url?url={_u.quote('https://ndakubet.com')}&text={q}",
                "twitter":  f"https://twitter.com/intent/tweet?text={q}",
                "facebook": f"https://www.facebook.com/sharer/sharer.php?u={_u.quote('https://ndakubet.com')}&quote={q}",
            },
        }

    @router.get("/public/card/{bet_id}.png")
    async def public_parlay_card(bet_id: str):
        """Unauthenticated card endpoint for social-media crawlers.

        Safe: only `status='placed'` parlays that are NOT lost are served,
        and the PNG embeds NO account identifiers — just stake, odds, picks.
        """
        from fastapi.responses import Response
        from parlay_card import render_parlay_card

        doc = await db.betway_bets.find_one({"id": bet_id}, {"_id": 0, "screenshot_b64": 0})
        if not doc or doc.get("status") not in ("placed", "running"):
            raise HTTPException(status_code=404, detail="Not shareable")
        if ((doc.get("settlement") or {}).get("verdict") or "").lower() == "lost":
            raise HTTPException(status_code=404, detail="Not shareable")
        try:
            png = render_parlay_card(doc, user_handle="a NDAKUBET user")
        except ValueError:
            raise HTTPException(status_code=404, detail="Not shareable")
        except Exception as e:
            logger.exception(f"public card render failed for {bet_id}: {e}")
            raise HTTPException(status_code=500, detail="render failed")
        return Response(
            content=png, media_type="image/png",
            headers={"Cache-Control": "public, max-age=300"},
        )

    @router.get("/parlays")
    async def list_parlays(
        user=Depends(get_current_user),
        limit: int = 20,
        status: Optional[str] = None,
        stage: Optional[str] = None,
        before: Optional[str] = None,
    ):
        """2026-12-II — Slip History page uses this endpoint.  Added
        ``status`` / ``stage`` / ``before``-cursor filters and capped
        limit at 100.  Still user-scoped and still excludes
        ``screenshot_b64`` (heavy).
        """
        limit = max(1, min(limit, 100))
        q: Dict[str, Any] = {"user_id": user["id"]}
        if status:
            # Accept "failed" as an alias for every non-"placed" terminal
            # state the worker records.  Keeps the UI chip simple.
            if status == "failed":
                q["status"] = {"$in": ["failed", "error",
                                        "slip_verify_failed",
                                        "slip_build_failed"]}
            else:
                q["status"] = status
        if stage:
            q["stage"] = stage
        if before:
            q["created_at"] = {"$lt": before}
        cursor = db.betway_bets.find(
            q, {"_id": 0, "screenshot_b64": 0},
        ).sort("created_at", -1).limit(limit)
        return {"bets": await cursor.to_list(None)}

    @router.get("/parlays/{bet_id}/legs")
    async def get_parlay_legs(bet_id: str, user=Depends(get_current_user)):
        """2026-12-II — Return the legs of a Betway slip the LOGGED-IN
        user placed.  Each leg carries ``kickoff_utc`` and a
        ``started`` boolean looked up by ``match_id`` so the
        Re-add flow can skip legs whose match has already kicked
        off.  Never exposes slips belonging to other users.
        """
        doc = await db.betway_bets.find_one(
            {"id": bet_id, "user_id": user["id"]},
            {"_id": 0, "screenshot_b64": 0},
        )
        if not doc:
            raise HTTPException(404, "slip not found")
        raw_legs = (doc.get("placed_selections") or []) \
                   or (doc.get("selections") or [])
        # Collect match_ids so we can look up kickoff + status in ONE
        # round-trip (batches of ≤20 keep Mongo snappy on 18-leg slips).
        match_ids = [lg.get("match_id") for lg in raw_legs if lg.get("match_id")]
        match_rows: Dict[str, Dict[str, Any]] = {}
        if match_ids:
            async for m in db.matches.find(
                {"id": {"$in": match_ids}},
                {"_id": 0, "id": 1, "kickoff_utc": 1, "date": 1,
                 "status": 1, "fixture_id": 1},
            ):
                match_rows[m["id"]] = m
        now = _iso_now()
        legs_out: List[Dict[str, Any]] = []
        for lg in raw_legs:
            mid = lg.get("match_id")
            m = match_rows.get(mid) or {}
            ko = (m.get("kickoff_utc") or m.get("date")
                   or lg.get("kickoff_utc"))
            started = False
            if ko:
                try:
                    started = (str(ko) <= now) or bool(
                        m.get("status") and m["status"] != "NS"
                    )
                except Exception:
                    started = False
            legs_out.append({
                "match_id": mid,
                "fixture_id": lg.get("fixture_id") or m.get("fixture_id"),
                "home_team": lg.get("home_team"),
                "away_team": lg.get("away_team"),
                "league": lg.get("league"),
                "country": lg.get("country"),
                "market_label": lg.get("market_label"),
                "pick": lg.get("pick"),
                "line": lg.get("line"),
                "odds": lg.get("odds") or lg.get("clicked_button_odds"),
                "confidence": lg.get("confidence"),
                "kickoff_utc": ko,
                "started": bool(started),
                "match_status": m.get("status"),
                "failure_reason": lg.get("failure_reason"),
                "outcome": lg.get("outcome"),
            })
        return {
            "id": doc["id"],
            "source": "slip",
            "status": doc.get("status"),
            "stage": doc.get("stage"),
            "message": doc.get("message"),
            "created_at": doc.get("created_at"),
            "placed_at": doc.get("placed_at"),
            "stake": doc.get("stake"),
            "combined_odds": (
                (doc.get("slip_odds") or {}).get("combined_decimal")
                if isinstance(doc.get("slip_odds"), dict) else None
            ),
            "legs": legs_out,
        }

    @router.post("/diagnostic")
    async def run_diagnostic(bg: BackgroundTasks, user=Depends(get_current_user)):
        """Credential-free probe of Betway reachability + selector health.

        Fire-and-poll (same shape as /parlay) so long network waits never hit
        the ingress timeout. Returns { diag_id } immediately; poll GET
        /diagnostic/{diag_id}. Uses the user's saved Betway URL if present.
        """
        from betway_automation import run_betway_diagnostic

        account = await db.betway_accounts.find_one(
            {"user_id": user["id"]}, {"_id": 0, "betway_url": 1}
        )
        target_url = (account or {}).get("betway_url")

        diag_id = str(uuid.uuid4())
        now = _iso_now()
        await db.betway_diagnostics.insert_one({
            "id": diag_id,
            "user_id": user["id"],
            "status": "running",
            "target_url": target_url,
            "created_at": now,
            "updated_at": now,
            "report": None,
        })

        async def _worker(diag_id_: str, url_: Optional[str]):
            try:
                report = await asyncio.wait_for(
                    run_betway_diagnostic(betway_url=url_), timeout=90
                )
            except asyncio.TimeoutError:
                report = {
                    "reachable": False,
                    "target_url": url_,
                    "final_url": None,
                    "login_button_found": False,
                    "username_input_found": False,
                    "password_input_found": False,
                    "submit_button_found": False,
                    "captcha_detected": False,
                    "dom_probe": None,
                    "screenshot_b64": "",
                    "message": "Diagnostic exceeded 90s — Betway is likely unreachable from this network.",
                }
            except Exception as e:
                logger.exception("diagnostic worker crashed")
                report = {
                    "reachable": False,
                    "target_url": url_,
                    "final_url": None,
                    "login_button_found": False,
                    "username_input_found": False,
                    "password_input_found": False,
                    "submit_button_found": False,
                    "captcha_detected": False,
                    "dom_probe": None,
                    "screenshot_b64": "",
                    "message": f"Diagnostic crashed: {e}",
                }
            await db.betway_diagnostics.update_one(
                {"id": diag_id_},
                {"$set": {"status": "done", "report": report, "updated_at": _iso_now()}},
            )

        bg.add_task(_worker, diag_id, target_url)
        return {"diag_id": diag_id, "status": "running", "target_url": target_url}

    @router.get("/diagnostic/{diag_id}")
    async def get_diagnostic(diag_id: str, user=Depends(get_current_user)):
        doc = await db.betway_diagnostics.find_one(
            {"id": diag_id, "user_id": user["id"]},
            {"_id": 0},
        )
        if not doc:
            raise HTTPException(status_code=404, detail="Diagnostic not found")
        return doc

    # ───────────────────────────────────────────────────────────────
    # Availability cache — public (no auth) so the homepage can paint
    # "✓ On Betway" badges without requiring a login.
    # ───────────────────────────────────────────────────────────────
    @router.get("/availability/status")
    async def availability_status():
        """Diagnostic — returns cache age + per-league fixture counts."""
        from betway_availability import cache_status
        return cache_status()

    @router.post("/availability/refresh")
    async def availability_refresh(background_tasks: BackgroundTasks):
        """Manually trigger a Betway availability refresh in the
        background.  Useful after seeding new aliases / URL paths so the
        cache picks them up immediately instead of waiting for the next
        5-minute scheduled cycle."""
        # 2026-11 — runs in the dedicated background refresh thread (own
        # asyncio loop), never on the API loop / request thread pool.
        from betway_availability import trigger_background_refresh
        return trigger_background_refresh("manual")

    @router.get("/availability/sample")
    async def availability_sample():
        """Debug — returns first 3 cards per league (raw + normalised text)."""
        from betway_availability import cache_sample
        return cache_sample(3)

    @router.post("/availability/href")
    async def availability_href(q: AvailabilityQuery = Body(...)):
        """Diagnostic — returns the exact cached Betway event URL that
        the placement bot would jump to for each (home, away, league)
        tuple.  Lets us verify the cached-href routing path without
        actually placing a real-money bet."""
        from betway_availability import get_match_href
        out = []
        for m in q.matches:
            href = get_match_href(
                m.get("home_team") or "",
                m.get("away_team") or "",
                m.get("league"),
                country=m.get("country"),
            )
            out.append({
                "home_team": m.get("home_team"),
                "away_team": m.get("away_team"),
                "league": m.get("league"),
                "href": href,
                "absolute_url": (
                    f"https://betway.com{href}" if href and href.startswith("/")
                    else href
                ),
            })
        return {"results": out}

    @router.post("/availability/check")
    async def availability_check(q: AvailabilityQuery = Body(...)):
        """Batch-check a list of (home, away, league) tuples against the
        availability cache.  Returns {results: [bool|null]} in the same
        order — `null` means "cache doesn't know" (unmapped league or
        stale cache) so the frontend should leave the badge off."""
        from betway_availability import is_match_available
        out = []
        for m in q.matches:
            out.append(is_match_available(
                m.get("home_team") or "",
                m.get("away_team") or "",
                m.get("league"),
                country=m.get("country"),
            ))
        return {"results": out}

    # ───────────────────────────────────────────────────────────────
    # Iter 289 — 5-state eligibility check that Bet Slip uses in place
    # of the old boolean availability/check endpoint.  Reuses
    # autopilot's ``verdict`` + the availability cache so a selection
    # that passes here will pass autopilot too.
    # ───────────────────────────────────────────────────────────────
    @router.post("/eligibility")
    async def eligibility_check(q: EligibilityQuery = Body(...)):
        """Return a 5-state eligibility verdict per selection.

        ``results[i].state`` is one of:
          * ``selection_verified`` — Betway has the fixture AND the
            specific pick's odd is cached.
          * ``match_listed`` — fixture is on Betway's menu right now;
            individual market not checked (non-1X2).
          * ``league_supported`` — league passes autopilot's verdict
            but the specific fixture is unknown (stale cache, etc.).
            UI must NOT render a green "available" badge for this.
          * ``unavailable`` — explicitly rejected (league disabled,
            match not on Betway, etc.) with a machine ``reason``.
          * ``unknown`` — too little information to judge.
        """
        from betway_eligibility import check_many

        payload = [s.model_dump() for s in q.selections]
        results = await check_many(db, payload)
        return {"results": results}

    @router.post("/availability/odds")
    async def availability_odds(q: AvailabilityQuery = Body(...)):
        """Batch-fetch 1X2 decimal odds for a list of (home, away,
        league) tuples.  Returns:
            {results: [{home, draw, away, href} | null]}
        in the same order as the input.  `null` means the fixture
        isn't in cache OR odds couldn't be parsed."""
        from betway_availability import get_match_odds
        out = []
        for m in q.matches:
            out.append(get_match_odds(
                m.get("home_team") or "",
                m.get("away_team") or "",
                m.get("league"),
                country=m.get("country"),
            ))
        return {"results": out}

    # ───────────────────────────────────────────────────────────────
    # Team-alias learning system — public so the homepage can prompt
    # users to teach the matcher (PSG ≡ Paris Saint Germain etc.).
    # ───────────────────────────────────────────────────────────────
    @router.get("/availability/teams")
    async def availability_teams():
        """Return every team currently scraped on Betway, grouped by
        league.  Used by the alias-diff UI."""
        from betway_availability import all_teams
        return all_teams()

    @router.post("/aliases/diff")
    async def aliases_diff(q: AvailabilityQuery = Body(...)):
        """For each (home, away, league) tuple, return the best fuzzy
        match found on Betway plus a similarity score.  Pairs scoring
        below ~0.95 are candidates the user should TEACH the matcher
        (e.g. "PSG" → "Paris Saint Germain").  Pairs below ~0.6 are
        likely just not on Betway yet — flagged but not promoted."""
        from betway_availability import find_betway_match_for, get_match_href
        out = []
        for m in q.matches:
            h = m.get("home_team") or ""
            a = m.get("away_team") or ""
            lg = m.get("league")
            href = get_match_href(h, a, lg)
            best = find_betway_match_for(h, a, lg)
            out.append({
                "home_team": h,
                "away_team": a,
                "league": lg,
                "matched": href is not None,
                "best": best,
            })
        return {"results": out}

    @router.get("/aliases/pending")
    async def aliases_pending(home: str, away: str, league: str):
        """Return the alias-confirmation prompts for a single fixture
        that the matcher could not resolve.  Returns at most 2 questions
        ({source_name, betway_name, score}) — one per side that didn't
        match.  The frontend asks the user "is X the same as Y?" for
        each, then POSTs back to /aliases/confirm."""
        from betway_availability import find_betway_match_for, get_match_href
        from team_aliases import teams_equal, is_negative
        if get_match_href(home, away, league) is not None:
            return {"prompts": []}
        best = find_betway_match_for(home, away, league)
        if not best:
            return {"prompts": []}
        prompts = []
        for src, bw, score_key in (
            (home, best["betway_home"], "home_score"),
            (away, best["betway_away"], "away_score"),
        ):
            if not src or not bw:
                continue
            if teams_equal(src, bw):
                continue
            if is_negative(src, bw):
                continue
            sc = best.get(score_key, 0.0)
            # Don't bother asking for very low confidence — likely just
            # a different match that happens to be on the same league.
            if sc < 0.45:
                continue
            prompts.append({
                "source_name": src,
                "betway_name": bw,
                "league": league,
                "score": sc,
            })
        return {"prompts": prompts, "betway_match": best}

    @router.post("/aliases/confirm")
    async def aliases_confirm(payload: AliasConfirm = Body(...)):
        """Persist a user's "yes/no, these teams are the same/different"
        decision.  `betway_name` becomes the canonical (it's the form
        we'll be matching against in our own scrapes)."""
        from team_aliases import add_alias, index_size, negative_count
        await add_alias(
            canonical=payload.betway_name,
            alias=payload.source_name,
            same=payload.same,
        )
        return {
            "ok": True,
            "index_size": index_size(),
            "negative_count": negative_count(),
        }

    @router.get("/aliases/all")
    async def aliases_all():
        """Diagnostic — return every confirmed alias from MongoDB."""
        cur = db.team_aliases.find({}, {"_id": 0}).sort("canonical", 1)
        return {"aliases": [doc async for doc in cur]}

    @router.post("/aliases/backfill")
    async def aliases_backfill(payload: BackfillIn = Body(...)):
        """One-shot diff of every distinct team in the predictions
        collection against the live Betway team cache.

        For each prediction-side team:
        1. If it already canonicalises to a Betway team → skip.
        2. If best fuzzy score ≥ `auto_confirm_threshold` (default 0.95)
           → auto-confirm the alias and persist to MongoDB.
        3. If best fuzzy score is between `min_review_score` and
           `auto_confirm_threshold` → return as a "needs review" item
           for the user to confirm via the popup.
        4. Below `min_review_score` → ignored (likely just not on
           Betway right now).

        Returns:
            {
              auto_confirmed: [...],
              needs_review:   [...],
              skipped_unmatched_league: int,
              total_predictions_teams: int,
            }
        """
        from betway_availability import all_teams, _CACHE
        from team_aliases import (
            canonical_team, teams_similar, add_alias, is_negative,
            _basic_norm,
        )

        if _CACHE["updated_at"] == 0:
            raise HTTPException(503, "Betway availability cache empty — wait for first refresh")

        # 1) Pull every distinct (team, league) pair from predictions
        #    Note: predictions are stored by `match` referencing fixture
        #    documents.  Easiest source is the fixtures/matches collection.
        seen: Dict[str, Dict[str, str]] = {}
        async for doc in db.matches.find(
            {}, {"_id": 0, "home_team": 1, "away_team": 1, "league": 1}
        ).limit(5000):
            league = (doc.get("league") or {}).get("name") or ""
            for side in ("home_team", "away_team"):
                t = (doc.get(side) or {}).get("name") or ""
                if not t or not league:
                    continue
                key = f"{t}::{league}"
                if key not in seen:
                    seen[key] = {"team": t, "league": league}

        # 2) Build per-league lookup of Betway teams
        betway_per_league = all_teams()  # league(normalised) -> [team names]

        def _resolve_league_teams(lg: str) -> List[str]:
            from betway_availability import _normalize_team
            n = _normalize_team(lg)
            if n in betway_per_league:
                return betway_per_league[n]
            for k, v in betway_per_league.items():
                if n in k or k in n:
                    return v
            return []

        auto_confirmed = []
        needs_review = []
        skipped_no_league = 0

        for entry in seen.values():
            src = entry["team"]
            lg = entry["league"]
            betway_teams = _resolve_league_teams(lg)
            if not betway_teams:
                skipped_no_league += 1
                continue
            # If already resolves via existing index, skip.
            src_canon = canonical_team(src)
            if any(_basic_norm(bt) == src_canon for bt in betway_teams):
                continue
            if any(canonical_team(bt) == src_canon for bt in betway_teams):
                continue
            # Find best fuzzy candidate among this league's Betway teams
            best_score = 0.0
            best_betway = ""
            for bt in betway_teams:
                if is_negative(src, bt):
                    continue
                _, score = teams_similar(src, bt, threshold=0.0)
                if score > best_score:
                    best_score = score
                    best_betway = bt
            if not best_betway:
                continue
            if best_score >= payload.auto_confirm_threshold:
                if not payload.dry_run:
                    await add_alias(
                        canonical=best_betway,
                        alias=src,
                        same=True,
                    )
                auto_confirmed.append({
                    "source_name": src,
                    "betway_name": best_betway,
                    "league": lg,
                    "score": round(best_score, 3),
                })
            elif best_score >= payload.min_review_score:
                needs_review.append({
                    "source_name": src,
                    "betway_name": best_betway,
                    "league": lg,
                    "score": round(best_score, 3),
                })

        # Sort needs_review highest score first — most-likely-correct
        # questions get asked first.
        needs_review.sort(key=lambda x: x["score"], reverse=True)

        return {
            "auto_confirmed": auto_confirmed,
            "needs_review": needs_review,
            "skipped_unmatched_league": skipped_no_league,
            "total_predictions_teams": len(seen),
            "dry_run": payload.dry_run,
        }

    # ─────────────────────────────────────────────────────────────
    # Iter 296 — Unified placed-bet history
    # ─────────────────────────────────────────────────────────────
    # Combines CONFIRMED NDAKUBET bets from four sources into one
    # chronologically-sorted feed:
    #
    #   1. Bet Slip  (``betway_bets``)           action == "place"
    #                                            status ∈ {placed, uncertain,
    #                                                       running}
    #   2. Autopilot (``auto_bet_tickets``)      dry_run != True
    #                                            state ∈ {placed, settled,
    #                                                       needs_review}
    #   3. X5        (``x5_rollover_days``)      state ∈ {placed, needs_review}
    #   4. T20       (``t20_rollover_days``)     state ∈ {placed, needs_review}
    #
    # Failed / rejected / booking-code-only / dry-run jobs are EXCLUDED
    # — this is a confirmed-money history, not a submission log.
    #
    # For Bet-Slip partial slips we show only the legs actually placed
    # (``placed_selections``) rather than the whole requested selection
    # set, so the ledger reflects what Betway actually priced.
    #
    # Every leg is enriched with the shared ``parlay_tracker`` (one of
    # hit / miss / void / live / pending).  For rows past kickoff whose
    # outcome can't be loaded, the tracker is flipped to ``unknown`` so
    # the UI can render a neutral badge instead of an evergreen
    # "pending" that would never resolve.
    #
    # Pagination: cursor on ``placed_at`` (ISO string).  ``before`` is
    # the oldest timestamp the client has already seen; the response
    # returns up to ``limit`` records strictly older than that plus a
    # ``next_before`` cursor (or ``null`` when the feed is exhausted).
    @router.get("/history")
    async def get_betway_history(
        limit: int = 20,
        before: Optional[str] = None,
        user=Depends(get_current_user),
    ):
        from parlay_tracker import enrich_slip

        limit = max(1, min(int(limit or 20), 100))
        uid = user["id"]

        def _ts_before_filter(field: str) -> Dict[str, Any]:
            return {field: {"$lt": before}} if before else {}

        rows: List[Dict[str, Any]] = []

        # 1) Bet Slip — betway_bets ------------------------------------
        slip_q: Dict[str, Any] = {
            "user_id": uid,
            "status": {"$in": ["placed", "uncertain", "running"]},
            "action": "place",
        }
        if before:
            # "placed_at" preferred, fall back to "created_at" for older rows.
            slip_q["$or"] = [
                {"placed_at": {"$lt": before}},
                {"placed_at": {"$exists": False}, "created_at": {"$lt": before}},
            ]
        slip_cur = db.betway_bets.find(
            slip_q, {"_id": 0},
        ).sort([("placed_at", -1), ("created_at", -1)]).limit(limit + 1)
        async for doc in slip_cur:
            # Prefer the legs Betway actually accepted; fall back to the
            # whole requested slip if the worker didn't record a partial
            # set (e.g. early failure before the slip was read).
            norm_legs = _normalise_slip_legs(doc)
            rows.append({
                "source": "slip",
                "id": doc["id"],
                "placed_at": doc.get("placed_at") or doc.get("settled_at") or doc.get("created_at"),
                "stake": float(doc.get("stake") or 0),
                "receipt": doc.get("bet_id_betway") or doc.get("booking_code"),
                "status": doc.get("status"),
                "combined_odds": (
                    (doc.get("slip_odds") or {}).get("combined_decimal")
                    if isinstance(doc.get("slip_odds"), dict) else None
                ),
                "legs": norm_legs,
            })

        # 2) Autopilot — auto_bet_tickets ------------------------------
        ap_q: Dict[str, Any] = {
            "user_id": uid,
            "state": {"$in": ["placed", "settled", "needs_review"]},
            # dry_run: either missing or False — exclude booking-only runs.
            "$or": [{"dry_run": {"$exists": False}}, {"dry_run": {"$ne": True}}],
        }
        if before:
            ap_q["placed_at"] = {"$lt": before}
        ap_cur = db.auto_bet_tickets.find(
            ap_q, {"_id": 0},
        ).sort("placed_at", -1).limit(limit + 1)
        async for doc in ap_cur:
            req = doc.get("request") or {}
            leg = {
                "match_id": req.get("match_id"),
                "fixture_id": req.get("fixture_id"),
                "home_team": req.get("home_team"),
                "away_team": req.get("away_team"),
                "league": req.get("league"),
                "country": req.get("country"),
                "market_label": req.get("market_label"),
                "pick": req.get("pick"),
                "odds": req.get("odds"),
                "kickoff_utc": req.get("kickoff_utc"),
            }
            slip_odds = doc.get("slip_odds") or {}
            rows.append({
                "source": "autopilot",
                "id": doc.get("id"),
                "placed_at": doc.get("placed_at") or doc.get("updated_at"),
                "stake": float(doc.get("stake") or 0),
                "receipt": doc.get("betway_bet_id") or doc.get("booking_code"),
                "status": doc.get("state"),
                "combined_odds": (
                    slip_odds.get("combined_decimal") if isinstance(slip_odds, dict)
                    else None
                ) or (float(leg["odds"]) if leg.get("odds") else None),
                "legs": [leg],
            })

        # 3+4) X5 / T20 rollover — same shape on both collections -----
        for src_key, col in (("x5", "x5_rollover_days"), ("t20", "t20_rollover_days")):
            rr_q: Dict[str, Any] = {
                "user_id": uid,
                "state": {"$in": ["placed", "needs_review"]},
            }
            if before:
                rr_q["placed_at"] = {"$lt": before}
            rr_cur = db[col].find(rr_q, {"_id": 0}).sort(
                "placed_at", -1,
            ).limit(limit + 1)
            async for doc in rr_cur:
                legs = doc.get("legs") or []
                rows.append({
                    "source": src_key,
                    "id": doc.get("day_id") or doc.get("_id") or f"{src_key}-{doc.get('date')}",
                    "placed_at": doc.get("placed_at") or doc.get("created_at"),
                    "stake": float(doc.get("stake") or 0),
                    "receipt": doc.get("bet_id") or doc.get("booking_code"),
                    "status": doc.get("state"),
                    "combined_odds": doc.get("combined_live_odds"),
                    "legs": [
                        {
                            "match_id": lg.get("match_id"),
                            "fixture_id": lg.get("fixture_id"),
                            "home_team": lg.get("home_team"),
                            "away_team": lg.get("away_team"),
                            "league": lg.get("league"),
                            "country": lg.get("country"),
                            "market_label": lg.get("market_label"),
                            "pick": lg.get("pick"),
                            "odds": lg.get("odds"),
                            "kickoff_utc": lg.get("kickoff_utc"),
                        }
                        for lg in legs
                    ],
                })

        # Merge-sort by placed_at desc and apply pagination cutoff.
        rows.sort(
            key=lambda r: r.get("placed_at") or "",
            reverse=True,
        )
        page = rows[:limit]
        # Hit-tracker enrichment: run every row through enrich_slip so
        # each leg carries ``tracker`` + live-score fields, then flip
        # "pending" → "unknown" for legs where the match row couldn't
        # be loaded at all (``status is None``) — this is the
        # "unavailable results shown as unknown" rule.  A regular
        # pre-kickoff fixture keeps ``pending`` because its match
        # document IS available (status = "NS").
        enriched_page = []
        for r in page:
            slip_shape = {"legs": r["legs"]}
            try:
                await enrich_slip(db, slip_shape)
            except Exception:
                slip_shape = {"legs": r["legs"], "slip_tracker": "pending"}
            legs_out = slip_shape.get("legs") or []
            for lg in legs_out:
                if lg.get("tracker") == "pending" and lg.get("status") is None:
                    lg["tracker"] = "unknown"
            trackers = [lg.get("tracker") or "pending" for lg in legs_out]
            # Compute slip_tracker including unknown.
            if not trackers:
                st = "pending"
            elif any(t == "miss" for t in trackers):
                st = "miss"
            elif all(t == "hit" for t in trackers):
                st = "hit"
            elif any(t == "live" for t in trackers):
                st = "live"
            elif any(t == "unknown" for t in trackers):
                st = "unknown"
            elif any(t == "pending" for t in trackers):
                st = "pending"
            else:
                st = "void"
            r["legs"] = legs_out
            r["slip_tracker"] = st
            enriched_page.append(r)

        next_before = None
        if len(rows) > limit:
            # There is at least one row beyond this page — safe to paginate.
            last_ts = enriched_page[-1].get("placed_at") if enriched_page else None
            next_before = last_ts

        return {
            "items": enriched_page,
            "next_before": next_before,
            "limit": limit,
        }

    return router
