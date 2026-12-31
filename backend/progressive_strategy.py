"""
Progressive Daily Auto-Betting Strategy (Module 2).

Daily engine that:
  1. Reads each opted-in user's strategy config.
  2. Pulls today's top Double Chance + Halftime picks.
  3. Filters to picks available on Betway (via betway_availability cache).
  4. Computes stake (fixed | percent_balance | multiplier of last_win).
  5. Calls the same /api/betway/parlay code path to place the parlay.
  6. Persists per-run audit (`strategy_runs`) and per-week roll-ups.

Safety:
  - Hard ceiling: `max_daily_stake` capped at $50 by default.
  - Stop-loss: aborts placement when last 3 runs all lost (recency-only).
  - Cooldown: refuses to fire twice the same UTC day.
  - Min confidence floor (default 75%) — never wagers on a low-conf leg.
"""
from __future__ import annotations

import asyncio
import logging
import uuid
from datetime import datetime, timezone, timedelta
from typing import Any, Dict, List, Optional
from hidden_picks import drop_hidden, refresh as refresh_hidden

logger = logging.getLogger(__name__)


# Default config — applied when a user toggles enabled=true without a
# saved override.
DEFAULT_CONFIG: Dict[str, Any] = {
    "enabled": False,
    "stake_mode": "fixed",        # fixed | percent_balance | multiplier
    "stake_value": 5.0,            # USD when fixed; 0..1 when percent
    "max_daily_stake": 50.0,
    "min_confidence": 75.0,        # confidence floor per leg
    "markets": ["double_chance", "halftime"],  # which compilers to draw from
    "max_legs": 3,                 # parlay leg count (1–6 sane range)
    "stop_loss_threshold": 3,      # consecutive losses before pause
    "auto_place": False,           # require explicit user toggle to actually fire
    "review_day_of_week": 0,       # 0=Mon weekly review email
}


def _strip_id(doc: Dict[str, Any]) -> Dict[str, Any]:
    """Drop the bson ObjectId that motor adds in-place during insert_one()."""
    doc.pop("_id", None)
    return doc


def _iso_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _today_utc() -> str:
    return datetime.now(timezone.utc).date().isoformat()


async def get_user_config(db, user_id: str) -> Dict[str, Any]:
    """Return the user's strategy config, merged on top of DEFAULT_CONFIG."""
    doc = await db.progressive_strategy_configs.find_one(
        {"user_id": user_id}, {"_id": 0}
    )
    cfg = dict(DEFAULT_CONFIG)
    if doc:
        cfg.update({k: v for k, v in doc.items() if k in DEFAULT_CONFIG})
    return cfg


async def save_user_config(db, user_id: str, patch: Dict[str, Any]) -> Dict[str, Any]:
    """Persist a partial config update for a user."""
    allowed = {k: v for k, v in patch.items() if k in DEFAULT_CONFIG}
    allowed["user_id"] = user_id
    allowed["updated_at"] = _iso_now()
    await db.progressive_strategy_configs.update_one(
        {"user_id": user_id},
        {"$set": allowed, "$setOnInsert": {"created_at": _iso_now()}},
        upsert=True,
    )
    return await get_user_config(db, user_id)


async def _recent_outcomes(db, user_id: str, limit: int = 5) -> List[str]:
    """Return verdicts ('won'|'lost'|'pending') for this user's last N strategy
    runs, newest first."""
    cur = db.progressive_strategy_runs.find(
        {"user_id": user_id, "status": "placed"},
        {"_id": 0, "verdict": 1, "created_at": 1},
    ).sort("created_at", -1).limit(limit)
    return [(d.get("verdict") or "pending") async for d in cur]


def _compute_stake(cfg: Dict[str, Any], balance: float, last_payout: float) -> float:
    """Resolve the stake number from config + recent context."""
    mode = cfg.get("stake_mode", "fixed")
    val = float(cfg.get("stake_value") or 0.0)
    if mode == "fixed":
        stake = val
    elif mode == "percent_balance":
        stake = (balance or 0.0) * val
    elif mode == "multiplier":
        # Stake = last winning payout × val (e.g. 2x for compounding).
        stake = max(val, (last_payout or 0.0) * val)
    else:
        stake = val
    cap = float(cfg.get("max_daily_stake") or 50.0)
    return max(0.0, min(stake, cap))


async def _fetch_candidate_legs(
    db, cfg: Dict[str, Any], date_str: str
) -> List[Dict[str, Any]]:
    """Pull today's top legs from the configured compilers, sorted by
    confidence desc, deduplicated by fixture_id."""
    out: List[Dict[str, Any]] = []
    seen: set = set()
    min_conf = float(cfg.get("min_confidence") or 0.0)

    if "double_chance" in (cfg.get("markets") or []):
        slate = await db.double_chance_daily.find_one(
            {"date": date_str}, {"_id": 0}
        )
        for leg in (slate or {}).get("picks", []) or []:
            pick = leg.get("pick") or {}
            conf = pick.get("confidence") or pick.get("adjusted_confidence") or 0
            if conf < min_conf:
                continue
            fid = leg.get("fixture_id")
            if fid in seen:
                continue
            seen.add(fid)
            out.append({
                "match_id": leg.get("match_id") or str(fid),
                "fixture_id": fid,
                "home_team": (leg.get("home_team") or {}).get("name") if isinstance(leg.get("home_team"), dict) else leg.get("home_team"),
                "away_team": (leg.get("away_team") or {}).get("name") if isinstance(leg.get("away_team"), dict) else leg.get("away_team"),
                "league": (leg.get("league") or {}).get("name") if isinstance(leg.get("league"), dict) else leg.get("league"),
                "country": (leg.get("league") or {}).get("country") if isinstance(leg.get("league"), dict) else None,
                "market_label": "Double Chance",
                "pick": pick.get("dc_code") or pick.get("prediction"),
                "confidence": float(conf),
            })

    if "halftime" in (cfg.get("markets") or []):
        slate = await db.halftime_betslip_daily.find_one(
            {"date": date_str}, {"_id": 0}
        )
        for leg in (slate or {}).get("picks", []) or []:
            pick = leg.get("pick") or {}
            conf = pick.get("adjusted_confidence") or pick.get("base_confidence") or 0
            if conf < min_conf:
                continue
            fid = leg.get("fixture_id")
            if fid in seen:
                continue
            seen.add(fid)
            out.append({
                "match_id": str(fid),
                "fixture_id": fid,
                "home_team": (leg.get("home_team") or {}).get("name") if isinstance(leg.get("home_team"), dict) else leg.get("home_team"),
                "away_team": (leg.get("away_team") or {}).get("name") if isinstance(leg.get("away_team"), dict) else leg.get("away_team"),
                "league": (leg.get("league") or {}).get("name") if isinstance(leg.get("league"), dict) else leg.get("league"),
                "country": (leg.get("league") or {}).get("country") if isinstance(leg.get("league"), dict) else None,
                "market_label": pick.get("market") or "HT O/U 0.5",
                "pick": pick.get("prediction"),
                "confidence": float(conf),
            })

    await refresh_hidden(db)
    out = drop_hidden(out)
    out.sort(key=lambda x: x["confidence"], reverse=True)
    return out


def _filter_betway_available(legs: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Drop legs whose fixture isn't on the cached Betway availability."""
    try:
        from betway_availability import is_match_available
    except Exception:
        return legs  # cache module not importable — pass through
    kept: List[Dict[str, Any]] = []
    for leg in legs:
        avail = is_match_available(
            leg.get("home_team") or "",
            leg.get("away_team") or "",
            leg.get("league"),
            country=leg.get("country"),
        )
        # avail can be True / False / None.  Keep True and unknown (None)
        # so we don't drop fixtures while the cache is still warming up.
        if avail is not False:
            kept.append(leg)
    return kept


async def _stop_loss_triggered(db, user_id: str, cfg: Dict[str, Any]) -> bool:
    threshold = int(cfg.get("stop_loss_threshold") or 0)
    if threshold <= 0:
        return False
    outcomes = await _recent_outcomes(db, user_id, limit=threshold)
    settled = [v for v in outcomes if v in ("won", "lost")]
    if len(settled) < threshold:
        return False
    return all(v == "lost" for v in settled[:threshold])


async def _already_ran_today(db, user_id: str, date_str: str) -> bool:
    """True only when a PLACED (real-money) run is logged for this user today.
    Skipped / dry_run / preview / failed records don't count — they're cheap to retry."""
    doc = await db.progressive_strategy_runs.find_one(
        {"user_id": user_id, "run_date": date_str, "status": "placed"},
        {"_id": 0, "id": 1},
    )
    return doc is not None


async def execute_strategy_for_user(
    db,
    user_id: str,
    dry_run: bool = False,
) -> Dict[str, Any]:
    """Top-level entry: assemble a parlay and (optionally) fire it.

    Returns a structured result dict — never raises. The caller persists.
    """
    today = _today_utc()
    cfg = await get_user_config(db, user_id)
    run_id = str(uuid.uuid4())
    base_record = {
        "id": run_id,
        "user_id": user_id,
        "run_date": today,
        "created_at": _iso_now(),
        "config_snapshot": cfg,
        "verdict": "pending",
    }

    # ── 1. Guard rails
    if not cfg.get("enabled"):
        record = {**base_record, "status": "skipped", "reason": "strategy_disabled"}
        await db.progressive_strategy_runs.insert_one(record)
        return _strip_id(record)

    if await _already_ran_today(db, user_id, today):
        record = {**base_record, "status": "skipped", "reason": "already_ran_today"}
        # No need to persist a duplicate "skipped" — surface it without insert.
        return record

    if await _stop_loss_triggered(db, user_id, cfg):
        record = {**base_record, "status": "skipped", "reason": "stop_loss_triggered"}
        await db.progressive_strategy_runs.insert_one(record)
        return _strip_id(record)

    # ── 2. Betway account presence
    account = await db.betway_accounts.find_one({"user_id": user_id}, {"_id": 0})
    if not account:
        record = {**base_record, "status": "skipped", "reason": "no_betway_account"}
        await db.progressive_strategy_runs.insert_one(record)
        return _strip_id(record)

    # ── 3. Candidate legs
    legs = await _fetch_candidate_legs(db, cfg, today)
    if not legs:
        record = {**base_record, "status": "skipped", "reason": "no_candidates"}
        await db.progressive_strategy_runs.insert_one(record)
        return _strip_id(record)

    legs = _filter_betway_available(legs)
    max_legs = max(1, int(cfg.get("max_legs") or 3))
    legs = legs[:max_legs]
    if not legs:
        record = {**base_record, "status": "skipped", "reason": "no_betway_matches"}
        await db.progressive_strategy_runs.insert_one(record)
        return _strip_id(record)

    # ── 4. Stake calculation (balance fetch is best-effort)
    balance = 0.0
    last_payout = 0.0
    last_won = await db.betway_bets.find_one(
        {"user_id": user_id, "status": "placed"},
        {"_id": 0, "stake": 1, "selections": 1, "settlement": 1},
        sort=[("created_at", -1)],
    )
    if last_won and (last_won.get("settlement") or {}).get("verdict") == "won":
        last_payout = float(last_won.get("settlement", {}).get("payout") or 0.0)
    stake = _compute_stake(cfg, balance, last_payout)
    if stake <= 0:
        record = {**base_record, "status": "skipped", "reason": "stake_zero"}
        await db.progressive_strategy_runs.insert_one(record)
        return _strip_id(record)

    # ── 5. Build the parlay payload
    selections = [
        {
            "match_id": leg.get("match_id") or "",
            "home_team": leg.get("home_team") or "",
            "away_team": leg.get("away_team") or "",
            "league": leg.get("league"),
            "country": leg.get("country"),
            "market_label": leg.get("market_label") or "Double Chance",
            "pick": leg.get("pick") or "",
            "confidence": leg.get("confidence"),
        }
        for leg in legs
    ]

    if dry_run or not cfg.get("auto_place"):
        record = {
            **base_record,
            "status": "dry_run" if dry_run else "skipped",
            "reason": "preview_only" if dry_run else "auto_place_disabled",
            "planned_stake": stake,
            "planned_selections": selections,
        }
        await db.progressive_strategy_runs.insert_one(record)
        return _strip_id(record)

    # ── 6. Fire the bet via the existing automation
    from betway_automation import run_betway_parlay
    from security_utils import decrypt_pair

    try:
        username, password = decrypt_pair(
            account["enc_username"], account["enc_password"]
        )
    except Exception as e:
        record = {**base_record, "status": "failed", "reason": f"decrypt_failed: {e}"}
        await db.progressive_strategy_runs.insert_one(record)
        return _strip_id(record)

    try:
        result = await asyncio.wait_for(
            run_betway_parlay(
                username=username,
                password=password,
                stake=stake,
                selections=selections,
                betway_url=account.get("betway_url"),
                action="place",
                app_user_id=user_id,
            ),
            timeout=60 + len(selections) * 30,
        )
    except asyncio.TimeoutError:
        record = {**base_record, "status": "failed", "reason": "automation_timeout",
                  "planned_stake": stake, "planned_selections": selections}
        await db.progressive_strategy_runs.insert_one(record)
        return _strip_id(record)
    except Exception as e:
        logger.exception("strategy automation crashed")
        record = {**base_record, "status": "failed", "reason": f"crashed: {e}",
                  "planned_stake": stake, "planned_selections": selections}
        await db.progressive_strategy_runs.insert_one(record)
        return _strip_id(record)

    # Mirror into betway_bets so the Bet Coach UI sees the run too.
    bet_doc_id = str(uuid.uuid4())
    bet_doc = {
        "id": bet_doc_id,
        "user_id": user_id,
        "status": "placed" if result.get("success") else "failed",
        "stage": result.get("stage", "unknown"),
        "stake": stake,
        "bet_type": "accumulator",
        "action": "place",
        "is_live": False,
        "selections": selections,
        "message": result.get("message", ""),
        "bet_id_betway": result.get("bet_id"),
        "booking_code": result.get("booking_code"),
        "skipped_selections": result.get("skipped_selections", []) or [],
        "screenshot_b64": result.get("screenshot_b64", "") or "",
        "created_at": _iso_now(),
        "updated_at": _iso_now(),
        "source": "progressive_strategy",
        "strategy_run_id": run_id,
    }
    await db.betway_bets.insert_one(bet_doc)

    record = {
        **base_record,
        "status": "placed" if result.get("success") else "failed",
        "reason": result.get("stage"),
        "message": result.get("message"),
        "stake": stake,
        "selections": selections,
        "bet_id": bet_doc_id,
        "betway_bet_id": result.get("bet_id"),
        "skipped_selections": result.get("skipped_selections", []) or [],
    }
    await db.progressive_strategy_runs.insert_one(record)
    return _strip_id(record)


async def weekly_review_for_user(
    db, user_id: str, end_date: Optional[str] = None
) -> Dict[str, Any]:
    """Aggregate the past 7 days of runs into a roll-up."""
    end_dt = (
        datetime.fromisoformat(end_date)
        if end_date
        else datetime.now(timezone.utc)
    )
    start_dt = end_dt - timedelta(days=7)
    cur = db.progressive_strategy_runs.find(
        {
            "user_id": user_id,
            "created_at": {
                "$gte": start_dt.isoformat(),
                "$lte": end_dt.isoformat(),
            },
        },
        {"_id": 0},
    ).sort("created_at", 1)
    runs: List[Dict[str, Any]] = [d async for d in cur]
    total_placed = sum(1 for r in runs if r.get("status") == "placed")
    total_won = sum(1 for r in runs if r.get("verdict") == "won")
    total_lost = sum(1 for r in runs if r.get("verdict") == "lost")
    total_pending = sum(
        1 for r in runs
        if r.get("status") == "placed" and r.get("verdict") in (None, "pending")
    )
    total_staked = sum(float(r.get("stake") or 0.0) for r in runs if r.get("status") == "placed")
    total_returned = sum(
        float((r.get("payout") or 0.0)) for r in runs if r.get("verdict") == "won"
    )
    roi = (total_returned - total_staked) / total_staked if total_staked > 0 else 0.0
    return {
        "user_id": user_id,
        "window_start": start_dt.isoformat(),
        "window_end": end_dt.isoformat(),
        "total_runs": len(runs),
        "placed": total_placed,
        "won": total_won,
        "lost": total_lost,
        "pending": total_pending,
        "total_staked": round(total_staked, 2),
        "total_returned": round(total_returned, 2),
        "roi_pct": round(roi * 100, 2),
        "win_rate_pct": (
            round((total_won / (total_won + total_lost)) * 100, 2)
            if (total_won + total_lost) > 0 else None
        ),
    }


async def run_strategy_for_all_users(db) -> Dict[str, Any]:
    """Cron entry — iterates every user with `enabled=true` and executes."""
    cur = db.progressive_strategy_configs.find(
        {"enabled": True, "auto_place": True}, {"_id": 0, "user_id": 1}
    )
    user_ids = [d["user_id"] async for d in cur]
    out = {"users_processed": 0, "results": []}
    for uid in user_ids:
        try:
            res = await execute_strategy_for_user(db, uid)
            out["results"].append({"user_id": uid, "status": res.get("status"),
                                   "reason": res.get("reason")})
            out["users_processed"] += 1
        except Exception as e:
            logger.exception(f"strategy run failed for user {uid}: {e}")
            out["results"].append({"user_id": uid, "status": "exception",
                                   "reason": str(e)})
    return out
