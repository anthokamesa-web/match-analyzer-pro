"""Iter 209e — one-shot backlog backfill.

Before this script:  6,057 Classic + 3,760 Quantum + 45 AH + 36 GT picks stuck.
Strands the previous accuracy tracker's 48h-window / 5-day-kickoff bug.

After this script + the cron-job fixes:  the sliding windows are gone,
new settlements catch everything, and historical pending rows have been
re-checked + graded where the match data was in db.matches.

No new feature — bug fix + backfill.  Safe to re-run.
"""
import asyncio
import os
import sys
from datetime import datetime, timezone

sys.path.insert(0, "/app/backend")
from dotenv import load_dotenv
load_dotenv("/app/backend/.env")


async def main():
    from motor.motor_asyncio import AsyncIOMotorClient
    from accuracy_tracker import update_results_for_finished_matches
    from quantum_settle import settle_quantum_for_finished
    from markets_value_compiler import (
        settle_ah_slate_for_date,
        settle_goal_timing_slate_for_date,
    )
    from halftime_betslip_compiler import settle_halftime_betslip_for_date

    cli = AsyncIOMotorClient(os.environ["MONGO_URL"])
    db = cli[os.environ["DB_NAME"]]
    api_key = os.environ.get("RAPIDAPI_KEY") or os.environ.get("API_FOOTBALL_KEY")

    print("=" * 72)
    print(" Iter 209e — Settlement backlog backfill")
    print("=" * 72)

    # 1. Classic — sweep the backlog in 500-fixture batches until empty.
    print("\n[1/4] Classic settler — backlog sweep …")
    total_settled = 0
    for batch_no in range(1, 30):  # up to 30 batches = 15,000 fixtures
        result = await update_results_for_finished_matches(
            db, api_key, full_backlog=True,
        )
        processed = result.get("fixtures_processed") or 0
        settled_now = result.get("markets_settled_this_run") or 0
        total_settled += settled_now
        print(f"   batch {batch_no:>2}: processed={processed:>4}  "
              f"market_rows_settled={settled_now:>5}  "
              f"api_errors={result.get('api_errors', 0):>3}  "
              f"not_finished_yet={result.get('not_finished_yet', 0):>3}")
        if processed == 0:
            break
    print(f"   TOTAL CLASSIC MARKET ROWS SETTLED THIS RUN: {total_settled:,}")

    # 2. Quantum — same idea.
    print("\n[2/4] Quantum settler — backlog sweep …")
    q_total = 0
    for batch_no in range(1, 30):
        result = await settle_quantum_for_finished(db)
        processed = result.get("processed") or 0
        settled_now = result.get("total_markets") or 0
        q_total += settled_now
        print(f"   batch {batch_no:>2}: processed={processed:>4}  "
              f"market_rows_settled={settled_now:>5}  "
              f"skipped_no_match={result.get('skipped_no_match', 0):>3}  "
              f"skipped_no_score={result.get('skipped_no_score', 0):>3}")
        if processed == 0:
            break
    print(f"   TOTAL QUANTUM MARKET ROWS SETTLED THIS RUN: {q_total:,}")

    # 3. AH + Goal Timing slates — settle every date with pending picks.
    print("\n[3/4] AH + Goal Timing slates — settle all pending dates …")
    ah_dates = set()
    async for sd in db.ah_daily_slate.find(
        {"picks.outcome": "pending"}, {"_id": 0, "date": 1}
    ):
        if sd.get("date"):
            ah_dates.add(sd["date"])
    gt_dates = set()
    async for sd in db.goal_timing_daily_slate.find(
        {"picks.outcome": "pending"}, {"_id": 0, "date": 1}
    ):
        if sd.get("date"):
            gt_dates.add(sd["date"])
    print(f"   AH dates with pending picks: {len(ah_dates)} → {sorted(ah_dates)}")
    print(f"   GT dates with pending picks: {len(gt_dates)} → {sorted(gt_dates)}")
    for d in sorted(ah_dates):
        try:
            r = await settle_ah_slate_for_date(db, d)
            print(f"   AH[{d}]: settled={r.get('settled', 0)} pending={r.get('pending', 0)}")
        except Exception as e:
            print(f"   AH[{d}]: ERROR {e}")
    for d in sorted(gt_dates):
        try:
            r = await settle_goal_timing_slate_for_date(db, d)
            print(f"   GT[{d}]: settled={r.get('settled', 0)} pending={r.get('pending', 0)}")
        except Exception as e:
            print(f"   GT[{d}]: ERROR {e}")

    # 4. Halftime betslip — same.
    print("\n[4/4] Halftime betslip — settle all pending dates …")
    ht_dates = set()
    async for sd in db.halftime_betslip.find(
        {"picks.outcome": "pending"}, {"_id": 0, "date": 1}
    ):
        if sd.get("date"):
            ht_dates.add(sd["date"])
    print(f"   HT betslip dates with pending picks: {len(ht_dates)} → {sorted(ht_dates)}")
    for d in sorted(ht_dates):
        try:
            r = await settle_halftime_betslip_for_date(db, d)
            print(f"   HT[{d}]: {r}")
        except Exception as e:
            print(f"   HT[{d}]: ERROR {e}")

    # AFTER snapshot
    print("\n" + "=" * 72)
    print(" AFTER SNAPSHOT")
    print("=" * 72)
    print(f"prediction_results (Classic) docs:      "
          f"{await db.prediction_results.count_documents({}):,}")
    print(f"quantum_prediction_results docs:        "
          f"{await db.quantum_prediction_results.count_documents({}):,}")
    ah_p = 0; ah_g = 0
    async for sd in db.ah_daily_slate.find({}):
        for p in sd.get("picks", []) or []:
            if (p.get("outcome") or "pending") == "pending": ah_p += 1
            else: ah_g += 1
    gt_p = 0; gt_g = 0
    async for sd in db.goal_timing_daily_slate.find({}):
        for p in sd.get("picks", []) or []:
            if (p.get("outcome") or "pending") == "pending": gt_p += 1
            else: gt_g += 1
    print(f"AH slate:        pending={ah_p}  graded={ah_g}")
    print(f"GT slate:        pending={gt_p}  graded={gt_g}")

    cli.close()


if __name__ == "__main__":
    asyncio.run(main())
