"""Iter 285 — Top-20 Elite rollover settler.

Mirrors ``x5_rollover_settler.settle_x5_days`` but scoped to the T20
collections (``t20_rollover_days``, ``t20_rollover_cycles``,
``t20_rollover_config``).  The two rollovers do not share state, so the
settlement logic lives in its own module per spec.

Behaviour (per iter 284 cycle-isolation rules):

1. Walk every ``t20_rollover_days`` doc in ``state=='placed'``.
2. Resolve per-leg outcomes from ``prediction_results.results[]``
   (same shared source the X5 + snapshot settlers use).  If any leg is
   still undecided, keep the day in ``placed``.
3. If every leg wins: mark the day ``settled`` / ``outcome='all_win'``,
   record ``actual_return`` (prefer Betway's scraped payout, else
   ``stake * combined_live_odds``), $inc the cycle's ``net_pnl``, and
   roll ``t20_rollover_config.current_stake`` forward **only when the
   day's cycle is still the user's current cycle**.
4. If any leg loses: mark the day ``settled`` / ``outcome='lost'``,
   flip the cycle to ``ended`` with ``ended_reason='leg_lost'`` **only
   if that cycle is currently ``active``** (already-ended cycles keep
   their original ``ended_reason`` — user_stop / user_restart), and
   freeze the config (``enabled=False``, ``current_cycle_id=None``)
   **only if this cycle is still the user's current cycle**.
5. The finder is gated on ``state=='placed'`` so a re-run is a no-op —
   settled docs are invisible to subsequent sweeps.

Only writes: ``t20_rollover_days``, ``t20_rollover_cycles``,
``t20_rollover_config``.  Reads: ``matches``, ``prediction_results``.
"""
from __future__ import annotations

import logging
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple

from t20_rollover_engine import CONFIG_COL, CYCLES_COL, DAYS_COL

logger = logging.getLogger(__name__)


async def _per_leg_outcomes(db, legs: List[Dict[str, Any]]
                            ) -> Tuple[List[Optional[bool]], bool]:
    """Return (outcomes_list, all_decided).  Outcomes are True/False/None
    aligned with the legs list."""
    mids = [str(l.get("match_id") or "") for l in legs if l.get("match_id")]
    mid_to_fid: Dict[str, int] = {}
    if mids:
        async for m in db.matches.find(
            {"id": {"$in": mids}}, {"_id": 0, "id": 1, "fixture_id": 1}
        ):
            fid = m.get("fixture_id")
            if fid is not None:
                mid_to_fid[str(m["id"])] = int(fid)
    fids = list(set(mid_to_fid.values()))
    outcomes_by_fid: Dict[int, Dict[Tuple[str, str], Optional[bool]]] = {}
    if fids:
        async for r in db.prediction_results.find(
            {"fixture_id": {"$in": fids}},
            {"_id": 0, "fixture_id": 1, "results": 1},
        ):
            fid = int(r.get("fixture_id") or 0)
            lookup: Dict[Tuple[str, str], Optional[bool]] = {}
            for entry in r.get("results", []) or []:
                key = (
                    str(entry.get("market_type") or ""),
                    str(entry.get("prediction") or ""),
                )
                lookup[key] = entry.get("outcome")
            outcomes_by_fid[fid] = lookup

    results: List[Optional[bool]] = []
    for leg in legs:
        mid = str(leg.get("match_id") or "")
        market = str(leg.get("market_label") or leg.get("market_type") or "")
        pick = str(leg.get("pick") or leg.get("prediction") or "")
        fid = mid_to_fid.get(mid)
        if fid is None:
            results.append(None)
            continue
        lookup = outcomes_by_fid.get(fid, {})
        results.append(lookup.get((market, pick)))
    all_decided = all(r is not None for r in results)
    return results, all_decided


async def _try_betway_actual_return(bet_id: Optional[str],
                                    stake: float) -> Optional[float]:
    """Best-effort Betway scrape (same path as X5 settler)."""
    try:
        from betway_my_bets_scraper import fetch_my_settled_bets
    except Exception:
        return None
    try:
        res = await fetch_my_settled_bets()
    except Exception as e:
        logger.warning(f"[t20-settler] my_bets scrape err: {e}")
        return None
    if not res or not res.get("ok"):
        return None
    best: Optional[float] = None
    for slip in res.get("slips") or []:
        ref = slip.get("external_ref")
        if bet_id and ref and str(ref) == str(bet_id):
            payout = slip.get("potential_payout")
            if payout is not None:
                return float(payout)
        slip_stake = slip.get("stake")
        if slip_stake is not None and abs(float(slip_stake) - float(stake)) < 0.01:
            payout = slip.get("potential_payout")
            if payout is not None:
                best = float(payout)
    return best


async def settle_t20_days(db) -> Dict[str, Any]:
    """Walk every ``placed`` T20 day doc and settle whichever ones are
    now fully decided.  Returns a summary dict."""
    summary = {"scanned": 0, "settled_won": 0, "settled_lost": 0, "pending": 0}
    cursor = db[DAYS_COL].find({"state": "placed"})
    async for d in cursor:
        summary["scanned"] += 1
        legs = d.get("legs") or []
        if not legs:
            continue
        outcomes, decided = await _per_leg_outcomes(db, legs)
        if not decided:
            summary["pending"] += 1
            continue
        any_lost = any(o is False for o in outcomes)
        all_won = all(o is True for o in outcomes)
        stake = float(d.get("stake") or 0.0)
        combined = float(d.get("combined_live_odds") or 0.0) or 1.0
        bet_id = d.get("bet_id")
        user_id = d.get("user_id")
        cycle_id = d.get("cycle_id")

        if all_won:
            actual = await _try_betway_actual_return(bet_id, stake)
            if actual is None:
                actual = round(stake * combined, 2)
            await db[DAYS_COL].update_one(
                {"_id": d["_id"]},
                {"$set": {
                    "state": "settled",
                    "outcome": "all_win",
                    "actual_return": float(actual),
                    "settled_at": datetime.now(timezone.utc).isoformat(),
                    "per_leg_outcomes": outcomes,
                }},
            )
            if user_id and cycle_id:
                # pnl is always booked on the day's OWN cycle.
                await db[CYCLES_COL].update_one(
                    {"cycle_id": cycle_id},
                    {"$inc": {"net_pnl": float(actual) - stake}},
                )
                # Config rolls forward ONLY when this cycle is still
                # the user's current cycle (iter-284 isolation rule).
                await db[CONFIG_COL].update_one(
                    {"user_id": user_id, "current_cycle_id": cycle_id},
                    {"$set": {"current_stake": float(actual)}},
                )
            summary["settled_won"] += 1
        elif any_lost:
            actual = await _try_betway_actual_return(bet_id, stake) or 0.0
            await db[DAYS_COL].update_one(
                {"_id": d["_id"]},
                {"$set": {
                    "state": "settled",
                    "outcome": "lost",
                    "actual_return": float(actual),
                    "settled_at": datetime.now(timezone.utc).isoformat(),
                    "per_leg_outcomes": outcomes,
                }},
            )
            if user_id and cycle_id:
                active_update = await db[CYCLES_COL].update_one(
                    {"cycle_id": cycle_id, "status": "active"},
                    {"$set": {
                        "status": "ended",
                        "ended_at": datetime.now(timezone.utc).isoformat(),
                        "ended_reason": "leg_lost",
                    },
                     "$inc": {"net_pnl": float(actual) - stake}},
                )
                if getattr(active_update, "matched_count", 0) == 0:
                    # Already ended — book pnl without rewriting the
                    # ended_reason (user_stop / user_restart kept).
                    await db[CYCLES_COL].update_one(
                        {"cycle_id": cycle_id},
                        {"$inc": {"net_pnl": float(actual) - stake}},
                    )
                await db[CONFIG_COL].update_one(
                    {"user_id": user_id, "current_cycle_id": cycle_id},
                    {"$set": {"enabled": False, "current_cycle_id": None}},
                )
            summary["settled_lost"] += 1
    return summary
