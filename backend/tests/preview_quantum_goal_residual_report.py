"""Baseline + post-change metrics for the 2026-02 goal-residual fix.

Produces:

  (A) Average expected total goals vs average REAL total goals for the
      last 14 days of settled predictions.
  (B) Over vs Under split (predicted picks) at 1.5 / 2.5 / 3.5 lines.
  (C) Over / Under HIT-RATE for those lines across the same 14-day
      window.
  (D) Mean / median per-team goal residual (what the new centring
      offset will subtract).

Run twice around the regeneration — once against today's predictions
BEFORE the fix landed (what's in the DB now) and once AFTER.
Read-only.
"""
from __future__ import annotations

import asyncio
import os
import sys
from datetime import datetime, timedelta, timezone
from statistics import mean, median

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from motor.motor_asyncio import AsyncIOMotorClient


LINES = (1.5, 2.5, 3.5)


def _actual_total(score):
    try:
        return int(score.get("home")) + int(score.get("away"))
    except (TypeError, ValueError, AttributeError):
        return None


async def _collect_14_day_hits(db, window_days: int = 14):
    cutoff = (datetime.now(timezone.utc) - timedelta(days=window_days)).isoformat()
    buckets = {line: {"over_hits": 0, "over_total": 0,
                      "under_hits": 0, "under_total": 0}
               for line in LINES}
    async for r in db.quantum_prediction_results.find(
        {"settled_at": {"$gte": cutoff},
         "actual_score.home": {"$exists": True},
         "voided": {"$ne": True}},
        {"_id": 0, "fixture_id": 1, "actual_score": 1, "results": 1},
    ):
        at = _actual_total(r.get("actual_score"))
        if at is None:
            continue
        results = r.get("results") or []
        if not isinstance(results, list):
            continue
        for m in results:
            mt = m.get("market_type") or ""
            pred = (m.get("prediction") or "").lower()
            for line in LINES:
                if f"{line}" not in mt:
                    continue
                if "over" in pred:
                    buckets[line]["over_total"] += 1
                    if at > line:
                        buckets[line]["over_hits"] += 1
                elif "under" in pred:
                    buckets[line]["under_total"] += 1
                    if at < line:
                        buckets[line]["under_hits"] += 1
    return buckets


async def _collect_pick_splits_today(db):
    """For today's (not-yet-settled or newly settled) predictions,
    show how many Over vs Under picks the model emitted at each line.
    """
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    buckets = {line: {"over": 0, "under": 0} for line in LINES}
    async for r in db.quantum_predictions.find(
        {"generated_at": {"$regex": f"^{today}"}},
        {"_id": 0, "markets": 1},
    ):
        for m in (r.get("markets") or []):
            mt = m.get("market_type") or ""
            pred = (m.get("prediction") or "").lower()
            for line in LINES:
                if f"{line}" not in mt:
                    continue
                if "over" in pred:
                    buckets[line]["over"] += 1
                elif "under" in pred:
                    buckets[line]["under"] += 1
    return buckets


async def _collect_expected_vs_real(db, window_days: int = 14):
    """For settled predictions in the window, average the model's
    expected total goals vs the actual total.  `meta.lam_home` +
    `meta.lam_away` is the expected total.
    """
    cutoff = (datetime.now(timezone.utc) - timedelta(days=window_days)).isoformat()
    expected = []
    actual = []
    async for r in db.quantum_prediction_results.find(
        {"settled_at": {"$gte": cutoff},
         "actual_score.home": {"$exists": True},
         "voided": {"$ne": True}},
        {"_id": 0, "fixture_id": 1, "actual_score": 1},
    ):
        at = _actual_total(r.get("actual_score"))
        if at is None:
            continue
        pred_doc = await db.quantum_predictions.find_one(
            {"fixture_id": r["fixture_id"], "meta.lam_home": {"$exists": True}},
            {"_id": 0, "meta.lam_home": 1, "meta.lam_away": 1},
        )
        if not pred_doc:
            continue
        meta = pred_doc.get("meta") or {}
        try:
            et = float(meta.get("lam_home")) + float(meta.get("lam_away"))
        except (TypeError, ValueError):
            continue
        expected.append(et)
        actual.append(at)
    return expected, actual


async def _residual_centering_estimate(db):
    """Report the global mean residual the new centring offset will
    subtract.  This is what will be baked into the batch.
    """
    cursor = db.quantum_predictions.find(
        {"meta.lam_home": {"$exists": True}},
        {"_id": 0, "fixture_id": 1, "meta.lam_home": 1, "meta.lam_away": 1},
        sort=[("generated_at", -1)],
    ).limit(500)
    rows = [r async for r in cursor]
    fx_ids = [r.get("fixture_id") for r in rows if r.get("fixture_id") is not None]
    results = {r["fixture_id"]: r.get("actual_score") or {}
               async for r in db.quantum_prediction_results.find(
                   {"fixture_id": {"$in": fx_ids},
                    "actual_score.home": {"$exists": True},
                    "voided": {"$ne": True}},
                   {"_id": 0, "fixture_id": 1, "actual_score": 1},
               )}
    residuals = []
    for r in rows:
        score = results.get(r.get("fixture_id"))
        if not score: continue
        meta = r.get("meta") or {}
        try:
            if meta.get("lam_home") is not None and score.get("home") is not None:
                residuals.append(float(score["home"]) - float(meta["lam_home"]))
            if meta.get("lam_away") is not None and score.get("away") is not None:
                residuals.append(float(score["away"]) - float(meta["lam_away"]))
        except (TypeError, ValueError):
            continue
    if not residuals:
        return None
    return {
        "n": len(residuals),
        "mean": mean(residuals),
        "median": median(residuals),
        "pct_positive": 100 * sum(1 for x in residuals if x > 0) / len(residuals),
    }


async def main(label: str):
    db = AsyncIOMotorClient(os.environ["MONGO_URL"])[os.environ["DB_NAME"]]
    print(f"\n{'=' * 60}\n{label}\n{'=' * 60}")

    centring = await _residual_centering_estimate(db)
    print(f"\n[D] Global goal residual (last 500 sides):")
    if centring:
        print(f"  n={centring['n']}  mean={centring['mean']:+.3f}  "
              f"median={centring['median']:+.3f}  "
              f"pct_positive={centring['pct_positive']:.1f}%")
    else:
        print("  no data")

    exp, act = await _collect_expected_vs_real(db, 14)
    print(f"\n[A] Expected vs Real total goals (last 14 days, n={len(exp)}):")
    if exp:
        print(f"  avg_expected={mean(exp):.3f}  avg_real={mean(act):.3f}  "
              f"delta={mean(exp)-mean(act):+.3f}")

    splits = await _collect_pick_splits_today(db)
    print(f"\n[B] Over vs Under picks for TODAY's predictions:")
    for line, b in splits.items():
        tot = b["over"] + b["under"]
        pct = (100 * b["over"] / tot) if tot else 0
        print(f"  line={line}: over={b['over']}  under={b['under']}  "
              f"over_pct={pct:.1f}%")

    buckets = await _collect_14_day_hits(db, 14)
    print(f"\n[C] Over / Under hit-rate (last 14 days):")
    for line, b in buckets.items():
        ovr = (100 * b["over_hits"] / b["over_total"]) if b["over_total"] else 0
        und = (100 * b["under_hits"] / b["under_total"]) if b["under_total"] else 0
        print(f"  line={line}: over_hit={ovr:.1f}% ({b['over_hits']}/{b['over_total']})  "
              f"under_hit={und:.1f}% ({b['under_hits']}/{b['under_total']})")


if __name__ == "__main__":
    import argparse
    p = argparse.ArgumentParser()
    p.add_argument("--label", default="snapshot")
    args = p.parse_args()
    asyncio.get_event_loop().run_until_complete(main(args.label))
