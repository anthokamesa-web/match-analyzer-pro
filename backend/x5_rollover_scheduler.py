"""Iter 248 — X5 Rollover (DC + HT) daily scheduler.

Once-per-day loop that, for every user with ``x5_rollover_config.enabled=True``:

  1. Finds the active cycle (``x5_rollover_cycles.status='active'``).
  2. Checks today's day doc.  If it's already in ``placing`` /
     ``placed`` / ``settled`` / ``skipped``, we stop (idempotent — no
     double betting).
  3. Loads today's locked ``x5`` picks via ``x5_rollover_engine``,
     filters out matches kicking off within ``kickoff_lead_min``
     minutes, sorts by confidence desc.
  4. Writes a ``planning`` day doc BEFORE touching Betway, so a crash
     mid-tick doesn't retry.
  5. Walks subsets from biggest (up to 5 legs) down to 2 legs; the
     only odds authority is Betway's live slip read via
     ``run_betway_parlay(action='place', min_odds=2.00, max_odds=3.00)``
     — the slip is dropped if its live combined price lies outside the
     band, so no bet is placed blind.
  6. On success flips the day to ``placed`` with the actual slip combined
     odds and ``bet_id``.  On "all attempts rejected because odds too
     low" flips to ``skipped`` (not a loss).

The settler runs separately (``x5_rollover_settler.settle_x5_days``)
and does the stake-rollover update after Betway confirms the win.
"""
from __future__ import annotations

import asyncio
import logging
import os
import time
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional

from x5_rollover_engine import (
    CONFIG_COL,
    CYCLES_COL,
    DAYS_COL,
    MAX_COMBINED_ODDS,
    MIN_COMBINED_ODDS,
    MIN_KICKOFF_LEAD_MIN,
    build_search_subsets,
    filter_kickoff_window,
    load_x5_snapshot_picks,
    picks_to_parlay_selections,
    sort_by_confidence_desc,
    today_utc_str,
)

logger = logging.getLogger(__name__)

# Last-tick cache (process-local).  Keep it per-day so a single
# `placing` attempt per user per day is enough.
_LAST_TICK_DAY: Dict[str, str] = {}
_ENABLED = True


def disable_scheduler_for_tests() -> None:
    global _ENABLED
    _ENABLED = False


def _iso_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _new_day_id() -> str:
    return "x5d_" + uuid.uuid4().hex[:16]


def _new_cycle_id() -> str:
    return "x5c_" + uuid.uuid4().hex[:16]


async def _get_or_create_active_cycle(db, user_id: str,
                                      starting_stake: float) -> Dict[str, Any]:
    """Return the (single) active cycle for ``user_id``, creating one
    if none exists yet.  A cycle ends when any day loses — the next
    call then starts a fresh cycle at ``starting_stake``."""
    doc = await db[CYCLES_COL].find_one(
        {"user_id": user_id, "status": "active"}, {"_id": 0},
    )
    if doc:
        return doc
    cid = _new_cycle_id()
    doc = {
        "cycle_id": cid,
        "user_id": user_id,
        "status": "active",
        "starting_stake": float(starting_stake),
        "net_pnl": 0.0,
        "started_at": _iso_now(),
        "ended_at": None,
        "ended_reason": None,
    }
    await db[CYCLES_COL].insert_one(dict(doc))
    await db[CONFIG_COL].update_one(
        {"user_id": user_id},
        {"$set": {"current_cycle_id": cid, "current_stake": float(starting_stake)}},
        upsert=True,
    )
    logger.info(f"[x5-rollover] user={user_id[:8]} new cycle {cid} stake=${starting_stake}")
    return doc


async def _todays_day_doc(db, user_id: str, cycle_id: str, date_str: str
                          ) -> Optional[Dict[str, Any]]:
    return await db[DAYS_COL].find_one(
        {"user_id": user_id, "cycle_id": cycle_id, "date": date_str},
        {"_id": 0},
    )


async def _write_day(db, doc: Dict[str, Any]) -> None:
    """Upsert the current day doc keyed on (user_id, cycle_id, date)."""
    await db[DAYS_COL].update_one(
        {"user_id": doc["user_id"],
         "cycle_id": doc["cycle_id"],
         "date": doc["date"]},
        {"$set": doc},
        upsert=True,
    )


async def _decrypt_betway(db, user_id: str):
    account = await db.betway_accounts.find_one({"user_id": user_id})
    if not account:
        return None, None, None
    try:
        from routes.auto_bet_routes import decrypt_pair
        username, password = decrypt_pair(
            account["enc_username"], account["enc_password"]
        )
        return username, password, account.get("betway_url")
    except Exception as e:
        logger.warning(f"[x5-rollover] decrypt failed user={user_id[:8]}: {e}")
        return None, None, None


async def run_x5_day(db, user_id: str, *, trigger: str = "scheduler",
                     dry_run: bool = False, date_str: Optional[str] = None
                     ) -> Dict[str, Any]:
    """Place (or dry-run) today's X5 Rollover slip for ``user_id``.

    Returns an envelope describing exactly what was decided and why so
    the route handler can forward it to the UI.
    """
    started = time.time()
    date_str = date_str or today_utc_str()
    envelope: Dict[str, Any] = {
        "trigger": trigger,
        "at": _iso_now(),
        "user_id": user_id,
        "date": date_str,
        "dry_run": dry_run,
        "stage": None,
        "message": None,
        "day": None,
        "duration_ms": 0,
    }

    cfg_doc = await db[CONFIG_COL].find_one({"user_id": user_id}, {"_id": 0})
    if not cfg_doc:
        envelope["stage"] = "no_config"
        envelope["message"] = "X5 Rollover not configured — press Start Cycle first."
        envelope["duration_ms"] = int((time.time() - started) * 1000)
        return envelope
    if not dry_run and not cfg_doc.get("enabled"):
        envelope["stage"] = "disabled"
        envelope["message"] = "X5 Rollover is OFF."
        envelope["duration_ms"] = int((time.time() - started) * 1000)
        return envelope

    starting_stake = float(cfg_doc.get("starting_stake") or 10.0)
    max_stake = float(cfg_doc.get("max_stake") or 500.0)
    current_stake = float(cfg_doc.get("current_stake") or starting_stake)
    stake = min(max(current_stake, 0.01), max_stake)
    kickoff_lead = int(cfg_doc.get("kickoff_lead_min") or MIN_KICKOFF_LEAD_MIN)
    min_odds = float(cfg_doc.get("min_combined_odds") or MIN_COMBINED_ODDS)
    max_odds = float(cfg_doc.get("max_combined_odds") or MAX_COMBINED_ODDS)
    max_legs = int(cfg_doc.get("max_legs") or 5)
    min_legs = max(2, int(cfg_doc.get("min_legs") or 2))

    # Only materialize/open a cycle on a real tick. A dry run must be
    # purely read-only against x5_rollover_cycles so repeated preview
    # clicks don't leave orphan cycles behind.
    if dry_run:
        cycle = await db[CYCLES_COL].find_one(
            {"user_id": user_id, "status": "active"}, {"_id": 0},
        )
        cycle_id = cycle["cycle_id"] if cycle else None
    else:
        cycle = await _get_or_create_active_cycle(db, user_id, starting_stake)
        cycle_id = cycle["cycle_id"]
    envelope["cycle_id"] = cycle_id
    envelope["stake"] = stake

    # Short-circuit: today already handled on this cycle?
    today_doc = None
    if cycle_id:
        today_doc = await _todays_day_doc(db, user_id, cycle_id, date_str)
    if today_doc and not dry_run and today_doc.get("state") in (
            "planning", "placing", "placed", "settled", "skipped"
    ):
        envelope["stage"] = "already_handled"
        envelope["message"] = (
            f"Day {date_str} already in state '{today_doc.get('state')}' "
            f"on cycle {cycle_id} — refusing to double-bet."
        )
        envelope["day"] = today_doc
        envelope["duration_ms"] = int((time.time() - started) * 1000)
        return envelope

    # Load picks + candidate subsets
    raw_picks = await load_x5_snapshot_picks(db, date_str)
    if not raw_picks:
        envelope["stage"] = "no_picks"
        envelope["message"] = f"No x5 snapshot locked for {date_str}."
        envelope["duration_ms"] = int((time.time() - started) * 1000)
        return envelope
    filtered = filter_kickoff_window(raw_picks, min_minutes=kickoff_lead)
    if len(filtered) < min_legs:
        envelope["stage"] = "not_enough_picks"
        envelope["message"] = (
            f"Only {len(filtered)} pick(s) left after kickoff-lead filter "
            f"({kickoff_lead} min); need ≥ {min_legs}."
        )
        envelope["duration_ms"] = int((time.time() - started) * 1000)
        return envelope
    sorted_picks = sort_by_confidence_desc(filtered)
    subsets = build_search_subsets(sorted_picks, max_size=max_legs, min_size=min_legs)
    envelope["candidates_considered"] = len(sorted_picks)
    envelope["subsets_to_try"] = len(subsets)

    # Dry-run — stop here with a plan + the subset the scheduler WOULD try first.
    if dry_run:
        envelope["stage"] = "dry_run_plan"
        envelope["message"] = (
            f"Dry-run plan: would try {len(subsets)} subset(s) starting with "
            f"{len(subsets[0])} legs for ${stake:.2f}, band [{min_odds}, {max_odds}]."
        )
        envelope["plan"] = {
            "stake": stake,
            "min_odds": min_odds,
            "max_odds": max_odds,
            "subsets": [
                [
                    {"match_id": p.get("match_id"),
                     "home": p.get("home"), "away": p.get("away"),
                     "market": p.get("market_type"),
                     "pick": p.get("prediction"),
                     "conf": p.get("confidence")}
                    for p in s
                ]
                for s in subsets
            ],
        }
        envelope["duration_ms"] = int((time.time() - started) * 1000)
        return envelope

    # ── Real placement path ─────────────────────────────────────
    username, password, bw_url = await _decrypt_betway(db, user_id)
    if not username:
        envelope["stage"] = "no_betway_account"
        envelope["message"] = "No Betway account linked / decrypt failed."
        envelope["duration_ms"] = int((time.time() - started) * 1000)
        return envelope

    day_id = _new_day_id()
    attempts: List[Dict[str, Any]] = []
    planning_doc: Dict[str, Any] = {
        "day_id": day_id,
        "user_id": user_id,
        "cycle_id": cycle_id,
        "date": date_str,
        "state": "planning",
        "stake": stake,
        "min_odds": min_odds,
        "max_odds": max_odds,
        "legs": [],
        "bet_id": None,
        "combined_live_odds": None,
        "attempts": attempts,
        "created_at": _iso_now(),
    }
    await _write_day(db, planning_doc)

    from betway_automation import run_betway_parlay, _american_to_decimal_str  # type: ignore

    # Flip auto_bet.enabled on just for this slip so the auto-bet gate
    # inside the Playwright runner doesn't short-circuit us (matches the
    # existing autopilot parlay flow in live_iter242_autopilot_parlay.py).
    await db.auto_bet_config.update_one(
        {"user_id": user_id}, {"$set": {"enabled": True}}, upsert=True,
    )

    placed_result: Optional[Dict[str, Any]] = None
    final_legs: List[Dict[str, Any]] = []
    try:
        for idx, subset in enumerate(subsets):
            selections = picks_to_parlay_selections(subset)
            logger.info(
                f"[x5-rollover] user={user_id[:8]} attempt {idx+1}/{len(subsets)} "
                f"legs={len(subset)} stake=${stake:.2f}"
            )
            try:
                result = await asyncio.wait_for(
                    run_betway_parlay(
                        username=username, password=password, stake=stake,
                        selections=selections, betway_url=bw_url,
                        action="place",
                        require_all_legs=True,
                        min_odds=min_odds, max_odds=max_odds,
                    ),
                    timeout=300,
                )
            except asyncio.TimeoutError:
                result = {"success": False, "stage": "timeout",
                          "message": "Playwright run timed out after 300s"}
            attempts.append({
                "idx": idx,
                "n_legs": len(subset),
                "success": bool(result.get("success")),
                "stage": result.get("stage"),
                "message": result.get("message"),
                "bet_id": result.get("bet_id"),
                "slip_odds": result.get("slip_odds"),
            })
            # Persist attempts progressively so the UI sees progress
            await db[DAYS_COL].update_one(
                {"day_id": day_id}, {"$set": {"attempts": attempts}}
            )

            if result.get("success"):
                placed_result = result
                final_legs = selections
                break

            stage = result.get("stage") or ""
            msg = (result.get("message") or "").lower()
            # odds > max → drop lowest conf (next subset is already smaller)
            if stage == "odds_rejected" and ("> max_odds" in msg or "above" in msg):
                continue
            # odds < min → smaller subsets will be even lower, abort day
            if stage == "odds_rejected" and ("< min_odds" in msg or "below" in msg):
                logger.info(
                    f"[x5-rollover] user={user_id[:8]} day skipped — "
                    f"biggest subset already < {min_odds}"
                )
                break
            # slip construction failed (leg missing, blacklisted market, …)
            # — retry with a smaller slate.
            continue
    finally:
        await db.auto_bet_config.update_one(
            {"user_id": user_id}, {"$set": {"enabled": False}},
        )

    duration_ms = int((time.time() - started) * 1000)

    if placed_result and placed_result.get("success"):
        combined_live = None
        try:
            slip_odds = placed_result.get("slip_odds") or {}
            combined_live = slip_odds.get("combined_decimal")
            if combined_live is None:
                combined_am = (
                    (placed_result.get("placed_selections") or [{}])[-1]
                    .get("slip_combined_american")
                )
                combined_live = _american_to_decimal_str(combined_am)
        except Exception:
            combined_live = None
        placed_doc = {
            "state": "placed",
            "legs": final_legs,
            "bet_id": placed_result.get("bet_id"),
            "booking_code": placed_result.get("booking_code"),
            "combined_live_odds": float(combined_live) if combined_live else None,
            "placed_at": _iso_now(),
            "message": placed_result.get("message"),
            "attempts": attempts,
        }
        await db[DAYS_COL].update_one({"day_id": day_id}, {"$set": placed_doc})
        envelope["stage"] = "placed"
        envelope["message"] = (
            f"Placed {len(final_legs)}-leg slip for ${stake:.2f} at live combined "
            f"odds {combined_live}."
        )
    else:
        reason = "all_attempts_failed"
        last_stage = (attempts[-1].get("stage") if attempts else "")
        last_msg = (attempts[-1].get("message") if attempts else "no attempt")
        if last_stage == "odds_rejected" and (
            "< min_odds" in (last_msg or "").lower() or "below" in (last_msg or "").lower()
        ):
            reason = "odds_below_band"
        skip_doc = {
            "state": "skipped",
            "skip_reason": reason,
            "message": last_msg,
            "attempts": attempts,
            "skipped_at": _iso_now(),
        }
        await db[DAYS_COL].update_one({"day_id": day_id}, {"$set": skip_doc})
        envelope["stage"] = "skipped"
        envelope["message"] = (
            f"Day skipped ({reason}): {last_msg or 'see attempts'}."
        )

    envelope["day"] = await db[DAYS_COL].find_one({"day_id": day_id}, {"_id": 0})
    envelope["duration_ms"] = duration_ms
    return envelope


async def _settle_safely(db) -> None:
    try:
        from x5_rollover_settler import settle_x5_days
        summary = await settle_x5_days(db)
        if any(summary.get(k) for k in ("settled_won", "settled_lost")):
            logger.info(f"[x5-rollover] settle summary: {summary}")
    except Exception as e:
        logger.warning(f"[x5-rollover] settle err: {e}")


async def _loop(db) -> None:
    logger.info("[x5-rollover] scheduler loop started")
    while _ENABLED:
        try:
            # 1) Settle any already-placed day whose fixtures finished.
            await _settle_safely(db)

            # 2) Tick every enabled user at most once per day.
            today = today_utc_str()
            async for cfg in db[CONFIG_COL].find({"enabled": True}, {"_id": 0}):
                user_id = cfg.get("user_id")
                if not user_id:
                    continue
                last_day = _LAST_TICK_DAY.get(user_id)
                if last_day == today:
                    continue
                try:
                    env = await run_x5_day(db, user_id, trigger="scheduler")
                    _LAST_TICK_DAY[user_id] = today
                    logger.info(
                        f"[x5-rollover] user={user_id[:8]} stage={env.get('stage')} "
                        f"msg={env.get('message')}"
                    )
                except Exception as te:
                    logger.exception(
                        f"[x5-rollover] tick failed user={user_id[:8]}: {te}"
                    )
            await asyncio.sleep(60)
        except asyncio.CancelledError:
            logger.info("[x5-rollover] loop cancelled")
            raise
        except Exception as outer:
            logger.exception(f"[x5-rollover] outer err: {outer}")
            await asyncio.sleep(60)
    logger.info("[x5-rollover] loop exited (disabled)")


def start_scheduler(app, db) -> None:
    """Attach a startup handler to spawn the x5 rollover loop."""
    if os.environ.get("DISABLE_X5_ROLLOVER_SCHEDULER") == "1":
        logger.info("[x5-rollover] scheduler disabled by env flag")
        return

    @app.on_event("startup")
    async def _spawn_x5():
        asyncio.create_task(_loop(db))
