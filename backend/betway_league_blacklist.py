"""Iter 90b — Auto-learning Betway league coverage blacklist.

Betway's regional coverage is narrower than our DB's `betway_eligible` flag
suggests — e.g., Copa do Brasil U20, Uganda Premier League, lower-tier
youth cups are flagged eligible in our data but return 404 or
"no_selections" on betway.com/g/en-ca. Rather than hard-coding a
rejection list (which rots), this module records failures as they
happen and lets the autopilot skip leagues that keep failing.

Semantics
---------
- Each failure increments `fail_count` for `(league_name, stage)`.
- When `fail_count >= FAIL_THRESHOLD` within `FAIL_WINDOW_HOURS`,
  the league is blacklisted for `BLACKLIST_HOURS`.
- A SUCCESS clears the counter (league back online).
- The autopilot calls `is_blacklisted(league_name)` before picking.

Collection: `betway_league_blacklist`
    { league_name, stage, fail_count, last_fail_at, blacklisted_until }
"""
from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Optional

logger = logging.getLogger(__name__)

FAIL_THRESHOLD = 2          # 2 consecutive failures → blacklist
FAIL_WINDOW_HOURS = 24      # within 24h
BLACKLIST_HOURS = 24        # blacklist duration


def _iso_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _norm(name: Optional[str]) -> str:
    return (name or "").strip().lower()


async def record_failure(db, league_name: str, stage: Optional[str] = None,
                         home_team: Optional[str] = None, away_team: Optional[str] = None) -> None:
    """Record a Betway placement failure. If the league has reached the
    threshold, blacklists it for 24h. Idempotent per failure."""
    key = _norm(league_name)
    if not key:
        return
    now = datetime.now(timezone.utc)
    cutoff = (now - timedelta(hours=FAIL_WINDOW_HOURS)).isoformat()
    now_iso = now.isoformat()

    doc = await db.betway_league_blacklist.find_one({"league_name": key}, {"_id": 0})
    if doc:
        # Reset counter if last failure was outside the window
        last_fail = doc.get("last_fail_at") or ""
        if last_fail and last_fail < cutoff:
            fail_count = 1
        else:
            fail_count = int(doc.get("fail_count") or 0) + 1
    else:
        fail_count = 1

    update: Dict[str, Any] = {
        "league_name": key,
        "display_name": league_name,
        "fail_count": fail_count,
        "last_fail_at": now_iso,
        "last_stage": stage,
        "last_fixture": f"{home_team} vs {away_team}" if home_team and away_team else None,
    }
    if fail_count >= FAIL_THRESHOLD:
        until = (now + timedelta(hours=BLACKLIST_HOURS)).isoformat()
        update["blacklisted_until"] = until
        logger.warning(
            f"[betway-blacklist] auto-blacklisting league {league_name!r} "
            f"(fail_count={fail_count}, until {until[:19]} UTC, stage={stage})"
        )

    await db.betway_league_blacklist.update_one(
        {"league_name": key},
        {"$set": update, "$setOnInsert": {"created_at": now_iso}},
        upsert=True,
    )


async def record_success(db, league_name: str) -> None:
    """Clear the blacklist for a league after a successful placement."""
    key = _norm(league_name)
    if not key:
        return
    await db.betway_league_blacklist.update_one(
        {"league_name": key},
        {"$set": {"fail_count": 0, "blacklisted_until": None,
                  "last_success_at": _iso_now()}},
    )


async def is_blacklisted(db, league_name: str) -> bool:
    """Return True iff the league is currently blacklisted (within
    BLACKLIST_HOURS of hitting the fail threshold)."""
    key = _norm(league_name)
    if not key:
        return False
    doc = await db.betway_league_blacklist.find_one(
        {"league_name": key}, {"_id": 0, "blacklisted_until": 1}
    )
    until = (doc or {}).get("blacklisted_until")
    if not until:
        return False
    return until > _iso_now()


async def all_blacklisted_leagues(db) -> set:
    """Return the full set of currently-blacklisted league names (normalised)."""
    now_iso = _iso_now()
    cursor = db.betway_league_blacklist.find(
        {"blacklisted_until": {"$gt": now_iso}},
        {"_id": 0, "league_name": 1},
    )
    return {d["league_name"] async for d in cursor if d.get("league_name")}


async def list_blacklist_entries(db, limit: int = 100) -> list:
    """Admin UI helper: return the blacklist for display."""
    cursor = db.betway_league_blacklist.find({}, {"_id": 0}).sort("last_fail_at", -1).limit(min(max(1, limit), 500))
    return [d async for d in cursor]
