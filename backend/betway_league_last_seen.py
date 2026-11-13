"""
betway_league_last_seen.py — unified "when was this league last on
Betway's menu?" ledger.

Both ``betway_availability.refresh_once`` (5-min scrape of Betway's
soccer landing + per-league hubs) and ``betway_catalog_sync`` (daily
exhaustive discovery) write here.  The autopilot pre-filter and the
``betway_supported_leagues.verdict`` guard then reject leagues that
haven't been confirmed on Betway's live menu in the last 48 hours —
closes the EFL-Trophy-style failure mode where a league was mapped
decades ago but Betway no longer carries it.

Collection: ``betway_league_last_seen``
    { _id, country_normalized, normalized,
      display_country, display_name,
      last_seen_at, source }
Unique index on (country_normalized, normalized).
"""
from __future__ import annotations

import logging
import re
import unicodedata
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Iterable, List, Optional, Set, Tuple

logger = logging.getLogger(__name__)

COLLECTION = "betway_league_last_seen"
RECENT_SEEN_HOURS = 48
_INDEX_CREATED = False

# Keep in sync with betway_supported_leagues._COUNTRY_KEY_ALIASES so the
# normalized country keys we store here match what ``verdict()`` looks
# up with.  Without this alias, an MLS fixture would be stored under
# country_normalized="usa" but queried as "unitedstates", so the 48h
# seen-guard would permanently reject an actively-listed league.
# Keep in sync with betway_supported_leagues._COUNTRY_KEY_ALIASES so the
# normalized country keys we store here match what ``verdict()`` looks
# up with.  Without this alias, an MLS fixture would be stored under
# country_normalized="usa" but queried as "unitedstates", so the 48h
# seen-guard would permanently reject an actively-listed league.
#
# 2026-11 (identity integration) — kept as a bootstrap fallback only;
# the primary path is through
# :func:`betway_league_identity.country_match_key`, which also handles
# Türkiye/Turkey, South Korea/Korea Republic, FYR/North Macedonia,
# Côte d'Ivoire/Ivory Coast and other variants that used to fail the
# recency gate silently.
_COUNTRY_KEY_ALIASES = {
    "usa": "unitedstates",
}


def _strip_accents(s: str) -> str:
    s = unicodedata.normalize("NFKD", s or "")
    return "".join(c for c in s if not unicodedata.combining(c))


def _norm(value: Optional[str]) -> str:
    """Lowercase alnum-only (matches betway_supported_leagues._key).

    Delegates to :func:`betway_league_identity.league_match_key` so
    every writer and reader of this ledger converges on one
    normalisation.
    """
    try:
        from betway_league_identity import league_match_key
        return league_match_key(value)
    except Exception:
        return re.sub(r"[^a-z0-9]+", "", _strip_accents((value or "").lower())).strip()


def _country_norm(value: Optional[str]) -> str:
    """Country-aware norm — same alias map
    ``betway_supported_leagues._country_key`` applies, so the stored
    key matches what ``verdict()`` queries with."""
    try:
        from betway_league_identity import country_match_key
        ck = country_match_key(value)
        if ck:
            return ck
    except Exception:
        pass
    ck = _norm(value)
    return _COUNTRY_KEY_ALIASES.get(ck, ck)


async def ensure_indexes(db) -> None:
    global _INDEX_CREATED
    if _INDEX_CREATED:
        return
    try:
        await db[COLLECTION].create_index(
            [("country_normalized", 1), ("normalized", 1)],
            unique=True,
            name="country_league_unique",
        )
        _INDEX_CREATED = True
    except Exception as e:  # pragma: no cover
        logger.debug(f"[league_last_seen] index ensure skipped: {e}")


async def touch(db, country: Optional[str], name: Optional[str],
                *, source: str = "refresh") -> None:
    """Upsert last_seen_at for a single (country, league) pair."""
    nk = _norm(name)
    if not nk:
        return
    ck = _country_norm(country)
    await ensure_indexes(db)
    now = datetime.now(timezone.utc)
    try:
        await db[COLLECTION].update_one(
            {"country_normalized": ck, "normalized": nk},
            {
                "$set": {
                    "last_seen_at": now,
                    "display_country": country or "",
                    "display_name": name or "",
                    "source": source,
                },
                "$setOnInsert": {
                    "country_normalized": ck,
                    "normalized": nk,
                    "first_seen_at": now,
                },
            },
            upsert=True,
        )
    except Exception as e:
        logger.warning(f"[league_last_seen] touch failed {name!r}: {e}")


async def touch_many(db, pairs: Iterable[Tuple[Optional[str], Optional[str]]],
                     *, source: str = "refresh") -> int:
    """Upsert many at once.  ``pairs`` yields ``(country, name)`` tuples."""
    await ensure_indexes(db)
    now = datetime.now(timezone.utc)
    n = 0
    for country, name in pairs:
        nk = _norm(name)
        if not nk:
            continue
        ck = _country_norm(country)
        try:
            await db[COLLECTION].update_one(
                {"country_normalized": ck, "normalized": nk},
                {
                    "$set": {
                        "last_seen_at": now,
                        "display_country": country or "",
                        "display_name": name or "",
                        "source": source,
                    },
                    "$setOnInsert": {
                        "country_normalized": ck,
                        "normalized": nk,
                        "first_seen_at": now,
                    },
                },
                upsert=True,
            )
            n += 1
        except Exception as e:
            logger.debug(f"[league_last_seen] touch_many row failed: {e}")
    return n


async def was_seen_recently(db, country: Optional[str], name: Optional[str],
                            hours: int = RECENT_SEEN_HOURS) -> bool:
    nk = _norm(name)
    if not nk:
        return False
    ck = _country_norm(country)
    cutoff = datetime.now(timezone.utc) - timedelta(hours=hours)
    try:
        doc = await db[COLLECTION].find_one(
            {"country_normalized": ck, "normalized": nk,
             "last_seen_at": {"$gte": cutoff}},
            {"_id": 1},
        )
        return doc is not None
    except Exception as e:
        logger.warning(f"[league_last_seen] query failed: {e}")
        # Fail-open: if the ledger itself is unavailable we don't want
        # to drop every leg.
        return True


async def recently_seen_keys(db, hours: int = RECENT_SEEN_HOURS) -> Set[Tuple[str, str]]:
    """Return the set of ``(country_norm, league_norm)`` pairs seen on
    Betway's menu in the last ``hours``.  Used by
    :func:`betway_supported_leagues.get_history` to pre-filter the
    whitelist to currently-listed leagues."""
    cutoff = datetime.now(timezone.utc) - timedelta(hours=hours)
    out: Set[Tuple[str, str]] = set()
    try:
        cursor = db[COLLECTION].find(
            {"last_seen_at": {"$gte": cutoff}},
            {"_id": 0, "country_normalized": 1, "normalized": 1},
        )
        async for row in cursor:
            ck = row.get("country_normalized") or ""
            nk = row.get("normalized") or ""
            if nk:
                out.add((ck, nk))
    except Exception as e:
        logger.warning(f"[league_last_seen] recently_seen_keys failed: {e}")
    return out


async def leagues_seen_for_country(
    db, country: Optional[str], hours: int = RECENT_SEEN_HOURS,
) -> List[Dict[str, Any]]:
    """Return every league seen on Betway's menu for the given country
    in the last ``hours``.  Used by the League-review history card to
    show the user the alternatives when a leg fails with
    ``league_not_found``."""
    ck = _country_norm(country)
    cutoff = datetime.now(timezone.utc) - timedelta(hours=hours)
    out: List[Dict[str, Any]] = []
    try:
        cursor = db[COLLECTION].find(
            {"country_normalized": ck, "last_seen_at": {"$gte": cutoff}},
            {"_id": 0, "display_name": 1, "normalized": 1,
             "last_seen_at": 1, "source": 1},
        ).sort("display_name", 1)
        async for row in cursor:
            name = row.get("display_name") or row.get("normalized") or ""
            if not name:
                continue
            lsa = row.get("last_seen_at")
            out.append({
                "name": name,
                "normalized": row.get("normalized") or "",
                "last_seen_at": lsa.isoformat() if hasattr(lsa, "isoformat") else lsa,
                "source": row.get("source") or "",
            })
    except Exception as e:
        logger.warning(f"[league_last_seen] leagues_for_country failed: {e}")
    return out


async def build_reconcile_plan(db) -> List[Dict[str, Any]]:
    """Return the explicit migration plan for this ledger.

    Every entry is a dict with the full shape required by the
    reconciliation CLI (collection, original ``_id``, complete
    original document, proposed update, canonical destination, intended
    deletion, reason).  The plan is the single source of truth: the
    dry-run report, the backup and ``apply_reconcile_plan`` must all
    consume the SAME plan.  Legacy rows that produce no whitelist
    duplicate still appear here as long as their stored
    ``country_normalized`` disagrees with the shared-identity key.

    Plan entry shape::

        {
          "collection":               "betway_league_last_seen",
          "original_id":              <_id>,
          "original_doc":             {...full doc...},
          "action":                   "merge_delete" | "rename",
          "proposed_update":          {<$set payload>},
          "canonical_destination_id": <_id> | None,
          "canonical_destination_doc":{...} | None,
          "intended_deletion":        True | False,
          "reason":                   "legacy_country_key=... → ...",
          "legacy_filter":            {"country_normalized": ..., "normalized": ...},
          "canonical_filter":         {"country_normalized": ..., "normalized": ...},
        }
    """
    try:
        from betway_league_identity import country_match_key
    except Exception:
        return []
    await ensure_indexes(db)
    plan: List[Dict[str, Any]] = []
    try:
        cursor = db[COLLECTION].find({})
        async for row in cursor:
            legacy_ck = row.get("country_normalized") or ""
            canonical_ck = country_match_key(
                row.get("display_country") or legacy_ck,
            )
            if not canonical_ck or canonical_ck == legacy_ck:
                continue
            nk = row.get("normalized") or ""
            if not nk:
                continue
            legacy_filter = {"country_normalized": legacy_ck, "normalized": nk}
            canonical_filter = {
                "country_normalized": canonical_ck, "normalized": nk,
            }
            try:
                existing = await db[COLLECTION].find_one(canonical_filter)
            except Exception:
                existing = None
            if existing is not None:
                # Merge — preserve earliest first_seen_at and latest
                # last_seen_at, then delete the legacy row.
                set_doc: Dict[str, Any] = {}
                fs_old = existing.get("first_seen_at")
                fs_new = row.get("first_seen_at")
                if fs_old and fs_new and fs_new < fs_old:
                    set_doc["first_seen_at"] = fs_new
                elif not fs_old and fs_new:
                    set_doc["first_seen_at"] = fs_new
                ls_old = existing.get("last_seen_at")
                ls_new = row.get("last_seen_at")
                if ls_old and ls_new and ls_new > ls_old:
                    set_doc["last_seen_at"] = ls_new
                elif not ls_old and ls_new:
                    set_doc["last_seen_at"] = ls_new
                # Preserve disable flags, disable_reason, and source
                # provenance if the canonical row lacks them.  Apply
                # repeats these checks against the LIVE canonical row,
                # so even if the row changes between build and apply
                # we never silently clobber an existing flag.
                for flag in ("disabled", "manually_disabled", "auto_disabled"):
                    if row.get(flag) and not existing.get(flag):
                        set_doc[flag] = row.get(flag)
                if row.get("disable_reason") and not existing.get("disable_reason"):
                    set_doc["disable_reason"] = row.get("disable_reason")
                if row.get("source") and not existing.get("source"):
                    set_doc["source"] = row.get("source")
                plan.append({
                    "collection": COLLECTION,
                    "original_id": row.get("_id"),
                    "original_doc": {k: v for k, v in row.items()},
                    "action": "merge_delete",
                    "proposed_update": {"$set": set_doc} if set_doc else {},
                    "canonical_destination_id": existing.get("_id"),
                    "canonical_destination_doc": {
                        k: v for k, v in existing.items()
                    },
                    "intended_deletion": True,
                    "reason": (
                        f"country_normalized={legacy_ck!r}→{canonical_ck!r}: "
                        "canonical row exists, merge timestamps then delete legacy"
                    ),
                    "legacy_filter": legacy_filter,
                    "canonical_filter": canonical_filter,
                })
            else:
                plan.append({
                    "collection": COLLECTION,
                    "original_id": row.get("_id"),
                    "original_doc": {k: v for k, v in row.items()},
                    "action": "rename",
                    "proposed_update": {
                        "$set": {"country_normalized": canonical_ck},
                    },
                    "canonical_destination_id": None,
                    "canonical_destination_doc": None,
                    "intended_deletion": False,
                    "reason": (
                        f"country_normalized={legacy_ck!r}→{canonical_ck!r}: "
                        "no canonical row yet, rename in place"
                    ),
                    "legacy_filter": legacy_filter,
                    "canonical_filter": canonical_filter,
                })
    except Exception as e:
        logger.warning(f"[league_last_seen] plan build failed: {e}")
    return plan


def _legacy_fingerprint(doc: Dict[str, Any]) -> Tuple[Any, Any, Any]:
    """Minimal fingerprint used for stale-plan detection.  The plan
    carries ``original_doc`` as a snapshot; at apply time we re-fetch
    the legacy row and compare these three fields.  If any differs,
    somebody wrote to the row between build and apply — do NOT trust
    the stored plan.  (Timestamps + source are enough: the collection
    is uniquely keyed on ``(country_normalized, normalized)`` so no
    other identity-defining field can silently drift under us.)
    """
    return (
        doc.get("first_seen_at"),
        doc.get("last_seen_at"),
        doc.get("source"),
    )


async def apply_reconcile_plan(
    db,
    plan: List[Dict[str, Any]],
    *,
    is_backed_up=None,
) -> Dict[str, Any]:
    """Apply a plan previously built by :func:`build_reconcile_plan`.

    Hardened writer — every entry goes through:

      1. backup predicate (``is_backed_up``) — refuse without a verified
         backup; flagged as ``skipped_no_backup``.
      2. stale detection — re-read the legacy doc under its filter;
         if it's gone or any fingerprint field differs from the plan's
         ``original_doc`` snapshot the entry is ``skipped_stale``.
      3. action:
         * ``rename`` — refuse if a canonical row has appeared since
           the plan was built (``skipped_stale``); otherwise rewrite
           the country key on the legacy row and verify matched_count.
         * ``merge_delete`` — refuse if the canonical destination is
           gone (``failed``); preserve earliest ``first_seen_at``,
           latest ``last_seen_at``, every disable flag + disable_reason
           from the live legacy row; verify the update matched; verify
           the canonical row is still present; **only then** delete
           the legacy row and verify ``deleted_count == 1``.

    Returns::

        {"scanned", "migrated", "merged",
         "skipped_no_backup", "skipped_stale",
         "failed", "deleted_legacy", "status"}

    where ``status`` is one of ``"ok" | "incomplete" | "failed"``.
    ``ok`` means every eligible entry applied cleanly.  ``incomplete``
    means at least one entry was skipped (no backup / stale / dropped
    canonical) — the caller SHOULD re-run after re-planning.
    ``failed`` means at least one entry raised during the write path.

    Idempotent — a re-run against an already-reconciled ledger finds
    no legacy row and reports every entry as ``skipped_stale``.
    """
    stats: Dict[str, Any] = {
        "scanned": 0, "migrated": 0, "merged": 0,
        "skipped_no_backup": 0, "skipped_stale": 0,
        "failed": 0, "deleted_legacy": 0,
    }
    status = "ok"
    for entry in plan:
        if entry.get("collection") != COLLECTION:
            continue
        stats["scanned"] += 1

        if is_backed_up is not None and not is_backed_up(entry):
            stats["skipped_no_backup"] += 1
            status = "incomplete"
            logger.warning(
                "[league_last_seen] apply skipped — no backup for %s",
                entry.get("legacy_filter"),
            )
            continue

        legacy_filter = entry.get("legacy_filter") or {}
        canonical_filter = entry.get("canonical_filter") or {}
        original_doc = entry.get("original_doc") or {}

        # Stale detection — re-read the legacy row.
        try:
            live_legacy = await db[COLLECTION].find_one(legacy_filter)
        except Exception as e:
            logger.warning(
                "[league_last_seen] legacy re-read failed for %s: %s",
                legacy_filter, e,
            )
            stats["failed"] += 1
            status = "failed"
            continue

        if live_legacy is None:
            # Row already gone — either the plan already executed
            # or an operator deleted it.  Not a write path we can
            # safely assume succeeded; mark stale and keep going.
            stats["skipped_stale"] += 1
            # Not a hard failure — a prior successful run would land
            # here.  Keep status unchanged so re-runs after a clean
            # apply still report ``ok``.
            continue

        if _legacy_fingerprint(live_legacy) != _legacy_fingerprint(original_doc):
            logger.warning(
                "[league_last_seen] stale plan for %s — live row drifted "
                "since plan was built; skipping",
                legacy_filter,
            )
            stats["skipped_stale"] += 1
            status = "incomplete"
            continue

        action = entry.get("action")
        try:
            if action == "merge_delete":
                # Canonical must still exist — never delete legacy if
                # the merge destination disappeared.
                live_canonical = await db[COLLECTION].find_one(
                    canonical_filter,
                )
                if live_canonical is None:
                    logger.warning(
                        "[league_last_seen] canonical missing at apply time "
                        "for %s — refusing to delete legacy",
                        canonical_filter,
                    )
                    stats["failed"] += 1
                    status = "incomplete"
                    continue

                set_payload: Dict[str, Any] = dict(
                    (entry.get("proposed_update") or {}).get("$set") or {}
                )
                # Preserve disable flags + reasons + source provenance
                # from the live legacy row if the canonical lacks them.
                # Timestamps already covered by build_reconcile_plan.
                for flag in ("disabled", "manually_disabled", "auto_disabled"):
                    if live_legacy.get(flag) and not live_canonical.get(flag):
                        set_payload[flag] = live_legacy.get(flag)
                if (live_legacy.get("disable_reason")
                        and not live_canonical.get("disable_reason")):
                    set_payload["disable_reason"] = live_legacy.get("disable_reason")
                if (live_legacy.get("source")
                        and not live_canonical.get("source")):
                    set_payload["source"] = live_legacy.get("source")

                if set_payload:
                    upd = await db[COLLECTION].update_one(
                        canonical_filter, {"$set": set_payload},
                    )
                    if getattr(upd, "matched_count", 0) < 1:
                        logger.warning(
                            "[league_last_seen] canonical update matched=0 for %s",
                            canonical_filter,
                        )
                        stats["failed"] += 1
                        status = "failed"
                        continue

                # Re-verify canonical is still present — otherwise the
                # update may have been against a transient row.  Only
                # then may we delete the legacy row.
                verify = await db[COLLECTION].find_one(canonical_filter)
                if verify is None:
                    stats["failed"] += 1
                    status = "failed"
                    continue

                dres = await db[COLLECTION].delete_one(legacy_filter)
                if getattr(dres, "deleted_count", 0) < 1:
                    logger.warning(
                        "[league_last_seen] legacy delete count=0 for %s",
                        legacy_filter,
                    )
                    stats["failed"] += 1
                    status = "failed"
                    continue
                stats["deleted_legacy"] += 1
                stats["merged"] += 1

            elif action == "rename":
                # Canonical collision check — a canonical row must NOT
                # have appeared in the meantime, otherwise the rename
                # would create a duplicate.
                collision = await db[COLLECTION].find_one(canonical_filter)
                if collision is not None:
                    logger.warning(
                        "[league_last_seen] canonical collision during "
                        "rename for %s — re-plan required",
                        canonical_filter,
                    )
                    stats["skipped_stale"] += 1
                    status = "incomplete"
                    continue

                set_payload = (entry.get("proposed_update") or {}).get("$set") or {}
                upd = await db[COLLECTION].update_one(
                    legacy_filter, {"$set": set_payload},
                )
                if getattr(upd, "matched_count", 0) < 1:
                    logger.warning(
                        "[league_last_seen] rename matched=0 for %s",
                        legacy_filter,
                    )
                    stats["failed"] += 1
                    status = "failed"
                    continue
                stats["migrated"] += 1

            else:
                logger.warning(
                    "[league_last_seen] unknown action %r for %s",
                    action, legacy_filter,
                )
                stats["failed"] += 1
                status = "failed"

        except Exception as e:
            logger.warning(
                "[league_last_seen] apply failed for %s: %s",
                legacy_filter, e,
            )
            stats["failed"] += 1
            status = "failed"

    stats["status"] = status
    return stats


async def reconcile_stored_keys(db) -> Dict[str, int]:
    """Legacy entry point — builds a plan, applies it unconditionally.

    New callers MUST go through ``build_reconcile_plan`` →
    backup → ``apply_reconcile_plan`` so every document that will
    change is backed up BEFORE the write.  This wrapper exists only
    for in-process tests and already-safe call sites that don't need
    a backup round-trip.
    """
    plan = await build_reconcile_plan(db)
    return await apply_reconcile_plan(db, plan)


__all__ = [
    "COLLECTION",
    "RECENT_SEEN_HOURS",
    "ensure_indexes",
    "touch",
    "touch_many",
    "was_seen_recently",
    "recently_seen_keys",
    "leagues_seen_for_country",
    "reconcile_stored_keys",
    "build_reconcile_plan",
    "apply_reconcile_plan",
]
