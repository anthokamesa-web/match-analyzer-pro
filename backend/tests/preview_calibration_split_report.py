"""Before/after inspector for the 2026-02 per-league_id calibration keying.

Reads db.quantum_market_calibration + db.market_calibration and reports
Over/Under 2.5 bucket statistics for the leagues the user flagged:

  - "Serie A" (Brazil vs Italy)
  - "Premier League" (3 countries — picks the top 3 by sample count)

Read-only.
"""
from __future__ import annotations

import asyncio
import os
import sys
from collections import defaultdict

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from motor.motor_asyncio import AsyncIOMotorClient


MARKET = "Over/Under 2.5"
TARGETS = [
    ("Serie A", 2),      # show top 2 countries
    ("Premier League", 3),
]


async def report(db, collection_name: str, label: str):
    coll = db[collection_name]
    print(f"\n========== {label}  ({collection_name}) ==========")

    # 1. Rows that still match by league_name only (legacy or merged shape)
    name_only_rows = defaultdict(list)
    async for r in coll.find({"market_type": MARKET}, {"_id": 0}):
        name_only_rows[r.get("league_name") or "?"].append(r)

    for league_name, top_n in TARGETS:
        print(f"\n-- {league_name!r} ({MARKET}) --")
        rows = name_only_rows.get(league_name, [])
        if not rows:
            print(f"   (no rows found under league_name={league_name!r})")
            continue

        # Group by league_id / country if we have those.
        by_key = defaultdict(list)
        has_league_id = any("league_id" in r and r.get("league_id") not in (None, "_GLOBAL_")
                            for r in rows)
        for r in rows:
            lid = r.get("league_id")
            country = r.get("country")
            if has_league_id and lid and lid != "_GLOBAL_":
                key = f"league_id={lid}  country={country!r}"
            else:
                key = f"name={league_name!r}  (country={country!r})"
            by_key[key].append(r)

        # Show summary per key, sorted by total samples descending.
        totals = []
        for key, group in by_key.items():
            samples = sum(int(r.get("samples") or 0) for r in group)
            hits    = sum(int(r.get("hits") or 0) for r in group)
            if samples == 0:
                continue
            hit_rate = hits / samples * 100
            raw_avg = sum((r.get("raw_avg_conf") or 0) * (r.get("samples") or 0) for r in group) / samples
            delta = hit_rate - raw_avg
            totals.append((samples, hits, hit_rate, raw_avg, delta, key, group))
        totals.sort(reverse=True)
        for samples, hits, hr, ra, d, key, group in totals[:top_n]:
            n_buckets = len(group)
            print(f"   [{key}]  buckets={n_buckets}  samples={samples}  hits={hits}  "
                  f"hit_rate={hr:.1f}%  raw_avg_conf={ra:.1f}%  delta_pp={d:+.1f}")

        # Grand total across ALL keys (what the old code collapsed into one row).
        all_samples = sum(int(r.get("samples") or 0) for r in rows)
        all_hits = sum(int(r.get("hits") or 0) for r in rows)
        if all_samples:
            print(f"   >> MERGED (old key-by-name total): samples={all_samples} "
                  f"hits={all_hits} hit_rate={all_hits/all_samples*100:.1f}%")


async def main():
    db = AsyncIOMotorClient(os.environ["MONGO_URL"])[os.environ["DB_NAME"]]
    import argparse
    p = argparse.ArgumentParser()
    p.add_argument("--label", default="snapshot")
    args = p.parse_args()
    print(f"\n{'=' * 68}\n  {args.label}\n{'=' * 68}")
    await report(db, "market_calibration", "Daily-Slip (Classic)")
    await report(db, "quantum_market_calibration", "Quantum")


if __name__ == "__main__":
    asyncio.get_event_loop().run_until_complete(main())
