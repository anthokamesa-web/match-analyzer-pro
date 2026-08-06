"""
Slip Learning (Iter 86)
=======================

Closes the loop on the *daily betslip* compiler so it improves with
every settled match.  Goal: drive published-vs-actual hit-rate
calibration to ~100% within the picks we actually surface.

The existing `loss_analyzer.py` already shrinks confidence on
under-performing markets/buckets at the SOLO level.  This module adds
a SLIP-level layer:

1. **Per-(market, league) slip-leg hit-rate** — joins
   `daily_slips.legs[]` with `prediction_results.results[]` to compute
   how often a (market_type, league) combination ACTUALLY wins when
   it's part of a slip (not just isolated).
2. **Slip-leg admission gate** — `is_safe_for_slip()` rejects
   candidates whose recent slip-leg hit-rate is below `MIN_HIT_RATE`
   over `MIN_SAMPLE` legs, even if their isolated confidence is high.
3. **Adaptive confidence floor** — `compute_floor()` raises the slip
   `MIN_CONFIDENCE` when the trailing-30-slip win rate sags, and
   relaxes it back when the model is hitting.

All math is pure / deterministic given the inputs — no DB writes.
The compiler caches the rules dict at load time so admit checks are
O(1) per candidate.
"""

import logging
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Tuple

logger = logging.getLogger(__name__)

# ---- Tuning knobs -----------------------------------------------------------
MIN_SAMPLE = 6           # need at least N past legs of this signature
MIN_HIT_RATE = 0.55      # below this, the (market, league) is rejected
LOOKBACK_DAYS = 60       # slip history window
ADAPTIVE_FLOOR_BASE = 60.0
ADAPTIVE_FLOOR_MIN = 55.0
ADAPTIVE_FLOOR_MAX = 75.0
ROLLING_SLIPS = 30       # how many recent slips drive the adaptive floor


def _bucket_trust(conf: float) -> str:
    """Coarse trust bucket aligned with loss_analyzer."""
    if conf >= 80:
        return "80+"
    if conf >= 70:
        return "70-79"
    if conf >= 60:
        return "60-69"
    return "<60"


def _signature(market_type: str, league_name: Optional[str], confidence: float) -> Tuple[str, str, str]:
    """Per-leg signature used for hit-rate aggregation."""
    return (
        (market_type or "").strip(),
        (league_name or "").strip(),
        _bucket_trust(float(confidence or 0)),
    )


async def build_slip_admit_rules(db) -> Dict[Tuple[str, str, str], Dict[str, Any]]:
    """
    Walk the last `LOOKBACK_DAYS` of `daily_slips` and join each leg
    with its outcome from `prediction_results`.  Aggregates per
    (market_type, league_name, trust_bucket) signature.

    Returns:
        { (market, league, bucket): {
              "n": <legs settled>,
              "won": <legs won>,
              "hit_rate": <won/n, 0..1>,
              "admit": True if n >= MIN_SAMPLE and hit_rate >= MIN_HIT_RATE,
          },
          ... }
    """
    cutoff = (datetime.now(timezone.utc) - timedelta(days=LOOKBACK_DAYS)).isoformat()
    slips: List[Dict] = []
    async for doc in db.daily_slips.find(
        {"compiled_at": {"$gte": cutoff}},
        {"_id": 0, "legs": 1, "compiled_at": 1, "date": 1},
    ).sort("compiled_at", -1).limit(120):
        slips.append(doc)

    if not slips:
        return {}

    # Collect unique fixture_ids to batch-fetch results.
    fids = set()
    for s in slips:
        for leg in s.get("legs") or []:
            fid = leg.get("fixture_id")
            if fid:
                fids.add(fid)
    if not fids:
        return {}

    results_by_fid: Dict[int, Dict[str, bool]] = {}
    async for r in db.prediction_results.find(
        {"fixture_id": {"$in": list(fids)}},
        {"_id": 0, "fixture_id": 1, "results": 1},
    ):
        fid = r.get("fixture_id")
        market_outcomes: Dict[str, bool] = {}
        for mr in r.get("results") or []:
            mt = mr.get("market_type")
            outcome = mr.get("outcome")
            if mt and outcome is not None:
                market_outcomes[mt] = bool(outcome)
        if fid:
            results_by_fid[fid] = market_outcomes

    # Aggregate by signature.
    agg: Dict[Tuple[str, str, str], Dict[str, int]] = defaultdict(lambda: {"n": 0, "won": 0})
    for s in slips:
        for leg in s.get("legs") or []:
            fid = leg.get("fixture_id")
            mt = leg.get("market_type")
            outcomes = results_by_fid.get(fid)
            if not outcomes or mt not in outcomes:
                continue
            sig = _signature(mt, leg.get("league"), leg.get("confidence", 0))
            agg[sig]["n"] += 1
            if outcomes[mt]:
                agg[sig]["won"] += 1

    rules: Dict[Tuple[str, str, str], Dict[str, Any]] = {}
    for sig, ag in agg.items():
        n, won = ag["n"], ag["won"]
        if n == 0:
            continue
        hr = won / n
        rules[sig] = {
            "n": n,
            "won": won,
            "hit_rate": round(hr, 4),
            "admit": (n >= MIN_SAMPLE and hr >= MIN_HIT_RATE),
        }
    return rules


def is_safe_for_slip(
    rules: Dict[Tuple[str, str, str], Dict[str, Any]],
    market_type: str,
    league_name: Optional[str],
    confidence: float,
) -> bool:
    """
    Return True if the candidate leg is safe to admit.  Rejects only
    when we have a *meaningful* sample showing under-performance.
    Unknown signatures pass through (innocent until proven guilty).
    """
    sig = _signature(market_type, league_name, confidence)
    rule = rules.get(sig)
    if not rule:
        return True  # no history yet — let it through
    if rule["n"] < MIN_SAMPLE:
        return True  # too thin to penalise
    return rule["hit_rate"] >= MIN_HIT_RATE


async def compute_adaptive_floor(db) -> float:
    """
    Look at the last `ROLLING_SLIPS` daily slips' average leg-hit rate
    and bump the slip MIN_CONFIDENCE accordingly.

    - Average win rate >= 70% → relax floor toward `ADAPTIVE_FLOOR_MIN`.
    - 50-70% → keep `ADAPTIVE_FLOOR_BASE`.
    - 35-50% → raise to 65.
    - < 35% → raise to `ADAPTIVE_FLOOR_MAX`.
    """
    cutoff = (datetime.now(timezone.utc) - timedelta(days=LOOKBACK_DAYS)).isoformat()
    legs_n = 0
    legs_won = 0
    fids: set = set()
    slips: List[Dict] = []
    async for doc in db.daily_slips.find(
        {"compiled_at": {"$gte": cutoff}},
        {"_id": 0, "legs": 1, "compiled_at": 1},
    ).sort("compiled_at", -1).limit(ROLLING_SLIPS):
        slips.append(doc)
    for s in slips:
        for leg in s.get("legs") or []:
            fid = leg.get("fixture_id")
            if fid:
                fids.add(fid)
    if not fids:
        return ADAPTIVE_FLOOR_BASE

    results_by_fid: Dict[int, Dict[str, bool]] = {}
    async for r in db.prediction_results.find(
        {"fixture_id": {"$in": list(fids)}},
        {"_id": 0, "fixture_id": 1, "results": 1},
    ):
        fid = r.get("fixture_id")
        market_outcomes: Dict[str, bool] = {}
        for mr in r.get("results") or []:
            mt = mr.get("market_type")
            outcome = mr.get("outcome")
            if mt and outcome is not None:
                market_outcomes[mt] = bool(outcome)
        if fid:
            results_by_fid[fid] = market_outcomes

    for s in slips:
        for leg in s.get("legs") or []:
            fid = leg.get("fixture_id")
            mt = leg.get("market_type")
            outcomes = results_by_fid.get(fid)
            if not outcomes or mt not in outcomes:
                continue
            legs_n += 1
            if outcomes[mt]:
                legs_won += 1

    if legs_n < 10:
        return ADAPTIVE_FLOOR_BASE  # not enough data

    rate = legs_won / legs_n
    if rate >= 0.70:
        floor = ADAPTIVE_FLOOR_MIN
    elif rate >= 0.50:
        floor = ADAPTIVE_FLOOR_BASE
    elif rate >= 0.35:
        floor = 65.0
    else:
        floor = ADAPTIVE_FLOOR_MAX

    logger.info(
        f"[slip-learning] rolling-{ROLLING_SLIPS} hit-rate {rate:.1%} "
        f"on n={legs_n} legs → floor {floor}%"
    )
    return floor


async def slip_learning_insights(db) -> Dict[str, Any]:
    """Snapshot for the API/UI.  Lists worst (market, league) combos so
    the user can see exactly which signatures are being suppressed."""
    rules = await build_slip_admit_rules(db)
    floor = await compute_adaptive_floor(db)
    slot_drift = await compute_slot_drift(db)

    rejected: List[Dict[str, Any]] = []
    accepted: List[Dict[str, Any]] = []
    for (mt, lg, bucket), info in rules.items():
        row = {
            "market_type": mt,
            "league": lg,
            "bucket": bucket,
            "n": info["n"],
            "won": info["won"],
            "hit_rate_pct": round(info["hit_rate"] * 100, 1),
        }
        if info["admit"]:
            accepted.append(row)
        else:
            rejected.append(row)

    rejected.sort(key=lambda r: (r["hit_rate_pct"], -r["n"]))
    accepted.sort(key=lambda r: (-r["hit_rate_pct"], -r["n"]))

    return {
        "lookback_days": LOOKBACK_DAYS,
        "min_sample": MIN_SAMPLE,
        "min_hit_rate_pct": round(MIN_HIT_RATE * 100, 1),
        "adaptive_floor_pct": floor,
        "slot_drift": slot_drift,
        "rejected_signatures": rejected[:50],
        "top_signatures": accepted[:25],
        "total_rejected": len(rejected),
        "total_accepted": len(accepted),
    }


# ---------------------------------------------------------------------------
# Iter 94 — per-slot calibration drift detection
# ---------------------------------------------------------------------------
SLOT_DRIFT_ALERT_THRESHOLD_PP = 10.0  # alert when |morning - evening| > 10pp


async def compute_slot_drift(db) -> Dict[str, Any]:
    """
    Compare leg hit-rates between morning slips (06:00 UTC) and evening
    slips (16:00 UTC) over the rolling LOOKBACK_DAYS window.

    A meaningful drift (>10pp) signals one slot is mis-calibrated relative
    to the other — e.g. evening slip picks late-kickoff CONMEBOL fixtures
    where data quality is thinner. The slip compiler can use this to
    raise the floor on the under-performing slot specifically.

    Returns:
        {
            morning: { n, won, hit_rate_pct },
            evening: { n, won, hit_rate_pct },
            drift_pp: <morning_pct - evening_pct>,
            verdict: "morning_stronger" | "evening_stronger" | "balanced" | "insufficient_data",
            recommended_floor_lift_pp: { morning: 0.0, evening: 5.0 },
        }
    """
    cutoff = (datetime.now(timezone.utc) - timedelta(days=LOOKBACK_DAYS)).isoformat()

    morning_slips: List[Dict] = []
    evening_slips: List[Dict] = []
    async for doc in db.daily_slips.find(
        {"compiled_at": {"$gte": cutoff}},
        {"_id": 0, "legs": 1, "slot": 1, "slip_id": 1},
    ).sort("compiled_at", -1):
        slot = doc.get("slot")
        # Back-compat: pre-Iter 66 slips have no slot field; treat as morning
        if slot == "evening":
            evening_slips.append(doc)
        else:
            morning_slips.append(doc)

    fids: set = set()
    for s in morning_slips + evening_slips:
        for leg in s.get("legs") or []:
            fid = leg.get("fixture_id")
            if fid:
                fids.add(fid)

    if not fids:
        return {
            "morning": {"n": 0, "won": 0, "hit_rate_pct": None},
            "evening": {"n": 0, "won": 0, "hit_rate_pct": None},
            "drift_pp": None,
            "verdict": "insufficient_data",
        }

    results_by_fid: Dict[int, Dict[str, bool]] = {}
    async for r in db.prediction_results.find(
        {"fixture_id": {"$in": list(fids)}},
        {"_id": 0, "fixture_id": 1, "results": 1},
    ):
        fid = r.get("fixture_id")
        market_outcomes: Dict[str, bool] = {}
        for mr in r.get("results") or []:
            mt = mr.get("market_type")
            outcome = mr.get("outcome")
            if mt and outcome is not None:
                market_outcomes[mt] = bool(outcome)
        if fid:
            results_by_fid[fid] = market_outcomes

    def _stats(slips: List[Dict]) -> Dict[str, Any]:
        legs_n, legs_won = 0, 0
        for s in slips:
            for leg in s.get("legs") or []:
                fid = leg.get("fixture_id")
                mt = leg.get("market_type")
                outcomes = results_by_fid.get(fid)
                if not outcomes or mt not in outcomes:
                    continue
                legs_n += 1
                if outcomes[mt]:
                    legs_won += 1
        rate = (legs_won / legs_n * 100) if legs_n else None
        return {
            "n": legs_n,
            "won": legs_won,
            "hit_rate_pct": round(rate, 1) if rate is not None else None,
        }

    morning = _stats(morning_slips)
    evening = _stats(evening_slips)

    if morning["n"] < 5 or evening["n"] < 5:
        return {
            "morning": morning,
            "evening": evening,
            "drift_pp": None,
            "verdict": "insufficient_data",
        }

    drift = (morning["hit_rate_pct"] or 0) - (evening["hit_rate_pct"] or 0)
    if abs(drift) <= SLOT_DRIFT_ALERT_THRESHOLD_PP:
        verdict = "balanced"
        lift_morning, lift_evening = 0.0, 0.0
    elif drift > 0:
        verdict = "morning_stronger"
        # Evening is weaker — raise its floor proportional to the gap
        lift_morning, lift_evening = 0.0, min(8.0, abs(drift) - 5.0)
    else:
        verdict = "evening_stronger"
        lift_morning, lift_evening = min(8.0, abs(drift) - 5.0), 0.0

    return {
        "morning": morning,
        "evening": evening,
        "drift_pp": round(drift, 1),
        "verdict": verdict,
        "alert_threshold_pp": SLOT_DRIFT_ALERT_THRESHOLD_PP,
        "recommended_floor_lift_pp": {
            "morning": round(lift_morning, 1),
            "evening": round(lift_evening, 1),
        },
    }
