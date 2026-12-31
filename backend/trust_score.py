"""
Trust Score — visual confidence gauge (Iter 76)

Combines three signals into a 1-5 star rating:
1. **League hit-rate** — how accurate the model is for this league
   over the last 90 days.  Sourced from the Mongo aggregation already
   used by `/api/accuracy/by_league`.
2. **Bucket calibration** — how close the bucket's actual hit-rate
   is to the bucket midpoint.  Sourced from `loss_insights` doc.
3. **Sample size** — log-scaled to keep low-volume picks honest
   (a market with 5 samples can never get 5 stars).

Final score is mapped to integer stars: 1 = "speculative", 5 = "elite".
The score and component breakdown are attached per-market so the UI
can render `★★★★☆ 4/5` next to the confidence number.

Public API:
- `compute_trust_score(market_type, league_name, confidence) -> dict`
- `attach_trust_scores(prediction_dict, league_name)` — in-place
  decorate every market with `trust_score` + `trust_components`.
"""

import logging
import math
from typing import Dict, Optional
from hidden_picks import mongo_row_filter as hidden_row_filter

logger = logging.getLogger(__name__)

# Populated by `prime_trust_cache(db)` at startup + after each
# loss-analyzer / calibration rebuild.
_LEAGUE_ACC: Dict[str, Dict] = {}      # {league_name: {acc, n}}
_BUCKET_ACC: Dict[str, Dict] = {}      # {market: {bucket: {acc, n}}}

CONF_BUCKETS = [(50, 60), (60, 70), (70, 80), (80, 90), (90, 101)]


def _bucket_for(conf: float) -> Optional[str]:
    for lo, hi in CONF_BUCKETS:
        if lo <= conf < hi:
            return f"{lo}-{hi-1}"
    return None


def _bucket_midpoint(bucket: str) -> float:
    try:
        lo, hi = bucket.split("-")
        return (float(lo) + float(hi) + 1) / 2.0
    except Exception:
        return 70.0


async def prime_trust_cache(db) -> Dict:
    """Refresh the in-memory caches from the latest aggregations.
    Called from startup + after every calibration rebuild."""
    # 1. Per-league accuracy (90 days, market-agnostic)
    from datetime import datetime, timezone, timedelta
    cutoff = (datetime.now(timezone.utc) - timedelta(days=90)).isoformat()
    pipe = [
        {"$match": {"settled_at": {"$gte": cutoff}}},
        {"$unwind": "$results"}, {"$match": hidden_row_filter()},
        {"$match": {
            "results.outcome": {"$in": [True, False]},
            "results.league_name": {"$nin": [None, "", "Unknown"]},
        }},
        {"$group": {
            "_id": "$results.league_name",
            "n": {"$sum": 1},
            "hits": {"$sum": {"$cond": ["$results.outcome", 1, 0]}},
        }},
    ]
    _LEAGUE_ACC.clear()
    async for r in db.prediction_results.aggregate(pipe):
        if r["n"] >= 10:
            _LEAGUE_ACC[r["_id"]] = {
                "acc": r["hits"] / r["n"] * 100,
                "n": r["n"],
            }

    # 2. Per-(market, bucket) accuracy from the same data window.
    _BUCKET_ACC.clear()
    pipe2 = [
        {"$match": {"settled_at": {"$gte": cutoff}}},
        {"$unwind": "$results"}, {"$match": hidden_row_filter()},
        {"$match": {"results.outcome": {"$in": [True, False]}}},
        {"$project": {
            "market": "$results.market_type",
            "conf": {"$ifNull": ["$results.confidence", 50]},
            "hit": {"$cond": ["$results.outcome", 1, 0]},
        }},
    ]
    bucket_agg: Dict[str, Dict[str, Dict]] = {}
    async for r in db.prediction_results.aggregate(pipe2):
        b = _bucket_for(float(r.get("conf", 50)))
        if not b:
            continue
        mt = r["market"]
        d = bucket_agg.setdefault(mt, {}).setdefault(b, {"n": 0, "hits": 0})
        d["n"] += 1
        d["hits"] += int(r["hit"])
    for mt, buckets in bucket_agg.items():
        out = {}
        for b, v in buckets.items():
            if v["n"] >= 10:
                out[b] = {"acc": v["hits"] / v["n"] * 100, "n": v["n"]}
        if out:
            _BUCKET_ACC[mt] = out

    logger.info(
        f"trust_score cache primed: leagues={len(_LEAGUE_ACC)} markets={len(_BUCKET_ACC)}"
    )
    return {"leagues": len(_LEAGUE_ACC), "markets": len(_BUCKET_ACC)}


def compute_trust_score(
    market_type: str,
    league_name: str,
    confidence: float,
) -> Dict:
    """Return `{score: 1-5, components: {league, bucket, sample_size}}`.

    Each component is normalized to [0..1].  Final score = weighted sum
    mapped to integer stars.

    Returns 3 stars (NEUTRAL) when no calibration data exists for the
    pair — so a brand-new league/market doesn't appear "untrusted".
    """
    components = {
        "league_hit_rate_pct": None,
        "league_n": None,
        "bucket_calibration_gap_pp": None,
        "bucket_n": None,
        "sample_size_score": None,
    }

    # 1. League component — accuracy normalized so 50%→0, 80%→1.
    league = _LEAGUE_ACC.get(league_name) if league_name else None
    if league and league["n"] >= 10:
        components["league_hit_rate_pct"] = round(league["acc"], 1)
        components["league_n"] = league["n"]
        league_norm = max(0.0, min(1.0, (league["acc"] - 50.0) / 30.0))
    else:
        league_norm = 0.5  # neutral when unknown

    # 2. Bucket calibration — how close actual hit-rate is to confidence
    # midpoint.  gap=0 → 1.0; gap=20pp → 0.0.
    bucket_norm = 0.5
    bucket = _bucket_for(float(confidence or 50))
    if bucket and market_type in _BUCKET_ACC:
        b = _BUCKET_ACC[market_type].get(bucket)
        if b and b["n"] >= 10:
            mid = _bucket_midpoint(bucket)
            gap = abs(b["acc"] - mid)
            components["bucket_calibration_gap_pp"] = round(gap, 1)
            components["bucket_n"] = b["n"]
            bucket_norm = max(0.0, min(1.0, 1.0 - gap / 20.0))

    # 3. Sample size — log-scaled so 10→0.3, 100→0.7, 500+→1.0.
    n = max(
        components.get("league_n") or 0,
        components.get("bucket_n") or 0,
    )
    if n <= 0:
        sample_norm = 0.3
    else:
        sample_norm = min(1.0, math.log10(max(n, 1)) / math.log10(500.0))
    components["sample_size_score"] = round(sample_norm, 2)

    # Weights: league 0.40, bucket 0.40, sample 0.20.  Tuned to keep
    # 5-star rare (requires high league acc + tight bucket cal + decent n).
    final = 0.40 * league_norm + 0.40 * bucket_norm + 0.20 * sample_norm
    # Map 0..1 to 1..5 stars (rounding to nearest integer with floor at 1).
    stars = max(1, min(5, round(1.0 + final * 4.0)))
    return {
        "score": stars,
        "score_raw": round(final, 3),
        "components": components,
    }


def attach_trust_scores(pred: Dict, league_name: str = "") -> None:
    """In-place decorate every market in `pred.markets` with a trust score."""
    for m in pred.get("markets") or []:
        try:
            ts = compute_trust_score(
                market_type=m.get("market_type") or "",
                league_name=league_name,
                confidence=float(m.get("confidence") or 50),
            )
            m["trust_score"] = ts["score"]
            m["trust_components"] = ts["components"]
        except Exception as e:
            logger.debug(f"trust score skipped for market: {e}")
