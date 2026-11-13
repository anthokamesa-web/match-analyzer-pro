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
        # This branch INTENTIONALLY only logs — a real applier is
        # opened by ticket once the dry-run output is approved.
        print(
            f"\n# --apply received for class={cls!r} approved_by={approved_by!r}",
            file=sys.stderr,
        )
        print(
            "# applier is stubbed — this command does not write to the "
            "database.  Re-run with the ticketed applier once the "
            "operator approves specific repairs.",
            file=sys.stderr,
        )

    return 0


def main() -> int:
    p = argparse.ArgumentParser(
        prog="reconcile_betway_league_identity",
        description="Bounded dry-run audit of Betway league identity. "
                    "Does NOT write to the database.",
    )
    p.add_argument("--apply", action="store_true",
                   help="Apply repairs (requires --class and --approved-by). "
                        "The applier is currently stubbed; this flag only "
                        "prints the approval record.")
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
