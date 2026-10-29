"""Ticket 288530 - verify against Betway My Bets before a rollover day that
was parked in ``needs_review`` is declared "not placed" and freed for a retry.

"No bet was placed" is a human claim; if Betway actually accepted the bet,
re-enabling X5 / T20 would stake the day twice.  The claim is only honoured
when the user's open My Bets list holds no slip with any of the day's games.
Fails closed: if My Bets cannot be read, the day stays in needs_review.
"""
from __future__ import annotations

import logging
from typing import Any, Awaitable, Callable, Dict, List, Optional, Tuple

logger = logging.getLogger(__name__)


def _same_team(ours: str, theirs: str) -> bool:
    from betway_automation import _normalize_team, _team_in_text
    if not ours or not theirs:
        return False
    return (_team_in_text(ours, _normalize_team(theirs), theirs.lower())
            or _team_in_text(theirs, _normalize_team(ours), ours.lower()))


def find_matching_slips(legs: List[Dict[str, Any]],
                        slips: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Slips that contain at least one of ``legs`` (matched on both teams)."""
    wanted = [(str(l.get("home_team") or l.get("home") or ""),
               str(l.get("away_team") or l.get("away") or "")) for l in legs or []]
    hits: List[Dict[str, Any]] = []
    for slip in slips or []:
        for sl in slip.get("legs") or []:
            sh, sa = str(sl.get("home_team") or ""), str(sl.get("away_team") or "")
            if any(_same_team(h, sh) and _same_team(a, sa) for h, a in wanted):
                hits.append(slip)
                break
    return hits


async def verify_not_placed(
    db, user_id: str, day_doc: Dict[str, Any],
    fetch: Optional[Callable[..., Awaitable[Dict[str, Any]]]] = None,
) -> Tuple[bool, str]:
    """``(True, "")`` when no matching open bet exists, else ``(False, why)``."""
    legs = day_doc.get("legs") or []
    if not legs:
        return False, "This day has no recorded legs to check against My Bets."
    try:
        account = await db.betway_accounts.find_one({"user_id": user_id})
        if not account:
            return False, "No Betway account linked, so My Bets cannot be checked."
        from routes.auto_bet_routes import decrypt_pair
        username, password = decrypt_pair(
            account["enc_username"], account["enc_password"])
        if fetch is None:
            from betway_my_bets_scraper import fetch_my_open_bets as fetch
        res = await fetch(username=username, password=password)
    except Exception as e:
        logger.warning(f"[bet-check] My Bets lookup crashed: {type(e).__name__}")
        return False, "Could not read Betway My Bets, so the day stays in needs review."
    if not res or not res.get("ok"):
        return False, (
            "Could not read Betway My Bets ("
            f"{(res or {}).get('message') or 'no result'}), so the day stays in "
            "needs review. Try again, or choose 'Bet was placed'."
        )
    hits = find_matching_slips(legs, res.get("slips") or [])
    if hits:
        return False, (
            f"Betway My Bets already shows {len(hits)} open slip(s) with this day's "
            "games - the bet WAS placed. Choose 'Bet was placed' instead."
        )
    return True, ""
