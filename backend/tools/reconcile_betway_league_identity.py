"""2026-11 — ``reconcile_betway_league_identity`` — bounded,
dry-run-by-default audit of the whitelist, extension catalog and
availability cache against the shared identity module.

Reports (never writes unless ``--apply`` is passed AND a separate
operator approval flag is set).  Reported classes:

  1. Domestic rows with blank countries (likely broken capture).
  2. Duplicate scoped pairs (same ``(country_key, league_key)``
     persisted more than once — whitelist, catalog, cache).
  3. Esports contamination (rows that should have been rejected by
     the shared predicate but slipped through).
  4. Identity conflicts (two rows mapping the same identity to
     different Betway slugs OR IDs).
  5. Name-only cache entries that pre-date the version-prefixed
     ``identity_cache_key`` format.
  6. Suspect cross-country aliases (an alias appearing on one
     country's row that is a verified display name of another
     country's row).

Preserves manual disable preferences, respects the catalog's
add-only history, and backs up affected records to a Mongo
collection before any apply.  A historical league name alone
cannot establish its country — repair proposals require a fresh
authoritative source (event ID, slug or Betway bucket name).

Usage::

    # Dry run — prints everything, writes nothing:
    python backend/tools/reconcile_betway_league_identity.py

    # Apply ONLY after an operator approves a specific class:
    python backend/tools/reconcile_betway_league_identity.py \\
        --apply --class name_only_cache --approved-by alice
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
from collections import defaultdict
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple

# Allow running from repo root or from within /app/backend/tools.
_HERE = os.path.dirname(os.path.abspath(__file__))
_BACKEND = os.path.abspath(os.path.join(_HERE, os.pardir))
if _BACKEND not in sys.path:
    sys.path.insert(0, _BACKEND)

try:
    from dotenv import load_dotenv
    load_dotenv(os.path.join(_BACKEND, ".env"))
except Exception:
    pass

from betway_league_identity import (  # noqa: E402  (after sys.path edit)
    IDENTITY_VERSION,
    build_identity,
    country_match_key,
    is_esports_identity,
    is_international_country,
    league_match_key,
    parse_cache_key,
)

REPORT_CLASSES = (
    "domestic_blank_country",
    "duplicate_scoped_pair",
    "esports_contamination",
    "identity_conflict",
    "name_only_cache",
    "suspect_cross_country_alias",
)


# ─── helpers ─────────────────────────────────────────────────────


def _utc_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _count(d: Dict[str, Any], k: str) -> int:
    v = d.get(k)
    return len(v) if isinstance(v, (list, tuple, set)) else 0


def _plan_entry_key(entry: Dict[str, Any]) -> Tuple[str, str, str]:
    """Stable identity for a plan entry — used for backup indexing and
    the ``is_backed_up`` lookup at apply time.  (collection,
    legacy country_normalized, normalized).
    """
    lf = entry.get("legacy_filter") or {}
    return (
        str(entry.get("collection") or ""),
        str(lf.get("country_normalized") or ""),
        str(lf.get("normalized") or ""),
    )


async def _write_plan_backup(backup_coll, run_id: str,
                             plan: List[Dict[str, Any]]):
    """Persist one backup document per plan entry.  Each document
    contains BOTH the source (``original_doc``) and, when the plan
    involves a merge into an existing canonical row, the destination
    (``canonical_destination_doc``).  Returns the ``set`` of plan
    entry keys that were successfully persisted, or ``None`` if the
    read-back count doesn't match the write count (partial backup —
    the caller MUST refuse to apply).
    """
    if not plan:
        return set()
    written: set = set()
    docs: List[Dict[str, Any]] = []
    for entry in plan:
        key = _plan_entry_key(entry)
        docs.append({
            "run_id": run_id,
            "plan_key": "|".join(key),
            "collection": entry.get("collection"),
            "action": entry.get("action"),
            "reason": entry.get("reason"),
            "original_id": entry.get("original_id"),
            "original_doc": entry.get("original_doc"),
            "canonical_destination_id": entry.get("canonical_destination_id"),
            "canonical_destination_doc": entry.get("canonical_destination_doc"),
            "proposed_update": entry.get("proposed_update"),
            "intended_deletion": bool(entry.get("intended_deletion")),
            "legacy_filter": entry.get("legacy_filter"),
            "canonical_filter": entry.get("canonical_filter"),
            "backed_up_at": _utc_iso(),
        })
        written.add("|".join(key))
    try:
        res = await backup_coll.insert_many(docs, ordered=True)
    except Exception as e:
        # Any insert failure means we don't have a verified backup of
        # the whole plan — refuse to proceed.
        print(f"backup insert_many failed: {e}", file=sys.stderr)
        return None
    if len(getattr(res, "inserted_ids", []) or []) != len(docs):
        # Partial write — must not apply.
        return None
    # Read-back verification: count documents for this run_id.
    try:
        n_persisted = await backup_coll.count_documents({"run_id": run_id})
    except Exception as e:
        print(f"backup readback failed: {e}", file=sys.stderr)
        return None
    if n_persisted < len(docs):
        return None
    return written


async def _collect(db) -> Dict[str, List[Dict[str, Any]]]:
    out: Dict[str, List[Dict[str, Any]]] = {c: [] for c in REPORT_CLASSES}

    # ── Scan betway_supported_leagues ─────────────────────────────
    whitelist_by_id: Dict[Tuple[str, str], List[Dict[str, Any]]] = defaultdict(list)
    alias_by_display: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    cursor = db.betway_supported_leagues.find({}, {"_id": 0})
    async for row in cursor:
        country = row.get("country") or ""
        betway_name = row.get("betway_name") or ""
        is_intl = bool(row.get("is_international"))
        aliases = row.get("app_aliases") or []
        manually_disabled = bool(row.get("manually_disabled"))

        # 3) Esports contamination (keep the row visible — do not
        #     auto-remove; operator decides).
        if is_esports_identity(country=country, league=betway_name, aliases=aliases):
            out["esports_contamination"].append({
                "source": "whitelist",
                "country": country or None,
                "betway_name": betway_name,
                "manually_disabled": manually_disabled,
                "reason": "matches shared esports predicate",
            })
            continue  # don't let a contaminated row seed further checks

        # 1) Domestic rows with blank country.
        if not is_intl and not country.strip():
            out["domestic_blank_country"].append({
                "source": "whitelist",
                "betway_name": betway_name,
                "aliases": aliases,
                "manually_disabled": manually_disabled,
                # Repair proposal is intentionally None — a historical
                # name alone cannot establish its country per spec.
                "proposed_country": None,
                "proposal_source": None,
            })

        ident = build_identity(country=country, league=betway_name, aliases=aliases)
        whitelist_by_id[(ident.country_key, ident.league_key)].append(row)
        if betway_name:
            alias_by_display[betway_name.strip().lower()].append(row)

    # 2) Duplicate scoped pairs.
    for key, rows in whitelist_by_id.items():
        if len(rows) > 1:
            out["duplicate_scoped_pair"].append({
                "source": "whitelist",
                "country_key": key[0], "league_key": key[1],
                "rows": [
                    {"country": r.get("country"), "betway_name": r.get("betway_name"),
                     "created_at": str(r.get("created_at")),
                     "manually_disabled": bool(r.get("manually_disabled"))}
                    for r in rows
                ],
            })

    # 6) Suspect cross-country aliases — an alias on country A that
    #    is ALSO the canonical display name of a row in country B.
    for row in [r for rows in whitelist_by_id.values() for r in rows]:
        country = row.get("country") or ""
        own_display = (row.get("betway_name") or "").strip().lower()
        for alias in row.get("app_aliases") or []:
            a = (alias or "").strip().lower()
            if not a or a == own_display:
                continue
            others = [r for r in alias_by_display.get(a, [])
                      if (r.get("country") or "") != country]
            if others:
                out["suspect_cross_country_alias"].append({
                    "source": "whitelist",
                    "country": country or None,
                    "betway_name": row.get("betway_name"),
                    "suspect_alias": alias,
                    "also_canonical_in": sorted({
                        r.get("country") for r in others if r.get("country")
                    }),
                })

    # ── Scan betway_league_extensions (catalog) ──────────────────
    catalog_by_id: Dict[Tuple[str, str], List[Dict[str, Any]]] = defaultdict(list)
    cursor = db.betway_league_extensions.find({}, {"_id": 0})
    async for row in cursor:
        country = row.get("country") or ""
        name = row.get("name") or ""
        if is_esports_identity(country=country, league=name):
            out["esports_contamination"].append({
                "source": "catalog",
                "country": country or None,
                "name": name,
                "slug": row.get("slug"),
                "country_slug": row.get("country_slug"),
            })
            continue
        ident = build_identity(country=country, league=name,
                               country_slug=row.get("country_slug"),
                               league_slug=row.get("slug"))
        catalog_by_id[(ident.country_key, ident.league_key)].append(row)

    for key, rows in catalog_by_id.items():
        # 4) Identity conflict — same identity, different slug OR
        #    url.  Skip when all slugs/urls match (idempotent writes
        #    are expected).
        slugs = {(r.get("country_slug"), r.get("slug")) for r in rows}
        if len(rows) > 1 and len(slugs) > 1:
            out["identity_conflict"].append({
                "source": "catalog",
                "country_key": key[0], "league_key": key[1],
                "candidates": [
                    {"country": r.get("country"), "name": r.get("name"),
                     "country_slug": r.get("country_slug"), "slug": r.get("slug")}
                    for r in rows
                ],
            })

    # ── Scan availability cache for legacy name-only keys ────────
    # The current cache (if any) lives in-process; persisted copies
    # live in ``betway_availability_cache``.  Only the persisted
    # form is auditable here.
    try:
        async for row in db.betway_availability_cache.find({}, {"_id": 0}):
            key = row.get("key") or row.get("identity_key") or ""
            parsed = parse_cache_key(key)
            if parsed is None:
                out["name_only_cache"].append({
                    "source": "availability_cache",
                    "key": key,
                    "has_country": bool(row.get("country")),
                    "has_league": bool(row.get("league")),
                })
    except Exception:
        # Collection may not exist yet — not an error.
        pass

    return out


def _print_report(report: Dict[str, List[Dict[str, Any]]]) -> None:
    now = _utc_iso()
    print(f"# betway identity reconciliation — {now}")
    print(f"# identity_version = {IDENTITY_VERSION}")
    total = sum(len(v) for v in report.values())
    print(f"# total findings  = {total}")
    print()
    for cls in REPORT_CLASSES:
        rows = report.get(cls) or []
        print(f"## {cls} ({len(rows)})")
        if not rows:
            print("  (none)")
        else:
            for r in rows[:50]:
                print("  " + json.dumps(r, default=str, ensure_ascii=False))
            if len(rows) > 50:
                print(f"  … and {len(rows) - 50} more (full list only in --json mode)")
        print()


async def _run(apply: bool, cls: Optional[str], approved_by: Optional[str],
               json_out: bool) -> int:
    if apply and not approved_by:
        print("refusing --apply without --approved-by", file=sys.stderr)
        return 2
    if apply and cls not in REPORT_CLASSES:
        print(f"--apply requires --class in {REPORT_CLASSES}", file=sys.stderr)
        return 2
    try:
        from motor.motor_asyncio import AsyncIOMotorClient
    except Exception as e:  # pragma: no cover
        print(f"motor not installed: {e}", file=sys.stderr)
        return 3
    mongo_url = os.environ.get("MONGO_URL")
    db_name = os.environ.get("DB_NAME")
    if not (mongo_url and db_name):
        print("MONGO_URL / DB_NAME missing from environment", file=sys.stderr)
        return 3
    client = AsyncIOMotorClient(mongo_url)
    db = client[db_name]

    report = await _collect(db)
    if json_out:
        print(json.dumps(
            {"identity_version": IDENTITY_VERSION,
             "generated_at": _utc_iso(),
             "findings": report},
            default=str, ensure_ascii=False, indent=2,
        ))
    else:
        _print_report(report)

    if apply:
        # 2026-02 (migration integrity fix) — the previous flow backed
        # up ONLY the whitelist rows reported as duplicate_scoped_pair,
        # but the apply path then rewrote ledger + extension records
        # whose scope might never have been flagged as a whitelist
        # duplicate.  Those rows could be rewritten without a backup.
        #
        # New flow:
        #   1. Build ONE explicit migration plan from the ledger
        #      (``betway_league_last_seen.build_reconcile_plan``) and
        #      the catalog (``betway_catalog_sync.build_reconcile_plan``).
        #   2. Write a backup document for every source AND destination
        #      document touched by the plan BEFORE applying anything.
        #   3. If backup writing fails or the readback count doesn't
        #      match, abort — never execute a plan whose backup is
        #      incomplete.
        #   4. Apply each half of the plan with a backup-verification
        #      callback so a per-entry backup gap skips that entry.
        print(
            f"\n# --apply received for class={cls!r} approved_by={approved_by!r}",
            file=sys.stderr,
        )
        backup_coll = db["betway_identity_reconcile_backups"]
        run_id = _utc_iso()
        applied: Dict[str, Any] = {"run_id": run_id, "approved_by": approved_by,
                                   "class": cls, "backup_collection": backup_coll.name}
        if cls == "duplicate_scoped_pair":
            try:
                from betway_league_last_seen import (
                    build_reconcile_plan as _ls_plan,
                    apply_reconcile_plan as _ls_apply,
                )
                from betway_catalog_sync import (
                    build_reconcile_plan as _cat_plan,
                    apply_reconcile_plan as _cat_apply,
                )
            except Exception as e:
                print(f"# could not import reconcile helpers: {e}",
                      file=sys.stderr)
                return 3

            # 1) Build the explicit migration plan.
            ls_plan = await _ls_plan(db)
            cat_plan = await _cat_plan(db)
            plan = list(ls_plan) + list(cat_plan)
            applied["plan_size"] = len(plan)
            applied["plan_ls_size"] = len(ls_plan)
            applied["plan_cat_size"] = len(cat_plan)
            print(
                f"# migration plan: {len(ls_plan)} ledger entry(ies), "
                f"{len(cat_plan)} extension entry(ies), "
                f"total={len(plan)}",
                file=sys.stderr,
            )

            # 2) Back up every source AND destination document that
            #    the plan would touch.  A single failure here aborts
            #    the apply.  Readback is counted so we KNOW the
            #    backup persisted.
            try:
                plan_keys = await _write_plan_backup(
                    backup_coll, run_id, plan,
                )
            except Exception as e:
                print(f"backup failed: {e} — refusing to proceed",
                      file=sys.stderr)
                return 4
            if plan_keys is None:
                # Partial-backup case — _write_plan_backup detected
                # a short write.  Must not apply.
                print("backup incomplete — refusing to apply any plan",
                      file=sys.stderr)
                return 4
            applied["backup_entries_written"] = len(plan_keys)
            print(
                f"# backup: {len(plan_keys)} plan entry(ies) archived "
                f"to {backup_coll.name!r}",
                file=sys.stderr,
            )

            # 3) Apply with a per-entry backup-verification callback.
            def _is_backed_up(entry: Dict[str, Any]) -> bool:
                return "|".join(_plan_entry_key(entry)) in plan_keys

            try:
                ls_result = await _ls_apply(
                    db, ls_plan, is_backed_up=_is_backed_up,
                )
                applied["last_seen_result"] = ls_result
                print(f"# last_seen reconcile: {ls_result}", file=sys.stderr)
            except Exception as e:
                applied["last_seen_error"] = str(e)
                print(f"# last_seen reconcile FAILED: {e}", file=sys.stderr)
            try:
                cat_result = await _cat_apply(
                    db, cat_plan, is_backed_up=_is_backed_up,
                )
                applied["catalog_result"] = cat_result
                print(f"# catalog reconcile:   {cat_result}", file=sys.stderr)
            except Exception as e:
                applied["catalog_error"] = str(e)
                print(f"# catalog reconcile FAILED: {e}", file=sys.stderr)
            # Invalidate the in-process whitelist cache so the next
            # verdict() call rereads from Mongo.
            try:
                import betway_supported_leagues as _bsl
                if hasattr(_bsl, "_cache") and isinstance(_bsl._cache, dict):
                    _bsl._cache.clear()
                    print("# invalidated betway_supported_leagues._cache",
                          file=sys.stderr)
            except Exception as e:
                print(f"# cache-invalidate failed (non-fatal): {e}",
                      file=sys.stderr)
            print("\n# VERIFICATION QUERIES (run after apply):")
            print("# db.betway_league_last_seen.aggregate([{$group:")
            print("#   {_id:'$country_normalized', n:{$sum:1}}},")
            print("#   {$sort:{n:-1}}])  # expect no legacy keys")
            print("# db.betway_league_extensions.aggregate([{$group:")
            print("#   {_id:'$country_normalized', n:{$sum:1}}},")
            print("#   {$sort:{n:-1}}])  # expect no legacy keys")
            print("\n# RECOVERY (if needed):")
            print(f"# db.betway_identity_reconcile_backups.find("
                  f"{{run_id: '{run_id}'}})")
            if json_out:
                print(json.dumps(applied, default=str, ensure_ascii=False, indent=2))
        else:
            print(
                "# applier for this class is not implemented — the "
                "Task 5 brief only authorises `duplicate_scoped_pair` "
                "and `name_only_cache` for now.  Re-run with one of "
                "those classes once the dry-run output is approved.",
                file=sys.stderr,
            )
            return 2

    return 0


def main() -> int:
    p = argparse.ArgumentParser(
        prog="reconcile_betway_league_identity",
        description="Bounded dry-run audit of Betway league identity. "
                    "``--apply --class duplicate_scoped_pair`` is now "
                    "executable; other classes remain dry-run only.",
    )
    p.add_argument("--apply", action="store_true",
                   help="Apply reconciliation for the given --class. "
                        "Only 'duplicate_scoped_pair' is implemented.")
    p.add_argument("--class", dest="cls", choices=list(REPORT_CLASSES),
                   help="Restrict apply to one report class.")
    p.add_argument("--approved-by",
                   help="Operator tag required for --apply.")
    p.add_argument("--json", action="store_true",
                   help="Emit machine-readable JSON instead of human text.")
    args = p.parse_args()
    return asyncio.run(_run(args.apply, args.cls, args.approved_by, args.json))


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
