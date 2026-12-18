"""Top-20 Elite Rollover — scheduler.

Standalone copy of the X5 Rollover scheduler for the Top-20 Elite
list.  Reuses PURE helpers (combinatorial engine, kickoff/subset
helpers, Playwright-less logic from auto_bet_engine) from the X5
side — no modifications to any X5 or Betway module.

Collections: `t20_rollover_config`, `t20_rollover_cycles`,
`t20_rollover_days` (via `t20_rollover_engine`).
List source: `t20_list_builder.build_or_load_t20_snapshot` →
`top20_elite.select_top20_elite` + `betway_supported_leagues.verdict`.
"""
from __future__ import annotations

import asyncio
import logging
import time
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Tuple

try:
    from zoneinfo import ZoneInfo
except Exception:  # pragma: no cover
    ZoneInfo = None  # type: ignore

from auto_bet_engine import bet_may_have_been_placed as _bet_may_have_been_placed
from t20_rollover_engine import (
    CONFIG_COL,
    CYCLES_COL,
    DAYS_COL,
    MIN_COMBINED_ODDS,
    MAX_COMBINED_ODDS,
    MIN_KICKOFF_LEAD_MIN,
)
from x5_rollover_engine import (
    _parse_kickoff,
    build_search_subsets,
    drop_unplaceable_legs,
    filter_kickoff_window,
    picks_to_parlay_selections,
    sort_by_confidence_desc,
)

logger = logging.getLogger(__name__)

# Process-local retry-window state (per-user cadence + terminal cache).
_DAY_DONE: Dict[str, Tuple[str, str]] = {}
_LAST_ATTEMPT_AT: Dict[str, datetime] = {}
_ENABLED = True


def _iso_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _new_day_id() -> str:
    return "t20d_" + uuid.uuid4().hex[:16]


def _new_cycle_id() -> str:
    return "t20c_" + uuid.uuid4().hex[:16]


def today_utc_str() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d")


async def _get_or_create_active_cycle(db, user_id: str,
                                      starting_stake: float) -> Dict[str, Any]:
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
    logger.info(f"[t20-rollover] user={user_id[:8]} new cycle {cid} stake=${starting_stake}")
    return doc


async def _todays_day_doc(db, user_id: str, cycle_id: str, date_str: str
                          ) -> Optional[Dict[str, Any]]:
    return await db[DAYS_COL].find_one(
        {"user_id": user_id, "cycle_id": cycle_id, "date": date_str},
        {"_id": 0},
    )


async def _write_day(db, doc: Dict[str, Any]) -> None:
    await db[DAYS_COL].update_one(
        {"user_id": doc["user_id"], "cycle_id": doc["cycle_id"], "date": doc["date"]},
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
        logger.warning(f"[t20-rollover] decrypt failed user={user_id[:8]}: {e}")
        return None, None, None


# ────────────────────────────────────────────────────────────────────
# Core per-day runner — identical state-machine to run_x5_day
# ────────────────────────────────────────────────────────────────────


async def run_t20_day(db, user_id: str, *, trigger: str = "scheduler",
                      dry_run: bool = False, date_str: Optional[str] = None
                      ) -> Dict[str, Any]:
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
        envelope["message"] = "T20 Elite Rollover not configured — press Start Cycle first."
        envelope["duration_ms"] = int((time.time() - started) * 1000)
        return envelope
    if not dry_run and not cfg_doc.get("enabled"):
        envelope["stage"] = "disabled"
        envelope["message"] = "T20 Elite Rollover is OFF."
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

    today_doc = None
    if cycle_id:
        today_doc = await _todays_day_doc(db, user_id, cycle_id, date_str)
    if today_doc and not dry_run and today_doc.get("state") in (
            "placed", "settled", "expired", "needs_review"
    ):
        envelope["stage"] = "already_handled"
        envelope["message"] = (
            f"Day {date_str} already in state '{today_doc.get('state')}' on cycle "
            f"{cycle_id} — refusing to double-bet."
        )
        envelope["day"] = today_doc
        envelope["duration_ms"] = int((time.time() - started) * 1000)
        return envelope

    # ── Load today's T20 Elite list ───────────────────────────────────
    # 2026-02 — "Pick from" source: saved_list (default, Schedule-saved
    # Top 20 Elite New list) or live_schedule (recompute via
    # select_top20_elite on today's live schedule and freeze the slip).
    pick_from = str(cfg_doc.get("pick_from") or "saved_list").lower()
    if pick_from not in ("saved_list", "live_schedule"):
        pick_from = "saved_list"
    envelope["pick_from"] = pick_from
    try:
        if pick_from == "live_schedule":
            from t20_list_builder import build_t20_from_live_schedule
            snap_info = await build_t20_from_live_schedule(db, date_str)
        else:
            from t20_list_builder import build_or_load_t20_snapshot
            snap_info = await build_or_load_t20_snapshot(db, date_str)
        raw_picks = snap_info.get("picks") or []
        envelope["elite_source"] = snap_info.get("source")
        envelope["elite_total_before_filter"] = snap_info.get("total_before_filter")
        envelope["elite_dropped_betway_supported"] = snap_info.get("dropped_betway_supported") or []
        if raw_picks:
            logger.info(
                f"[t20-rollover] user={user_id[:8]} pick_from={pick_from} "
                f"source={snap_info.get('source')} picks={len(raw_picks)} dropped="
                f"{len(snap_info.get('dropped_betway_supported') or [])}"
            )
    except Exception as be:
        logger.exception(f"[t20-rollover] list build failed ({pick_from}): {be}")
        envelope["stage"] = "list_build_error"
        envelope["message"] = f"Failed to build T20 snapshot: {be}"
        envelope["duration_ms"] = int((time.time() - started) * 1000)
        return envelope
    if not raw_picks:
        envelope["stage"] = "no_picks"
        envelope["message"] = (
            f"No Top 20 Elite picks for {date_str} "
            f"(pick_from={pick_from})."
        )
        envelope["duration_ms"] = int((time.time() - started) * 1000)
        return envelope

    # ── Kickoff-lead filter ───────────────────────────────────────────
    filtered = filter_kickoff_window(raw_picks, min_minutes=kickoff_lead)
    if len(filtered) < min_legs:
        envelope["stage"] = "not_enough_picks"
        envelope["message"] = (
            f"Only {len(filtered)} pick(s) left after kickoff-lead "
            f"({kickoff_lead} min); need ≥ {min_legs}."
        )
        envelope["duration_ms"] = int((time.time() - started) * 1000)
        return envelope

    sorted_picks = sort_by_confidence_desc(filtered)
    # 2026-02 — Live-schedule mode freezes the slip to top-`max_legs` of
    # the pool so failed legs are only ever dropped, never substituted.
    if pick_from == "live_schedule":
        sorted_picks = sorted_picks[:max_legs]
    subsets = build_search_subsets(sorted_picks, max_size=max_legs, min_size=min_legs)
    envelope["candidates_considered"] = len(sorted_picks)
    envelope["subsets_to_try"] = len(subsets)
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

    # ── Dry-run stops here with the plan ──────────────────────────────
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
                     "conf": p.get("confidence"),
                     "league_name": p.get("league_name"),
                     "league_country": p.get("league_country")}
                    for p in s
                ]
                for s in subsets
            ],
        }
        envelope["duration_ms"] = int((time.time() - started) * 1000)
        return envelope

    # ── Real placement path ───────────────────────────────────────────
    username, password, bw_url = await _decrypt_betway(db, user_id)
    if not username:
        envelope["stage"] = "no_betway_account"
        envelope["message"] = "No Betway account linked / decrypt failed."
        envelope["duration_ms"] = int((time.time() - started) * 1000)
        return envelope

    day_id = _new_day_id()
    attempts: List[Dict[str, Any]] = []
    planning_doc = {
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
    # ── Iter 282 — atomic per-day placement claim (same pattern as X5) ──
    from rollover_placement_guard import (
        reap_stale_placings, claim_day_for_placement, finalize_placement,
        find_unsettled_prior_slip,
    )
    await reap_stale_placings(db, DAYS_COL)
    # ── Iter 283 — wait for settlement ───────────────────────────────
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
                    "— resolve it on Betway before T20 can place the next day."
                )
            else:
                envelope["message"] = (
                    f"Previous slip for {blocker.get('date')} is still "
                    "awaiting settlement — T20 waits for it to decide before "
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

    from betway_automation import run_betway_parlay, _american_to_decimal_str

    # Preserve Auto-bet master switch (same guard as X5).
    _ab_prev_doc = await db.auto_bet_config.find_one(
        {"user_id": user_id}, {"_id": 0, "enabled": 1}
    )
    _ab_prev_enabled = bool((_ab_prev_doc or {}).get("enabled"))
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
                f"[t20-rollover] user={user_id[:8]} attempt {idx+1}/{len(subsets)} "
                f"legs={len(subset)} stake=${stake:.2f}"
            )
            try:
                result = await asyncio.wait_for(
                    run_betway_parlay(
                        username=username, password=password, stake=stake,
                        selections=selections, betway_url=bw_url,
                        action="place", require_all_legs=True,
                        min_odds=min_odds, max_odds=max_odds,
                        app_user_id=user_id,
                    ),
                    timeout=300,
                )
            except asyncio.TimeoutError:
                result = {"success": False, "stage": "timeout",
                          "message": "Playwright run timed out after 300s"}
            except Exception as _run_err:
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
            await db[DAYS_COL].update_one(
                {"day_id": day_id}, {"$set": {"attempts": attempts}}
            )

            if result.get("success"):
                placed_result = result
                final_legs = selections
                break
            if _bet_may_have_been_placed(result):
                uncertain_result = result
                final_legs = selections
                logger.warning(
                    f"[t20-rollover] user={user_id[:8]} attempt {idx+1} ended at "
                    f"stage={result.get('stage')!r} after Place Bet may have been "
                    f"clicked — stopping for today (needs_review)."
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
                        f"[t20-rollover] user={user_id[:8]} dropping "
                        f"{len(sorted_picks) - len(remaining)} unplaceable leg(s); "
                        f"{len(remaining)} candidate(s) left"
                    )
                    sorted_picks = remaining
                    subsets[idx + 1:] = build_search_subsets(
                        sorted_picks, max_size=max_legs, min_size=min_legs)
                    continue
            if stage == "odds_rejected" and ("> max_odds" in msg or "above" in msg):
                continue
            if stage == "odds_rejected" and ("< min_odds" in msg or "below" in msg):
                break
            continue
    finally:
        try:
            await db.auto_bet_config.update_one(
                {"user_id": user_id},
                {"$set": {"enabled": bool(_ab_prev_enabled)}},
            )
        except Exception as _rest_err:
            logger.exception(
                f"[t20-rollover] auto_bet.enabled restore failed: {_rest_err}"
            )

    duration_ms = int((time.time() - started) * 1000)

    # Capture live Betway balance so the Autopilot widget updates in
    # real time after every T20 placement attempt that reached Betway —
    # mirrors the single-bet, parlay-mode and X5 paths.
    try:
        from balance_capture import capture_balance_from_result
        if placed_result or uncertain_result:
            await capture_balance_from_result(
                db, user_id, placed_result or uncertain_result,
                source="t20_rollover_placement", last_bet_id=day_id,
            )
    except Exception as bal_err:
        logger.warning(f"[t20-rollover] balance capture failed: {bal_err}")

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
        # Iter 282 — CAS finalize on placing_token (same as X5).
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
        review_msg = (
            "Place Bet may have gone through on Betway but no confirmation was "
            "recorded. T20 Rollover stopped for today to avoid a second bet — "
            "check My Bets on Betway. Last result: "
            + str(uncertain_result.get("message") or uncertain_result.get("stage"))
        )
        await finalize_placement(
            db, days_col=DAYS_COL, token=_placement_token,
            new_state="needs_review", set_fields={
                "legs": final_legs,
                "message": review_msg,
                "attempts": attempts,
                "needs_review_at": _iso_now(),
                "needs_review_reason": "uncertain_place_result",
            },
        )
        envelope["stage"] = "needs_review"
        envelope["message"] = review_msg
    else:
        reason = "all_attempts_failed"
        last_stage = (attempts[-1].get("stage") if attempts else "")
        last_msg = (attempts[-1].get("message") if attempts else "no attempt")
        if last_stage == "odds_rejected" and (
            "< min_odds" in (last_msg or "").lower() or "below" in (last_msg or "").lower()
        ):
            reason = "odds_below_band"
        await finalize_placement(
            db, days_col=DAYS_COL, token=_placement_token,
            new_state="skipped", set_fields={
                "skip_reason": reason,
                "message": last_msg,
                "attempts": attempts,
                "skipped_at": _iso_now(),
            },
        )
        envelope["stage"] = "skipped"
        envelope["message"] = (
            f"Day skipped ({reason}): {last_msg or 'see attempts'}."
        )

    envelope["day"] = await db[DAYS_COL].find_one({"day_id": day_id}, {"_id": 0})
    envelope["duration_ms"] = duration_ms
    return envelope


# ─── Retry-window helpers (identical shape to X5 for the routes) ─────


def _user_now_and_date(cfg: Dict[str, Any]) -> Tuple[datetime, datetime, str]:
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
    now_utc, now_local, local_date = _user_now_and_date(cfg)
    h, m = _parse_hhmm(cfg.get("daily_run_time"))
    start_local = now_local.replace(hour=h, minute=m, second=0, microsecond=0)
    return now_local >= start_local, now_utc, now_local, local_date


def _compute_cutoff_utc(picks: List[Dict[str, Any]], *, lead_min: int) -> Optional[datetime]:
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
    """Iter 287 — read the T20 pick list that matches ``cfg.pick_from``
    so the cutoff calculation lines up with the picks placement will
    actually use.

    * ``pick_from == "live_schedule"`` → call
      ``build_t20_from_live_schedule`` (documented read-only).
    * Otherwise → ``build_or_load_t20_snapshot`` (saved list).

    All failures are swallowed and logged; the caller gets an empty
    list, which degrades gracefully to "no cutoff known, keep
    retrying".
    """
    pick_from = str(cfg.get("pick_from") or "saved_list").lower()
    if pick_from not in ("saved_list", "live_schedule"):
        pick_from = "saved_list"
    try:
        if pick_from == "live_schedule":
            from t20_list_builder import build_t20_from_live_schedule
            snap = await build_t20_from_live_schedule(db, date_str)
        else:
            from t20_list_builder import build_or_load_t20_snapshot
            snap = await build_or_load_t20_snapshot(db, date_str)
        return list((snap or {}).get("picks") or [])
    except Exception as e:
        logger.warning(
            f"[t20-rollover] cutoff peek failed "
            f"(pick_from={pick_from}, date={date_str}): {e}"
        )
        return []


async def _tick_user(db, cfg: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """Per-user tick, mirrors X5's `_tick_user`."""
    user_id = cfg.get("user_id")
    if not user_id:
        return {"skip": "no_user_id"}
    in_window, now_utc, now_local, local_date = _is_in_run_window(cfg)
    if not in_window:
        return {"skip": "pre_window", "local": now_local.isoformat()}

    done = _DAY_DONE.get(user_id)
    if done and done[0] == local_date:
        return {"skip": f"done_{done[1]}", "date": local_date}

    retry_min = int(cfg.get("retry_interval_min") or 15)
    last = _LAST_ATTEMPT_AT.get(user_id)
    if last is not None and (now_utc - last) < timedelta(minutes=retry_min):
        return {"skip": "retry_cooldown"}

    # Iter 287 — honour cfg.pick_from (saved_list vs live_schedule).
    raw_picks = await _peek_picks_for_cutoff(db, cfg, local_date)
    lead_min = int(cfg.get("kickoff_lead_min") or MIN_KICKOFF_LEAD_MIN)
    cutoff_lead_min = int(cfg.get("cutoff_before_last_kickoff_min") or 60)
    cutoff = _compute_cutoff_utc(raw_picks, lead_min=cutoff_lead_min)
    if cutoff is not None and now_utc >= cutoff:
        _DAY_DONE[user_id] = (local_date, "expired")
        return {"skip": "cutoff_passed", "cutoff_utc": cutoff.isoformat()}

    _LAST_ATTEMPT_AT[user_id] = now_utc
    try:
        env = await run_t20_day(db, user_id, trigger="scheduler", date_str=local_date)
    except Exception as e:
        logger.exception(f"[t20-rollover] run_t20_day crashed user={user_id[:8]}: {e}")
        return {"skip": "crash", "err": str(e)}
    if env.get("stage") in ("placed", "needs_review"):
        _DAY_DONE[user_id] = (local_date, env.get("stage"))
    return env


async def _settle_safely(db) -> None:
    """Iter 285 — run the T20 settler against T20 collections.

    Was previously a no-op stub (import of ``settle_x5_days`` was never
    executed against T20 collections).  Now calls the dedicated
    ``t20_rollover_settler.settle_t20_days`` which mirrors X5's logic
    on ``t20_rollover_days`` / ``t20_rollover_cycles`` /
    ``t20_rollover_config``.  All failures are swallowed so a settler
    hiccup does not break the placement loop.
    """
    try:
        from t20_rollover_settler import settle_t20_days
        await settle_t20_days(db)
    except Exception as e:
        logger.warning(f"[t20-rollover] settle sweep err: {e}")


async def _loop(db) -> None:
    logger.info("[t20-rollover] scheduler loop started (retry-window mode)")
    # Iter 282 — one-time unique-index bootstrap so interrupted
    # workers cannot double-bet across replicas.
    try:
        from rollover_placement_guard import ensure_day_unique_index
        await ensure_day_unique_index(db, DAYS_COL)
    except Exception as idx_err:
        logger.warning(f"[t20-rollover] unique day index bootstrap: {idx_err}")
    # 2026-11 — leader-gated so a 2-replica deployment doesn't fire
    # T20 slips twice.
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
            # Iter 285 — settle any already-placed T20 day whose fixtures
            # finished, before ticking placement.  Mirrors X5's loop
            # shape so a win rolls stake forward in time for the next
            # placement attempt in the same tick.
            await _settle_safely(db)
            async for cfg in db[CONFIG_COL].find({"enabled": True}, {"_id": 0}):
                try:
                    res = await _tick_user(db, cfg)
                    uid = (cfg.get("user_id") or "")[:8]
                    if res and "skip" in res:
                        logger.debug(f"[t20-rollover] user={uid} skip: {res}")
                    elif res:
                        logger.info(
                            f"[t20-rollover] user={uid} stage={res.get('stage')} "
                            f"msg={res.get('message')}"
                        )
                except Exception as te:
                    logger.exception(f"[t20-rollover] tick err: {te}")
            await asyncio.sleep(60)
        except asyncio.CancelledError:
            logger.info("[t20-rollover] loop cancelled")
            raise
        except Exception as outer:
            logger.exception(f"[t20-rollover] outer err: {outer}")
            await asyncio.sleep(60)
    logger.info("[t20-rollover] loop exited")


def start_scheduler(app, db) -> None:
    """Iter 286 — Attach a FastAPI startup handler that spawns the T20
    rollover loop.  Mirrors ``x5_rollover_scheduler.start_scheduler``:

    * Honours ``DISABLE_T20_ROLLOVER_SCHEDULER=1`` as an emergency
      shut-off (no loop spawned, no DB touched).
    * Leader election + per-tick ``{enabled: True}`` filter still gate
      every placement — registering the scheduler does NOT auto-enable
      anybody.  Users with ``enabled=False`` are ignored.
    * Logs a one-line summary of how many ``enabled=True`` T20 configs
      exist at startup so operators see exactly which accounts the
      scheduler will tick.
    """
    import os

    if os.environ.get("DISABLE_T20_ROLLOVER_SCHEDULER") == "1":
        logger.info("[t20-rollover] scheduler disabled by env flag")
        return

    @app.on_event("startup")
    async def _spawn_t20():
        # Admin visibility only — no mutations.
        try:
            enabled_count = await db[CONFIG_COL].count_documents({"enabled": True})
            logger.info(
                f"[t20-rollover] scheduler starting — "
                f"{enabled_count} user(s) with enabled=True will be ticked "
                f"(leader-gated, wait-for-settlement enforced)."
            )
        except Exception as cnt_err:
            logger.warning(f"[t20-rollover] startup summary skipped: {cnt_err}")
        asyncio.create_task(_loop(db))


def start_t20_rollover_scheduler(db) -> None:
    """Backward-compat shim for callers that already use the old
    ``(db)``-only signature.  Prefer ``start_scheduler(app, db)``.
    """
    async def _spawn():
        asyncio.create_task(_loop(db))
    asyncio.create_task(_spawn())
