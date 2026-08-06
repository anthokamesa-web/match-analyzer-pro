"""
Iter 249 · Phase B — Concept-drift detector.

Monitors the rolling 30-day Brier-score EMA for each (league, market)
weight vector.  When the EMA deteriorates by more than the alarm
threshold, we flag the pair and — optionally — trigger a weight
recalibration (soft: increase the SMOOTHING_ALPHA temporarily so
weights adapt faster; hard: reset to defaults + rebuild from the last
90 days of results).

Design notes
------------
* Drift is a fact of football (managers change, key players injured,
  tactical eras).  We DON'T want to overreact to a single bad month,
  so the alarm fires only when 30d EMA vs 90d baseline diverges by
  more than DRIFT_ALARM_DELTA for at least DRIFT_MIN_OBS observations.

* Baseline is the 90-day EMA of the same market.  We store both in the
  same `league_weights` doc for cheap lookup (`brier_ema_short` and
  `brier_ema_long`).

* This module is READ-only in Phase A.  Phase B ships the auto-reweight
  action; for now the detector emits alerts to the log and to the
  admin dashboard payload.
"""
from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone
from typing import Dict, List

logger = logging.getLogger("drift_detector")

DRIFT_ALARM_DELTA = 0.03   # 3-point Brier delta = worth investigating
DRIFT_CRITICAL_DELTA = 0.06
DRIFT_MIN_OBS = 30


async def scan_drift(db) -> Dict:
    """
    Iterate every (league, market) pair and compute a drift score.
    """
    col = db["league_weights"]
    now = datetime.now(timezone.utc)
    cursor = col.find({"n": {"$gte": DRIFT_MIN_OBS}})
    alerts: List[Dict] = []
    critical: List[Dict] = []
    total = 0
    async for doc in cursor:
        total += 1
        short = float(doc.get("brier_ema_short") or doc.get("brier_ema") or 0.25)
        long_ = float(doc.get("brier_ema_long") or doc.get("brier_ema") or 0.25)
        delta = short - long_
        if abs(delta) >= DRIFT_CRITICAL_DELTA:
            critical.append({
                "league_id": doc.get("league_id"),
                "market": doc.get("market"),
                "brier_short": round(short, 4),
                "brier_long": round(long_, 4),
                "delta": round(delta, 4),
                "n": doc.get("n"),
            })
        elif abs(delta) >= DRIFT_ALARM_DELTA:
            alerts.append({
                "league_id": doc.get("league_id"),
                "market": doc.get("market"),
                "brier_short": round(short, 4),
                "brier_long": round(long_, 4),
                "delta": round(delta, 4),
                "n": doc.get("n"),
            })
    return {
        "scanned_at": now.isoformat(),
        "pairs_scanned": total,
        "alerts": alerts,
        "critical": critical,
        "threshold_alarm_delta": DRIFT_ALARM_DELTA,
        "threshold_critical_delta": DRIFT_CRITICAL_DELTA,
    }


async def apply_soft_reweight(db, *, league_id: int, market: str) -> Dict:
    """
    Soft response to drift — reset the short-window EMA counter so the
    next observations dominate faster.  Phase A stub; Phase B will run
    a real backtest before deciding.
    """
    col = db["league_weights"]
    await col.update_one(
        {"league_id": int(league_id), "market": market},
        {"$set": {"brier_ema_short": 0.25, "drift_reset_at": datetime.now(timezone.utc)}},
    )
    logger.info("[drift] soft reweight applied league=%s market=%s", league_id, market)
    return {"status": "soft_reweighted", "league_id": league_id, "market": market}
