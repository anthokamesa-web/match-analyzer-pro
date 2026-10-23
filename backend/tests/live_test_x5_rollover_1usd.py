"""Iter 248 — X5 Rollover (DC + HT) ONE-SHOT live test ($1 stake).

Authorized by the user ("Yes, run the tiny live test with $1 stake")
for a single real-money placement on Betway to verify the new
``x5_rollover_scheduler.run_x5_day()`` end-to-end.

Steps:
  1. Target user = admin@ndakubet.com (uid 401ad45c-786) — real
     Betway creds `danielnzo` linked, region betway.com/g/en-ca/.
  2. Seed / overwrite x5_rollover_config at $1 stake, kickoff lead
     30 min, band [2.00, 3.00], 2–5 legs. ``enabled=False`` so the
     background scheduler won't double-tick while we run this.
  3. Dry-run first: print the plan (subset sizes, stake, band).
  4. Live-run: ``run_x5_day(dry_run=False, trigger='live_test_1usd')``.
  5. Print the envelope + the final day doc.

Nothing in this script edits parlay_engine.py or betway_automation.py.
"""
from __future__ import annotations

import asyncio
import json
import os
import sys
import time
import traceback
from pathlib import Path

HERE = Path(__file__).resolve().parent
BACKEND = HERE.parent
if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))

from motor.motor_asyncio import AsyncIOMotorClient  # noqa: E402
from dotenv import load_dotenv  # noqa: E402

load_dotenv(BACKEND / ".env")

from x5_rollover_scheduler import run_x5_day  # noqa: E402
from x5_rollover_engine import today_utc_str  # noqa: E402


TARGET_EMAIL = "admin@ndakubet.com"
STAKE = 1.0
MAX_STAKE = 5.0


def dump(label: str, obj) -> None:
    try:
        print(f"\n── {label} ──")
        print(json.dumps(obj, indent=2, default=str))
    except Exception:
        print(f"\n── {label} (repr) ──")
        print(repr(obj))


async def main() -> int:
    mongo_url = os.environ.get("MONGO_URL")
    db_name = os.environ.get("DB_NAME")
    if not mongo_url or not db_name:
        print("[FAIL] MONGO_URL/DB_NAME missing")
        return 2
    client = AsyncIOMotorClient(mongo_url)
    db = client[db_name]

    user = await db.users.find_one({"email": TARGET_EMAIL})
    if not user:
        print(f"[FAIL] user {TARGET_EMAIL} not found")
        return 2
    user_id = user.get("id") or user.get("user_id")
    print(f"[info] target user_id={user_id} email={user.get('email')}")

    bw = await db.betway_accounts.find_one({"user_id": user_id})
    if not bw:
        print("[FAIL] no betway_accounts doc for this user")
        return 2
    print(f"[info] betway_url={bw.get('betway_url')}")

    # Seed x5 config @ $1 stake. enabled=False → background scheduler
    # won't fire us; we invoke run_x5_day() directly.
    await db.x5_rollover_config.update_one(
        {"user_id": user_id},
        {"$set": {
            "user_id": user_id,
            "enabled": False,
            "starting_stake": STAKE,
            "max_stake": MAX_STAKE,
            "current_stake": STAKE,
            "kickoff_lead_min": 30,
            "min_combined_odds": 2.0,
            "max_combined_odds": 3.0,
            "max_legs": 5,
            "min_legs": 2,
        }},
        upsert=True,
    )
    cfg = await db.x5_rollover_config.find_one({"user_id": user_id}, {"_id": 0})
    dump("seeded x5 config", cfg)

    # Ensure there is no leftover active cycle so stake isn't carried
    # over from an older playground run.  Keep the row for history —
    # just mark it ended so a fresh cycle starts @ $1.
    await db.x5_rollover_cycles.update_many(
        {"user_id": user_id, "status": "active"},
        {"$set": {"status": "ended", "ended_at": "live_test_reset",
                  "ended_reason": "live_test_1usd fresh start"}},
    )
    # Also clear any planning/placing day doc for today so the idempotency
    # guard doesn't block us from a fresh placement attempt.
    today = today_utc_str()
    bust = await db.x5_rollover_days.delete_many(
        {"user_id": user_id, "date": today,
         "state": {"$in": ["planning", "placing"]}}
    )
    if bust.deleted_count:
        print(f"[info] cleared {bust.deleted_count} stale planning/placing day doc(s)")

    # ── Dry-run first ──
    t0 = time.time()
    env_dry = await run_x5_day(db, user_id, trigger="live_test_dry", dry_run=True)
    dump(f"DRY-RUN envelope ({int((time.time()-t0)*1000)} ms)", env_dry)

    stage = env_dry.get("stage")
    if stage not in ("dry_run_plan",):
        print(f"\n[STOP] dry-run returned stage={stage!r}. Nothing to place.")
        print(f"       message: {env_dry.get('message')}")
        client.close()
        return 0

    # ── Live-run — ONE SHOT, $1 stake ──
    # Flip enabled=True ONLY for this one invocation (the live path
    # short-circuits with stage='disabled' otherwise). Pre-populate the
    # scheduler's _LAST_TICK_DAY cache so the background loop doesn't
    # race us for a second tick today.
    import x5_rollover_scheduler as _sch
    _sch._LAST_TICK_DAY[user_id] = today
    await db.x5_rollover_config.update_one(
        {"user_id": user_id}, {"$set": {"enabled": True}}
    )
    try:
        print("\n>>> Proceeding to LIVE placement ($1). Playwright will open "
              "a browser session via Browserless CDP and try subsets biggest→smallest.")
        t1 = time.time()
        env_live = await run_x5_day(db, user_id, trigger="live_test_1usd", dry_run=False)
        dump(f"LIVE envelope ({int((time.time()-t1)*1000)} ms)", env_live)
    finally:
        await db.x5_rollover_config.update_one(
            {"user_id": user_id}, {"$set": {"enabled": False}}
        )

    # Re-read the day doc from the DB — it may have been updated by the
    # settler between the envelope and now.
    day = await db.x5_rollover_days.find_one(
        {"user_id": user_id, "date": today}, {"_id": 0}
    )
    dump("Final x5_rollover_days doc", day)

    # One last safety print of the cycle + config so we see current_stake
    # value the UI will show on the next refresh.
    cycle = await db.x5_rollover_cycles.find_one(
        {"user_id": user_id, "status": "active"}, {"_id": 0}
    )
    cfg_after = await db.x5_rollover_config.find_one(
        {"user_id": user_id}, {"_id": 0}
    )
    dump("Active cycle after test", cycle)
    dump("Config after test", cfg_after)

    client.close()
    return 0 if env_live.get("stage") in ("placed", "skipped") else 1


if __name__ == "__main__":
    try:
        sys.exit(asyncio.run(main()))
    except KeyboardInterrupt:
        print("\n[abort] interrupted")
        sys.exit(130)
    except Exception:
        traceback.print_exc()
        sys.exit(2)
