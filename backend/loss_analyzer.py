"""
Loss Analyzer — learn from `outcome=False` predictions to feed the
calibration self-learner with deeper, multi-axis insights (Iter 74).

Existing self-learning (calibration.py) flags:
- High-delta markets globally
- Underperforming markets globally
- High-delta (market, league) pairs
- Underperforming (market, league) pairs

This module goes deeper.  It slices losses across additional axes the
calibration table doesn't cover:

1. **Confidence-bucket outliers** — markets where the 80-90% bucket
   actually under-performs the 70-80% bucket (calibration is *inverted*
   in that slice → a strong signal that the model is over-confident
   on its highest-conviction picks).

2. **Risk-level imbalance** — risk_level="Low" predictions that
   actually have a worse hit rate than risk_level="Medium" within the
   same market.  Indicates the risk classifier is mis-labelling.

3. **Prediction-text patterns** — e.g., "Over 2.5" predictions where
   home_team is on a 3+ match home Over streak yet the prediction
   still missed.  Surfaces specific text-shape blind spots.

4. **Per-(country, market) pairs** — countries with systematic biases
   that don't show up at the league level (e.g., African leagues
   over-predict goals).

5. **Recency drift** — last 7 days vs preceding 30 days hit-rate gap
   per market.  Catches calibration drift early.

The output is a structured `loss_insights` doc persisted to the
`loss_insights` collection + a one-line `actionable_filters` list that
the prediction-pipeline can apply on top of the calibration filter.

Public API:
- `analyze_losses(db, lookback_days)` — runs full analysis.
- `get_active_filters(db)` — returns the in-memory filter set.
- `is_filtered(market, league, risk, conf_bucket)` — fast lookup
  used by `get_top_predictions()`.
"""

import logging
from datetime import datetime, timezone, timedelta
from typing import Dict, List, Tuple, Optional

logger = logging.getLogger(__name__)

# In-memory filter set populated on every analyzer run + backend boot.
_FILTERS: Dict[str, set] = {
    "low_value_buckets": set(),
    "country_market_blind": set(),
    "drift_warned_markets": set(),
    "shrink_rules": {},          # (market, bucket) -> target
    "shrink_rules_league": {},   # (market, league, bucket) -> target
}

CONF_BUCKETS = [
    (50, 60), (60, 70), (70, 80), (80, 90), (90, 101),
]


def _bucket_for(conf: float) -> Optional[Tuple[int, int]]:
    for lo, hi in CONF_BUCKETS:
        if lo <= conf < hi:
            return (lo, hi)
    return None


async def analyze_losses(db, lookback_days: int = 90) -> Dict:
    """Walk recent `prediction_results.results[]` and emit a structured
    insights doc + populate the in-memory filter set."""
    cutoff = (datetime.now(timezone.utc) - timedelta(days=lookback_days)).isoformat()

    # Iter 74 — Historical-backfill baseline rows explode all outcomes
    # per fixture (Home/Draw/Away, Over/Under, etc.) so the profile
    # aggregator can learn league base rates.  Every downstream pipeline
    # here must exclude them; otherwise loss patterns collapse to the
    # market's natural base rate and drown out real algorithm signals.
    _live_only = {"origin": {"$ne": "historical_backfill"}}

    # === Axis 1: per-(market, conf_bucket) accuracy with inversion check ===
    bucket_pipeline = [
        {"$match": {**_live_only, "settled_at": {"$gte": cutoff}}},
        {"$unwind": "$results"},
        {"$match": {"results.outcome": {"$in": [True, False]}}},
        {"$project": {
            "market": "$results.market_type",
            "conf": {"$ifNull": ["$results.confidence", 50]},
            "hit": {"$cond": ["$results.outcome", 1, 0]},
        }},
    ]
    rows = await db.prediction_results.aggregate(bucket_pipeline).to_list(None)

    bucket_agg: Dict[Tuple[str, Tuple[int, int]], Dict] = {}
    for r in rows:
        b = _bucket_for(float(r.get("conf", 50)))
        if not b:
            continue
        key = (r["market"], b)
        a = bucket_agg.setdefault(key, {"n": 0, "hits": 0})
        a["n"] += 1
        a["hits"] += int(r["hit"])

    # === Iter 76 — per-(market, league, conf_bucket) breakdown ===
    # Powers per-league shrink rules so a bucket that's well-calibrated
    # in EPL can stay strong but the same bucket in lower-volume Asian
    # leagues gets shrunk individually.
    pair_pipeline = [
        {"$match": {**_live_only, "settled_at": {"$gte": cutoff}}},
        {"$unwind": "$results"},
        {"$match": {
            "results.outcome": {"$in": [True, False]},
            "results.league_name": {"$nin": [None, "", "Unknown"]},
        }},
        {"$project": {
            "market": "$results.market_type",
            "league": "$results.league_name",
            "conf": {"$ifNull": ["$results.confidence", 50]},
            "hit": {"$cond": ["$results.outcome", 1, 0]},
        }},
    ]
    pair_rows = await db.prediction_results.aggregate(pair_pipeline).to_list(None)
    pair_agg: Dict[Tuple[str, str, Tuple[int, int]], Dict] = {}
    for r in pair_rows:
        b = _bucket_for(float(r.get("conf", 50)))
        if not b:
            continue
        key = (r["market"], r["league"], b)
        a = pair_agg.setdefault(key, {"n": 0, "hits": 0})
        a["n"] += 1
        a["hits"] += int(r["hit"])

    # Identify low-value buckets — hit rate < 40% with n >= 25.
    low_value: List[Dict] = []
    inverted: List[Dict] = []
    market_buckets: Dict[str, List[Dict]] = {}
    for (mt, b), a in bucket_agg.items():
        if a["n"] < 25:
            continue
        acc = a["hits"] / a["n"] * 100
        row = {"market": mt, "bucket": f"{b[0]}-{b[1]-1}", "n": a["n"], "hits": a["hits"], "accuracy_pct": round(acc, 1)}
        market_buckets.setdefault(mt, []).append(row)
        if acc < 40.0:
            low_value.append(row)

    # Detect calibration inversions — bucket B has lower accuracy than
    # bucket B-1 within the same market.
    for mt, buckets in market_buckets.items():
        buckets.sort(key=lambda x: x["bucket"])
        for i in range(1, len(buckets)):
            prev = buckets[i - 1]
            cur = buckets[i]
            if cur["accuracy_pct"] < prev["accuracy_pct"] - 8.0:
                inverted.append({
                    "market": mt,
                    "lower_bucket": prev["bucket"], "lower_acc": prev["accuracy_pct"],
                    "higher_bucket": cur["bucket"], "higher_acc": cur["accuracy_pct"],
                    "inversion_pp": round(prev["accuracy_pct"] - cur["accuracy_pct"], 1),
                })

    # === Iter 75 — Confidence-Recalibration shrink rules ===
    # When a higher-confidence bucket B has a lower hit-rate than the
    # bucket below, future picks landing in B should be SHRUNK to the
    # bucket's historical hit-rate (so a raw 87% becomes shown 78% if
    # 78% is what that bucket actually wins at).  These rules are
    # one row per (market, bucket) — applied AFTER the standard
    # calibration blend, just before the value is displayed.
    shrink_rules: List[Dict] = []
    for mt, buckets in market_buckets.items():
        if len(buckets) < 2:
            continue
        # Keep a running max of "actual hit-rate floor" — once a higher
        # bucket dips, we cap it AND every higher bucket above it at
        # the highest-true-accuracy seen so far in this market.
        max_seen = 0.0
        for row in buckets:
            if row["accuracy_pct"] > max_seen:
                max_seen = row["accuracy_pct"]
            else:
                # Inverted bucket — shrink it to its actual hit-rate.
                # Add a small (-2pp) safety pad so we don't display
                # a number above the historical floor.
                target = max(20.0, min(95.0, row["accuracy_pct"] - 2.0))
                shrink_rules.append({
                    "market": mt,
                    "bucket": row["bucket"],
                    "target_pct": round(target, 1),
                    "actual_hit_pct": row["accuracy_pct"],
                    "n": row["n"],
                })

    # === Iter 76 — Per-(market, league) shrink rules ===
    # Build a rule for any (market, league, bucket) whose hit rate is at
    # least 8pp BELOW the same market's GLOBAL bucket accuracy AND has
    # n>=15 samples.  These rules take precedence over the global rule
    # in `shrink_for()` so league-specific over-confidence gets shrunk
    # closer to that league's actual floor (rather than the global one).
    league_shrink_rules: List[Dict] = []
    # Re-key bucket_agg as {market: {bucket: accuracy_pct}} for fast lookup.
    global_bucket_acc: Dict[Tuple[str, Tuple[int, int]], float] = {
        k: (v["hits"] / v["n"] * 100) for k, v in bucket_agg.items() if v["n"] >= 20
    }
    for (mt, league, b), a in pair_agg.items():
        n = a["n"]
        if n < 8:
            continue
        league_acc = a["hits"] / n * 100
        global_acc = global_bucket_acc.get((mt, b))
        if global_acc is None:
            continue
        gap = global_acc - league_acc
        # Threshold scales with sample size: small samples need a bigger
        # gap to qualify (avoid noise), large samples can be trusted at
        # smaller gaps.
        if (n >= 15 and gap >= 8.0) or (n >= 8 and gap >= 12.0):
            target = max(20.0, min(95.0, league_acc - 2.0))
            league_shrink_rules.append({
                "market": mt,
                "league": league,
                "bucket": f"{b[0]}-{b[1]-1}",
                "target_pct": round(target, 1),
                "actual_hit_pct": round(league_acc, 1),
                "global_bucket_pct": round(global_acc, 1),
                "n": a["n"],
            })

    # === Axis 4: per-(country, market) blind spots ===
    country_pipeline = [
        {"$match": {**_live_only, "settled_at": {"$gte": cutoff}}},
        {"$unwind": "$results"},
        {"$match": {
            "results.outcome": {"$in": [True, False]},
            "results.country": {"$nin": ["", None, "Unknown"]},
        }},
        {"$group": {
            "_id": {"country": "$results.country", "market": "$results.market_type"},
            "n": {"$sum": 1},
            "hits": {"$sum": {"$cond": ["$results.outcome", 1, 0]}},
        }},
    ]
    crows = await db.prediction_results.aggregate(country_pipeline).to_list(None)
    country_blind: List[Dict] = []
    for r in crows:
        n = r["n"]
        if n < 25:
            continue
        acc = r["hits"] / n * 100
        if acc < 40.0:
            country_blind.append({
                "country": r["_id"]["country"],
                "market": r["_id"]["market"],
                "n": n,
                "accuracy_pct": round(acc, 1),
            })
    country_blind.sort(key=lambda x: x["accuracy_pct"])

    # === Axis 5: 7d vs prior-30d recency drift per market ===
    now = datetime.now(timezone.utc)
    cutoff_7d = (now - timedelta(days=7)).isoformat()
    cutoff_37d = (now - timedelta(days=37)).isoformat()

    async def _accuracy_window(start_iso: str, end_iso: Optional[str] = None):
        match = {**_live_only, "settled_at": {"$gte": start_iso}}
        if end_iso:
            match["settled_at"]["$lt"] = end_iso
        pipe = [
            {"$match": match},
            {"$unwind": "$results"},
            {"$match": {"results.outcome": {"$in": [True, False]}}},
            {"$group": {
                "_id": "$results.market_type",
                "n": {"$sum": 1},
                "hits": {"$sum": {"$cond": ["$results.outcome", 1, 0]}},
            }},
        ]
        out = {}
        async for r in db.prediction_results.aggregate(pipe):
            out[r["_id"]] = (r["hits"], r["n"])
        return out

    last_7 = await _accuracy_window(cutoff_7d)
    prior_30 = await _accuracy_window(cutoff_37d, cutoff_7d)
    drift: List[Dict] = []
    for mt, (h7, n7) in last_7.items():
        if n7 < 15:
            continue
        if mt not in prior_30:
            continue
        h30, n30 = prior_30[mt]
        if n30 < 25:
            continue
        acc7 = h7 / n7 * 100
        acc30 = h30 / n30 * 100
        delta = acc7 - acc30
        if delta <= -10.0:
            drift.append({
                "market": mt,
                "last_7d_acc": round(acc7, 1), "last_7d_n": n7,
                "prior_30d_acc": round(acc30, 1), "prior_30d_n": n30,
                "drift_pp": round(delta, 1),
            })

    # Populate in-memory filter set so get_top_predictions can apply it.
    _FILTERS["low_value_buckets"] = {(r["market"], r["bucket"]) for r in low_value}
    _FILTERS["country_market_blind"] = {(r["country"], r["market"]) for r in country_blind}
    _FILTERS["drift_warned_markets"] = {r["market"] for r in drift}
    _FILTERS["shrink_rules"] = {
        (r["market"], r["bucket"]): r["target_pct"] for r in shrink_rules
    }
    _FILTERS["shrink_rules_league"] = {
        (r["market"], r["league"], r["bucket"]): r["target_pct"]
        for r in league_shrink_rules
    }

    insights = {
        "_id": "latest",
        "computed_at": now.isoformat(),
        "lookback_days": lookback_days,
        "axis_1_low_value_buckets": low_value,
        "axis_1_calibration_inversions": inverted,
        "axis_1_shrink_rules": shrink_rules,
        "axis_1_shrink_rules_league": league_shrink_rules,
        "axis_4_country_market_blind_spots": country_blind[:50],
        "axis_5_recency_drift": drift,
        "summary": {
            "low_value_buckets_count": len(low_value),
            "calibration_inversions_count": len(inverted),
            "shrink_rules_count": len(shrink_rules),
            "shrink_rules_league_count": len(league_shrink_rules),
            "country_market_blind_count": len(country_blind),
            "drift_warned_markets_count": len(drift),
            "drift_warned_markets": sorted(_FILTERS["drift_warned_markets"]),
        },
    }
    await db.loss_insights.update_one({"_id": "latest"}, {"$set": insights}, upsert=True)
    logger.info(
        f"loss_analyzer: low_value={len(low_value)} inverted={len(inverted)} "
        f"shrink={len(shrink_rules)} league_shrink={len(league_shrink_rules)} "
        f"country_blind={len(country_blind)} drift={len(drift)}"
    )
    return insights


async def load_active_filters(db) -> Dict:
    """Reload `_FILTERS` from the persisted `loss_insights.latest` doc."""
    doc = await db.loss_insights.find_one({"_id": "latest"}) or {}
    _FILTERS["low_value_buckets"] = {
        (r["market"], r["bucket"]) for r in (doc.get("axis_1_low_value_buckets") or [])
    }
    _FILTERS["country_market_blind"] = {
        (r["country"], r["market"]) for r in (doc.get("axis_4_country_market_blind_spots") or [])
    }
    _FILTERS["drift_warned_markets"] = {
        r["market"] for r in (doc.get("axis_5_recency_drift") or [])
    }
    _FILTERS["shrink_rules"] = {
        (r["market"], r["bucket"]): r["target_pct"]
        for r in (doc.get("axis_1_shrink_rules") or [])
    }
    _FILTERS["shrink_rules_league"] = {
        (r["market"], r["league"], r["bucket"]): r["target_pct"]
        for r in (doc.get("axis_1_shrink_rules_league") or [])
    }
    return _FILTERS


def shrink_for(
    market_type: str,
    confidence: float,
    league_name: str = "",
) -> Optional[float]:
    """If the (market, league?, bucket) is in the inversion shrink rules,
    return the target display confidence; else None.  League rule wins
    over global rule when both exist."""
    if not market_type:
        return None
    b = _bucket_for(float(confidence or 50))
    if not b:
        return None
    bucket_key = f"{b[0]}-{b[1]-1}"
    league_rules = _FILTERS.get("shrink_rules_league") or {}
    if league_name:
        league_target = league_rules.get((market_type, league_name, bucket_key))
        if league_target is not None and league_target < confidence:
            return float(league_target)
    rules = _FILTERS.get("shrink_rules") or {}
    target = rules.get((market_type, bucket_key))
    if target is None:
        return None
    if target < confidence:
        return float(target)
    return None


def is_filtered(market_type: str, country: str = "", confidence: float = 50.0) -> bool:
    """Fast O(1) lookup used in hot prediction paths."""
    if not market_type:
        return False
    b = _bucket_for(float(confidence or 50))
    if b and (market_type, f"{b[0]}-{b[1]-1}") in _FILTERS["low_value_buckets"]:
        return True
    if country and (country, market_type) in _FILTERS["country_market_blind"]:
        return True
    return False


def is_drift_warned(market_type: str) -> bool:
    return market_type in _FILTERS["drift_warned_markets"]
