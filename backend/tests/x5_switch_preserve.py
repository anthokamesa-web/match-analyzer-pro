"""One-shot verification that X5 Rollover now preserves the Auto-bet
master switch (`auto_bet_config.enabled`) across an attempt.

Flow:
  * Reads the user's current `auto_bet_config.enabled`.
  * Sets it explicitly to a known value (parametrised: on=True by
    default so Daily Autopilot's intended state is "on").
  * Monkey-patches `betway_automation.run_betway_parlay` so NOTHING
    reaches Playwright / Betway — the stub returns a failure envelope.
  * Invokes `run_x5_day` on the real path (dry_run=False) with a
    stake-safe stub so the save/restore code path actually runs.
  * Reads `auto_bet_config.enabled` again.
  * Repeats with the switch pre-set to False.
  * Reports before/after for each case.

Places NO bets. Does NOT contact Betway.
"""
from __future__ import annotations

import asyncio
import os
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
BACKEND = HERE.parent
if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))

from dotenv import load_dotenv  # noqa: E402
load_dotenv(BACKEND / ".env")

from motor.motor_asyncio import AsyncIOMotorClient  # noqa: E402

USER_ID = "24d159c5-23f0-4b77-bab6-e960d5074959"
DATE = "2026-10-24"


async def _read_enabled(db) -> bool:
    doc = await db.auto_bet_config.find_one(
        {"user_id": USER_ID}, {"_id": 0, "enabled": 1}
    )
    return bool((doc or {}).get("enabled"))


async def _set_enabled(db, value: bool) -> None:
    await db.auto_bet_config.update_one(
        {"user_id": USER_ID},
        {"$set": {"enabled": value}},
        upsert=True,
    )


async def _run_case(db, pre_value: bool) -> None:
    import betway_automation
    import x5_rollover_scheduler as sch

    await _set_enabled(db, pre_value)
    before = await _read_enabled(db)
    print(f"\n── case: auto_bet.enabled BEFORE  = {before}  "
          f"(pre-set to {pre_value})")

    # Stub Playwright — no network, returns a failure envelope so the
    # scheduler's attempt loop breaks out cleanly and the finally
    # restores the switch.
    _real = betway_automation.run_betway_parlay

    async def _stub(**kwargs):
        return {
            "success": False,
            "stage": "slip_verify_failed",
            "message": "stubbed for ticket #288530 switch-preservation test",
        }

    betway_automation.run_betway_parlay = _stub
    try:
        env = await sch.run_x5_day(
            db, USER_ID, trigger="switch_preservation_test",
            dry_run=False, date_str=DATE,
        )
    finally:
        betway_automation.run_betway_parlay = _real

    after = await _read_enabled(db)
    print(f"   run_x5_day stage = {env.get('stage')!r}")
    print(f"── case: auto_bet.enabled AFTER   = {after}")
    status = "PASS" if before == after else "FAIL"
    print(f"── {status}: switch preserved" if before == after
          else f"── {status}: switch was changed from {before} to {after}")


async def run() -> int:
    client = AsyncIOMotorClient(os.environ["MONGO_URL"])
    db = client[os.environ["DB_NAME"]]
    print("=" * 70)
    print("X5 Rollover — Auto-bet master switch preservation (ticket #288530)")
    print(f"user={USER_ID[:12]}…  date={DATE}")
    print("=" * 70)

    orig_enabled = await _read_enabled(db)
    print(f"original auto_bet.enabled = {orig_enabled}")

    # Enable the X5 Rollover config itself so run_x5_day goes past the
    # "disabled" short-circuit and actually reaches the switch-touching
    # block.  We restore its state at the end.
    x5_cfg = await db.x5_rollover_config.find_one({"user_id": USER_ID}, {"_id": 0, "enabled": 1})
    x5_prev_enabled = bool((x5_cfg or {}).get("enabled"))
    await db.x5_rollover_config.update_one(
        {"user_id": USER_ID}, {"$set": {"enabled": True}}, upsert=True,
    )
    try:
        # Case A — switch ON (the user's bug: Daily Autopilot gets stopped)
        await _run_case(db, pre_value=True)
        # Case B — switch OFF (control: must stay OFF)
        await _run_case(db, pre_value=False)
    finally:
        # Restore X5 Rollover config state.
        await db.x5_rollover_config.update_one(
            {"user_id": USER_ID}, {"$set": {"enabled": x5_prev_enabled}},
        )

    # Restore whatever we found originally.
    await _set_enabled(db, orig_enabled)
    final = await _read_enabled(db)
    print("")
    print(f"restored auto_bet.enabled to original value: {final}")
    print(f"restored x5_rollover.enabled to original value: {x5_prev_enabled}")
    print("── done, no bets placed. STOP. ──")
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(run()))
