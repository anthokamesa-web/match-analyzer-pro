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
import hashlib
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


def _json_default(o):
    """JSON encoder for plan entries — ObjectId / datetime are
    stringified, ``bytes`` are hex-encoded, anything else falls
    through to the default ``str()`` fallback.
    """
    try:
        from bson import ObjectId  # type: ignore
        if isinstance(o, ObjectId):
            return {"__oid__": str(o)}
    except Exception:
        pass
    if isinstance(o, datetime):
        return {"__dt__": o.isoformat()}
    if isinstance(o, bytes):
        return o.hex()
    return str(o)


def _plan_sha256(plan: List[Dict[str, Any]]) -> str:
    """Stable hash of a serialised plan — written next to the plan
    file and re-verified at apply time so a hand-edited plan cannot
    be fed to --apply.
    """
    canonical = json.dumps(
        plan, default=_json_default, sort_keys=True, ensure_ascii=False,
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _write_plan_file(path: str, plan: List[Dict[str, Any]],
                     meta: Dict[str, Any]) -> str:
    """Write ``path`` with ``{meta, sha256, plan}``.  Returns the
    sha256 of ``plan``.  The operator reviews the file; ``--apply``
    is then run with ``--plan-in <path> --plan-sha256 <hash>``.
    """
    sha = _plan_sha256(plan)
    envelope = {"meta": meta, "sha256": sha, "plan": plan}
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(envelope, fh, default=_json_default,
                  ensure_ascii=False, indent=2, sort_keys=True)
    return sha


def _read_plan_file(path: str) -> Tuple[List[Dict[str, Any]], str, Dict[str, Any]]:
    """Return ``(plan, sha256, meta)`` from a plan file."""
    with open(path, "r", encoding="utf-8") as fh:
        env = json.load(fh)
    return env.get("plan") or [], env.get("sha256") or "", env.get("meta") or {}


def _CACHE_RELOAD_WARNING() -> str:
    return (
        "\n# ╔════════════════ CACHE-RELOAD WARNING ════════════════════╗\n"
        "# ║ This CLI cleared its OWN in-process caches only.          ║\n"
        "# ║ Running FastAPI workers (uvicorn/supervisor) still hold   ║\n"
        "# ║ the pre-migration whitelist / league-identity caches.     ║\n"
        "# ║ To make the apply visible to live traffic you MUST:       ║\n"
        "# ║   sudo supervisorctl restart backend                      ║\n"
        "# ║ Without a worker restart the autopilot, availability,     ║\n"
        "# ║ catalog-sync and verdict() paths will keep reading the    ║\n"
        "# ║ stale cache until each one's TTL expires on its own.      ║\n"
        "# ╚═══════════════════════════════════════════════════════════╝\n"
    )


async def recover_from_backup(
    db,
    backup_coll,
    run_id: str,
) -> Dict[str, Any]:
    """Restore every row the plan with ``run_id`` touched to its exact
    pre-migration state.

    The two write actions apply undoes differently:

      * ``rename`` — apply left the original row under its original
        ``_id`` but with ``country_normalized`` rewritten to the canonical
        key (so it now matches ``canonical_filter``, not
        ``legacy_filter``).  Recovery deletes that row by ``_id`` and
        re-inserts the full ``original_doc`` verbatim.  **No upsert at
        the legacy_filter**, because an upsert leaves the renamed row
        behind at ``canonical_filter`` and creates a second row at
        ``legacy_filter`` with a fresh ``_id`` — a canonical duplicate.
      * ``merge_delete`` — apply deleted the legacy row and ``$set``-
        updated the canonical row with merged timestamps / disable
        flags.  Recovery re-inserts the legacy row verbatim (preserving
        its original ``_id``) and ``replace_one``-restores the canonical
        row to the exact snapshot captured at plan time (preserving its
        ``_id`` as well).

    Every write checks its result (``inserted_id`` / ``matched_count`` /
    ``upserted_id`` / ``deleted_count``) and records an error when the
    DB disagrees.

    Returns ``{run_id, restored_legacy, restored_canonical,
    removed_renamed_duplicate, missing_backup, errors, status}`` where
    ``status`` is ``"ok" | "partial" | "failed"``.
    """
    stats: Dict[str, Any] = {
        "run_id": run_id,
        "restored_legacy": 0,
        "restored_canonical": 0,
        "removed_renamed_duplicate": 0,
        "missing_backup": 0,
        "errors": [],
    }
    status = "ok"
    try:
        cursor = backup_coll.find({"run_id": run_id})
    except Exception as e:
        return {**stats, "status": "failed", "errors": [f"backup read: {e}"]}

    async for bdoc in cursor:
        coll_name = bdoc.get("collection")
        legacy_filter = bdoc.get("legacy_filter") or {}
        canonical_filter = bdoc.get("canonical_filter") or {}
        original_doc = bdoc.get("original_doc") or {}
        canonical_doc = bdoc.get("canonical_destination_doc") or {}
        intended_deletion = bool(bdoc.get("intended_deletion"))
        action = bdoc.get("action") or (
            "merge_delete" if intended_deletion else "rename"
        )

        if not coll_name or not legacy_filter or not original_doc:
            stats["missing_backup"] += 1
            status = "partial"
            continue

        original_id = original_doc.get("_id")
        if original_id is None:
            original_id = bdoc.get("original_id")
        canonical_id = canonical_doc.get("_id") if canonical_doc else None
        if canonical_id is None:
            canonical_id = bdoc.get("canonical_destination_id")

        # ── Restore the legacy row ──────────────────────────────────
        try:
            if action == "rename":
                # The renamed row still exists under original_id; drop
                # it first so re-inserting original_doc (same _id) can
                # succeed and no duplicate is left behind at
                # canonical_filter.
                if original_id is not None:
                    del_res = await db[coll_name].delete_one(
                        {"_id": original_id},
                    )
                    if getattr(del_res, "deleted_count", 0) >= 1:
                        stats["removed_renamed_duplicate"] += 1
                else:
                    # No _id in the backup — best-effort: drop any live
                    # row at canonical_filter that carries the legacy
                    # row's normalized league key (the renamed row's
                    # only distinguishing field).
                    live_at_canon = await db[coll_name].find_one(
                        canonical_filter,
                    )
                    if (live_at_canon is not None
                            and live_at_canon.get("normalized")
                            == original_doc.get("normalized")):
                        d = await db[coll_name].delete_one(canonical_filter)
                        if getattr(d, "deleted_count", 0) >= 1:
                            stats["removed_renamed_duplicate"] += 1

                ins_res = await db[coll_name].insert_one(dict(original_doc))
                if getattr(ins_res, "inserted_id", None) is None:
                    stats["errors"].append(
                        f"rename restore insert failed {legacy_filter}"
                    )
                    status = "partial"
                else:
                    stats["restored_legacy"] += 1

            elif action == "merge_delete":
                # Legacy row was deleted by apply.  Re-insert verbatim
                # so the original ``_id`` is preserved.  If something
                # already sits under legacy_filter, replace it by _id.
                live_legacy = await db[coll_name].find_one(legacy_filter)
                if live_legacy is None:
                    ins_res = await db[coll_name].insert_one(
                        dict(original_doc),
                    )
                    if getattr(ins_res, "inserted_id", None) is None:
                        stats["errors"].append(
                            f"merge restore insert failed {legacy_filter}"
                        )
                        status = "partial"
                    else:
                        stats["restored_legacy"] += 1
                elif original_id is not None:
                    rep_res = await db[coll_name].replace_one(
                        {"_id": original_id}, dict(original_doc),
                        upsert=True,
                    )
                    if (getattr(rep_res, "upserted_id", None) is None
                            and getattr(rep_res, "matched_count", 0) < 1):
                        stats["errors"].append(
                            f"merge restore replace failed {legacy_filter}"
                        )
                        status = "partial"
                    else:
                        stats["restored_legacy"] += 1

            else:
                stats["errors"].append(
                    f"unknown action {action!r} for {legacy_filter}"
                )
                status = "partial"
        except Exception as e:
            stats["errors"].append(f"restore legacy {legacy_filter}: {e}")
            status = "partial"

        # ── Restore the canonical row (merge_delete only) ──────────
        if (action == "merge_delete" and canonical_doc
                and canonical_filter):
            try:
                if canonical_id is not None:
                    rep_res = await db[coll_name].replace_one(
                        {"_id": canonical_id}, dict(canonical_doc),
                        upsert=True,
                    )
                else:
                    rep_res = await db[coll_name].replace_one(
                        canonical_filter, dict(canonical_doc),
                        upsert=True,
                    )
                if (getattr(rep_res, "upserted_id", None) is None
                        and getattr(rep_res, "matched_count", 0) < 1):
                    stats["errors"].append(
                        f"canonical restore failed {canonical_filter}"
                    )
                    status = "partial"
                else:
                    stats["restored_canonical"] += 1
            except Exception as e:
                stats["errors"].append(
                    f"restore canonical {canonical_filter}: {e}",
                )
                status = "partial"

    if stats["errors"] and status == "ok":
        status = "partial"
    stats["status"] = status
    return stats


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


async def _build_duplicate_pair_plan(db) -> Tuple[List[Dict[str, Any]],
                                                  List[Dict[str, Any]],
                                                  List[Dict[str, Any]]]:
    """Build the unified ledger + catalog plan.  Returns
    ``(combined_plan, ls_plan, cat_plan)``."""
    from betway_league_last_seen import (  # noqa: E402
        build_reconcile_plan as _ls_plan,
    )
    from betway_catalog_sync import (  # noqa: E402
        build_reconcile_plan as _cat_plan,
    )
    ls_plan = await _ls_plan(db)
    cat_plan = await _cat_plan(db)
    return list(ls_plan) + list(cat_plan), ls_plan, cat_plan


def _print_production_plan(plan: List[Dict[str, Any]]) -> None:
    """Print one explicit "PRODUCTION PLAN" banner so an operator
    reviewing a plan file knows exactly what the apply would do.
    """
    print("\n# ╔════════════ PRODUCTION MIGRATION PLAN ═══════════╗")
    print(f"# ║ entries: {len(plan):<42d} ║")
    print("# ║ review every entry; then --apply --plan-in …     ║")
    print("# ╚══════════════════════════════════════════════════╝")
    merges = [e for e in plan if e.get("action") == "merge_delete"]
    renames = [e for e in plan if e.get("action") == "rename"]
    print(f"# merge_delete: {len(merges)}  rename: {len(renames)}")
    for i, entry in enumerate(plan, start=1):
        lf = entry.get("legacy_filter") or {}
        cf = entry.get("canonical_filter") or {}
        print(
            f"# [{i:03d}] {entry.get('collection')} "
            f"{entry.get('action')}  "
            f"{lf.get('country_normalized')!r}/{lf.get('normalized')!r} "
            f"→ {cf.get('country_normalized')!r}/{cf.get('normalized')!r}  "
            f"delete_source={bool(entry.get('intended_deletion'))}"
        )
        reason = entry.get("reason")
        if reason:
            print(f"#       reason: {reason}")
    print()


async def _run(apply: bool, cls: Optional[str], approved_by: Optional[str],
               json_out: bool,
               plan_out: Optional[str],
               plan_in: Optional[str],
               plan_sha256: Optional[str],
               recover: bool,
               run_id_arg: Optional[str]) -> int:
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

    # ─── Recovery subcommand ────────────────────────────────────
    if recover:
        if not run_id_arg:
            print("--recover requires --run-id", file=sys.stderr)
            return 2
        backup_coll = db["betway_identity_reconcile_backups"]
        res = await recover_from_backup(db, backup_coll, run_id_arg)
        print(json.dumps(res, default=_json_default, ensure_ascii=False,
                         indent=2))
        print(_CACHE_RELOAD_WARNING(), file=sys.stderr)
        if res.get("status") == "ok":
            return 0
        if res.get("status") == "partial":
            return 5
        return 4

    if apply and not approved_by:
        print("refusing --apply without --approved-by", file=sys.stderr)
        return 2
    if apply and cls not in REPORT_CLASSES:
        print(f"--apply requires --class in {REPORT_CLASSES}", file=sys.stderr)
        return 2
    if apply and not plan_in:
        print(
            "refusing --apply without --plan-in — first run the tool "
            "WITHOUT --apply plus --plan-out <path>, review the file, "
            "then --apply --plan-in <path> --plan-sha256 <hex>",
            file=sys.stderr,
        )
        return 2
    if apply and not plan_sha256:
        print("refusing --apply without --plan-sha256", file=sys.stderr)
        return 2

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

    # ─── Dry-run plan write (--plan-out) ────────────────────────
    if plan_out and not apply:
        if cls != "duplicate_scoped_pair":
            print("--plan-out currently supports --class duplicate_scoped_pair",
                  file=sys.stderr)
            return 2
        combined, ls_plan, cat_plan = await _build_duplicate_pair_plan(db)
        _print_production_plan(combined)
        meta = {
            "generated_at": _utc_iso(),
            "identity_version": IDENTITY_VERSION,
            "class": cls,
            "ls_count": len(ls_plan),
            "cat_count": len(cat_plan),
        }
        sha = _write_plan_file(plan_out, combined, meta)
        print(f"# wrote plan: {plan_out}")
        print(f"# sha256:     {sha}")
        print(f"# next:       --apply --class {cls} --approved-by <you> \\")
        print(f"#               --plan-in {plan_out} --plan-sha256 {sha}")
        return 0

    if apply:
        print(
            f"\n# --apply received for class={cls!r} approved_by={approved_by!r}",
            file=sys.stderr,
        )
        backup_coll = db["betway_identity_reconcile_backups"]
        run_id = _utc_iso()
        applied: Dict[str, Any] = {
            "run_id": run_id, "approved_by": approved_by,
            "class": cls, "backup_collection": backup_coll.name,
        }

        if cls != "duplicate_scoped_pair":
            print(
                "# applier for this class is not implemented — the "
                "Task 5 brief only authorises `duplicate_scoped_pair` "
                "for now.",
                file=sys.stderr,
            )
            return 2

        # 1) Load the reviewed plan file and verify its sha256.
        try:
            plan_from_file, file_sha, file_meta = _read_plan_file(plan_in)
        except Exception as e:
            print(f"# could not read --plan-in {plan_in!r}: {e}",
                  file=sys.stderr)
            return 3
        if file_sha != plan_sha256:
            print(
                f"# plan file sha256 mismatch: file has {file_sha}, "
                f"--plan-sha256 was {plan_sha256}",
                file=sys.stderr,
            )
            return 4
        actual_sha = _plan_sha256(plan_from_file)
        if actual_sha != plan_sha256:
            print(
                f"# plan content sha256 mismatch: content is {actual_sha}, "
                f"envelope says {plan_sha256}",
                file=sys.stderr,
            )
            return 4

        # 2) Reconstitute ObjectIds/datetimes from the envelope so the
        #    Mongo filters and _id references still match.
        from bson import ObjectId  # noqa: E402

        def _reviver(obj):
            if isinstance(obj, dict):
                if "__oid__" in obj and len(obj) == 1:
                    try:
                        return ObjectId(obj["__oid__"])
                    except Exception:
                        return obj["__oid__"]
                if "__dt__" in obj and len(obj) == 1:
                    try:
                        return datetime.fromisoformat(obj["__dt__"])
                    except Exception:
                        return obj["__dt__"]
                return {k: _reviver(v) for k, v in obj.items()}
            if isinstance(obj, list):
                return [_reviver(v) for v in obj]
            return obj

        plan = _reviver(plan_from_file)
        ls_plan = [e for e in plan if e.get("collection")
                   == "betway_league_last_seen"]
        cat_plan = [e for e in plan if e.get("collection")
                    == "betway_league_extensions"]
        applied["plan_size"] = len(plan)
        applied["plan_ls_size"] = len(ls_plan)
        applied["plan_cat_size"] = len(cat_plan)
        applied["plan_sha256"] = plan_sha256
        applied["plan_meta"] = file_meta
        print(
            f"# migration plan: {len(ls_plan)} ledger entry(ies), "
            f"{len(cat_plan)} extension entry(ies), total={len(plan)}",
            file=sys.stderr,
        )
        _print_production_plan(plan)

        # 3) Back up every source AND destination document the plan
        #    would touch.
        try:
            plan_keys = await _write_plan_backup(backup_coll, run_id, plan)
        except Exception as e:
            print(f"backup failed: {e} — refusing to proceed",
                  file=sys.stderr)
            return 4
        if plan_keys is None:
            print("backup incomplete — refusing to apply any plan",
                  file=sys.stderr)
            return 4
        applied["backup_entries_written"] = len(plan_keys)
        print(
            f"# backup: {len(plan_keys)} plan entry(ies) archived "
            f"to {backup_coll.name!r}",
            file=sys.stderr,
        )

        # 4) Apply each half with per-entry backup verification.
        def _is_backed_up(entry: Dict[str, Any]) -> bool:
            return "|".join(_plan_entry_key(entry)) in plan_keys

        from betway_league_last_seen import (  # noqa: E402
            apply_reconcile_plan as _ls_apply,
        )
        from betway_catalog_sync import (  # noqa: E402
            apply_reconcile_plan as _cat_apply,
        )

        overall = "ok"
        try:
            ls_result = await _ls_apply(db, ls_plan, is_backed_up=_is_backed_up)
            applied["last_seen_result"] = ls_result
            print(f"# last_seen reconcile: {ls_result}", file=sys.stderr)
            if ls_result.get("status") == "failed":
                overall = "failed"
            elif ls_result.get("status") == "incomplete" and overall != "failed":
                overall = "incomplete"
        except Exception as e:
            applied["last_seen_error"] = str(e)
            print(f"# last_seen reconcile FAILED: {e}", file=sys.stderr)
            overall = "failed"

        try:
            cat_result = await _cat_apply(db, cat_plan, is_backed_up=_is_backed_up)
            applied["catalog_result"] = cat_result
            print(f"# catalog reconcile:   {cat_result}", file=sys.stderr)
            if cat_result.get("status") == "failed":
                overall = "failed"
            elif cat_result.get("status") == "incomplete" and overall != "failed":
                overall = "incomplete"
        except Exception as e:
            applied["catalog_error"] = str(e)
            print(f"# catalog reconcile FAILED: {e}", file=sys.stderr)
            overall = "failed"

        applied["status"] = overall

        # 5) Clear in-process CLI caches.  This is NOT enough — see
        #    the big warning banner below for the worker side.
        try:
            import betway_supported_leagues as _bsl
            if hasattr(_bsl, "_cache") and isinstance(_bsl._cache, dict):
                _bsl._cache.clear()
                print("# invalidated betway_supported_leagues._cache (CLI only)",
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
        print(f"# python backend/tools/reconcile_betway_league_identity.py \\")
        print(f"#   --recover --run-id {run_id!r}")
        print(f"# (reads db.betway_identity_reconcile_backups where "
              f"run_id={run_id!r}")
        print(f"#  and restores every original_doc/canonical_destination_doc)")
        print(_CACHE_RELOAD_WARNING(), file=sys.stderr)

        if json_out:
            print(json.dumps(applied, default=_json_default,
                             ensure_ascii=False, indent=2))

        if overall == "failed":
            return 4
        if overall == "incomplete":
            return 5
        return 0

    return 0


def main() -> int:
    p = argparse.ArgumentParser(
        prog="reconcile_betway_league_identity",
        description="Bounded dry-run audit of Betway league identity. "
                    "``--apply --class duplicate_scoped_pair "
                    "--plan-in <file> --plan-sha256 <hex>`` is the only "
                    "write path; use ``--plan-out`` first to produce a "
                    "reviewable plan file.  ``--recover --run-id <id>`` "
                    "restores every doc the plan touched from the backup "
                    "collection.",
    )
    p.add_argument("--apply", action="store_true",
                   help="Apply reconciliation.  Requires --plan-in + "
                        "--plan-sha256.")
    p.add_argument("--class", dest="cls", choices=list(REPORT_CLASSES),
                   help="Restrict apply to one report class.")
    p.add_argument("--approved-by",
                   help="Operator tag required for --apply.")
    p.add_argument("--json", action="store_true",
                   help="Emit machine-readable JSON instead of human text.")
    p.add_argument("--plan-out", dest="plan_out",
                   help="Dry-run only: write the explicit plan JSON "
                        "(with sha256) to this path for operator review.")
    p.add_argument("--plan-in", dest="plan_in",
                   help="Path to a plan file written by --plan-out.  "
                        "Required with --apply.")
    p.add_argument("--plan-sha256", dest="plan_sha256",
                   help="Expected sha256 of the plan content.  Required "
                        "with --apply.  Mismatch aborts before any write.")
    p.add_argument("--recover", action="store_true",
                   help="Restore every doc a prior apply run touched "
                        "from the backup collection.  Needs --run-id.")
    p.add_argument("--run-id", dest="run_id_arg",
                   help="run_id of the apply pass to roll back.")
    args = p.parse_args()
    return asyncio.run(_run(
        args.apply, args.cls, args.approved_by, args.json,
        args.plan_out, args.plan_in, args.plan_sha256,
        args.recover, args.run_id_arg,
    ))


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
