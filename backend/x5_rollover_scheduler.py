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
from typing import Any, Dict, List, Optional, Tuple

try:
    from zoneinfo import ZoneInfo  # py3.9+
except Exception:  # pragma: no cover
    ZoneInfo = None  # type: ignore

from x5_rollover_engine import (
    CONFIG_COL,
    CYCLES_COL,
    DAYS_COL,
    MAX_COMBINED_ODDS,
    MIN_COMBINED_ODDS,
    MIN_KICKOFF_LEAD_MIN,
    _parse_kickoff,
    build_search_subsets,
    drop_unplaceable_legs,
    filter_kickoff_window,
    load_x5_snapshot_picks,
    picks_to_parlay_selections,
    sort_by_confidence_desc,
    today_utc_str,
)
# Iter 94 — shared with auto_bet_engine.py / auto_bet_routes.py (ticket
# #288530) so Single/Parlay auto-bet and X5 Rollover use one definition of
# "Betway may have accepted this bet even though we can't confirm it."
from auto_bet_engine import bet_may_have_been_placed as _bet_may_have_been_placed

logger = logging.getLogger(__name__)

# ─── Retry-window state (process-local) ──────────────────────────────
# Terminal day cache: (user_id -> (local_date_str, outcome)).  Outcome
# "placed" or "expired" means we're done for the day; anything else
# (or missing) means the retry loop may try again.
_DAY_DONE: Dict[str, Tuple[str, str]] = {}
# Last-attempt wall-clock per user; used to enforce retry_interval_min.
_LAST_ATTEMPT_AT: Dict[str, datetime] = {}
# Backwards-compat alias for callers that pre-populate the cache to
# suppress the loop (e.g. tests).  Writing to this still prevents the
# scheduler from attempting the user today — we translate "today's date"
# into a terminal "placed" cache entry at import-time read sites below.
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

    # Short-circuit: terminal state already reached today?  Only
    # "placed" / "settled" / "expired" are terminal — the retry loop
    # may re-enter after a transient "skipped" or crashed "planning"
    # outcome (per 2026-11 retry-window spec).
    today_doc = None
    if cycle_id:
        today_doc = await _todays_day_doc(db, user_id, cycle_id, date_str)
    if today_doc and not dry_run and today_doc.get("state") in (
            "placed", "settled", "expired", "needs_review"
    ):
        envelope["stage"] = "already_handled"
        envelope["message"] = (
            f"Day {date_str} already in state '{today_doc.get('state')}' "
            f"on cycle {cycle_id} — refusing to double-bet."
        )
        envelope["day"] = today_doc
        envelope["duration_ms"] = int((time.time() - started) * 1000)
        return envelope

    # Load picks + candidate subsets.  Build on the server if no
    # Schedule-page snapshot exists yet (2026-11 autonomy spec — the
    # X5 flow must not depend on anyone opening the Schedule page).
    # Same "Only Betway-eligible leagues" switch Single uses (autopilot_config,
    # default ON).  OFF → X5 sees the full, unfiltered list.
    ap_cfg = await db.autopilot_config.find_one(
        {"user_id": user_id}, {"_id": 0, "only_betway_eligible_leagues": 1}
    ) or {}
    only_supported = bool(ap_cfg.get("only_betway_eligible_leagues", True))
    envelope["only_betway_supported"] = only_supported
    # 2026-02 — "Pick from" source: saved_list (default, Schedule snapshot)
    # or live_schedule (recompute X5 Odds list from today's live schedule
    # and freeze the chosen slip; no substitution from outside on retry).
    pick_from = str(cfg_doc.get("pick_from") or "saved_list").lower()
    if pick_from not in ("saved_list", "live_schedule"):
        pick_from = "saved_list"
    envelope["pick_from"] = pick_from
    try:
        if pick_from == "live_schedule":
            from x5_list_builder import build_x5_from_live_schedule
            snap_info = await build_x5_from_live_schedule(
                db, date_str, only_betway_supported=only_supported,
            )
        else:
            from x5_list_builder import build_or_load_x5_snapshot
            snap_info = await build_or_load_x5_snapshot(
                db, date_str, only_betway_supported=only_supported,
            )
        raw_picks = snap_info.get("picks") or []
        if snap_info.get("betway_filter_removed"):
            envelope["betway_filter_removed"] = snap_info["betway_filter_removed"]
        if raw_picks:
            logger.info(
                f"[x5-rollover] user={user_id[:8]} pick_from={pick_from} source="
                f"{snap_info.get('source')} picks={len(raw_picks)} "
                f"product={snap_info.get('product')}"
            )
    except Exception as be:
        logger.warning(f"[x5-rollover] list build failed ({pick_from}): {be}; "
                       f"falling back to existing snapshot")
        raw_picks = await load_x5_snapshot_picks(db, date_str)
    if not raw_picks and not envelope.get("betway_filter_removed"):
        envelope["stage"] = "no_picks"
        envelope["message"] = f"No x5 snapshot locked for {date_str}."
        envelope["duration_ms"] = int((time.time() - started) * 1000)
        return envelope
    filtered = filter_kickoff_window(raw_picks, min_minutes=kickoff_lead)
    # Ticket 288530 — drop legs from leagues the bot can't reach on Betway
    # Canada (same filter as the Single autopilot).  Re-applied here to
    # cover the fallback path that reads the stored snapshot directly.
    if only_supported:
        from betway_supported_leagues import filter_supported
        before = len(filtered)
        filtered, removed = await filter_supported(db, filtered)
        if removed:
            logger.info(
                f"[x5-rollover] user={user_id[:8]} betway-supported filter removed "
                f"{before - len(filtered)} of {before} pick(s): {removed}"
            )
            envelope["betway_filter_removed"] = {
                **(envelope.get("betway_filter_removed") or {}), **removed}
    if len(filtered) < min_legs:
        removed_any = bool(envelope.get("betway_filter_removed"))
        if only_supported and removed_any:
            envelope["stage"] = "not_enough_supported_games"
            envelope["message"] = (
                f"Not enough Betway-supported games: {len(filtered)} left after "
                f"dropping unsupported leagues {envelope['betway_filter_removed']} "
                f"and games inside the {kickoff_lead}-min kickoff lead; need ≥ {min_legs}."
            )
            envelope["skip_reason"] = "not_enough_betway_supported_games"
            if not dry_run and cycle_id:
                await _write_day(db, {
                    "day_id": _new_day_id(), "user_id": user_id,
                    "cycle_id": cycle_id, "date": date_str,
                    "state": "skipped",
                    "skip_reason": "not_enough_betway_supported_games",
                    "message": envelope["message"],
                    "stake": stake, "legs": [], "attempts": [],
                    "skipped_at": _iso_now(),
                })
        else:
            envelope["stage"] = "not_enough_picks"
            envelope["message"] = (
                f"Only {len(filtered)} pick(s) left after the kickoff-lead "
                f"({kickoff_lead} min) filter; need ≥ {min_legs}."
            )
        envelope["duration_ms"] = int((time.time() - started) * 1000)
        return envelope
    sorted_picks = sort_by_confidence_desc(filtered)
    # 2026-02 — Live-schedule mode freezes the slip to top-`max_legs` of the
    # pool.  Shrinks the candidate universe to exactly those legs so that
    # when a leg can't be placed we only ever drop legs from the frozen set
    # — we never substitute in the next-best pick from outside the slip.
    if pick_from == "live_schedule":
        sorted_picks = sorted_picks[:max_legs]
    subsets = build_search_subsets(sorted_picks, max_size=max_legs, min_size=min_legs)
    envelope["candidates_considered"] = len(sorted_picks)
    envelope["subsets_to_try"] = len(subsets)
    # Freeze the chosen legs so the UI can display them before placement.
    frozen_legs = [
        {"match_id": p.get("match_id"),
         "home": p.get("home"), "away": p.get("away"),
         "league_name": p.get("league_name"),
         "league_country": p.get("league_country"),
         "kickoff_iso": p.get("kickoff_iso"),
         "market_type": p.get("market_type"),
         "prediction": p.get("prediction"),
         "confidence": p.get("confidence")}
        for p in sorted_picks
    ]
    envelope["frozen_legs"] = frozen_legs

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
        "stake": stake,
        "min_odds": min_odds,
        "max_odds": max_odds,
        "legs": [],
        "frozen_legs": frozen_legs,
        "pick_from": pick_from,
        "bet_id": None,
        "combined_live_odds": None,
        "attempts": attempts,
    }
    # ── Iter 282 — atomic per-day placement claim ───────────────────
    # Before writing a "planning" doc and racing into Betway, run the
    # reaper to flip any interrupted-worker docs to needs_review, then
    # atomically claim today's day.  Two concurrent workers can NOT
    # both land a bet for the same (user, cycle, date).
    from rollover_placement_guard import (
        reap_stale_placings, claim_day_for_placement, finalize_placement,
        find_unsettled_prior_slip,
    )
    await reap_stale_placings(db, DAYS_COL)
    # ── Iter 283 — wait for settlement ───────────────────────────────
    # Refuse to place today's slip while any prior day in this cycle is
    # still unresolved (placed-not-yet-settled or needs_review).  The
    # rollover stake rolls forward from the prior outcome so placing
    # before settlement would use a stale stake and break the cycle.
    if cycle_id:
        blocker = await find_unsettled_prior_slip(
            db, days_col=DAYS_COL, user_id=user_id,
            cycle_id=cycle_id, date_str=date_str,
        )
        if blocker is not None:
            envelope["stage"] = "awaiting_settlement"
            envelope["blocker_date"] = blocker.get("date")
            envelope["blocker_state"] = blocker.get("state")
            envelope["blocker_bet_id"] = blocker.get("bet_id")
            envelope["day"] = blocker
            if blocker.get("state") == "needs_review":
                envelope["message"] = (
                    f"Previous slip for {blocker.get('date')} needs review "
                    "— resolve it on Betway before X5 can place the next day."
                )
            else:
                envelope["message"] = (
                    f"Previous slip for {blocker.get('date')} is still "
                    "awaiting settlement — X5 waits for it to decide before "
                    "rolling the next day."
                )
            envelope["duration_ms"] = int((time.time() - started) * 1000)
            return envelope
    claim = await claim_day_for_placement(
        db, days_col=DAYS_COL,
        user_id=user_id, cycle_id=cycle_id, date_str=date_str,
        planning_doc=planning_doc,
    )
    if not claim["ok"]:
        envelope["stage"] = claim["reason"]
        existing = claim.get("day") or {}
        envelope["day"] = existing
        envelope["message"] = (
            existing.get("message") or
            f"Day {date_str} claim refused ({claim['reason']}) — "
            "refusing to double-bet."
        )
        envelope["duration_ms"] = int((time.time() - started) * 1000)
        return envelope
    _placement_token = claim["token"]

    from betway_automation import run_betway_parlay, _american_to_decimal_str  # type: ignore

    # Ticket #288530 — PRESERVE the Auto-bet master switch across this run.
    # Previously we unconditionally set it ON before the slip and OFF
    # afterwards, which stopped Daily Autopilot every time X5 Rollover ran.
    # Now: save the user's current value, flip ON only if it isn't already,
    # and restore the ORIGINAL value in the `finally` below — regardless of
    # whether the attempt placed, skipped, timed out or crashed.
    _ab_prev_doc = await db.auto_bet_config.find_one(
        {"user_id": user_id}, {"_id": 0, "enabled": 1}
    )
    _ab_prev_enabled = bool((_ab_prev_doc or {}).get("enabled"))
    _ab_prev_existed = _ab_prev_doc is not None
    await db.auto_bet_config.update_one(
        {"user_id": user_id}, {"$set": {"enabled": True}}, upsert=True,
    )

    placed_result: Optional[Dict[str, Any]] = None
    uncertain_result: Optional[Dict[str, Any]] = None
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
                        app_user_id=user_id,
                    ),
                    timeout=300,
                )
            except asyncio.TimeoutError:
                result = {"success": False, "stage": "timeout",
                          "message": "Playwright run timed out after 300s"}
            except Exception as _run_err:  # ticket #288530
                result = {"success": False, "stage": "crash",
                          "message": f"Betway run crashed: {_run_err}"}
            attempts.append({
                "idx": idx,
                "n_legs": len(subset),
                "success": bool(result.get("success")),
                "stage": result.get("stage"),
                "message": result.get("message"),
                "bet_id": result.get("bet_id"),
                "slip_odds": result.get("slip_odds"),
                "skipped": [
                    {"home": s.get("home_team"), "away": s.get("away_team"),
                     "reason": s.get("reason")}
                    for s in (result.get("skipped_selections") or [])
                ],
            })
            # Persist attempts progressively so the UI sees progress
            await db[DAYS_COL].update_one(
                {"day_id": day_id}, {"$set": {"attempts": attempts}}
            )

            if result.get("success"):
                placed_result = result
                final_legs = selections
                break

            # Ticket #288530 - Place Bet may already have been accepted by Betway
            # (no confirmation seen, timeout, or crash after the click).  Never try
            # another slip or retry later today: that could place a second real bet.
            if _bet_may_have_been_placed(result):
                uncertain_result = result
                final_legs = selections
                logger.warning(
                    f"[x5-rollover] user={user_id[:8]} attempt {idx+1} ended at "
                    f"stage={result.get('stage')!r} after Place Bet may have been "
                    f"clicked - stopping for today (needs_review), no retry."
                )
                break

            stage = result.get("stage") or ""
            msg = (result.get("message") or "").lower()
            # Ticket 288530 — legs Betway couldn't add will fail again; drop
            # them and rebuild from the next-best picks (capped at 8 attempts).
            if stage in ("incomplete_slip", "slip_leg_missing") and len(attempts) < 8:
                remaining = drop_unplaceable_legs(
                    sorted_picks, result.get("skipped_selections"))
                if len(remaining) < len(sorted_picks):
                    logger.info(
                        f"[x5-rollover] user={user_id[:8]} dropping "
                        f"{len(sorted_picks) - len(remaining)} unplaceable leg(s); "
                        f"{len(remaining)} candidate(s) left"
                    )
                    sorted_picks = remaining
                    subsets[idx + 1:] = build_search_subsets(
                        sorted_picks, max_size=max_legs, min_size=min_legs)
                    continue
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
        # Restore the master switch to EXACTLY what it was before the run
        # (ticket #288530). The attempt may have placed, skipped, timed out
        # or crashed — in every path the user's original Auto-bet setting
        # survives.  If the config doc did not exist before we started, we
        # leave the upsert in place but set enabled back to False (its
        # natural default) so Daily Autopilot stays off.
        try:
            await db.auto_bet_config.update_one(
                {"user_id": user_id},
                {"$set": {"enabled": bool(_ab_prev_enabled)}},
            )
            logger.info(
                f"[x5-rollover] user={user_id[:8]} auto_bet.enabled "
                f"restored to {bool(_ab_prev_enabled)!r} "
                f"(pre-run doc_existed={_ab_prev_existed})"
            )
        except Exception as _rest_err:
            logger.exception(
                f"[x5-rollover] auto_bet.enabled restore failed: {_rest_err}"
            )

    duration_ms = int((time.time() - started) * 1000)

    # Capture live Betway balance so the Autopilot widget updates in
    # real time after every X5 placement attempt that reached Betway —
    # mirrors the single-bet and parlay-mode paths.
    try:
        from balance_capture import capture_balance_from_result
        if placed_result or uncertain_result:
            await capture_balance_from_result(
                db, user_id, placed_result or uncertain_result,
                source="x5_rollover_placement", last_bet_id=day_id,
            )
    except Exception as bal_err:
        logger.warning(f"[x5-rollover] balance capture failed: {bal_err}")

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
        placed_fields = {
            "legs": final_legs,
            "bet_id": placed_result.get("bet_id"),
            "booking_code": placed_result.get("booking_code"),
            "combined_live_odds": float(combined_live) if combined_live else None,
            "placed_at": _iso_now(),
            "message": placed_result.get("message"),
            "attempts": attempts,
        }
        # Iter 282 — CAS finalize on placing_token.  If the reaper
        # already flipped us to needs_review (long placement that
        # exceeded the staleness window), do NOT clobber it.
        wrote = await finalize_placement(
            db, days_col=DAYS_COL, token=_placement_token,
            new_state="placed", set_fields=placed_fields,
        )
        if wrote:
            envelope["stage"] = "placed"
            envelope["message"] = (
                f"Placed {len(final_legs)}-leg slip for ${stake:.2f} at live combined "
                f"odds {combined_live}."
            )
        else:
            envelope["stage"] = "needs_review"
            envelope["message"] = (
                "Placed on Betway but the day was already flagged needs_review "
                "(reaper race) — leaving the review doc intact.  Check My Bets."
            )
    elif uncertain_result is not None:
        review_fields = {
            "legs": final_legs,
            "message": (
                "Place Bet may have gone through on Betway but no confirmation was "
                "recorded. X5 stopped for today to avoid a second bet - check My Bets "
                "on Betway. Last result: "
                + str(uncertain_result.get("message") or uncertain_result.get("stage"))
            ),
            "attempts": attempts,
            "needs_review_at": _iso_now(),
            "needs_review_reason": "uncertain_place_result",
        }
        await finalize_placement(
            db, days_col=DAYS_COL, token=_placement_token,
            new_state="needs_review", set_fields=review_fields,
        )
        envelope["stage"] = "needs_review"
        envelope["message"] = review_fields["message"]
    else:
        reason = "all_attempts_failed"
        last_stage = (attempts[-1].get("stage") if attempts else "")
        last_msg = (attempts[-1].get("message") if attempts else "no attempt")
        if last_stage == "odds_rejected" and (
            "< min_odds" in (last_msg or "").lower() or "below" in (last_msg or "").lower()
        ):
            reason = "odds_below_band"
        skip_fields = {
            "skip_reason": reason,
            "message": last_msg,
            "attempts": attempts,
            "skipped_at": _iso_now(),
        }
        await finalize_placement(
            db, days_col=DAYS_COL, token=_placement_token,
            new_state="skipped", set_fields=skip_fields,
        )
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


# ─── Retry-window helpers ────────────────────────────────────────────


def _user_now_and_date(cfg: Dict[str, Any]) -> Tuple[datetime, datetime, str]:
    """Return (now_utc, now_local, local_date_str) for the user's config."""
    now_utc = datetime.now(timezone.utc)
    tz_name = cfg.get("daily_run_timezone") or "America/Toronto"
    if ZoneInfo is not None:
        try:
            tz = ZoneInfo(tz_name)
        except Exception:
            tz = timezone.utc
    else:
        tz = timezone.utc
    now_local = now_utc.astimezone(tz)
    return now_utc, now_local, now_local.strftime("%Y-%m-%d")


def _parse_hhmm(hhmm: Optional[str]) -> Tuple[int, int]:
    try:
        h, m = (hhmm or "09:00").split(":")
        return max(0, min(23, int(h))), max(0, min(59, int(m)))
    except Exception:
        return 9, 0


def _is_in_run_window(cfg: Dict[str, Any]) -> Tuple[bool, datetime, datetime, str]:
    """True iff the user's local wall-clock has passed ``daily_run_time``
    today.  Returns (in_window, now_utc, now_local, local_date_str)."""
    now_utc, now_local, local_date = _user_now_and_date(cfg)
    h, m = _parse_hhmm(cfg.get("daily_run_time"))
    start_local = now_local.replace(hour=h, minute=m, second=0, microsecond=0)
    return now_local >= start_local, now_utc, now_local, local_date


def _compute_cutoff_utc(
    picks: List[Dict[str, Any]],
    *,
    lead_min: int,
) -> Optional[datetime]:
    """The *latest usable kickoff* on the list minus ``lead_min``.

    Once wall-clock passes this instant every leg on the list is
    inside its lead window → nothing bookable left, scheduler stops
    retrying for the day.
    """
    kos: List[datetime] = []
    for p in picks:
        ko = _parse_kickoff(p.get("kickoff_iso"))
        if ko is not None:
            kos.append(ko)
    if not kos:
        return None
    return max(kos) - timedelta(minutes=lead_min)


async def _peek_picks_for_cutoff(
    db, cfg: Dict[str, Any], date_str: str,
) -> List[Dict[str, Any]]:
    """Iter 287 — read the pick list that matches ``cfg.pick_from`` so
    the cutoff calculation lines up with the picks placement will
    actually use.

    * ``pick_from == "live_schedule"`` → call
      ``build_x5_from_live_schedule`` (documented read-only, never
      writes ``daily_picks_snapshots``).  Returns its ``picks``.
    * Otherwise → ``load_x5_snapshot_picks`` (the Schedule-locked
      snapshot), existing behaviour.

    All failures are swallowed and logged; the caller gets an empty
    list, which degrades gracefully to "no cutoff known, keep
    retrying" — identical to the pre-fix empty-snapshot path.
    """
    pick_from = str(cfg.get("pick_from") or "saved_list").lower()
    if pick_from not in ("saved_list", "live_schedule"):
        pick_from = "saved_list"
    try:
        if pick_from == "live_schedule":
            from x5_list_builder import build_x5_from_live_schedule
            snap = await build_x5_from_live_schedule(db, date_str)
            return list(snap.get("picks") or [])
        return await load_x5_snapshot_picks(db, date_str)
    except Exception as e:
        logger.warning(
            f"[x5-rollover] cutoff peek failed "
            f"(pick_from={pick_from}, date={date_str}): {e}"
        )
        return []


async def _tick_user(db, cfg: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """Decide whether to call ``run_x5_day`` for one user right now.

    Returns the ``run_x5_day`` envelope when it was called, or a short
    dict describing why we skipped (for logging).  Updates
    ``_LAST_ATTEMPT_AT`` on every real attempt and ``_DAY_DONE`` on
    terminal outcomes.
    """
    user_id = cfg.get("user_id")
    if not user_id:
        return {"skip": "no_user_id"}

    in_window, now_utc, now_local, local_date = _is_in_run_window(cfg)
    if not in_window:
        return {"skip": "pre_window", "local": now_local.isoformat()}

    # Already finished today?
    done = _DAY_DONE.get(user_id)
    if done and done[0] == local_date:
        return {"skip": f"done_{done[1]}", "date": local_date}
    # Legacy suppress-today cache (backwards-compat with pre-retry
    # tests): translate presence into a terminal "placed" sentinel.
    if _LAST_TICK_DAY.get(user_id) == local_date:
        _DAY_DONE[user_id] = (local_date, "placed")
        return {"skip": "legacy_tick_cache", "date": local_date}

    # Enforce retry interval.
    retry_min = int(cfg.get("retry_interval_min") or 15)
    last = _LAST_ATTEMPT_AT.get(user_id)
    if last is not None and (now_utc - last) < timedelta(minutes=retry_min):
        return {"skip": "retry_cooldown",
                "waits_s": int((timedelta(minutes=retry_min) - (now_utc - last)).total_seconds())}

    # Peek at today's picks to compute the hard cutoff.  Iter 287:
    # honour ``cfg.pick_from`` so live_schedule users compute their
    # cutoff from the live builder, not an empty saved-list snapshot.
    raw_picks = await _peek_picks_for_cutoff(db, cfg, local_date)
    lead_min = int(cfg.get("kickoff_lead_min") or MIN_KICKOFF_LEAD_MIN)
    cutoff_lead_min = int(cfg.get("cutoff_before_last_kickoff_min") or 60)
    cutoff = _compute_cutoff_utc(raw_picks, lead_min=cutoff_lead_min)
    if cutoff is not None and now_utc >= cutoff:
        _DAY_DONE[user_id] = (local_date, "expired")
        logger.info(
            f"[x5-rollover] user={user_id[:8]} cutoff passed "
            f"(latest_ko-{cutoff_lead_min}min={cutoff.isoformat()}) — day expired"
        )
        return {"skip": "cutoff_passed", "cutoff_utc": cutoff.isoformat()}

    # Fire a real attempt.
    _LAST_ATTEMPT_AT[user_id] = now_utc
    try:
        env = await run_x5_day(db, user_id, trigger="scheduler",
                                date_str=local_date)
    except Exception as e:
        logger.exception(f"[x5-rollover] run_x5_day crashed user={user_id[:8]}: {e}")
        return {"skip": "crash", "err": str(e)}

    stage = env.get("stage") or ""
    # Cache terminal outcomes so we stop ticking.
    if stage in ("placed", "needs_review"):
        _DAY_DONE[user_id] = (local_date, stage)
    # Transient / retriable:
    #   no_picks, not_enough_picks, not_enough_supported_games (the saved
    #   list is never topped up; the day just keeps being skipped), already_handled,
    #   skipped (odds band miss), no_betway_account, disabled, no_config.
    # None of these are terminal — the loop keeps retrying every
    # retry_interval_min until "placed" or cutoff.
    return env


# ─── Main loop ───────────────────────────────────────────────────────


async def _loop(db) -> None:
    logger.info("[x5-rollover] scheduler loop started (retry-window mode)")
    # Iter 282 — one-time unique-index + reaper bootstrap so interrupted
    # workers cannot double-bet across replicas.
    try:
        from rollover_placement_guard import ensure_day_unique_index
        await ensure_day_unique_index(db, DAYS_COL)
    except Exception as idx_err:
        logger.warning(f"[x5-rollover] unique day index bootstrap: {idx_err}")
    # 2026-11 — leader-gated so a 2-replica deployment doesn't fire
    # X5 slips twice.  Settlement + reaping also run only on the leader
    # to avoid double balance captures.
    try:
        from leader_lease import is_leader_sync
    except Exception:  # pragma: no cover
        def is_leader_sync() -> bool:  # type: ignore
            return True
    while _ENABLED:
        try:
            if not is_leader_sync():
                await asyncio.sleep(30)
                continue
            # 1) Settle any already-placed day whose fixtures finished.
            await _settle_safely(db)

            # 2) Tick each enabled user — the per-user helper enforces
            #    the daily-run-time window and the 15-min retry cadence.
            async for cfg in db[CONFIG_COL].find({"enabled": True}, {"_id": 0}):
                try:
                    res = await _tick_user(db, cfg)
                    uid = (cfg.get("user_id") or "")[:8]
                    if res and "skip" in res:
                        logger.debug(f"[x5-rollover] user={uid} tick skipped: {res}")
                    elif res:
                        logger.info(
                            f"[x5-rollover] user={uid} stage={res.get('stage')} "
                            f"msg={res.get('message')}"
                        )
                except Exception as te:
                    logger.exception(
                        f"[x5-rollover] tick failed user={(cfg.get('user_id') or '')[:8]}: {te}"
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
