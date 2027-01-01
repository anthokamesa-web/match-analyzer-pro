"""
balance_capture.py — Iter (live-balance after every placement)

Shared helper used by every autopilot placement path (single bets,
parlay-mode daily slip, X5 Rollover, Top-20 Rollover).  Reads the
``account_balance`` dict scraped by ``run_betway_parlay`` and upserts
it into ``db.betway_balance``, keyed by user, so the Autopilot balance
widget updates in real time regardless of which engine fired the bet.

Pure display-side plumbing — never mutates bet / slip / rollover state
and never raises; a scrape miss just leaves the previous balance in
place.
"""
from __future__ import annotations

import logging
from datetime import datetime, timezone
from typing import Any, Dict, Optional

logger = logging.getLogger(__name__)


def _iso_now() -> str:
    return datetime.now(timezone.utc).isoformat()


async def capture_balance_from_result(
    db,
    user_id: str,
    result: Optional[Dict[str, Any]],
    *,
    source: str,
    last_bet_id: Optional[str] = None,
) -> bool:
    """Persist ``result['account_balance']`` to ``db.betway_balance``.

    Returns ``True`` when a balance was captured, ``False`` otherwise.
    Fire-and-forget — any error is logged and swallowed so the caller's
    bet workflow isn't blocked by a telemetry hiccup.
    """
    try:
        acct_bal = (result or {}).get("account_balance")
        if not (acct_bal
                and isinstance(acct_bal, dict)
                and acct_bal.get("balance") is not None):
            return False
        if float(acct_bal["balance"]) <= 0:
            # A 0 is what an unhydrated header shows: keep the last real balance.
            return False
        await db.betway_balance.update_one(
            {"user_id": user_id},
            {"$set": {
                "user_id": user_id,
                "balance": acct_bal["balance"],
                "currency": acct_bal.get("currency") or "CAD",
                "raw": acct_bal.get("raw"),
                "updated_at": _iso_now(),
                "source": source,
                "last_bet_id": last_bet_id,
            }},
            upsert=True,
        )
        return True
    except Exception as e:
        logger.warning(f"balance_capture [{source}]: {e}")
        return False
