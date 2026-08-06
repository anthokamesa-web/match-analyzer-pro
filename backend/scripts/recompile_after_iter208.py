"""Iter 208b — One-shot recompilation script.

Purges every UNSETTLED, future-dated prediction generated under the
fabrication-prone code paths (iter ≤207a) and triggers fresh compiles
using the new no-fabrication engine (iter 207 + 207b + 208).

Run via:
    python3 /app/backend/scripts/recompile_after_iter208.py
"""
import asyncio
import os
import sys
from datetime import datetime, timedelta, timezone

# Make /app/backend importable as the script may be invoked from anywhere.
sys.path.insert(0, "/app/backend")

from motor.motor_asyncio import AsyncIOMotorClient   # noqa: E402
from dotenv import load_dotenv                       # noqa: E402

load_dotenv("/app/backend/.env")


async def main():
    cli = AsyncIOMotorClient(os.environ["MONGO_URL"])
    db = cli[os.environ["DB_NAME"]]

    now_iso = datetime.now(timezone.utc).isoformat()
    today_str = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    tomorrow_str = (
        datetime.now(timezone.utc) + timedelta(days=1)
    ).strftime("%Y-%m-%d")

    # ── 1. Purge stale daily slates ─────────────────────────────────────
    print("\n=== 1. Purging UNSETTLED future-dated daily slates ===")
    slate_q = {
        "$or": [{"settled": {"$ne": True}}, {"settled": {"$exists": False}}],
        "date": {"$gte": today_str},
    }
    for col in [
        "compiled_predictions",
        "daily_slips",
        "daily_double_slip",
        "halftime_betslip_daily",
        "ah_daily_slate",
        "goal_timing_daily_slate",
    ]:
        res = await db[col].delete_many(slate_q)
        print(f"  {col}: deleted {res.deleted_count}")

    # ── 2. Purge match-level predictions for future kickoffs ──────────
    print("\n=== 2. Purging future-kickoff match-level predictions ===")
    for col in ["predictions", "quantum_predictions", "halftime_predictions"]:
        res = await db[col].delete_many({"generated_at": {"$gte": today_str}})
        print(f"  {col}: deleted {res.deleted_count}")

    # ── 3. Recompile today + tomorrow slates ──────────────────────────
    print("\n=== 3. Triggering fresh compiles ===")
    try:
        from markets_value_compiler import (
            compile_ah_daily, compile_goal_timing_daily,
        )
        for date_str in [today_str, tomorrow_str]:
            out_ah = await compile_ah_daily(db, date_str=date_str)
            print(f"  AH slate {date_str}: {out_ah.get('n_picks', 0)} picks")
            out_gt = await compile_goal_timing_daily(db, date_str=date_str)
            print(f"  GT slate {date_str}: {out_gt.get('n_picks', 0)} picks")
    except Exception as e:
        print(f"  AH/GT recompile failed: {e}")

    try:
        from halftime_betslip_compiler import compile_halftime_betslip
        out_ht = await compile_halftime_betslip(db)
        print(f"  HT betslip: {out_ht.get('n_picks', 0)} picks")
    except Exception as e:
        print(f"  HT betslip recompile failed: {e}")

    try:
        from double_chance_compiler import compile_double_chance_betslip
        out_dc = await compile_double_chance_betslip(db)
        print(f"  Double-chance: {out_dc.get('legs_count', out_dc.get('n_picks', 0))} legs")
    except Exception as e:
        print(f"  Double-chance recompile failed: {e}")

    print(f"\nDone at {now_iso}")


if __name__ == "__main__":
    asyncio.run(main())
