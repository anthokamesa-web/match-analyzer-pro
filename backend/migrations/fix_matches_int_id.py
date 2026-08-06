"""
Iter 145ay/az — Migration: coerce `db.matches.id` from int → str.

Background
----------
Earlier the HT-betslip and Daily-Double settle paths upserted backfilled
fixtures with `"id": int(fid)` instead of a UUID string.  `FixtureDTO`
expects `match_id: str` so any of those rows landed in a day's slate
caused `/api/schedule/day` to 500.

The code paths are now fixed (id is always a string going forward).
This migration repairs ANY historical rows that still have an int id.

Idempotent — rows whose `id` is already a string are skipped.

Run modes
---------
* **Automatic** (Iter 145az) — called as a background task from
  FastAPI startup via `_bg(run_migration(db), "fix_matches_int_id")`
  in `server.py`.  Uses the app's existing motor client → repairs
  whatever DB the app is currently pointing at, including production.

* **Manual one-shot** — `python migrations/fix_matches_int_id.py`.
  Reads `MONGO_URL` / `DB_NAME` from the environment (not from a
  hardcoded .env path), so it can be invoked safely against any
  environment (preview, staging, prod) provided those env vars are
  set in the caller's shell.

The two run modes converge on the same `repair_matches_int_id(db)`
function so behaviour stays identical.
"""
from __future__ import annotations

import asyncio
import logging
import os
import sys
from typing import Dict

logger = logging.getLogger(__name__)


async def repair_matches_int_id(db, verbose: bool = False) -> Dict[str, int]:
    """Stringify every `db.matches.id` that is currently an int.

    Returns `{scanned, fixed, failed}`.  Idempotent.
    """
    scanned = 0
    int_rows = []
    cursor = db.matches.find({}, {"_id": 0, "id": 1, "fixture_id": 1})
    async for m in cursor:
        scanned += 1
        if isinstance(m.get("id"), int):
            int_rows.append({"id": m["id"], "fixture_id": m.get("fixture_id")})

    if verbose:
        print(f"Scanned {scanned} match documents.")
        print(f"Found {len(int_rows)} with integer `id`.")

    if not int_rows:
        logger.info(
            "[migration:fix_matches_int_id] scanned=%d nothing-to-fix", scanned
        )
        return {"scanned": scanned, "fixed": 0, "failed": 0}

    fixed = 0
    failed = 0
    for row in int_rows:
        old_id = row["id"]
        new_id = str(old_id)
        try:
            # Match by fixture_id + the corrupt int id, so we never
            # accidentally touch a row whose id is already a string.
            res = await db.matches.update_one(
                {"fixture_id": row["fixture_id"], "id": old_id},
                {"$set": {"id": new_id}},
            )
            if res.modified_count == 1:
                fixed += 1
                if verbose:
                    print(f"  fixed fixture_id={row['fixture_id']}: {old_id!r} -> {new_id!r}")
            else:
                failed += 1
                if verbose:
                    print(f"  no-op fixture_id={row['fixture_id']}: matched={res.matched_count}")
        except Exception as e:
            failed += 1
            logger.warning(
                "[migration:fix_matches_int_id] fixture_id=%s ERROR: %s",
                row["fixture_id"], e,
            )
            if verbose:
                print(f"  ERROR fixture_id={row['fixture_id']}: {e}")

    logger.info(
        "[migration:fix_matches_int_id] scanned=%d fixed=%d failed=%d",
        scanned, fixed, failed,
    )
    if verbose:
        print()
        print("=" * 60)
        print(f"Summary: scanned={scanned} fixed={fixed} failed={failed}")
        print("=" * 60)
    return {"scanned": scanned, "fixed": fixed, "failed": failed}


def _db_from_env():
    """Build a fresh motor db handle from process env (no .env file).

    Used only by the manual CLI entry point.  The automatic startup
    path reuses the FastAPI app's already-initialised db handle.
    """
    from motor.motor_asyncio import AsyncIOMotorClient

    mongo_url = os.environ.get("MONGO_URL")
    db_name = os.environ.get("DB_NAME")
    if not mongo_url or not db_name:
        print(
            "ERROR: MONGO_URL / DB_NAME must be set in the environment.",
            file=sys.stderr,
        )
        sys.exit(1)
    client = AsyncIOMotorClient(mongo_url)
    return client[db_name]


async def _cli_main() -> int:
    db = _db_from_env()
    result = await repair_matches_int_id(db, verbose=True)
    return 0 if result["failed"] == 0 else 1


if __name__ == "__main__":
    sys.exit(asyncio.run(_cli_main()))
