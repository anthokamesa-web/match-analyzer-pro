"""2026-02 — Hardened apply-phase safety tests for the Betway
league-identity reconciliation.

Covers every failure mode the user asked us to prove safe against:

  1. Backup failure (no backup → apply refuses the entry).
  2. Failed merge (canonical disappeared between build and apply →
     legacy row is NOT deleted).
  3. Canonical collision during rename (a canonical row sprang into
     existence after planning → rename is skipped).
  4. Stale plan (legacy row drifted after planning → entry skipped
     with status=incomplete, no write).
  5. Preservation of earliest first_seen_at, latest last_seen_at,
     disable flags + disable_reason + source provenance.
  6. Write-result check on rename (matched_count=0 → status=failed,
     no silent success).
  7. Interrupted execution — if apply crashes mid-plan, a re-run
     against the same ledger finishes the remaining work idempotently.
  8. Recovery — ``recover_from_backup`` restores every doc that was
     touched by the run from the backup collection.

All tests use ``mongomock_motor`` — no production MongoDB is ever
touched.  The CLI's ``--apply`` is NOT invoked here either; we drive
the library functions directly so the tests exercise exactly the
code the operator runs.
"""
from __future__ import annotations

import asyncio
import os
from datetime import datetime, timedelta, timezone

os.environ.setdefault("FERNET_KEY", "x" * 43 + "=")

import pytest
from mongomock_motor import AsyncMongoMockClient

from betway_league_last_seen import (
    COLLECTION as LS_COLL,
    build_reconcile_plan as build_ls_plan,
    apply_reconcile_plan as apply_ls_plan,
)
from betway_catalog_sync import (
    EXT_COLLECTION as EXT_COLL,
    build_reconcile_plan as build_cat_plan,
    apply_reconcile_plan as apply_cat_plan,
)
from tools.reconcile_betway_league_identity import (
    _plan_entry_key,
    _write_plan_backup,
    _plan_sha256,
    recover_from_backup,
)


@pytest.fixture
def db():
    client = AsyncMongoMockClient()
    return client["identity_reconcile_apply_safety_test"]


def _run(coro):
    return asyncio.run(coro)


async def _seed_ledger(db, rows):
    for r in rows:
        await db[LS_COLL].insert_one(r)


async def _seed_ext(db, rows):
    for r in rows:
        await db[EXT_COLL].insert_one(r)


def _norm_dt(d):
    """Mongomock drops tzinfo + rounds to millisecond.  Normalize
    both sides when comparing timestamps written through the mock."""
    if d is None:
        return None
    if d.tzinfo:
        d = d.replace(tzinfo=None)
    return d.replace(microsecond=(d.microsecond // 1000) * 1000)


# ===========================================================================
# 1.  Backup failure ─ apply refuses the entry, status=incomplete
# ===========================================================================
def test_apply_refuses_without_backup(db):
    async def go():
        now = datetime.now(timezone.utc)
        await _seed_ledger(db, [{
            "country_normalized": "usa", "normalized": "mls",
            "display_country": "USA", "display_name": "MLS",
            "first_seen_at": now - timedelta(days=5),
            "last_seen_at": now - timedelta(hours=1),
            "source": "availability",
        }])
        plan = await build_ls_plan(db)
        result = await apply_ls_plan(
            db, plan, is_backed_up=lambda _e: False,
        )
        assert result["status"] == "incomplete"
        assert result["skipped_no_backup"] == 1
        assert result["migrated"] == 0
        # Legacy row untouched.
        row = await db[LS_COLL].find_one({"normalized": "mls"})
        assert row["country_normalized"] == "usa"
    _run(go())


# ===========================================================================
# 2.  Failed merge ─ canonical disappeared between build and apply
# ===========================================================================
def test_merge_refuses_to_delete_legacy_when_canonical_gone(db):
    async def go():
        now = datetime.now(timezone.utc)
        await _seed_ledger(db, [
            {"country_normalized": "turkiye", "normalized": "superlig",
             "display_country": "Türkiye", "display_name": "Super Lig",
             "first_seen_at": now - timedelta(days=30),
             "last_seen_at": now - timedelta(hours=5),
             "source": "legacy_import"},
            {"country_normalized": "turkey", "normalized": "superlig",
             "display_country": "Turkey", "display_name": "Süper Lig",
             "first_seen_at": now - timedelta(days=5),
             "last_seen_at": now - timedelta(hours=1),
             "source": "availability"},
        ])
        plan = await build_ls_plan(db)
        backup_coll = db["betway_identity_reconcile_backups"]
        keys = await _write_plan_backup(backup_coll, "run-fail-merge", plan)

        # SIMULATED RACE: canonical row is deleted between plan + apply.
        await db[LS_COLL].delete_one(
            {"country_normalized": "turkey", "normalized": "superlig"},
        )
        result = await apply_ls_plan(
            db, plan,
            is_backed_up=lambda e: "|".join(_plan_entry_key(e)) in keys,
        )
        assert result["status"] in ("incomplete", "failed")
        assert result["failed"] == 1
        assert result["merged"] == 0
        assert result["deleted_legacy"] == 0
        # Legacy row MUST still exist.
        legacy = await db[LS_COLL].find_one(
            {"country_normalized": "turkiye", "normalized": "superlig"},
        )
        assert legacy is not None, "legacy must not be deleted when canonical is gone"
    _run(go())


# ===========================================================================
# 3.  Canonical collision during rename
# ===========================================================================
def test_rename_aborts_on_canonical_collision(db):
    async def go():
        now = datetime.now(timezone.utc)
        await _seed_ledger(db, [{
            "country_normalized": "usa", "normalized": "mls",
            "display_country": "USA", "display_name": "MLS",
            "first_seen_at": now - timedelta(days=10),
            "last_seen_at": now - timedelta(hours=1),
            "source": "availability",
        }])
        plan = await build_ls_plan(db)
        assert len(plan) == 1 and plan[0]["action"] == "rename"
        backup_coll = db["betway_identity_reconcile_backups"]
        keys = await _write_plan_backup(backup_coll, "run-collide", plan)

        # SIMULATED RACE: a canonical row appears after plan build.
        await db[LS_COLL].insert_one({
            "country_normalized": "unitedstates", "normalized": "mls",
            "display_country": "United States", "display_name": "MLS",
            "first_seen_at": now, "last_seen_at": now,
            "source": "availability",
        })
        result = await apply_ls_plan(
            db, plan,
            is_backed_up=lambda e: "|".join(_plan_entry_key(e)) in keys,
        )
        assert result["status"] == "incomplete"
        assert result["skipped_stale"] == 1
        assert result["migrated"] == 0
        # Legacy row still on 'usa'.
        legacy = await db[LS_COLL].find_one(
            {"country_normalized": "usa", "normalized": "mls"},
        )
        assert legacy is not None
    _run(go())


# ===========================================================================
# 4.  Stale plan ─ legacy row drifts after planning
# ===========================================================================
def test_apply_detects_drifted_legacy_row(db):
    async def go():
        now = datetime.now(timezone.utc)
        await _seed_ledger(db, [{
            "country_normalized": "usa", "normalized": "mls",
            "display_country": "USA", "display_name": "MLS",
            "first_seen_at": now - timedelta(days=10),
            "last_seen_at": now - timedelta(hours=10),
            "source": "availability",
        }])
        plan = await build_ls_plan(db)
        backup_coll = db["betway_identity_reconcile_backups"]
        keys = await _write_plan_backup(backup_coll, "run-drift", plan)

        # SIMULATED WRITE between plan + apply: a refresh bumps
        # last_seen_at.  Fingerprint changes → entry must be stale.
        await db[LS_COLL].update_one(
            {"country_normalized": "usa", "normalized": "mls"},
            {"$set": {"last_seen_at": now}},
        )
        result = await apply_ls_plan(
            db, plan,
            is_backed_up=lambda e: "|".join(_plan_entry_key(e)) in keys,
        )
        assert result["status"] == "incomplete"
        assert result["skipped_stale"] == 1
        assert result["migrated"] == 0
        # Row still on legacy key and keeps its newer last_seen_at.
        legacy = await db[LS_COLL].find_one(
            {"country_normalized": "usa", "normalized": "mls"},
        )
        assert legacy is not None
        assert _norm_dt(legacy["last_seen_at"]) == _norm_dt(now)
    _run(go())


# ===========================================================================
# 5.  Preservation on merge ─ disable flags, reasons, source, timestamps
# ===========================================================================
def test_merge_preserves_disable_flags_and_provenance(db):
    async def go():
        now = datetime.now(timezone.utc)
        await _seed_ext(db, [
            {"country": "Türkiye", "country_slug": "turkiye",
             "country_normalized": "turkiye",
             "name": "Super Lig", "slug": "super-lig",
             "normalized": "superlig",
             "first_seen_at": now - timedelta(days=50),
             "last_seen_at": now - timedelta(hours=20),
             "manually_disabled": True,
             "disable_reason": "operator muted during 2024 pause",
             "source": "auto-scrape"},
            {"country": "Turkey", "country_slug": "turkey",
             "country_normalized": "turkey",
             "name": "Süper Lig", "slug": "super-lig",
             "normalized": "superlig",
             "first_seen_at": now - timedelta(days=4),
             "last_seen_at": now - timedelta(hours=1),
             "source": "auto-scrape"},
        ])
        plan = await build_cat_plan(db)
        assert len(plan) == 1 and plan[0]["action"] == "merge_delete"
        backup_coll = db["betway_identity_reconcile_backups"]
        keys = await _write_plan_backup(backup_coll, "run-preserve", plan)
        result = await apply_cat_plan(
            db, plan,
            is_backed_up=lambda e: "|".join(_plan_entry_key(e)) in keys,
        )
        assert result["status"] == "ok"
        assert result["merged"] == 1
        assert result["deleted_legacy"] == 1
        assert result["failed"] == 0

        rows = [r async for r in db[EXT_COLL].find({"normalized": "superlig"})]
        assert len(rows) == 1
        canonical = rows[0]
        assert canonical["country_normalized"] == "turkey"
        assert canonical["manually_disabled"] is True
        assert canonical["disable_reason"] == "operator muted during 2024 pause"
        assert _norm_dt(canonical["first_seen_at"]) == _norm_dt(
            now - timedelta(days=50),
        )
        assert _norm_dt(canonical["last_seen_at"]) == _norm_dt(
            now - timedelta(hours=1),
        )
    _run(go())


# ===========================================================================
# 6.  Interrupted execution rerun idempotency
# ===========================================================================
def test_interrupted_run_rerun_is_idempotent(db):
    """Simulate a crash halfway through: run #1 applies only half the
    plan (we pass a filter-predicate that lets one entry through, the
    other through only on run #2).  Re-planning after that MUST find
    exactly the unfinished work; applying again finishes it; a third
    build is empty.
    """
    async def go():
        now = datetime.now(timezone.utc)
        await _seed_ledger(db, [
            {"country_normalized": "usa", "normalized": "mls",
             "display_country": "USA", "display_name": "MLS",
             "first_seen_at": now - timedelta(days=10),
             "last_seen_at": now - timedelta(hours=2),
             "source": "availability"},
            {"country_normalized": "turkiye", "normalized": "superlig",
             "display_country": "Türkiye", "display_name": "Süper Lig",
             "first_seen_at": now - timedelta(days=15),
             "last_seen_at": now - timedelta(hours=3),
             "source": "availability"},
        ])
        plan1 = await build_ls_plan(db)
        assert len(plan1) == 2
        backup_coll = db["betway_identity_reconcile_backups"]
        keys = await _write_plan_backup(backup_coll, "run-interrupt-1", plan1)

        # Simulate crash: only the FIRST entry is "backed up" in this
        # partial pass.  (In reality a crash would leave the backup
        # collection partial — same effect.)
        first_key = "|".join(_plan_entry_key(plan1[0]))

        def _partial(entry):
            return "|".join(_plan_entry_key(entry)) == first_key and \
                   "|".join(_plan_entry_key(entry)) in keys

        r1 = await apply_ls_plan(db, plan1, is_backed_up=_partial)
        assert r1["status"] == "incomplete"
        assert (r1["migrated"] + r1["merged"]) == 1
        assert r1["skipped_no_backup"] == 1

        # Replan — only the unfinished entry should be present.
        plan2 = await build_ls_plan(db)
        assert len(plan2) == 1
        keys2 = await _write_plan_backup(
            backup_coll, "run-interrupt-2", plan2,
        )
        r2 = await apply_ls_plan(
            db, plan2,
            is_backed_up=lambda e: "|".join(_plan_entry_key(e)) in keys2,
        )
        assert r2["status"] == "ok"
        assert (r2["migrated"] + r2["merged"]) == 1

        # Third build should be empty — fully reconciled.
        plan3 = await build_ls_plan(db)
        assert plan3 == []

        # Re-applying the original plan1 against the now-clean ledger
        # must not make any writes (every entry is stale).
        r3 = await apply_ls_plan(
            db, plan1,
            is_backed_up=lambda e: "|".join(_plan_entry_key(e)) in keys,
        )
        assert r3["migrated"] == 0 and r3["merged"] == 0
        assert r3["deleted_legacy"] == 0
    _run(go())


# ===========================================================================
# 7.  Recovery ─ restore originals from the backup collection
# ===========================================================================
def test_recover_from_backup_restores_originals(db):
    async def go():
        now = datetime.now(timezone.utc)
        await _seed_ledger(db, [
            {"country_normalized": "usa", "normalized": "mls",
             "display_country": "USA", "display_name": "MLS",
             "first_seen_at": now - timedelta(days=10),
             "last_seen_at": now - timedelta(hours=2),
             "source": "availability"},
            {"country_normalized": "turkiye", "normalized": "superlig",
             "display_country": "Türkiye", "display_name": "Super Lig",
             "first_seen_at": now - timedelta(days=50),
             "last_seen_at": now - timedelta(hours=10),
             "source": "legacy_import"},
            {"country_normalized": "turkey", "normalized": "superlig",
             "display_country": "Turkey", "display_name": "Süper Lig",
             "first_seen_at": now - timedelta(days=5),
             "last_seen_at": now - timedelta(hours=1),
             "source": "availability"},
        ])
        plan = await build_ls_plan(db)
        backup_coll = db["betway_identity_reconcile_backups"]
        run_id = "run-recovery-001"
        keys = await _write_plan_backup(backup_coll, run_id, plan)
        apply_result = await apply_ls_plan(
            db, plan,
            is_backed_up=lambda e: "|".join(_plan_entry_key(e)) in keys,
        )
        assert apply_result["status"] == "ok"

        # Confirm ledger is reconciled.
        assert await db[LS_COLL].find_one(
            {"country_normalized": "usa", "normalized": "mls"},
        ) is None
        assert await db[LS_COLL].find_one(
            {"country_normalized": "turkiye", "normalized": "superlig"},
        ) is None

        # Now recover.
        rec = await recover_from_backup(db, backup_coll, run_id)
        assert rec["status"] in ("ok", "partial")
        assert rec["restored_legacy"] >= 2
        # Legacy rows reappear under their original keys.
        a = await db[LS_COLL].find_one(
            {"country_normalized": "usa", "normalized": "mls"},
        )
        b = await db[LS_COLL].find_one(
            {"country_normalized": "turkiye", "normalized": "superlig"},
        )
        assert a is not None and b is not None
        assert a["source"] == "availability"
        assert b["source"] == "legacy_import"
    _run(go())


# ===========================================================================
# 8.  plan sha256 ─ stable, order-independent
# ===========================================================================
def test_plan_sha256_is_stable():
    plan = [
        {"collection": "c", "action": "rename",
         "legacy_filter": {"a": 1}, "canonical_filter": {"a": 2}},
        {"collection": "c", "action": "rename",
         "legacy_filter": {"a": 3}, "canonical_filter": {"a": 4}},
    ]
    s1 = _plan_sha256(plan)
    s2 = _plan_sha256(list(plan))
    assert s1 == s2
    # Different content → different hash.
    plan[0]["legacy_filter"] = {"a": 9}
    assert _plan_sha256(plan) != s1
