"""
daily_leg_blacklist.py — "don't pick this (game, market, pick, line)
again today" ledger.

The autopilot engine previously only remembered recent *match*-level
dedup keys (same fixture twice).  When a parlay slip failed because
Betway couldn't locate the exact market line (e.g. "Over 2.5 Goals" on
an obscure league page), the next tick would select the same leg
again, Betway would reject it again, and the slip would fail again —
burning Playwright time and tripping anti-bot rate limits.

This helper writes a per-user per-day document for every leg that
failed with a reason that implies the market line itself isn't on
Betway (``match_not_found``, ``market_not_found``, ``line_not_found``,
``outcome_not_found``, Betway slip-rejection phrases).  The engine
consults it before ranking and skips entries whose
``(home, away, market, pick, line)`` tuple is already blacklisted.

Reset: TTL index on ``expires_at`` set to end-of-day UTC + 2h grace
so a long-running tick doesn't miss the reset window.
"""
from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Set

logger = logging.getLogger(__name__)

COLLECTION = "autopilot_daily_leg_blacklist"
INDEX_CREATED = False

# Reasons recorded by the Betway worker that justify blacklisting the
# exact market line (not just the game).  Keep lowercase substrings.
BLACKLIST_REASONS = (
    "match_not_found",
    "market_not_found",
    "line_not_found",
    "outcome_not_found",
    "slip_rejected",
    "price changed",
    "selection unavailable",
    "no_odds",
)

# 2026-11 (EFL Trophy fix) — reasons that mean the WHOLE match is
# unusable today, not just the specific market line.  When Betway
# tells us the country or the league itself can't be located, every
# market on that fixture will fail the same way, so we blacklist by
# (home, away, "*", "*") so the next tick can't re-pick a different
# market on the same game.
MATCH_LEVEL_REASONS = (
    "league_not_found",
    "country_not_found",
    "league_404",
)

MATCH_WILDCARD = "*"


def _today_utc() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d")


def _norm(s: Optional[str]) -> str:
    return (s or "").strip().lower()


def _key(home: str, away: str, market: str, pick: str,
         line: Optional[str]) -> str:
    return "|".join([_norm(home), _norm(away), _norm(market),
                     _norm(pick), _norm(line)])


async def ensure_indexes(db) -> None:
    global INDEX_CREATED
    if INDEX_CREATED:
        return
    try:
        await db[COLLECTION].create_index(
            [("user_id", 1), ("date", 1), ("key", 1)],
            unique=True,
            name="user_date_key",
        )
        await db[COLLECTION].create_index(
            [("expires_at", 1)],
            expireAfterSeconds=0,
            name="ttl_expires_at",
        )
        INDEX_CREATED = True
    except Exception as e:
        logger.debug(f"[daily_blacklist] index ensure skipped: {e}")


async def record_failed_leg(
    db,
    user_id: str,
    *,
    home_team: str,
    away_team: str,
    market: str,
    pick: str,
    line: Optional[str] = None,
    reason: Optional[str] = None,
) -> bool:
    """Insert a blacklist row.  Idempotent on (user, date, key)."""
    await ensure_indexes(db)
    key = _key(home_team, away_team, market, pick, line)
    now = datetime.now(timezone.utc)
    # Expire at next UTC midnight + 2 h so tomorrow's first tick sees
    # a clean slate even if a tick straddles 00:00 UTC.
    tomorrow = (now + timedelta(days=1)).replace(
        hour=2, minute=0, second=0, microsecond=0,
    )
    try:
        await db[COLLECTION].update_one(
            {"user_id": user_id, "date": _today_utc(), "key": key},
            {
                "$setOnInsert": {
                    "user_id": user_id,
                    "date": _today_utc(),
                    "key": key,
                    "home_team": home_team,
                    "away_team": away_team,
                    "market": market,
                    "pick": pick,
                    "line": line,
                    "first_seen_at": now,
                    "expires_at": tomorrow,
                },
                "$set": {"last_seen_at": now, "last_reason": reason or ""},
                "$inc": {"hits": 1},
            },
            upsert=True,
        )
        return True
    except Exception as e:
        logger.warning(f"[daily_blacklist] record failed: {e}")
        return False


async def record_from_result(db, user_id: str, result: Dict[str, Any]) -> int:
    """Scan ``run_betway_parlay`` result's ``skipped_selections`` and
    blacklist every leg whose reason is in :data:`BLACKLIST_REASONS`.
    Returns the number of rows added.

    2026-11 (EFL Trophy fix) — reasons in :data:`MATCH_LEVEL_REASONS`
    (``league_not_found`` / ``country_not_found``) are recorded with
    ``market=pick="*"`` so EVERY market on that match is suppressed
    for the rest of the day, not just the specific line.
    """
    rows = (result or {}).get("skipped_selections") or []
    n = 0
    for sel in rows:
        reason = _norm(sel.get("reason") or sel.get("message") or "")
        if any(frag in reason for frag in MATCH_LEVEL_REASONS):
            ok = await record_failed_leg(
                db, user_id,
                home_team=sel.get("home_team") or "",
                away_team=sel.get("away_team") or "",
                market=MATCH_WILDCARD, pick=MATCH_WILDCARD,
                line=None, reason=reason,
            )
            if ok:
                n += 1
            continue
        if not any(frag in reason for frag in BLACKLIST_REASONS):
            continue
        ok = await record_failed_leg(
            db, user_id,
            home_team=sel.get("home_team") or "",
            away_team=sel.get("away_team") or "",
            market=sel.get("market_label") or sel.get("market") or "",
            pick=sel.get("pick") or sel.get("outcome") or "",
            line=sel.get("line"),
            reason=reason,
        )
        if ok:
            n += 1
    return n


async def load_today_keys(db, user_id: str) -> Set[str]:
    """Return the set of ``_key(...)`` values blacklisted for the user
    today.  Called at the top of every autopilot tick."""
    await ensure_indexes(db)
    try:
        cursor = db[COLLECTION].find(
            {"user_id": user_id, "date": _today_utc()},
            {"key": 1, "_id": 0},
        )
        keys: Set[str] = set()
        async for row in cursor:
            k = row.get("key")
            if k:
                keys.add(k)
        return keys
    except Exception as e:
        logger.warning(f"[daily_blacklist] load failed: {e}")
        return set()


def is_blacklisted(blacklist: Set[str], *, home: str, away: str,
                   market: str, pick: str,
                   line: Optional[str] = None) -> bool:
    """Pure helper — safe to call from the engine without I/O.

    Match-level entries (``market==pick==MATCH_WILDCARD``) suppress
    ALL markets on the fixture: e.g. a `league_not_found` failure
    stored as ``(home, away, "*", "*")`` blocks the next pick on the
    same game even if the engine would pick a different market.
    """
    # Specific-leg hit
    if _key(home, away, market, pick, line) in blacklist:
        return True
    # Match-level wildcard — any market on this fixture is blocked.
    if _key(home, away, MATCH_WILDCARD, MATCH_WILDCARD, None) in blacklist:
        return True
    return False
