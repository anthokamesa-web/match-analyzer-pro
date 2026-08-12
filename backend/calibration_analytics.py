"""Iter 59 — Calibration analytics from historical picks.

Computes Brier score, log-loss, and per-confidence-bucket reliability
curves from the already-graded picks in `db.prediction_results` (or
whichever collection stores W/L outcomes with their published confidence).

This is the "Are our 80%-confidence picks actually winning 80% of the
time?" analytics — the core validator for the hardening / veto system.

Full walk-forward historical replay (re-run the algo on past dates
using only pre-match state) is deferred as a multi-day infra build.
The current module works with already-graded predictions.

Public API
----------
    async def compute_calibration(db, *, days=90, engine=None) → dict
"""
from __future__ import annotations

import logging
import math
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional

logger = logging.getLogger(__name__)

# Standard confidence buckets used by the reliability curve.
_BUCKETS = [(50, 55), (55, 60), (60, 65), (65, 70), (70, 75),
             (75, 80), (80, 85), (85, 90), (90, 100)]


async def compute_calibration(
    db,
    *,
    days: int = 90,
    engine: Optional[str] = None,
) -> Dict[str, Any]:
    """Return calibration analytics over the last `days` graded picks.

    Args
    ----
    days   look-back window in days.
    engine optional filter — "classic" | "quantum" | "gold" | None (all).

    Returns
    -------
    {
      "sample": int,
      "brier_score": float,   # 0..1, lower is better
      "log_loss": float,      # 0..inf, lower is better
      "overall_hit_rate": float,
      "buckets": [
        {"range": "50-55%", "n": 42, "expected": 0.525, "actual": 0.548, "gap_pp": +2.3},
        ...
      ],
      "audit": [str],
    }
    """
    since = (datetime.now(timezone.utc) - timedelta(days=int(days))).isoformat()
    q: Dict[str, Any] = {
        "graded_at": {"$gte": since},
        "confidence": {"$ne": None},
        "outcome": {"$in": ["hit", "miss", "won", "lost", "WIN", "LOSS"]},
    }
    if engine:
        q["engine"] = engine
    try:
        cursor = db["prediction_results"].find(q, {"_id": 0, "confidence": 1, "outcome": 1, "engine": 1})
        rows = await cursor.to_list(length=10000)
    except Exception as e:
        logger.debug("calibration fetch failed: %s", e)
        return {"sample": 0, "brier_score": None, "log_loss": None,
                "overall_hit_rate": None, "buckets": [], "audit": [f"fetch_error: {e}"]}

    if not rows:
        return {"sample": 0, "brier_score": None, "log_loss": None,
                "overall_hit_rate": None, "buckets": [],
                "audit": ["no graded picks in window"]}

    # Normalise outcome → win boolean
    def _is_win(o: str) -> bool:
        return str(o).lower() in ("hit", "won", "win")

    total_brier = 0.0
    total_ll = 0.0
    total_wins = 0
    total_n = 0
    per_bucket: Dict[str, Dict[str, float]] = {}
    for lo, hi in _BUCKETS:
        per_bucket[f"{lo}-{hi}%"] = {"n": 0, "wins": 0, "conf_sum": 0.0, "lo": lo, "hi": hi}

    for r in rows:
        conf = float(r.get("confidence") or 0.0)
        if conf > 1.5:  # stored as percent
            p = conf / 100.0
        else:
            p = conf
        if not (0 <= p <= 1):
            continue
        won = 1 if _is_win(r.get("outcome") or "") else 0
        total_n += 1
        total_wins += won
        total_brier += (p - won) ** 2
        # Log loss (clipped to avoid inf)
        pc = min(max(p, 1e-6), 1 - 1e-6)
        total_ll += -(won * math.log(pc) + (1 - won) * math.log(1 - pc))

        # Bucket assignment
        for (lo, hi), bkey in zip(_BUCKETS, per_bucket.keys()):
            if lo / 100.0 <= p < hi / 100.0 or (hi == 100 and p >= 0.90):
                b = per_bucket[bkey]
                b["n"] += 1
                b["wins"] += won
                b["conf_sum"] += p
                break

    brier = total_brier / total_n if total_n else None
    log_loss = total_ll / total_n if total_n else None
    hit_rate = total_wins / total_n if total_n else None

    buckets: List[Dict[str, Any]] = []
    for bkey, b in per_bucket.items():
        n = b["n"]
        if n == 0:
            continue
        expected = b["conf_sum"] / n
        actual = b["wins"] / n
        buckets.append({
            "range": bkey,
            "n": n,
            "expected": round(expected, 4),
            "actual": round(actual, 4),
            "gap_pp": round((actual - expected) * 100, 2),
        })

    audit = [
        f"calibration: {total_n} picks over last {days}d "
        f"(engine={engine or 'ALL'}) — hit_rate={hit_rate:.3f} "
        f"brier={brier:.4f} log_loss={log_loss:.4f}"
    ]
    overconf_buckets = [b for b in buckets if b["gap_pp"] < -5 and b["n"] >= 15]
    if overconf_buckets:
        audit.append(
            "OVERCONFIDENT buckets: " + ", ".join(
                f"{b['range']} (exp {b['expected']*100:.1f}% vs actual {b['actual']*100:.1f}%, n={b['n']})"
                for b in overconf_buckets
            )
        )
    return {
        "sample": total_n,
        "brier_score": round(brier, 4) if brier is not None else None,
        "log_loss": round(log_loss, 4) if log_loss is not None else None,
        "overall_hit_rate": round(hit_rate, 4) if hit_rate is not None else None,
        "buckets": buckets,
        "engine_filter": engine,
        "days": int(days),
        "audit": audit,
    }
