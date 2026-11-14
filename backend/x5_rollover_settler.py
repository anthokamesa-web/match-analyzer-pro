"""Iter 248 — X5 Rollover settler.

For each ``x5_rollover_days`` doc in state ``placed``:

1. Resolve per-leg outcomes from ``db.prediction_results.results[]``
   (same source ``picks_snapshot_settler.py`` already uses).  If any
   leg is still undecided, keep the day in ``placed``.
2. If every leg is a win, mark the day settled with
   ``outcome='all_win'``.  Try to read the actual Betway return from
   ``betway_my_bets_scraper.fetch_my_settled_bets`` and use that as
   ``actual_return`` so rollover sizing uses Betway's authoritative
   number (stake + winnings).  If the scrape fails, fall back to
   ``stake * combined_live_odds`` captured at placement time.
3. If any leg loses, mark the day ``outcome='lost'`` and END the
   current cycle (``x5_rollover_cycles.status='ended'``,
   ``ended_reason='leg_lost'``).  Postponed / void legs: fall back to
   Betway's actual return when visible; otherwise treat as skipped
   (no stake impact).
4. Update the cycle's running ``current_stake`` for the next day's
   scheduler run when the outcome is all-win and the cycle is still
   active.

This module is read-mostly against ``prediction_results`` and only
writes ``x5_rollover_days`` + ``x5_rollover_cycles`` + the config's
``current_stake``.  It does NOT touch parlay docs.
"""
from __future__ import annotations

import logging
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple

logger = logging.getLogger(__name__)


async def _per_leg_outcomes(db, legs: List[Dict[str, Any]]
                            ) -> Tuple[List[Optional[bool]], bool]:
    """Return (outcomes_list, all_decided).  Outcomes are True/False/None
    aligned with the legs list."""
    # Collect match_ids → fixture_id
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
    """Best-effort: scrape Betway /my-bets/settled and find a matching
    slip by stake and/or external_ref.  Returns the ``potential_payout``
    (which Betway shows as the realised return on settled slips) when
    located, else None."""
    try:
        from betway_my_bets_scraper import fetch_my_settled_bets
    except Exception:
        return None
    try:
        res = await fetch_my_settled_bets()
    except Exception as e:
        logger.warning(f"[x5-settler] my_bets scrape err: {e}")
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
        # Fallback: match by stake (within 1 cent)
        slip_stake = slip.get("stake")
        if slip_stake is not None and abs(float(slip_stake) - float(stake)) < 0.01:
            payout = slip.get("potential_payout")
            if payout is not None:
                best = float(payout)
    return best


async def settle_x5_days(db) -> Dict[str, Any]:
    """Walk every ``placed`` day doc and settle whichever ones are now
    fully decided.  Returns a summary dict."""
    summary = {"scanned": 0, "settled_won": 0, "settled_lost": 0, "pending": 0}
    cursor = db.x5_rollover_days.find({"state": "placed"})
    async for d in cursor:
        summary["scanned"] += 1
        legs = d.get("legs") or []
        if not legs:
            continue
        outcomes, decided = await _per_leg_outcomes(db, legs)
        if not decided:
            summary["pending"] += 1
            continue
        # Decided — classify
        any_lost = any(o is False for o in outcomes)
        all_won = all(o is True for o in outcomes)
        stake = float(d.get("stake") or 0.0)
        combined = float(d.get("combined_live_odds") or 0.0) or 1.0
        bet_id = d.get("bet_id")
        if all_won:
            # Prefer Betway's actual return
            actual = await _try_betway_actual_return(bet_id, stake)
            if actual is None:
                actual = round(stake * combined, 2)
            await db.x5_rollover_days.update_one(
                {"_id": d["_id"]},
                {"$set": {
                    "state": "settled",
                    "outcome": "all_win",
                    "actual_return": float(actual),
                    "settled_at": datetime.now(timezone.utc).isoformat(),
                    "per_leg_outcomes": outcomes,
                }},
            )
            # Roll next stake forward on the cycle + user config.
            # Iter 284 — cycle isolation: scope BOTH writes by
            # ``cycle_id`` so a late-settling slip from an ENDED
            # cycle cannot overwrite a newer active cycle's stake
            # or its net_pnl.
            user_id = d.get("user_id")
            cycle_id = d.get("cycle_id")
            if user_id and cycle_id:
                await db.x5_rollover_cycles.update_one(
                    {"cycle_id": cycle_id},
                    {"$inc": {"net_pnl": float(actual) - stake}},
                )
                # Only touch config when this cycle is STILL the
                # user's current cycle.  If the user has stopped or
                # restarted, ``current_cycle_id`` will differ (or be
                # None) and this update is a no-op by design.
                await db.x5_rollover_config.update_one(
                    {"user_id": user_id, "current_cycle_id": cycle_id},
                    {"$set": {"current_stake": float(actual)}},
                )
            summary["settled_won"] += 1
        elif any_lost:
            actual = await _try_betway_actual_return(bet_id, stake) or 0.0
            await db.x5_rollover_days.update_one(
                {"_id": d["_id"]},
                {"$set": {
                    "state": "settled",
                    "outcome": "lost",
                    "actual_return": float(actual),
                    "settled_at": datetime.now(timezone.utc).isoformat(),
                    "per_leg_outcomes": outcomes,
                }},
            )
            user_id = d.get("user_id")
            cycle_id = d.get("cycle_id")
            if user_id and cycle_id:
                # Iter 284 — cycle isolation on loss.
                # (a) Only flip the cycle to ``ended/leg_lost`` if it
                #     is currently ACTIVE.  Already-ended cycles keep
                #     their original ``ended_reason`` (user_stop /
                #     user_restart) so we don't rewrite history.
                active_update = await db.x5_rollover_cycles.update_one(
                    {"cycle_id": cycle_id, "status": "active"},
                    {"$set": {
                        "status": "ended",
                        "ended_at": datetime.now(timezone.utc).isoformat(),
                        "ended_reason": "leg_lost",
                    },
                     "$inc": {"net_pnl": float(actual) - stake}},
                )
                if getattr(active_update, "matched_count", 0) == 0:
                    # Already ended — just book the pnl on THAT cycle
                    # (still cycle_id-scoped, so no spill to others).
                    await db.x5_rollover_cycles.update_one(
                        {"cycle_id": cycle_id},
                        {"$inc": {"net_pnl": float(actual) - stake}},
                    )
                # (b) Freeze config ONLY if this is still the user's
                #     current cycle.  A late loss from a cycle the
                #     user already stopped/restarted must NOT disable
                #     the newer active cycle.
                await db.x5_rollover_config.update_one(
                    {"user_id": user_id, "current_cycle_id": cycle_id},
                    {"$set": {"enabled": False, "current_cycle_id": None}},
                )
            summary["settled_lost"] += 1
    return summary
