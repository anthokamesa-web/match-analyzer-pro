"""Backtest the new per-match-historical Top-20-Elite selector vs the
old global-pool-then-diversify selector over the same window of historical
days.

Methodology:
  * Use the `prediction_results` collection (435 k docs, one per fixture)
    which stores every market considered for that fixture plus its final
    outcome.
  * Group docs by `settled_at`'s UTC date → one "day".
  * Pick the N most recent days with >=50 fixtures each.
  * For each day:
      - Reconstruct the schedule-style `day_payload` the live selectors
        expect (leagues → fixtures → markets).
      - Run the NEW selector (`select_top20_elite`, current code).
      - Run the OLD selector (snapshot of the pre-change code, inlined
        below) against the same payload.
      - Match each selector's picks back to the stored `outcome` field
        for the chosen `(match_id, market_type, prediction)`.
      - Record hits / total / size.
  * Both selectors use the SAME profile cache (built from all history),
    so there is a tiny look-ahead bias on each side — but the delta
    between old and new is fair since both see identical inputs.

Place NO bets.  Writes a CSV + prints a summary table.
"""
from __future__ import annotations

import asyncio
import os
import sys
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

HERE = Path(__file__).resolve().parent
BACKEND = HERE.parent
if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))

from dotenv import load_dotenv
load_dotenv(BACKEND / ".env")

from motor.motor_asyncio import AsyncIOMotorClient
import top20_elite as te

DAYS_TO_BACKTEST = 30
MIN_FIXTURES_PER_DAY = 50


# ─── OLD selector (snapshot of the pre-change body) ──────────────────────

async def _old_select(db, day_payload: Dict[str, Any]) -> Dict[str, Any]:
    """Faithful inline copy of the pre-2026-10 `select_top20_elite` body.

    Uses the SAME helpers / profile cache as the new flow; only the
    pool→sort→diversify logic that we removed is reproduced here.
    """
    profiles = await te.compute_market_profiles(db)
    markets = te._flatten_day(day_payload)

    stages = [
        ("A-preferred",   85, te.MIN_SAMPLE_PREFERRED,   False, True),
        ("B-strong",      82, te.MIN_SAMPLE_PREFERRED,   False, True),
        ("C-acceptable",  80, te.MIN_SAMPLE_ACCEPTABLE,  False, True),
        ("D-fallback-1",  78, te.MIN_SAMPLE_ACCEPTABLE,  True,  True),
        ("D-fallback-2",  76, te.MIN_SAMPLE_LAST_RESORT, True,  True),
        ("D-fallback-3",  te.CONFIDENCE_HARD_FLOOR, 0,   True,  False),
    ]
    pool, seen_keys = [], set()
    for name, conf, sample, medium, require_profile in stages:
        cand = te._build_candidates(markets, profiles, name, conf, sample, medium, require_profile)
        for c in cand:
            key = (c["match_id"], c["market_type"], te._norm_pred(c["prediction"], c["market_type"]))
            if key in seen_keys:
                continue
            seen_keys.add(key)
            pool.append(c)
        if len(pool) >= te.TARGET_POOL_MIN:
            break
    pool.sort(key=lambda c: (-c["quality_score"], -float(c.get("confidence") or 0)))
    picks = te._diversify(pool, te.TARGET_PICKS)
    return {"picks": picks, "count": len(picks)}


# ─── Payload reconstruction ───────────────────────────────────────────────

def _day_from_results(docs: List[Dict[str, Any]]) -> Dict[str, Any]:
    """Build a schedule-style day_payload from a list of prediction_results
    docs (one per fixture).  Each doc already carries its full market list
    with outcomes."""
    leagues: Dict[int, Dict[str, Any]] = {}
    for d in docs:
        lid = d.get("league_id")
        if lid is None:
            continue
        if lid not in leagues:
            leagues[lid] = {
                "league_id": lid,
                "league_name": d.get("league_name"),
                "league_country": d.get("country"),
                "betway_eligible": True,  # replay — assume all eligible
                "fixtures": [],
            }
        markets_raw = [r for r in (d.get("results") or [])
                       if r.get("market_type") and r.get("prediction") is not None]
        # Deduplicate (market_type, prediction) within a fixture.
        seen: set = set()
        markets_clean: List[Dict[str, Any]] = []
        for r in markets_raw:
            key = (str(r["market_type"]), str(r["prediction"]))
            if key in seen:
                continue
            seen.add(key)
            markets_clean.append({
                "market_type": r["market_type"],
                "prediction": r["prediction"],
                "confidence": r.get("confidence"),
                "risk_level": r.get("risk_level"),
                "outcome": r.get("outcome"),
            })
        leagues[lid]["fixtures"].append({
            "match_id": d.get("match_id") or str(d.get("fixture_id") or ""),
            "fixture_id": d.get("fixture_id"),
            "has_prediction": bool(markets_clean),
            "home_team": {"name": (markets_clean[0] if markets_clean else {}).get("home_team_name") or "H"},
            "away_team": {"name": (markets_clean[0] if markets_clean else {}).get("away_team_name") or "A"},
            "kickoff_iso": d.get("settled_at"),
            "markets": markets_clean,
        })
    return {"leagues": list(leagues.values())}


def _outcome_index(docs: List[Dict[str, Any]]) -> Dict[Tuple[Any, str, str], Optional[bool]]:
    """Map (match_id, market_type, normalised prediction) -> True / False / None."""
    out: Dict[Tuple[Any, str, str], Optional[bool]] = {}
    for d in docs:
        mid = d.get("match_id") or str(d.get("fixture_id") or "")
        for r in d.get("results") or []:
            mt, pred = r.get("market_type"), r.get("prediction")
            if mt is None or pred is None:
                continue
            key = (mid, str(mt), te._norm_pred(pred, mt))
            out.setdefault(key, r.get("outcome"))
    return out


def _hits(picks: List[Dict[str, Any]], index: Dict[Tuple[Any, str, str], Optional[bool]]) -> Tuple[int, int, int]:
    """Return (hits, misses, unknown) for a pick list."""
    h = m = u = 0
    for p in picks:
        key = (p["match_id"], str(p["market_type"]), te._norm_pred(p["prediction"], p["market_type"]))
        o = index.get(key)
        if o is True:
            h += 1
        elif o is False:
            m += 1
        else:
            u += 1
    return h, m, u


# ─── Main backtest loop ────────────────────────────────────────────────────

async def run() -> int:
    client = AsyncIOMotorClient(os.environ["MONGO_URL"])
    db = client[os.environ["DB_NAME"]]
    print(f"▶ warming profile cache from prediction_results …")
    profiles = await te.compute_market_profiles(db)
    print(f"  profiles loaded: {len(profiles)}")

    print(f"▶ enumerating available days with >= {MIN_FIXTURES_PER_DAY} fixtures …")
    pipeline = [
        {"$match": {"settled_at": {"$exists": True}, "results": {"$exists": True}}},
        {"$project": {
            "match_id": 1, "fixture_id": 1, "league_id": 1, "league_name": 1,
            "country": 1, "results": 1, "settled_at": 1,
            "day": {"$dateToString": {"format": "%Y-%m-%d", "date": {"$toDate": "$settled_at"}}},
        }},
        {"$group": {"_id": "$day", "n": {"$sum": 1}}},
        {"$match": {"n": {"$gte": MIN_FIXTURES_PER_DAY}}},
        {"$sort": {"_id": -1}},
        {"$limit": DAYS_TO_BACKTEST},
    ]
    day_rows = await db.prediction_results.aggregate(pipeline).to_list(length=None)
    days = [r["_id"] for r in day_rows]
    print(f"  days selected: {len(days)}  (newest first)")

    rows: List[Dict[str, Any]] = []
    for i, day in enumerate(days):
        docs = await db.prediction_results.find(
            {"settled_at": {"$regex": f"^{day}"}},
            {"_id": 0, "match_id": 1, "fixture_id": 1, "league_id": 1,
             "league_name": 1, "country": 1, "results": 1, "settled_at": 1},
        ).to_list(length=None)
        if len(docs) < MIN_FIXTURES_PER_DAY:
            continue
        payload = _day_from_results(docs)
        oidx = _outcome_index(docs)

        new_res = await te.select_top20_elite(db, payload)
        old_res = await _old_select(db, payload)
        nh, nm, nu = _hits(new_res["picks"], oidx)
        oh, om, ou = _hits(old_res["picks"], oidx)

        row = {
            "day": day,
            "fixtures": len(docs),
            "old_count": len(old_res["picks"]),
            "old_hits": oh,
            "old_misses": om,
            "old_unknown": ou,
            "old_rate": round(100.0 * oh / max(1, oh + om), 1),
            "new_count": len(new_res["picks"]),
            "new_hits": nh,
            "new_misses": nm,
            "new_unknown": nu,
            "new_rate": round(100.0 * nh / max(1, nh + nm), 1),
        }
        rows.append(row)
        print(f"  [{i+1:2d}/{len(days)}] {day}  fx={len(docs):3d}  "
              f"OLD {oh}/{oh+om} ({row['old_rate']:5.1f}%) size={row['old_count']:2d}  |  "
              f"NEW {nh}/{nh+nm} ({row['new_rate']:5.1f}%) size={row['new_count']:2d}")

    if not rows:
        print("no backtest rows generated"); return 1

    # Aggregate.
    tot_old_h = sum(r["old_hits"] for r in rows)
    tot_old_m = sum(r["old_misses"] for r in rows)
    tot_new_h = sum(r["new_hits"] for r in rows)
    tot_new_m = sum(r["new_misses"] for r in rows)
    tot_old_pk = sum(r["old_count"] for r in rows)
    tot_new_pk = sum(r["new_count"] for r in rows)
    old_rate = 100.0 * tot_old_h / max(1, tot_old_h + tot_old_m)
    new_rate = 100.0 * tot_new_h / max(1, tot_new_h + tot_new_m)

    print("")
    print("=" * 80)
    print(f"BACKTEST SUMMARY — {len(rows)} days")
    print("=" * 80)
    print(f"  OLD (global-pool, diversify)")
    print(f"    picks: {tot_old_pk}   hits: {tot_old_h}   misses: {tot_old_m}   "
          f"hit-rate: {old_rate:.2f}%   avg size/day: {tot_old_pk/len(rows):.1f}")
    print(f"  NEW (per-match historical)")
    print(f"    picks: {tot_new_pk}   hits: {tot_new_h}   misses: {tot_new_m}   "
          f"hit-rate: {new_rate:.2f}%   avg size/day: {tot_new_pk/len(rows):.1f}")
    delta = new_rate - old_rate
    print(f"  Δ hit-rate: {delta:+.2f} pp   "
          f"Δ volume: {tot_new_pk - tot_old_pk:+d} picks over {len(rows)} days")

    # CSV
    csv_path = "/tmp/top20_elite_backtest.csv"
    with open(csv_path, "w") as f:
        f.write("day,fixtures,old_count,old_hits,old_misses,old_unknown,old_rate,"
                "new_count,new_hits,new_misses,new_unknown,new_rate\n")
        for r in rows:
            f.write(f"{r['day']},{r['fixtures']},"
                    f"{r['old_count']},{r['old_hits']},{r['old_misses']},{r['old_unknown']},{r['old_rate']},"
                    f"{r['new_count']},{r['new_hits']},{r['new_misses']},{r['new_unknown']},{r['new_rate']}\n")
    print(f"  CSV: {csv_path}")
    print("── no bets placed, backtest only. ──")
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(run()))
