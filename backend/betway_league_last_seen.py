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


async def reconcile_stored_keys(db) -> Dict[str, int]:
    """Merge rows whose stored ``country_normalized`` key disagrees with
    the shared identity's ``country_match_key`` into the identity-key
    row.  Preserves the EARLIEST ``first_seen_at`` and the LATEST
    ``last_seen_at`` so freshness evidence isn't silently refreshed
    (violating the "missing capture data must not become proof of
    availability" invariant).  Never mutates rows whose stored key
    already matches the identity key.  Returns a counter dict useful
    for the reconciliation CLI / tests.

    Legacy rows this handles:

      * ``country_normalized == 'usa'`` → ``'unitedstates'`` (was the
        only hand-coded alias before the identity module).
      * ``country_normalized == 'turkiye'`` → ``'turkey'``.
      * ``country_normalized == 'korearepublic'`` → ``'southkorea'``.
      * ``country_normalized == 'fyrmacedonia'`` / ``'macedonia'``
        → ``'northmacedonia'``.
      * ``country_normalized == 'cotedivoire'`` → ``'ivorycoast'``.
      * Any other legacy spelling that normalises to a different
        identity key.

    Idempotent — re-running the reconcile on an already-reconciled
    ledger reports ``migrated=0``.
    """
    try:
        from betway_league_identity import country_match_key
    except Exception:
        return {"scanned": 0, "migrated": 0, "merged": 0, "skipped": 0}
    await ensure_indexes(db)

    scanned = migrated = merged = skipped = 0
    try:
        cursor = db[COLLECTION].find(
            {},
            {"_id": 0, "country_normalized": 1, "normalized": 1,
             "display_country": 1, "display_name": 1,
             "first_seen_at": 1, "last_seen_at": 1, "source": 1},
        )
        async for row in cursor:
            scanned += 1
            legacy_ck = row.get("country_normalized") or ""
            canonical_ck = country_match_key(row.get("display_country") or legacy_ck)
            if not canonical_ck or canonical_ck == legacy_ck:
                skipped += 1
                continue
            nk = row.get("normalized") or ""
            if not nk:
                skipped += 1
                continue
            # Does the canonical row already exist?
            try:
                existing = await db[COLLECTION].find_one(
                    {"country_normalized": canonical_ck, "normalized": nk},
                    {"_id": 0, "first_seen_at": 1, "last_seen_at": 1},
                )
            except Exception:
                existing = None
            if existing is not None:
                # Merge — keep the EARLIER first_seen_at and the
                # LATER last_seen_at.  No last_seen bumps are made
                # here (observation-data integrity invariant).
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
                try:
                    if set_doc:
                        await db[COLLECTION].update_one(
                            {"country_normalized": canonical_ck, "normalized": nk},
                            {"$set": set_doc},
                        )
                    await db[COLLECTION].delete_one(
                        {"country_normalized": legacy_ck, "normalized": nk},
                    )
                    merged += 1
                except Exception as e:
                    logger.warning(
                        f"[league_last_seen] merge failed "
                        f"{(legacy_ck, nk)}→{(canonical_ck, nk)}: {e}"
                    )
            else:
                # Rename in-place by rewriting the key.  Preserves
                # every other field, so disabled-preference / source
                # provenance are untouched.
                try:
                    await db[COLLECTION].update_one(
                        {"country_normalized": legacy_ck, "normalized": nk},
                        {"$set": {"country_normalized": canonical_ck}},
                    )
                    migrated += 1
                except Exception as e:
                    logger.warning(
                        f"[league_last_seen] rename failed "
                        f"{(legacy_ck, nk)}→{(canonical_ck, nk)}: {e}"
                    )
    except Exception as e:
        logger.warning(f"[league_last_seen] reconcile scan failed: {e}")
    return {"scanned": scanned, "migrated": migrated,
            "merged": merged, "skipped": skipped}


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
]
