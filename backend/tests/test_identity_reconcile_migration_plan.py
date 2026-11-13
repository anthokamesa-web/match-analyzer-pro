"""2026-02 — Explicit migration plan + backup integrity tests.

Verifies that ``reconcile_betway_league_identity`` builds one plan,
backs up every document the plan will touch (source AND destination),
and refuses to apply when the backup is incomplete.  Uses
``mongomock_motor`` for synthetic local data — never touches a real
MongoDB.

Key invariants:
  1. A legacy ledger row that produces NO whitelist duplicate still
     lands in the plan and the backup collection.
  2. The backup documents carry the complete original doc, the
     canonical destination doc (when merging), the proposed update,
     the intended deletion flag and the reason.
  3. If the backup write fails or is short, apply is refused and
     the ledger / extensions are left untouched.
  4. apply() is idempotent — a re-run against a reconciled ledger
     reports migrated=0 / merged=0.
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
)


@pytest.fixture
def db():
    client = AsyncMongoMockClient()
    return client["identity_reconcile_test"]


def _run(coro):
    return asyncio.get_event_loop().run_until_complete(coro) if False else asyncio.run(coro)


async def _seed_ledger(db, rows):
    for r in rows:
        await db[LS_COLL].insert_one(r)


async def _seed_ext(db, rows):
    for r in rows:
        await db[EXT_COLL].insert_one(r)


# ===========================================================================
# 1.  Legacy ledger row with NO whitelist duplicate still lands in the plan
# ===========================================================================
def test_legacy_ledger_without_whitelist_duplicate_is_in_plan(db):
    """The old defect: a ``country_normalized='usa'`` ledger row would
    be rewritten by apply() but never appeared in the whitelist
    duplicate report — so it was never backed up.  It MUST show up in
    the new plan regardless of whitelist contents.
    """
    async def go():
        now = datetime.now(timezone.utc)
        await _seed_ledger(db, [{
            "country_normalized": "usa",     # legacy spelling
            "normalized": "mls",
            "display_country": "USA",
            "display_name": "MLS",
            "first_seen_at": now - timedelta(days=30),
            "last_seen_at": now - timedelta(hours=2),
            "source": "availability",
        }])
        plan = await build_ls_plan(db)
        assert len(plan) == 1, plan
        entry = plan[0]
        assert entry["collection"] == LS_COLL
        assert entry["action"] == "rename"
        assert entry["legacy_filter"] == {
            "country_normalized": "usa", "normalized": "mls",
        }
        assert entry["canonical_filter"] == {
            "country_normalized": "unitedstates", "normalized": "mls",
        }
        assert entry["proposed_update"] == {
            "$set": {"country_normalized": "unitedstates"},
        }
        assert entry["intended_deletion"] is False
        # Complete original doc preserved — not just a key subset.
        assert entry["original_doc"]["display_country"] == "USA"
        assert entry["original_doc"]["source"] == "availability"
        assert entry["original_id"] is not None
        assert "country_normalized=" in entry["reason"]

    _run(go())


def test_legacy_ledger_without_whitelist_duplicate_is_backed_up(db):
    async def go():
        now = datetime.now(timezone.utc)
        await _seed_ledger(db, [{
            "country_normalized": "usa", "normalized": "mls",
            "display_country": "USA", "display_name": "MLS",
            "first_seen_at": now - timedelta(days=30),
            "last_seen_at": now - timedelta(hours=2),
            "source": "availability",
        }])
        plan = await build_ls_plan(db)
        run_id = "test-run-001"
        backup_coll = db["betway_identity_reconcile_backups"]
        keys = await _write_plan_backup(backup_coll, run_id, plan)
        # Must include this plan entry's key.
        assert keys is not None
        assert "|".join(_plan_entry_key(plan[0])) in keys
        # Readback the backup doc — original_doc preserved verbatim,
        # intended_deletion flag + reason land on the backup.
        bdoc = await backup_coll.find_one({"run_id": run_id})
        assert bdoc is not None
        assert bdoc["collection"] == LS_COLL
        assert bdoc["intended_deletion"] is False
        assert bdoc["original_doc"]["country_normalized"] == "usa"
        assert bdoc["original_doc"]["source"] == "availability"
        assert bdoc["canonical_destination_doc"] is None  # rename, not merge
        assert "country_normalized=" in bdoc["reason"]

    _run(go())


# ===========================================================================
# 2.  Merge case backs up BOTH source and destination docs
# ===========================================================================
def test_merge_entry_backs_up_both_source_and_destination(db):
    async def go():
        now = datetime.now(timezone.utc).replace(microsecond=0)
        await _seed_ledger(db, [
            # Legacy row
            {"country_normalized": "turkiye", "normalized": "superlig",
             "display_country": "Türkiye", "display_name": "Super Lig",
             "first_seen_at": now - timedelta(days=40),
             "last_seen_at": now - timedelta(hours=10),
             "source": "legacy_import"},
            # Canonical row already exists
            {"country_normalized": "turkey", "normalized": "superlig",
             "display_country": "Turkey", "display_name": "Süper Lig",
             "first_seen_at": now - timedelta(days=5),
             "last_seen_at": now - timedelta(hours=2),
             "source": "availability"},
        ])
        plan = await build_ls_plan(db)
        assert len(plan) == 1
        entry = plan[0]
        assert entry["action"] == "merge_delete"
        assert entry["intended_deletion"] is True
        # Destination doc present on the plan.
        dest = entry["canonical_destination_doc"]
        assert dest is not None
        assert dest["country_normalized"] == "turkey"
        # Proposed update keeps the EARLIER first_seen_at.
        proposed_set = entry["proposed_update"]["$set"]
        # mongomock drops tzinfo on readback — compare naive values.
        want_fs = (now - timedelta(days=40)).replace(tzinfo=None)
        got_fs = proposed_set["first_seen_at"]
        if hasattr(got_fs, "tzinfo") and got_fs.tzinfo is not None:
            got_fs = got_fs.replace(tzinfo=None)
        assert got_fs == want_fs

        run_id = "test-run-002"
        backup_coll = db["betway_identity_reconcile_backups"]
        keys = await _write_plan_backup(backup_coll, run_id, plan)
        assert keys is not None
        bdoc = await backup_coll.find_one({"run_id": run_id})
        assert bdoc["original_doc"]["country_normalized"] == "turkiye"
        assert bdoc["canonical_destination_doc"]["country_normalized"] == "turkey"
        assert bdoc["intended_deletion"] is True

    _run(go())


# ===========================================================================
# 3.  Apply refuses when backup is missing for an entry
# ===========================================================================
def test_apply_skips_entries_without_backup(db):
    async def go():
        now = datetime.now(timezone.utc)
        await _seed_ledger(db, [{
            "country_normalized": "usa", "normalized": "mls",
            "display_country": "USA", "display_name": "MLS",
            "first_seen_at": now - timedelta(days=30),
            "last_seen_at": now - timedelta(hours=2),
            "source": "availability",
        }])
        plan = await build_ls_plan(db)
        # Simulate NO backup written: every entry reports False.
        result = await apply_ls_plan(
            db, plan, is_backed_up=lambda _e: False,
        )
        assert result["migrated"] == 0
        assert result["merged"] == 0
        assert result["skipped_no_backup"] == 1
        assert result["status"] == "incomplete"
        # The ledger row MUST be untouched — still under 'usa'.
        remaining = await db[LS_COLL].find_one({"normalized": "mls"})
        assert remaining["country_normalized"] == "usa"

    _run(go())


# ===========================================================================
# 4.  Full plan-build → backup → apply happy path.
# ===========================================================================
def test_build_backup_apply_rename(db):
    async def go():
        now = datetime.now(timezone.utc)
        await _seed_ledger(db, [{
            "country_normalized": "usa", "normalized": "mls",
            "display_country": "USA", "display_name": "MLS",
            "first_seen_at": now - timedelta(days=30),
            "last_seen_at": now - timedelta(hours=2),
            "source": "availability",
        }])
        plan = await build_ls_plan(db)
        run_id = "test-run-003"
        backup_coll = db["betway_identity_reconcile_backups"]
        keys = await _write_plan_backup(backup_coll, run_id, plan)
        assert keys is not None

        def _ok(entry):
            return "|".join(_plan_entry_key(entry)) in keys

        result = await apply_ls_plan(db, plan, is_backed_up=_ok)
        assert result["migrated"] == 1
        assert result["merged"] == 0
        assert result["skipped_no_backup"] == 0
        assert result["skipped_stale"] == 0
        assert result["failed"] == 0
        assert result["status"] == "ok"

        # Ledger row is now on the canonical key.
        row = await db[LS_COLL].find_one({"normalized": "mls"})
        assert row["country_normalized"] == "unitedstates"
        assert row["source"] == "availability"  # other fields preserved

        # Idempotent — re-running finds nothing to migrate.
        plan2 = await build_ls_plan(db)
        assert plan2 == []

    _run(go())


def test_build_backup_apply_merge(db):
    async def go():
        now = datetime.now(timezone.utc)
        await _seed_ledger(db, [
            {"country_normalized": "turkiye", "normalized": "superlig",
             "display_country": "Türkiye", "display_name": "Super Lig",
             "first_seen_at": now - timedelta(days=40),
             "last_seen_at": now - timedelta(hours=10),
             "source": "legacy_import"},
            {"country_normalized": "turkey", "normalized": "superlig",
             "display_country": "Turkey", "display_name": "Süper Lig",
             "first_seen_at": now - timedelta(days=5),
             "last_seen_at": now - timedelta(hours=2),
             "source": "availability"},
        ])
        plan = await build_ls_plan(db)
        run_id = "test-run-004"
        backup_coll = db["betway_identity_reconcile_backups"]
        keys = await _write_plan_backup(backup_coll, run_id, plan)
        assert keys is not None
        result = await apply_ls_plan(
            db, plan,
            is_backed_up=lambda e: "|".join(_plan_entry_key(e)) in keys,
        )
        assert result["merged"] == 1
        assert result["migrated"] == 0
        assert result["skipped_no_backup"] == 0
        assert result["skipped_stale"] == 0
        assert result["failed"] == 0
        assert result["deleted_legacy"] == 1
        assert result["status"] == "ok"

        # Legacy row is gone; canonical row retains the EARLIER
        # first_seen_at (preserve earliest observation) and the
        # LATER last_seen_at (preserve latest observation).
        rows = [row async for row in db[LS_COLL].find({"normalized": "superlig"})]
        assert len(rows) == 1
        canonical = rows[0]
        assert canonical["country_normalized"] == "turkey"
        # mongomock strips tzinfo on readback and truncates sub-ms
        # precision (BSON stores datetimes as millisecond-resolution).
        def _norm(dt):
            dt = dt.replace(tzinfo=None) if dt.tzinfo else dt
            return dt.replace(microsecond=(dt.microsecond // 1000) * 1000)
        assert _norm(canonical["first_seen_at"]) == _norm(now - timedelta(days=40))
        assert _norm(canonical["last_seen_at"]) == _norm(now - timedelta(hours=2))

    _run(go())


# ===========================================================================
# 5.  Catalog (extension) plan also includes legacy rows with no duplicate
# ===========================================================================
def test_catalog_plan_includes_legacy_rows(db):
    async def go():
        now = datetime.now(timezone.utc)
        await _seed_ext(db, [{
            "country": "USA",
            "country_slug": "usa",
            "country_normalized": "usa",
            "name": "MLS Next Pro",
            "slug": "mls-next-pro",
            "normalized": "mlsnextpro",
            "first_seen_at": now - timedelta(days=90),
            "last_seen_at": now - timedelta(hours=1),
            "source": "auto-scrape",
            "manually_disabled": True,
            "disable_reason": "operator paused",
        }])
        plan = await build_cat_plan(db)
        assert len(plan) == 1
        entry = plan[0]
        assert entry["action"] == "rename"
        assert entry["intended_deletion"] is False
        # Full original doc preserved — manual_disabled flag + reason
        # must be restorable from the backup.
        assert entry["original_doc"]["manually_disabled"] is True
        assert entry["original_doc"]["disable_reason"] == "operator paused"

        run_id = "test-run-005"
        bcoll = db["betway_identity_reconcile_backups"]
        keys = await _write_plan_backup(bcoll, run_id, plan)
        assert keys is not None
        bdoc = await bcoll.find_one({"run_id": run_id})
        assert bdoc["collection"] == EXT_COLL
        assert bdoc["original_doc"]["manually_disabled"] is True

    _run(go())


# ===========================================================================
# 6.  Reason, destination, deletion flag all carried on every entry.
# ===========================================================================
def test_every_plan_entry_has_all_required_fields(db):
    async def go():
        now = datetime.now(timezone.utc)
        await _seed_ledger(db, [{
            "country_normalized": "cotedivoire", "normalized": "ligue1",
            "display_country": "Côte d'Ivoire", "display_name": "Ligue 1",
            "first_seen_at": now, "last_seen_at": now, "source": "x",
        }])
        plan = await build_ls_plan(db)
        required = {
            "collection", "original_id", "original_doc", "action",
            "proposed_update", "canonical_destination_id",
            "canonical_destination_doc", "intended_deletion", "reason",
            "legacy_filter", "canonical_filter",
        }
        for entry in plan:
            missing = required - set(entry.keys())
            assert not missing, f"plan entry missing fields: {missing}"

    _run(go())
