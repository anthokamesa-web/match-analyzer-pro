"""Iter 77 — Per-league veto for the underperforming Yes side of
BTTS + HT BTTS.

Post-mortem showed the aggregate "BTTS Yes 52.8%" and "HT BTTS Yes
22.2%" hide dramatic league-level dispersion:

    HT BTTS Yes — worst leagues (min n=15)
      Primera B Metropolitana (Arg)   1/26   =  3.8%
      J2/J3 League (Japan)            1/18   =  5.6%
      Primera C (Arg)                 5/88   =  5.7%
      NWSL Women (USA)                1/16   =  6.2%
      Primera Nacional (Arg)          2/27   =  7.4%
      …

    BTTS Yes — worst leagues (min n=15)
      Super League (Malawi)           4/21   = 19.0%
      Torneo Federal A (Arg)         20/83   = 24.1%
      Primera C (Arg)                24/86   = 27.9%
      Primera Nacional (Arg)         32/87   = 36.8%
      …

These are low-scoring / defensive leagues (Argentine lower divisions,
Scandinavian lower tiers, Asian second flights, women's / small
nations).  The Poisson model over-estimates goal probability for them
because global xG priors don't fit local defensive tactics.

Fix — build a Mongo-backed veto list of (market_direction, league_name)
pairs whose historical live-pick hit rate falls under a hard threshold,
then drop those picks at generation time.  Two thresholds:

    HT BTTS Yes → veto when historical hit rate < 30% and n >= 15
    BTTS Yes    → veto when historical hit rate < 40% and n >= 20

The list refreshes automatically once per hour from live picks in
`prediction_results` (never from the historical backfill).
"""
from __future__ import annotations

import logging
import time
from typing import Dict, Optional, Set, Tuple

logger = logging.getLogger(__name__)


# ── Thresholds ─────────────────────────────────────────────────────
_VETO_THRESHOLDS: Dict[str, Tuple[float, int]] = {
    # market_type → (max_hit_rate_pct, min_sample_size)
    "HT BTTS": (30.0, 15),
    "Both Teams to Score (BTTS)": (40.0, 20),
}

_CACHE_TTL_SECONDS = 3600           # 1 hour
_CACHE_KEY = "iter77_yes_side_veto"


# ── In-memory cache (per pod) ──────────────────────────────────────
_CACHE: Dict[str, object] = {
    "stamp": 0.0,
    "vetoed": set(),                # {(market_type, league_name_lower), ...}
    "detail": {},                   # {(market_type, league_name_lower): {"n": .., "rate": ..}}
}


async def _compute_vetoed(db) -> Tuple[Set[Tuple[str, str]], Dict]:
    """Walk live picks and emit (market_type, league_name) pairs whose
    Yes-side hit rate is below the market's veto threshold with enough
    samples to trust the estimate."""
    vetoed: Set[Tuple[str, str]] = set()
    detail: Dict[Tuple[str, str], Dict] = {}

    for market_type, (max_rate_pct, min_n) in _VETO_THRESHOLDS.items():
        pipeline = [
            {"$match": {"origin": {"$ne": "historical_backfill"}}},
            {"$unwind": "$results"},
            {"$match": {
                "results.market_type": market_type,
                "results.outcome": {"$ne": None},
                "results.prediction": {"$regex": "^yes", "$options": "i"},
            }},
            {"$group": {
                "_id": {"$ifNull": ["$league_name", "$results.league_name"]},
                "n": {"$sum": 1},
                "wins": {"$sum": {"$cond": ["$results.outcome", 1, 0]}},
            }},
            {"$match": {"n": {"$gte": min_n}}},
        ]
        async for row in db.prediction_results.aggregate(pipeline):
            league = (row.get("_id") or "").strip()
            if not league:
                continue
            n = int(row.get("n") or 0)
            wins = int(row.get("wins") or 0)
            rate = (wins / n) * 100.0 if n else 0.0
            if rate < max_rate_pct:
                key = (market_type, league.lower())
                vetoed.add(key)
                detail[key] = {"n": n, "wins": wins, "rate_pct": round(rate, 1)}

    return vetoed, detail


async def _refresh_cache(db) -> None:
    try:
        vetoed, detail = await _compute_vetoed(db)
        _CACHE["stamp"] = time.time()
        _CACHE["vetoed"] = vetoed
        _CACHE["detail"] = detail
        # Persist to Mongo so other pods pick up the same list without
        # re-running the aggregation.
        try:
            payload = [
                {"market_type": mt, "league_name": lg, **detail[(mt, lg)]}
                for (mt, lg) in vetoed
            ]
            await db.market_league_vetoes.delete_many({"_kind": _CACHE_KEY})
            await db.market_league_vetoes.insert_one({
                "_kind": _CACHE_KEY,
                "computed_at": _CACHE["stamp"],
                "count": len(payload),
                "entries": payload,
            })
        except Exception as e:
            logger.debug(f"veto persist skipped: {e}")
        logger.info(
            "iter77 yes-side veto refreshed: %d entries "
            "(BTTS %d, HT BTTS %d)",
            len(vetoed),
            sum(1 for m, _ in vetoed if m == "Both Teams to Score (BTTS)"),
            sum(1 for m, _ in vetoed if m == "HT BTTS"),
        )
    except Exception as e:
        logger.warning(f"iter77 veto refresh failed: {e}")


async def _load_from_mongo(db) -> None:
    """Warm the in-memory cache from the Mongo persist copy."""
    try:
        doc = await db.market_league_vetoes.find_one({"_kind": _CACHE_KEY})
        if not doc:
            return
        vetoed = set()
        detail = {}
        for e in doc.get("entries") or []:
            key = (e["market_type"], e["league_name"].lower())
            vetoed.add(key)
            detail[key] = {"n": e.get("n"), "wins": e.get("wins"), "rate_pct": e.get("rate_pct")}
        _CACHE["stamp"] = float(doc.get("computed_at") or 0.0)
        _CACHE["vetoed"] = vetoed
        _CACHE["detail"] = detail
    except Exception as e:
        logger.debug(f"iter77 mongo load skipped: {e}")


async def _ensure_fresh(db) -> None:
    now = time.time()
    stamp = float(_CACHE.get("stamp") or 0.0)
    if now - stamp < _CACHE_TTL_SECONDS:
        return
    # Try Mongo first (fast, avoids duplicate aggregation across pods).
    if stamp == 0.0:
        await _load_from_mongo(db)
        stamp = float(_CACHE.get("stamp") or 0.0)
        if now - stamp < _CACHE_TTL_SECONDS:
            return
    await _refresh_cache(db)


async def is_yes_side_vetoed(db, market_type: str, league_name: Optional[str]) -> bool:
    """Return True when the given (market, league) pair should skip the
    Yes-side prediction because its live hit rate is below threshold."""
    if not league_name:
        return False
    if market_type not in _VETO_THRESHOLDS:
        return False
    await _ensure_fresh(db)
    key = (market_type, league_name.strip().lower())
    return key in _CACHE["vetoed"]


async def get_veto_detail(db) -> Dict:
    """Diagnostics endpoint helper — returns the current veto snapshot."""
    await _ensure_fresh(db)
    entries = [
        {"market_type": mt, "league_name": lg, **_CACHE["detail"][(mt, lg)]}
        for (mt, lg) in sorted(_CACHE["vetoed"])
    ]
    return {
        "computed_at": _CACHE.get("stamp"),
        "count": len(entries),
        "thresholds": {
            mt: {"max_rate_pct": r, "min_sample": n}
            for mt, (r, n) in _VETO_THRESHOLDS.items()
        },
        "entries": entries,
    }
