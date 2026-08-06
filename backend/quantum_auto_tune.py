"""Iter 145bi — Auto-tune `parallel_sample_rate` based on Quantum
ROI vs Classic.

When Quantum is consistently winning over the last N days we want to
SAMPLE MORE (rate ↑ 1.0), so we have a wider live A/B base to learn
from.  When it's losing badly we want to throttle parallel runs back
(rate ↓ to 0.25) to save compute + LLM credits without going dark
entirely.

Behaviour:
  * Reads last 14 days of settled outcomes from BOTH engines.
  * Computes hit-rate + ROI per engine.
  * Picks a target rate based on Quantum's edge_pp vs Classic.
  * Smooths via a 30 % weight against the existing rate so the
    setting can't snap back and forth between cycles.
  * Persists to `db.system_config.engine_config.parallel_sample_rate`
    and logs to `db.quantum_auto_tune_log`.
"""
from __future__ import annotations

import logging
from datetime import datetime, timezone, timedelta
from typing import Any, Dict, Optional

logger = logging.getLogger(__name__)


def _decide_rate(quantum_edge_pp: Optional[float], current: float) -> float:
    """Map win-rate edge to a target parallel sample rate."""
    if quantum_edge_pp is None:
        return current  # not enough data — keep current
    # Quantum >= +5pp -> 100 %; +2pp -> 80 %; -2pp -> 50 %; -5pp -> 25 %
    if quantum_edge_pp >= 5:
        target = 1.0
    elif quantum_edge_pp >= 2:
        target = 0.85
    elif quantum_edge_pp >= -2:
        target = 0.60
    elif quantum_edge_pp >= -5:
        target = 0.35
    else:
        target = 0.20
    # Smooth: 70 % new + 30 % old → no whiplash
    smoothed = round(0.7 * target + 0.3 * current, 2)
    return max(0.10, min(1.0, smoothed))


async def auto_tune_sample_rate(
    db,
    *,
    days: int = 14,
    min_samples_per_engine: int = 50,
    updated_by: str = "auto-tune",
) -> Dict[str, Any]:
    """Run one auto-tune cycle.  Returns the decision + applied rate."""
    cutoff = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat()

    async def _hit_rate(coll) -> Dict[str, Any]:
        pipeline = [
            {"$match": {"settled_at": {"$gte": cutoff}}},
            {"$unwind": "$results"},
            {"$match": {"results.outcome": {"$in": [True, False]}}},
            {"$group": {
                "_id": None,
                "total": {"$sum": 1},
                "correct": {"$sum": {"$cond": ["$results.outcome", 1, 0]}},
            }},
        ]
        rows = await coll.aggregate(pipeline).to_list(None)
        if not rows:
            return {"samples": 0, "hit_rate_pct": None}
        r = rows[0]
        return {
            "samples": r["total"],
            "hit_rate_pct": round(r["correct"] * 100 / r["total"], 2) if r["total"] else None,
        }

    classic = await _hit_rate(db.prediction_results)
    quantum = await _hit_rate(db.quantum_prediction_results)

    edge_pp = None
    if (
        classic.get("samples", 0) >= min_samples_per_engine
        and quantum.get("samples", 0) >= min_samples_per_engine
        and classic["hit_rate_pct"] is not None
        and quantum["hit_rate_pct"] is not None
    ):
        edge_pp = round(quantum["hit_rate_pct"] - classic["hit_rate_pct"], 2)

    # Load current rate.
    cfg = await db.system_config.find_one({"_id": "engine_config"}, {"_id": 0}) or {}
    current_rate = float(cfg.get("parallel_sample_rate") or 1.0)
    new_rate = _decide_rate(edge_pp, current_rate)
    decision = (
        "no-change" if abs(new_rate - current_rate) < 0.02
        else "scale-up" if new_rate > current_rate else "scale-down"
    )

    # Persist new rate only when a meaningful change is needed.
    if decision != "no-change":
        await db.system_config.update_one(
            {"_id": "engine_config"},
            {"$set": {
                "parallel_sample_rate": new_rate,
                "updated_at": datetime.now(timezone.utc).isoformat(),
                "updated_by": updated_by,
            }},
            upsert=True,
        )

    log_entry = {
        "ran_at": datetime.now(timezone.utc).isoformat(),
        "days_window": days,
        "classic": classic,
        "quantum": quantum,
        "quantum_edge_pp": edge_pp,
        "previous_rate": current_rate,
        "new_rate": new_rate,
        "decision": decision,
        "applied": decision != "no-change",
    }
    await db.quantum_auto_tune_log.insert_one(log_entry.copy())
    log_entry.pop("_id", None)
    logger.info("[auto-tune] %s", log_entry)
    return log_entry
