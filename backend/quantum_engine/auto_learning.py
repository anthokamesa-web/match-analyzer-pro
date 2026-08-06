"""Auto-Learning — rolling per-market ROI tracker used to dynamically
reweight markets in the final ensemble.

Reads `db.prediction_results` (the canonical settled-outcome store)
and computes:
  * hit_rate per (engine, market_type, confidence bucket)
  * mean assumed odds per market
  * realised ROI (Kelly-flat 1u stake)

The ensemble pulls these rolling stats and de-prioritises markets where
the engine has been historically wrong.
"""
from __future__ import annotations

from typing import Any, Dict, List


async def build_market_performance_table(
    db,
    days: int = 60,
    engine: str = "quantum",
) -> Dict[str, Dict[str, float]]:
    """Compute hit-rate + ROI per market_type for the given engine.

    Returns `{market_type: {hit_rate, samples, est_roi}}`.
    """
    from datetime import datetime, timezone, timedelta
    cutoff = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat()
    table: Dict[str, Dict[str, Any]] = {}
    async for doc in db.prediction_results.find(
        {"settled_at": {"$gte": cutoff}},
        {"_id": 0, "results": 1},
    ):
        for r in doc.get("results") or []:
            # Only count rows authored by the requested engine.  Legacy
            # rows without `_engine` are treated as "classic".
            row_engine = r.get("_engine") or "classic"
            if row_engine != engine:
                continue
            mt = r.get("market_type") or "Unknown"
            cell = table.setdefault(mt, {"hit": 0, "samples": 0, "implied_sum": 0.0})
            cell["samples"] += 1
            if r.get("outcome") is True:
                cell["hit"] += 1
            # Use the model's stored confidence as the implied prob → odds
            conf = float(r.get("confidence") or 50) / 100.0
            implied_odds = 1.0 / max(0.05, conf)
            cell["implied_sum"] += implied_odds

    out: Dict[str, Dict[str, float]] = {}
    for mt, cell in table.items():
        n = cell["samples"]
        if n == 0:
            continue
        hr = cell["hit"] / n
        avg_odds = cell["implied_sum"] / n
        # Flat-stake ROI: hit_rate * avg_odds - 1
        est_roi = hr * avg_odds - 1.0
        out[mt] = {
            "hit_rate": round(hr, 4),
            "samples": n,
            "avg_implied_odds": round(avg_odds, 3),
            "est_roi": round(est_roi, 4),
        }
    return out


async def get_market_trust(
    db,
    market_type: str,
    engine: str = "quantum",
    days: int = 60,
    min_samples: int = 25,
) -> float:
    """Return a multiplier in [0.4, 1.4] reflecting how much to trust
    the engine on this market.  ROI > 0 → upweight, ROI < -10% →
    downweight.  Always returns 1.0 if we don't have enough samples
    (no penalty until we know the model is actually wrong)."""
    table = await build_market_performance_table(db, days=days, engine=engine)
    cell = table.get(market_type)
    if not cell or cell["samples"] < min_samples:
        return 1.0
    roi = cell["est_roi"]
    if roi > 0.10:
        return 1.4
    if roi > 0.02:
        return 1.2
    if roi > -0.05:
        return 1.0
    if roi > -0.15:
        return 0.7
    return 0.4


async def get_league_strength(db, league_id: int, days: int = 90) -> Dict[str, float]:
    """Aggregated league scoring profile: avg goals/game, BTTS rate.
    Used by Dixon-Coles `league_avg_goals` calibration."""
    from datetime import datetime, timezone, timedelta  # noqa: F401
    cutoff_iso = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat()  # noqa: F841
    sum_goals = 0.0
    btts = 0
    n = 0
    async for pr in db.prediction_results.find(
        {"league_id": league_id, "settled_at": {"$gte": "0"}},
        {"_id": 0, "actual_score": 1},
    ).limit(1000):
        s = pr.get("actual_score") or {}
        h, a = s.get("home"), s.get("away")
        if h is None or a is None:
            continue
        sum_goals += (h + a)
        if h > 0 and a > 0:
            btts += 1
        n += 1
    if n == 0:
        return {"avg_goals": 2.6, "btts_rate": 0.52, "samples": 0}
    return {
        "avg_goals": round(sum_goals / n, 3),
        "btts_rate": round(btts / n, 3),
        "samples": n,
    }
