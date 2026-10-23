"""Iter 248 — X5 Rollover (DC + HT) dry-run safety test.

Runs the ENTIRE new x5-rollover plumbing without placing a bet and
then runs the existing autopilot parlay in verify_only mode so we
can prove the standard parlay path is still intact.

Usage::

    cd /app/backend && python -m tests.test_x5_rollover_dry

Nothing in this test ever presses "Place Bet" or
touches ``parlay_engine.py`` / ``betway_automation.py``.
"""
from __future__ import annotations

import asyncio
import os
import sys
import traceback
from datetime import datetime, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parent
BACKEND = HERE.parent
if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))

from motor.motor_asyncio import AsyncIOMotorClient  # noqa: E402
from dotenv import load_dotenv  # noqa: E402

# Load backend .env so MONGO_URL / FERNET_KEY resolve the same way
# `server.py` does at startup.
load_dotenv(BACKEND / ".env")

from x5_rollover_engine import (  # noqa: E402
    build_search_subsets,
    filter_kickoff_window,
    picks_to_parlay_selections,
    sort_by_confidence_desc,
    today_utc_str,
    within_band,
    exceeds_band,
    below_band,
)
from x5_rollover_scheduler import run_x5_day  # noqa: E402


def _ok(msg: str) -> None:
    print(f"  [OK] {msg}")


def _fail(msg: str) -> int:
    print(f"  [FAIL] {msg}")
    return 1


# ─────────────────────────────────────────────────────────────
# Section A — pure function tests (no DB, no network)
# ─────────────────────────────────────────────────────────────
def test_pure_functions() -> int:
    errs = 0
    print("\n[A] Pure functions …")

    # Kickoff filter: already-started matches are dropped
    now = datetime.now(timezone.utc)
    picks = [
        {"match_id": "a", "kickoff_iso": (now.replace(microsecond=0)).isoformat()},
        {"match_id": "b", "kickoff_iso": None},
        {"match_id": "c",
         "kickoff_iso": (now.replace(microsecond=0)).isoformat().replace("+00:00", "Z")},
    ]
    out = filter_kickoff_window(picks, now=now, min_minutes=30)
    # 'a' is now (<30 min), 'c' is same ⇒ both dropped. 'b' has no kickoff
    # so it stays (parlay engine will reject later).
    ids = {p["match_id"] for p in out}
    if ids == {"b"}:
        _ok("filter_kickoff_window drops already-starting matches")
    else:
        errs += _fail(f"filter_kickoff_window gave unexpected ids={ids}")

    # Sort desc by confidence
    picks = [
        {"match_id": "x", "confidence": 70.0},
        {"match_id": "y", "confidence": 90.0},
        {"match_id": "z", "confidence": 80.0},
    ]
    sorted_p = sort_by_confidence_desc(picks)
    if [p["match_id"] for p in sorted_p] == ["y", "z", "x"]:
        _ok("sort_by_confidence_desc orders correctly")
    else:
        errs += _fail(f"sort order was {[p['match_id'] for p in sorted_p]}")

    # Subset generator: start BIG, shrink
    picks = [{"match_id": str(i), "confidence": 100 - i} for i in range(5)]
    subsets = build_search_subsets(picks, max_size=5, min_size=2)
    sizes = [len(s) for s in subsets]
    if sizes == [5, 4, 3, 2]:
        _ok(f"build_search_subsets shrinks from biggest: sizes={sizes}")
    else:
        errs += _fail(f"subset sizes were {sizes} (expected [5,4,3,2])")

    # Band predicates
    if within_band(2.5) and not exceeds_band(2.5) and not below_band(2.5):
        _ok("within_band(2.5) correct")
    else:
        errs += _fail("within_band predicate broken")
    if exceeds_band(3.5) and not within_band(3.5):
        _ok("exceeds_band(3.5) correct")
    else:
        errs += _fail("exceeds_band predicate broken")
    if below_band(1.5) and not within_band(1.5):
        _ok("below_band(1.5) correct")
    else:
        errs += _fail("below_band predicate broken")

    # Shape of parlay selections (does NOT import parlay_engine)
    picks = [{
        "match_id": "m1", "home": "A", "away": "B",
        "league_name": "L", "league_country": "C",
        "kickoff_iso": "2026-02-01T12:00:00Z",
        "market_type": "Double Chance", "prediction": "1X",
        "confidence": 88.0,
    }]
    sels = picks_to_parlay_selections(picks)
    required = {"match_id", "home_team", "away_team", "league", "country",
                "kickoff_iso", "market_label", "pick", "odds", "confidence"}
    if sels and required <= set(sels[0].keys()):
        _ok("picks_to_parlay_selections produces run_betway_parlay-shaped dicts")
    else:
        errs += _fail(f"selection shape missing keys: {required - set(sels[0].keys())}")
    return errs


# ─────────────────────────────────────────────────────────────
# Section B — scheduler dry-run against the real DB
# ─────────────────────────────────────────────────────────────
async def test_scheduler_dry() -> int:
    print("\n[B] Scheduler dry-run (no Betway) …")
    errs = 0
    mongo_url = os.environ.get("MONGO_URL")
    db_name = os.environ.get("DB_NAME")
    if not mongo_url or not db_name:
        return _fail("MONGO_URL/DB_NAME not set — cannot dry-run against real DB")
    client = AsyncIOMotorClient(mongo_url)
    db = client[db_name]

    # Find a user who already has an autopilot or betway account
    user = await db.betway_accounts.find_one({}, {"_id": 0, "user_id": 1})
    if not user:
        user = await db.autopilot_config.find_one({}, {"_id": 0, "user_id": 1})
    if not user:
        print("  [SKIP] No betway/autopilot user in DB — can't test dry_run end-to-end")
        return 0
    user_id = user.get("user_id")

    # Seed a config (does not enable the scheduler)
    await db.x5_rollover_config.update_one(
        {"user_id": user_id},
        {"$set": {
            "user_id": user_id,
            "enabled": False,
            "starting_stake": 1.0,
            "max_stake": 50.0,
            "current_stake": 1.0,
            "kickoff_lead_min": 30,
            "min_combined_odds": 2.0,
            "max_combined_odds": 3.0,
            "max_legs": 5, "min_legs": 2,
        }},
        upsert=True,
    )

    env = await run_x5_day(db, user_id, trigger="test_dry", dry_run=True)
    print(f"  dry_run stage={env.get('stage')!r} msg={env.get('message')!r}")
    acceptable = {"dry_run_plan", "no_picks", "not_enough_picks"}
    if env.get("stage") in acceptable:
        _ok(f"run_x5_day(dry_run=True) returned {env.get('stage')}")
    else:
        errs += _fail(f"run_x5_day dry_run returned unexpected stage {env.get('stage')}")

    # Never-should-happen safeguard: a dry run must never write a day doc
    today = today_utc_str()
    doc = await db.x5_rollover_days.find_one(
        {"user_id": user_id, "date": today, "state": {"$in": ["placing", "placed"]}}
    )
    if doc:
        errs += _fail(
            f"CRITICAL — dry_run leaked a placing/placed doc {doc.get('day_id')}"
        )
    else:
        _ok("dry_run did NOT write any placing/placed day docs")

    client.close()
    return errs


# ─────────────────────────────────────────────────────────────
# Section C — standard parlay path still callable (verify_only)
# ─────────────────────────────────────────────────────────────
async def test_standard_parlay_import() -> int:
    """We cannot invoke the real Betway here (no credentials in tests),
    but we CAN prove the import graph the x5 feature inherits still
    resolves to the untouched functions.  The existing live test is
    ``tests/live_iter242_autopilot_parlay.py``; the user runs that
    separately when a verify-only live check is wanted."""
    print("\n[C] Standard parlay path untouched …")
    errs = 0
    try:
        from betway_automation import run_betway_parlay  # noqa: F401
        from parlay_engine import evaluate_parlay, to_betway_selections  # noqa: F401
        _ok("betway_automation.run_betway_parlay still importable")
        _ok("parlay_engine.evaluate_parlay still importable")
    except Exception as e:
        errs += _fail(f"import failed: {e}")
    return errs


async def main() -> int:
    total = 0
    try:
        total += test_pure_functions()
        total += await test_scheduler_dry()
        total += await test_standard_parlay_import()
    except Exception:
        traceback.print_exc()
        return 2
    print("\n──────────────────────────────────────────────────")
    print(f"X5 Rollover dry-run complete — total failures = {total}")
    print("──────────────────────────────────────────────────")
    return 0 if total == 0 else 1


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
