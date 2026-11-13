"""Iter 275e — Daily Betway league catalog monitor.

Runs once every 24h.  Scrapes betway.com/sports/cat/soccer via the
existing Playwright infrastructure (`betway_availability._discover_betway_leagues`),
diffs the discovered {country, league} pairs against the curated
`BETWAY_KNOWN_LEAGUES` catalog + already-stored extensions, and
**appends** any new entries to `db.betway_league_extensions`.

Contract (per user request):
  • ADD-ONLY.  Never delete or overwrite catalog entries — even if
    Betway temporarily stops listing a league we already know about.
  • Idempotent.  Running the sync twice in a row is a no-op.
  • Additions are read by `betway_league_filter` at match time so the
    x5 / Top20 / EasyWin / Slips / Digest pipelines pick them up
    without a redeploy.

DB shape (`db.betway_league_extensions`):
    { _id: ObjectId,
      country: "France",
      country_slug: "france",
      name: "Coupe de la Ligue",
      slug: "coupe-de-la-ligue",
      normalized: "coupedelaligue",
      country_normalized: "france",
      first_seen_at: <iso datetime>,
      last_seen_at: <iso datetime>,
      source: "auto-scrape" }
"""
from __future__ import annotations

import logging
import re
from datetime import datetime, timezone
from typing import Any, Dict, List, Tuple

logger = logging.getLogger(__name__)

EXT_COLLECTION = "betway_league_extensions"


def _norm(s: str) -> str:
    """League match-key — thin wrapper around the shared identity
    module so writers in the catalog and the whitelist / ledger /
    availability readers agree on one spelling.
    """
    try:
        from betway_league_identity import league_match_key
        return league_match_key(s)
    except Exception:
        return re.sub(r"[^a-z0-9]+", "", (s or "").lower()).strip()


def _country_norm(s: str) -> str:
    """Country match-key honouring the shared alias map (USA →
    United States, Türkiye → Turkey, South Korea / Korea Republic,
    FYR / North Macedonia, Côte d'Ivoire / Ivory Coast).  Falls
    through to :func:`_norm` if the identity module isn't loadable.
    """
    try:
        from betway_league_identity import country_match_key
        ck = country_match_key(s)
        if ck:
            return ck
    except Exception:
        pass
    return _norm(s)


def _country_from_slug(slug: str) -> str:
    """Convert a Betway URL country slug (`en-gb`, `argentina`,
    `south-korea`) into a human-readable country name (`England`,
    `Argentina`, `South Korea`).  Uses a hand-picked map for the
    handful of shortened forms Betway uses and title-cases the rest.
    """
    if not slug:
        return ""
    manual = {
        "en-gb": "England",
        "en-ca": "Canada",
        "usa": "USA",
        "uae": "UAE",
        "world": "World",
        "international": "World",
        "international-club": "World",
        "uefa-club-competitions": "World",
        "concacaf-club-competitions": "World",
        "afc-club-competitions": "World",
        "caf-club-competitions": "World",
        "conmebol-club-competitions": "World",
        "fifa-club-competitions": "World",
        "south-korea": "South Korea",
        "north-macedonia": "North Macedonia",
        "bosnia-and-herzegovina": "Bosnia and Herzegovina",
        "northern-ireland": "Northern Ireland",
    }
    key = slug.lower()
    if key in manual:
        return manual[key]
    return " ".join(part.capitalize() for part in key.split("-"))


def _prettify_league(slug_or_name: str) -> str:
    """Turn a Betway URL slug (`copa-do-brasil`) or anchor text into a
    title-cased league name.  Anchor text already looks like a real
    name; slugs need de-hyphenation.
    """
    if not slug_or_name:
        return ""
    s = slug_or_name.strip()
    if "-" in s and s.islower():
        s = " ".join(part.capitalize() for part in s.split("-"))
    return s


def _existing_keys() -> set:
    """{(country_norm, league_norm)} from the built-in catalog.

    Uses ``_country_norm`` on the country axis so a legacy catalog
    entry with ``country='USA'`` matches a new discovery with
    ``country='United States'`` (and Türkiye/Turkey, etc.).
    """
    try:
        from betway_league_catalog import BETWAY_KNOWN_LEAGUES
    except Exception:
        return set()
    return {
        (_country_norm(e.get("country") or ""), _norm(e.get("name") or ""))
        for e in BETWAY_KNOWN_LEAGUES
        if e.get("name")
    }


async def _existing_extension_keys(db) -> set:
    keys = set()
    try:
        async for doc in db[EXT_COLLECTION].find({}, {
            "_id": 0, "country_normalized": 1, "normalized": 1,
        }):
            keys.add((doc.get("country_normalized") or "", doc.get("normalized") or ""))
    except Exception as e:
        logger.warning("[catalog-sync] failed to read extensions: %s", e)
    return keys


async def sync_betway_catalog(db) -> Dict[str, Any]:
    """Discover Betway leagues, add any new (country, league) pairs.

    Returns a summary dict — safe to log.  Never raises: the caller is
    a cron loop that must survive a Playwright / proxy blip.
    """
    started_at = datetime.now(timezone.utc)
    summary: Dict[str, Any] = {
        "started_at": started_at.isoformat(),
        "discovered": 0,
        "already_known": 0,
        "added": 0,
        "seen_touched": 0,
        "additions": [],
        "error": None,
    }

    # Discover via the existing Playwright helper.  This does its own
    # proxy / browser lifecycle handling.
    try:
        from betway_availability import _launch, _scrub_overlays, _discover_betway_leagues
    except Exception as e:
        summary["error"] = f"import: {e}"
        return summary

    discovered_raw: Dict[str, str] = {}
    try:
        pw, browser, page = await _launch(headless=True, slowmo_ms=0)
        try:
            try:
                await page.goto(
                    "https://betway.com/g/en-ca/sports",
                    wait_until="domcontentloaded", timeout=25000,
                )
                await _scrub_overlays(page)
            except Exception:
                pass
            discovered_raw = await _discover_betway_leagues(page) or {}
        finally:
            try:
                await browser.close()
            except Exception:
                pass
            try:
                await pw.stop()
            except Exception:
                pass
    except Exception as e:
        summary["error"] = f"scrape: {e}"
        return summary

    if not discovered_raw:
        summary["error"] = "no leagues discovered (proxy blocked / betway empty)"
        return summary

    # discovered_raw is {normalized_anchor_text: "/grp/soccer/{country}/{league}"}.
    # Build our canonical (country, name) pairs.
    parsed: List[Tuple[str, str, str, str]] = []
    for anchor_norm, path in discovered_raw.items():
        m = re.search(r"/grp/soccer/([^/]+)/([^/]+)", path or "")
        if not m:
            continue
        country_slug, league_slug = m.group(1), m.group(2)
        country_name = _country_from_slug(country_slug)
        # Prefer the anchor text if it looks reasonable, else the slug.
        # `anchor_norm` is the already-normalised anchor text — we need
        # to recover a display-friendly variant.  Fall back to the slug.
        league_name = _prettify_league(league_slug)
        parsed.append((country_name, league_name, country_slug, league_slug))

    summary["discovered"] = len(parsed)

    catalog_keys = _existing_keys()
    ext_keys = await _existing_extension_keys(db)
    now = datetime.now(timezone.utc)

    additions: List[Dict[str, Any]] = []
    seen_touched = 0
    for country, name, country_slug, league_slug in parsed:
        # 2026-11-13 — country axis uses ``_country_norm`` (shared
        # identity) so Türkiye vs Turkey, USA vs United States,
        # South Korea vs Korea Republic, FYR vs North Macedonia all
        # collapse to one scoped key.  Previously the catalog could
        # grow a duplicate extension row every time a Betway anchor
        # used a different spelling of the same country.
        cn = _country_norm(country)
        ln = _norm(name)
        if not cn or not ln:
            continue
        key = (cn, ln)
        if key in catalog_keys or key in ext_keys:
            # Already known — just bump last_seen_at when it's an
            # extension so we know the sync is still confirming it.
            if key in ext_keys:
                try:
                    await db[EXT_COLLECTION].update_one(
                        {"country_normalized": cn, "normalized": ln},
                        {"$set": {"last_seen_at": now}},
                    )
                    seen_touched += 1
                except Exception:
                    pass
            summary["already_known"] += 1
            continue

        additions.append({
            "country": country,
            "country_slug": country_slug,
            "name": name,
            "slug": league_slug,
            "normalized": ln,
            "country_normalized": cn,
            "first_seen_at": now,
            "last_seen_at": now,
            "source": "auto-scrape",
        })
        # Track locally so we don't insert duplicates within the same
        # sync pass (a single Betway hub occasionally lists the same
        # league under two anchor variants).
        ext_keys.add(key)

    if additions:
        try:
            await db[EXT_COLLECTION].insert_many(additions, ordered=False)
        except Exception as e:
            logger.warning("[catalog-sync] insert_many partial: %s", e)

    # Ensure a helpful index exists so filter-time lookups are cheap.
    try:
        await db[EXT_COLLECTION].create_index(
            [("country_normalized", 1), ("normalized", 1)],
            unique=True,
            name="betway_ext_country_league_unique",
        )
    except Exception:
        pass

    summary["added"] = len(additions)
    summary["seen_touched"] = seen_touched
    summary["additions"] = [
        {"country": a["country"], "name": a["name"], "slug": a["slug"]}
        for a in additions
    ]

    # 2026-11 (EFL Trophy fix) — stamp every discovered league in the
    # unified `betway_league_last_seen` ledger too, not just extensions.
    # The 48h-seen guard in supported_leagues.verdict + autopilot
    # pre-filter reads from that ledger and must see catalog leagues
    # (which never flow through the extensions table) as "live".
    try:
        import betway_league_last_seen as _lls
        pairs = [(country, name) for (country, name, _, _) in parsed]
        if pairs:
            await _lls.touch_many(db, pairs, source="catalog_sync")
    except Exception as e:
        logger.warning("[catalog-sync] last_seen stamping failed: %s", e)
    logger.info(
        "[catalog-sync] discovered=%d, already_known=%d, added=%d",
        summary["discovered"], summary["already_known"], summary["added"],
    )
    return summary


async def build_reconcile_plan(db) -> List[Dict[str, Any]]:
    """Return the explicit migration plan for the catalog extensions.

    Mirrors :func:`betway_league_last_seen.build_reconcile_plan`:
    every row whose stored ``country_normalized`` disagrees with the
    shared-identity key appears as a plan entry — regardless of
    whether the whitelist shows a duplicate for the same scope.

    Plan entry shape::

        {
          "collection":               EXT_COLLECTION,
          "original_id":              <_id>,
          "original_doc":             {...full doc...},
          "action":                   "merge_delete" | "rename",
          "proposed_update":          {"$set": {...}},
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
    plan: List[Dict[str, Any]] = []
    try:
        cursor = db[EXT_COLLECTION].find({})
        async for row in cursor:
            legacy_ck = row.get("country_normalized") or ""
            canonical_ck = country_match_key(
                row.get("country") or legacy_ck,
            )
            if not canonical_ck or canonical_ck == legacy_ck:
                continue
            ln = row.get("normalized") or ""
            if not ln:
                continue
            legacy_filter = {"country_normalized": legacy_ck, "normalized": ln}
            canonical_filter = {
                "country_normalized": canonical_ck, "normalized": ln,
            }
            try:
                existing = await db[EXT_COLLECTION].find_one(canonical_filter)
            except Exception:
                existing = None
            if existing is not None:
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
                for flag in ("disabled", "manually_disabled", "auto_disabled"):
                    if row.get(flag) and not existing.get(flag):
                        set_doc[flag] = row.get(flag)
                if row.get("disable_reason") and not existing.get("disable_reason"):
                    set_doc["disable_reason"] = row.get("disable_reason")
                plan.append({
                    "collection": EXT_COLLECTION,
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
                        "canonical extension exists, merge flags/timestamps then delete"
                    ),
                    "legacy_filter": legacy_filter,
                    "canonical_filter": canonical_filter,
                })
            else:
                plan.append({
                    "collection": EXT_COLLECTION,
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
                        "no canonical extension yet, rename in place"
                    ),
                    "legacy_filter": legacy_filter,
                    "canonical_filter": canonical_filter,
                })
    except Exception as e:
        logger.warning("[catalog-sync] plan build failed: %s", e)
    return plan


async def apply_reconcile_plan(
    db,
    plan: List[Dict[str, Any]],
    *,
    is_backed_up=None,
) -> Dict[str, int]:
    """Apply a plan produced by :func:`build_reconcile_plan`.  If
    ``is_backed_up`` returns False for an entry it is skipped — a
    missing backup must never be rewritten through."""
    scanned = migrated = merged = skipped = 0
    for entry in plan:
        if entry.get("collection") != EXT_COLLECTION:
            continue
        scanned += 1
        if is_backed_up is not None and not is_backed_up(entry):
            skipped += 1
            logger.warning(
                "[catalog-sync] apply skipped — no backup for %s",
                entry.get("legacy_filter"),
            )
            continue
        try:
            if entry.get("action") == "merge_delete":
                set_payload = (entry.get("proposed_update") or {}).get("$set") or {}
                if set_payload:
                    await db[EXT_COLLECTION].update_one(
                        entry["canonical_filter"],
                        {"$set": set_payload},
                    )
                await db[EXT_COLLECTION].delete_one(entry["legacy_filter"])
                merged += 1
            elif entry.get("action") == "rename":
                set_payload = (entry.get("proposed_update") or {}).get("$set") or {}
                await db[EXT_COLLECTION].update_one(
                    entry["legacy_filter"],
                    {"$set": set_payload},
                )
                migrated += 1
            else:
                skipped += 1
        except Exception as e:
            logger.warning(
                "[catalog-sync] apply failed for %s: %s",
                entry.get("legacy_filter"), e,
            )
            skipped += 1
    return {"scanned": scanned, "migrated": migrated,
            "merged": merged, "skipped": skipped}


async def reconcile_stored_keys(db) -> Dict[str, int]:
    """Legacy entry point — builds a plan and applies it in one shot.
    New callers MUST go through build/backup/apply.
    """
    plan = await build_reconcile_plan(db)
    return await apply_reconcile_plan(db, plan)
