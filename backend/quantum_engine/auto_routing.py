"""Iter 86 — Auto Route Optimiser.

Reads the Classic vs Quantum hit-rate table built by
`quantum_engine.auto_learning.build_market_performance_table` and
auto-adjusts `headline_routing` so every market is driven by the
engine that actually wins — Classic for the markets where it still
has the edge, Quantum for everything else.

Why this exists
---------------
Iter 85 flipped routing to Quantum-first across the board.  Over
weeks of settled picks, some markets may show Classic quietly
winning (small-market HT markets, specific correct-score ranges,
etc.).  Instead of asking the admin to A/B each market manually,
this optimiser runs nightly and flips the dial where there's
real statistical evidence.

Guardrails
----------
1. **Minimum samples**: both engines need ≥ `min_samples_per_engine`
   (default 50) settled picks over the lookback window.
2. **Minimum delta**: the winner must beat the loser by at least
   `min_delta_pp` percentage points on hit-rate (default 3pp) AND
   on ROI (default 2pp).  Both must agree to prevent flipping on
   edge noise.
3. **Rate limiting**: a market can only flip once every
   `cooldown_days` (default 14).  Prevents thrashing when two
   engines are within noise of each other.
4. **No wholesale regressions**: the "default" routing is never
   flipped automatically — only per-market overrides.  The system
   still has Quantum as the global default.
5. **Dry-run supported**: `dry_run=True` reports what *would* flip
   without touching the config.  Used by `/auto-route/preview`.

Output
------
Every run writes a `db.engine_routing_auto_log` document with the
full decision table + applied changes, so operators can audit every
automated flip.
"""
from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional

logger = logging.getLogger("auto_routing")


# ────────────────────────────────────────────────────────────────
# Public config
# ────────────────────────────────────────────────────────────────
DEFAULT_LOOKBACK_DAYS = 30
DEFAULT_MIN_SAMPLES = 50
DEFAULT_MIN_HIT_DELTA_PP = 3.0
DEFAULT_MIN_ROI_DELTA_PP = 2.0
DEFAULT_COOLDOWN_DAYS = 14


# Markets we deliberately never auto-route (either safety-critical
# like correct-score ranges, or markets Quantum doesn't publish at
# all, e.g. Cards).  Keeps the human-in-the-loop control for the
# oddball tails.
_LOCKED_MARKETS = frozenset({
    "Cards",         # Quantum doesn't publish Cards — always Classic.
    "Corners",       # same reasoning.
    "Correct Score", # 3-way+ market; tiny samples per bucket.
})


# ────────────────────────────────────────────────────────────────
# Decision engine
# ────────────────────────────────────────────────────────────────
def _decide_for_market(
    market_type: str,
    classic_stats: Dict[str, Any],
    quantum_stats: Dict[str, Any],
    current_route: str,
    min_samples: int,
    min_hit_delta_pp: float,
    min_roi_delta_pp: float,
) -> Dict[str, Any]:
    """Return a decision dict:
        {
            "market_type", "current_route", "new_route",
            "would_flip" (bool), "reason", "classic_n", "quantum_n",
            "classic_hit", "quantum_hit", "classic_roi", "quantum_roi",
            "hit_delta_pp", "roi_delta_pp",
        }
    `new_route` is set even when `would_flip` is False — it reflects
    what the optimiser believes to be the winner given current data.
    """
    classic_n = classic_stats.get("total") or classic_stats.get("samples") or 0
    quantum_n = quantum_stats.get("total") or quantum_stats.get("samples") or 0
    classic_hit = float(classic_stats.get("hit_rate") or 0.0) * 100.0
    quantum_hit = float(quantum_stats.get("hit_rate") or 0.0) * 100.0
    classic_roi = float(classic_stats.get("est_roi") or 0.0) * 100.0
    quantum_roi = float(quantum_stats.get("est_roi") or 0.0) * 100.0

    base = {
        "market_type": market_type,
        "current_route": current_route,
        "new_route": current_route,
        "would_flip": False,
        "reason": "",
        "classic_n": classic_n,
        "quantum_n": quantum_n,
        "classic_hit": round(classic_hit, 2),
        "quantum_hit": round(quantum_hit, 2),
        "classic_roi": round(classic_roi, 2),
        "quantum_roi": round(quantum_roi, 2),
        "hit_delta_pp": round(quantum_hit - classic_hit, 2),
        "roi_delta_pp": round(quantum_roi - classic_roi, 2),
    }

    if market_type in _LOCKED_MARKETS:
        base["reason"] = f"market locked (_LOCKED_MARKETS)"
        return base
    if classic_n < min_samples or quantum_n < min_samples:
        base["reason"] = (
            f"insufficient samples (classic={classic_n}, "
            f"quantum={quantum_n}, floor={min_samples})"
        )
        return base

    hit_delta = quantum_hit - classic_hit
    roi_delta = quantum_roi - classic_roi

    if hit_delta >= min_hit_delta_pp and roi_delta >= min_roi_delta_pp:
        winner = "quantum"
    elif -hit_delta >= min_hit_delta_pp and -roi_delta >= min_roi_delta_pp:
        winner = "classic"
    else:
        base["reason"] = (
            f"deltas inside noise band "
            f"(hit_Δ={hit_delta:+.1f}pp, roi_Δ={roi_delta:+.1f}pp)"
        )
        return base

    base["new_route"] = winner
    if winner != current_route:
        base["would_flip"] = True
        base["reason"] = (
            f"{winner} wins — hit_Δ={hit_delta:+.1f}pp, "
            f"roi_Δ={roi_delta:+.1f}pp over "
            f"n_classic={classic_n} / n_quantum={quantum_n}"
        )
    else:
        base["reason"] = (
            f"{winner} already routes to it "
            f"(hit_Δ={hit_delta:+.1f}pp, roi_Δ={roi_delta:+.1f}pp)"
        )
    return base


async def _last_flip_cutoff(db, cooldown_days: int) -> Dict[str, str]:
    """Return `{market_type: last_flip_iso}` for every market that
    has been flipped by the auto-router within the cooldown window.
    """
    if cooldown_days <= 0:
        return {}
    cutoff = (datetime.now(timezone.utc) - timedelta(days=cooldown_days)).isoformat()
    out: Dict[str, str] = {}
    async for doc in db.engine_routing_auto_log.find(
        {"ran_at": {"$gte": cutoff}, "applied_flips": {"$exists": True, "$ne": []}},
        {"_id": 0, "ran_at": 1, "applied_flips": 1},
    ):
        for flip in doc.get("applied_flips") or []:
            mt = flip.get("market_type")
            if not mt:
                continue
            existing = out.get(mt)
            if not existing or doc["ran_at"] > existing:
                out[mt] = doc["ran_at"]
    return out


# ────────────────────────────────────────────────────────────────
# Orchestrator
# ────────────────────────────────────────────────────────────────
async def optimise_headline_routing(
    db,
    days: int = DEFAULT_LOOKBACK_DAYS,
    min_samples: int = DEFAULT_MIN_SAMPLES,
    min_hit_delta_pp: float = DEFAULT_MIN_HIT_DELTA_PP,
    min_roi_delta_pp: float = DEFAULT_MIN_ROI_DELTA_PP,
    cooldown_days: int = DEFAULT_COOLDOWN_DAYS,
    dry_run: bool = False,
    actor: str = "auto-router",
) -> Dict[str, Any]:
    """Core entrypoint — run the comparison, decide flips, (optionally)
    persist to engine_config, log everything, return the full
    decision table."""
    from quantum_engine.auto_learning import build_market_performance_table
    from quantum_engine.engine_config import get_engine_config, update_engine_config

    classic_tbl = await build_market_performance_table(db, days=days, engine="classic")
    quantum_tbl = await build_market_performance_table(db, days=days, engine="quantum")
    cfg = await get_engine_config(db)
    routing = dict(cfg.get("headline_routing") or {})
    default_route = routing.get("default") or "quantum"

    cooldown_map = await _last_flip_cutoff(db, cooldown_days)
    markets = sorted(set(classic_tbl.keys()) | set(quantum_tbl.keys()))

    decisions: List[Dict[str, Any]] = []
    for mt in markets:
        current = routing.get(mt) or default_route
        d = _decide_for_market(
            mt,
            classic_tbl.get(mt) or {},
            quantum_tbl.get(mt) or {},
            current_route=current,
            min_samples=min_samples,
            min_hit_delta_pp=min_hit_delta_pp,
            min_roi_delta_pp=min_roi_delta_pp,
        )
        # Rate-limit: if this market flipped within the cooldown
        # window, do not flip again (even if the stats say so).
        cooldown_hit = cooldown_map.get(mt)
        if d["would_flip"] and cooldown_hit:
            d["would_flip"] = False
            d["reason"] = (
                f"flipped at {cooldown_hit} — still inside "
                f"{cooldown_days}-day cooldown"
            )
        decisions.append(d)

    applied_flips: List[Dict[str, Any]] = []
    if not dry_run:
        for d in decisions:
            if d["would_flip"]:
                routing[d["market_type"]] = d["new_route"]
                applied_flips.append({
                    "market_type": d["market_type"],
                    "from": d["current_route"],
                    "to": d["new_route"],
                    "hit_delta_pp": d["hit_delta_pp"],
                    "roi_delta_pp": d["roi_delta_pp"],
                })
        if applied_flips:
            await update_engine_config(
                db,
                headline_routing=routing,
                updated_by=actor,
            )

    log_doc = {
        "ran_at": datetime.now(timezone.utc).isoformat(),
        "actor": actor,
        "lookback_days": days,
        "min_samples": min_samples,
        "min_hit_delta_pp": min_hit_delta_pp,
        "min_roi_delta_pp": min_roi_delta_pp,
        "cooldown_days": cooldown_days,
        "dry_run": dry_run,
        "decisions": decisions,
        "applied_flips": applied_flips,
        "markets_evaluated": len(decisions),
        "flips_applied": len(applied_flips),
    }
    await db.engine_routing_auto_log.insert_one(dict(log_doc))
    log_doc.pop("_id", None)
    logger.info(
        "[auto-routing] evaluated=%d flipped=%d dry_run=%s",
        len(decisions), len(applied_flips), dry_run,
    )
    return log_doc


async def latest_status(db) -> Optional[Dict[str, Any]]:
    """Return the most recent auto-routing log entry (or None)."""
    doc = await db.engine_routing_auto_log.find_one(
        {}, {"_id": 0}, sort=[("ran_at", -1)],
    )
    return doc
