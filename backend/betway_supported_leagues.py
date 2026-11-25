"""Betway-supported leagues filter — DB-backed whitelist edition.

Used by Single bets, X5 Rollover, Top-20 Elite Rollover and the X5 list.

A game is kept iff:
  1. Its (country + Betway league name OR country + any app alias)
     matches a row in `betway_supported_leagues`, OR
  2. For UEFA / AFC / CONCACAF / CONMEBOL / Gulf CCL / UEFA Youth League
     etc., its competition name matches an international row
     (`is_international=true`, no country anchor).

And the matched row is NOT:
  - `manually_disabled=true`  (user removed it from the admin page)
  - `auto_disabled=true`      (bot repeatedly got "match not found")

If `MATCH_NOT_FOUND_LIMIT` consecutive misses are reached on an active
row, the bot FLIPS `auto_disabled=true` so the next run skips the
league until the user restores it from the admin page.

Legacy learning from `auto_bet_tickets` (reached / country_not_found /
league_not_found) remains available but no longer *allows* a league on
its own — the whitelist is now the source of truth.  It still FEEDS
auto-disable (counts match_not_found events).
"""
from __future__ import annotations

import logging
import re
import time
import unicodedata
from collections import Counter
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Set, Tuple

logger = logging.getLogger(__name__)

COLLECTION = "betway_supported_leagues"
# Iter 302 — soft-delete tombstones live here so a user "delete"
# on the admin page is remembered across restarts and is not
# resurrected by ``add_missing_intl_rows`` on the next boot.
TOMBSTONE_COLLECTION = "betway_supported_leagues_tombstones"
_CACHE_TTL_S = 60                # whitelist re-reads every minute
_MATCH_NOT_FOUND_LIMIT = 2
_REACHED_STAGES = {
    "placed", "no_confirmation", "place_bet", "no_booking_code",
    "verified_pre_place",
}
_REACHED_STATES = {"placed", "settled", "needs_review"}
# 2026-11 (Autopilot UEFA Youth League ticket) — three additional
# per-leg skip reasons now count as evidence a league isn't actually
# listed on Betway's menu.  Previously the only auto-disable triggers
# were ``match_not_found`` / ``couldn't locate`` / ``betway doesn't
# currently list``; a league that produced the newer
# ``no pre-match fixtures found`` / ``betway_redirect: <reason>`` /
# ``league_url_dead`` reasons would fail silently on every tick
# forever without ever tripping the ``_MATCH_NOT_FOUND_LIMIT`` guard.
_MNF_PREFIXES = (
    "match_not_found",
    "couldn't locate",
    "betway doesn't currently list",
    "no pre-match fixtures found",
    "betway_redirect",
    "league_url_dead",
)

_cache: Dict[str, Any] = {"at": 0.0}


# ─── Normalisation helpers ───────────────────────────────────────────

_WS_RE = re.compile(r"\s+")
_NON_ALNUM_RE = re.compile(r"[^a-z0-9]+")


def _norm(value: Optional[str]) -> str:
    """Lower-case, strip, collapse whitespace, FOLD diacritics so
    'Türkiye' ↔ 'Turkiye' and 'Revelação' ↔ 'Revelacao' match."""
    s = unicodedata.normalize("NFKD", (value or "").strip())
    s = "".join(c for c in s if not unicodedata.combining(c))
    return _WS_RE.sub(" ", s).lower()


def _key(value: Optional[str]) -> str:
    """Match-key: lowercase alnum-only. "NB I" → "nbi".

    Thin wrapper around :func:`betway_league_identity.league_match_key`
    so every reader/writer (whitelist, last-seen ledger, extensions,
    availability discovery, catalog sync) agrees on the same
    normalisation.  Kept as a module-local name so the many existing
    call sites don't need to be rewritten.
    """
    try:
        from betway_league_identity import league_match_key
        return league_match_key(value)
    except Exception:
        # Never let the identity module's import failure brick the
        # whitelist — fall through to the legacy inline form.
        return _NON_ALNUM_RE.sub("", _norm(value))


# Ticket 288530 — the live-schedule provider (API-Sports) and the
# whitelist's hand-entered `country` values don't always agree on a
# country's name (e.g. provider sends "USA", whitelist rows use
# "United States"). Map the provider's key onto the whitelist's key so
# a correctly-whitelisted league isn't dropped as "country not
# verified" purely over a naming mismatch.
#
# 2026-11 (identity integration) — the historical hand-maintained
# ``_COUNTRY_KEY_ALIASES`` map only covered "usa".  Türkiye vs Turkey,
# South Korea vs Korea Republic, Macedonia vs North Macedonia and
# Ivory Coast vs Côte d'Ivoire all silently failed the recency gate
# because the whitelist row and the seen-ledger normalised to
# different keys.  ``betway_league_identity.country_match_key`` is
# now the single source of truth — the local dict is retained only
# as a bootstrap fallback when the shared module isn't importable.
_COUNTRY_KEY_ALIASES = {
    "usa": "unitedstates",
}


def _country_key(value: Optional[str]) -> str:
    try:
        from betway_league_identity import country_match_key
        ck = country_match_key(value)
        if ck:
            return ck
    except Exception:
        pass
    ck = _key(value)
    return _COUNTRY_KEY_ALIASES.get(ck, ck)


# 2026-11 (whitelist-cleanup) — hard-drop rows whose country OR league
# name matches the esports pattern.  Applied at load-time so the
# runtime filter never sees them.  Same regex the capture layer uses
# in betway_calendar_feed._is_generic_youth_or_reserve.
_WHITELIST_ESPORTS_RE = re.compile(
    r"(?:\besoccer\b|\be-?sports?\b|\bgt\s+leagues?\s*$|\bvalhalla\s+cup\b|\bvalkyrie\s+cup\b|\badriatic\s*league\b)",
    re.IGNORECASE,
)


def _row_is_esports(row: Dict[str, Any]) -> bool:
    """A whitelist row is esports if EITHER its country or its name
    matches the esports pattern.  The country check is new in 2026-11
    (same pattern applied to the league name in capture)."""
    if _WHITELIST_ESPORTS_RE.search(row.get("country") or ""):
        return True
    if _WHITELIST_ESPORTS_RE.search(row.get("betway_name") or ""):
        return True
    for alias in (row.get("app_aliases") or []):
        if _WHITELIST_ESPORTS_RE.search(alias or ""):
            return True
    return False


def _intl_keys() -> Set[str]:
    try:
        import betway_automation as ba
        return set(ba._INTL_COUNTRY_KEYS)
    except Exception:
        return {"world", "europe", "international"}


def _stage_of(doc: dict) -> str:
    timeline = doc.get("timeline") or []
    note = (timeline[-1].get("note") if timeline else "") or ""
    return note.split("stage=", 1)[1].strip() if "stage=" in note else ""


# ─── Whitelist loader ────────────────────────────────────────────────


async def _load_whitelist(db) -> Dict[str, Any]:
    """Build in-memory indexes of the whitelist for O(1) lookup:

        by_country_name_key : (country_key, name_or_alias_key) -> row
        intl_name_key       : name_key -> row (no country)
    """
    by_country: Dict[Tuple[str, str], Dict[str, Any]] = {}
    intl: Dict[str, Dict[str, Any]] = {}
    cursor = db[COLLECTION].find({}, {"_id": 0})
    async for row in cursor:
        # 2026-11 (whitelist-cleanup) — skip any esports rows regardless
        # of whether the esports marker lives in the country column or
        # the league-name column (previously only checked the name).
        if _row_is_esports(row):
            continue
        country_key = _country_key(row.get("country"))
        for name in [row.get("betway_name"), *(row.get("app_aliases") or [])]:
            if not name:
                continue
            nk = _key(name)
            if row.get("is_international"):
                intl.setdefault(nk, row)
            elif country_key:
                by_country.setdefault((country_key, nk), row)
    return {"by_country": by_country, "intl": intl}


async def _load_mnf_counts(db, whitelist_index: Optional[Dict[str, Any]] = None) -> Counter:
    """Aggregate per-league 'match not found' counts from tickets.

    2026-11-13 (Bug fix) — resolves every ticket's
    ``(league, country)`` to the whitelist row's CANONICAL identity
    before counting.  Previously the counter was keyed by
    ``(_key(league), _key(country))`` — country ran through the
    league-match-key normaliser (no alias map) and league kept its
    alias form, so a ticket logged with ``country="USA"`` /
    ``league="Carabao Cup"`` incremented ``('carabaocup', 'usa')``
    while :func:`verdict` queried ``('eflcup', 'unitedstates')``.
    The two match-not-found events needed to trip auto-disable were
    silently stored in separate buckets.

    When no whitelist row resolves (e.g. a league that was later
    removed), we fall back to the alias-form key so the count is
    still recorded.
    """
    mnf: Counter = Counter()
    cursor = db.auto_bet_tickets.find(
        {"request.country": {"$nin": [None, ""]}},
        {"_id": 0, "state": 1, "timeline": 1, "skipped_selections": 1,
         "request.league": 1, "request.country": 1},
    )
    async for doc in cursor:
        req = doc.get("request") or {}
        league_in = req.get("league") or ""
        country_in = req.get("country") or ""
        # Attempt to resolve to the canonical row identity so USA
        # and United States (and "Carabao Cup" / "EFL Cup", etc.)
        # all count against one bucket.
        canonical_pair: Optional[Tuple[str, str]] = None
        if whitelist_index is not None:
            row = _lookup_from_index(whitelist_index, league_in, country_in)
            if row is not None:
                canonical_pair = (
                    _key(row.get("betway_name")),
                    _country_key(row.get("country")),
                )
        if canonical_pair is None:
            # Fall back to the ticket-side identity — but use
            # ``_country_key`` on the country axis so a USA ticket
            # still keys to ``unitedstates`` (matching what
            # ``verdict`` will query with).
            canonical_pair = (_key(league_in), _country_key(country_in))
        # 2026-11 (Autopilot UEFA Youth League ticket — item 3) —
        # previously we required BOTH components to be truthy via
        # ``all(canonical_pair)``.  International rows have
        # ``country=None`` → ``_country_key`` → ``""`` so their
        # pair was always skipped here and NO intl league could
        # ever accumulate MNF counts, which meant the new
        # ``league_url_dead`` / ``betway_redirect`` /
        # ``no pre-match fixtures found`` reasons could never
        # trip the auto-disable limit for leagues like UEFA Youth
        # League.  Only the LEFT component (league name) is
        # required to be truthy; empty country is legitimate for
        # intl rows and matches what ``verdict`` queries with.
        if not canonical_pair[0]:
            continue
        pair = canonical_pair
        reasons = [
            (s.get("reason") or "").strip().lower()
            for s in (doc.get("skipped_selections") or [])
        ]
        if (doc.get("state") in _REACHED_STATES
                or _stage_of(doc) in _REACHED_STAGES):
            # successful arrivals clear prior misses
            mnf[pair] = 0
            continue
        if any(r.startswith(_MNF_PREFIXES) for r in reasons):
            mnf[pair] += 1
    return mnf


def _lookup_from_index(wl_index: Dict[str, Any], league: Optional[str],
                       country: Optional[str]) -> Optional[Dict[str, Any]]:
    """Reduced form of :func:`_lookup` that works off the
    already-loaded whitelist index (``{by_country, intl}``) without
    building a fresh ``history`` dict.  Only used by
    :func:`_load_mnf_counts` so the loader doesn't recurse through
    :func:`get_history`."""
    if not league:
        return None
    lk = _key(league)
    if not lk:
        return None
    ck = _country_key(country) if country else ""
    by_country: Dict[Tuple[str, str], Dict[str, Any]] = wl_index.get("by_country") or {}
    intl_map: Dict[str, Dict[str, Any]] = wl_index.get("intl") or {}
    if ck:
        row = by_country.get((ck, lk))
        if row is not None:
            return row
    row = intl_map.get(lk)
    if row is not None:
        return row
    return None


async def get_history(db) -> Dict[str, Any]:
    """Return a cached snapshot of the whitelist + mnf counts.

    Call signature preserved from the pre-rewrite module — every caller
    uses it the same way (``history = await get_history(db); verdict(
    history, league, country)``).
    """
    now = time.time()
    if now - float(_cache.get("at") or 0) > _CACHE_TTL_S or "data" not in _cache:
        wl = await _load_whitelist(db)
        # Pass the just-loaded whitelist so ``_load_mnf_counts`` can
        # resolve each ticket's (league, country) to the canonical
        # row identity before incrementing — fixes the alias/country
        # drift that split one league's failures across two buckets.
        mnf = await _load_mnf_counts(db, whitelist_index=wl)
        # 2026-11 (EFL Trophy fix) — pre-load the 48h-seen set so
        # ``verdict`` can reject leagues Betway no longer menus.
        try:
            from betway_league_last_seen import recently_seen_keys
            seen = await recently_seen_keys(db)
        except Exception as e:
            logger.warning(f"[betway-supported] seen-keys load failed: {e}")
            seen = set()
        # 2026-11 (extensions-wiring fix) — the daily catalog-sync cron
        # (betway_catalog_sync.sync_betway_catalog) auto-discovers
        # leagues into `betway_league_extensions` and already feeds the
        # Schedule x5 / Daily Slip pipelines via betway_league_filter,
        # but this hand-seeded whitelist never consulted it, so
        # Autopilot rejected leagues the daily scrape had *already*
        # confirmed on Betway's live menu (e.g. "Friendlies"). Load it
        # here as a fallback source, same (country, name) key shape
        # betway_league_last_seen uses.
        ext: Set[Tuple[str, str]] = set()
        try:
            async for doc in db["betway_league_extensions"].find(
                {}, {"_id": 0, "country_normalized": 1, "normalized": 1},
            ):
                ck = doc.get("country_normalized") or ""
                nk = doc.get("normalized") or ""
                if nk:
                    ext.add((ck, nk))
        except Exception as e:
            logger.warning(f"[betway-supported] extensions load failed: {e}")
        # 2026-11 (Autopilot UEFA Youth League ticket — item 4) —
        # Build the set of international-league names the seen-ledger
        # has EVER recorded (any country_normalized value).  Used by
        # ``verdict`` below to reject seed-only intl rows that
        # betway_league_last_seen has never confirmed on Betway's
        # menu — the Autopilot picker then naturally backfills with
        # the next-ranked candidate because the rejected leg just
        # drops out of the eligible pool.
        intl_seen_names: Set[str] = set()
        try:
            async for row in db["betway_league_last_seen"].find(
                {}, {"_id": 0, "normalized": 1},
            ):
                nk = row.get("normalized") or ""
                if nk:
                    intl_seen_names.add(nk)
        except Exception as e:
            logger.warning(f"[betway-supported] intl_seen load failed: {e}")
        _cache["data"] = {**wl, "mnf": mnf, "seen": seen,
                           "extensions": ext,
                           "intl_seen_names": intl_seen_names}
        _cache["at"] = now
    return _cache["data"]


def _lookup(history: Dict[str, Any], league: Optional[str],
            country: Optional[str]) -> Optional[Dict[str, Any]]:
    nk = _key(league)
    ck = _country_key(country)
    if not nk:
        return None
    # International competitions ignore country.
    if nk in history["intl"] and (not ck or ck in _intl_keys()):
        return history["intl"][nk]
    if ck:
        return history["by_country"].get((ck, nk))
    return None


def verdict(history: Dict[str, Any], league: Optional[str],
            country: Optional[str]) -> Tuple[bool, str]:
    """True if the league is on the whitelist and not disabled.

    Reasons returned:
      - 'reached_whitelist'           : allowed, matched a whitelist row
      - 'international_competition'   : allowed, matched intl row
      - 'league_not_on_betway'        : not on whitelist
      - 'country_not_verified_on_betway' : country unknown + league not intl
      - 'manually_disabled'           : user removed from admin
      - 'auto_disabled'               : repeatedly failed on Betway
      - 'match_not_found_repeatedly'  : would also trigger auto-disable
      - 'league_not_recently_seen_on_betway' : not in menu <48h (EFL Trophy fix)
      - 'reached_catalog_extension'    : allowed, matched the daily
            catalog-sync's auto-discovered `betway_league_extensions`
            (no hand-seeded whitelist row exists yet)
    """
    nk = _key(league)
    ck = _country_key(country)
    if not nk:
        return True, "no_country_info"
    row = _lookup(history, league, country)
    if row is None:
        # 2026-11 (extensions-wiring fix) — before rejecting, check
        # whether the daily catalog-sync scrape already confirmed this
        # (country, league) on Betway's live menu, even though nobody
        # hand-seeded a whitelist row for it (e.g. "Friendlies", or any
        # competition betway_league_filter already trusts elsewhere).
        ext: Set[Tuple[str, str]] = history.get("extensions") or set()
        if ext and (ck, nk) in ext:
            return True, "reached_catalog_extension"
        if not ck:
            return False, "international_not_verified"
        return False, "country_not_verified_on_betway" if (
            not any(_country_key(r.get("country")) == ck
                    for r in history["by_country"].values())
        ) else "league_not_on_betway"
    if row.get("manually_disabled"):
        return False, "manually_disabled"
    if row.get("auto_disabled"):
        return False, "auto_disabled"
    # Still honour the "repeated match-not-found" guard so the bot can
    # flip auto_disabled next time it saves (the writer below does that).
    #
    # 2026-11-13 (Bug C — alias MNF accounting) — the mnf Counter is
    # now keyed by the CANONICAL ``(betway_name_key, country_key)`` of
    # the resolved whitelist row (see ``_load_mnf_counts``), so this
    # read must use the same pair.  Previously the read used
    # ``(nk, ck)`` from the INCOMING alias / provider country, which
    # split one league's failures across two buckets — e.g. two
    # ``country='USA'`` failures never added up with two
    # ``country='United States'`` failures, so the limit never tripped.
    canonical_ck = _country_key(row.get("country"))
    canonical_nk = _key(row.get("betway_name"))
    canonical_mnf = history["mnf"].get((canonical_nk, canonical_ck), 0)
    # Fall back to the alias-form read for any counts written by older
    # revisions of this module (pre-reconcile cache).  Capped at the
    # alias-form bucket's own value — the canonical count wins when
    # both exist.
    legacy_mnf = history["mnf"].get((nk, ck), 0)
    if max(canonical_mnf, legacy_mnf) >= _MATCH_NOT_FOUND_LIMIT:
        return False, "match_not_found_repeatedly"
    # 2026-11 (EFL Trophy fix) — reject leagues not seen in Betway's
    # menu in the last 48 h.  Only enforced when the seen-ledger has
    # content (fresh pod with an empty ledger would otherwise drop
    # everything).  Intl rows exempt — Betway menus them under
    # /world or /uefa-club-competitions, which don't always map 1:1
    # to our stored (country, league) pair.
    #
    # 2026-11-13 (Bug A — canonical-vs-alias recency) — once
    # ``_lookup`` resolved the whitelist row (via canonical name OR
    # an app-side alias), fresh-evidence MUST be checked against the
    # ROW's canonical identity, not the incoming alias key.
    # Previously, feeding "Carabao Cup" / "SPFL Premiership" /
    # "Copa Argentina" (all configured as aliases of their rows'
    # canonical ``betway_name``) was correctly resolved to the row
    # but then rejected as ``league_not_recently_seen_on_betway``
    # because the ledger stored the canonical pair and the recency
    # test used ``_key(league)`` of the alias.  10 production rows
    # across Argentina / Australia / Croatia / Denmark / England /
    # Northern Ireland / Scotland / Wales were affected on this
    # pod.  Fix: resolve the row's canonical ``(country, name)``
    # once and reuse it for both the recency AND the mnf account.
    seen: set = history.get("seen") or set()
    if seen and not row.get("is_international"):
        canonical_ck = _country_key(row.get("country"))
        canonical_nk = _key(row.get("betway_name"))
        # Primary check — canonical pair.  Aliases are considered
        # fresh evidence TOO, but the ledger writer stores the
        # canonical shape so this is the authoritative lookup.
        if (canonical_ck, canonical_nk) not in seen:
            # Fall back to the alias-level check so a ledger that
            # only recorded the alias form is still accepted (the
            # cleanup direction is "row first"; the writer path is
            # being tightened separately in catalog-sync / refresh).
            if (ck, nk) not in seen:
                return False, "league_not_recently_seen_on_betway"
    if row.get("is_international"):
        # 2026-11 (Autopilot UEFA Youth League ticket — item 4) —
        # reject seed-only intl rows that the seen-ledger has
        # NEVER confirmed on Betway's live menu.  This stops the
        # picker from rebuilding a slip around a competition the
        # scraper never actually found on Betway, which is the
        # exact failure mode behind the Youth-League tickets.
        # Non-seed intl rows (ones that reached us via extensions
        # or manual admin seeding) are exempt.  When the ledger
        # IS populated but THIS row is missing, we also check the
        # extensions set so a catalog-sync hit still rescues it.
        if row.get("source") == "seed":
            intl_seen_names: set = history.get("intl_seen_names") or set()
            if intl_seen_names and nk not in intl_seen_names:
                ext: Set[Tuple[str, str]] = history.get("extensions") or set()
                if not any(enk == nk for (_eck, enk) in ext):
                    return False, "international_not_seen_on_betway"
        return True, "international_competition"
    return True, "reached_whitelist"


async def mark_failing(db, league: str, country: Optional[str], *,
                       reason: str = "match_not_found_repeatedly") -> bool:
    """Auto-disable a whitelist row that keeps failing.  Called by the
    settler / autopilot once `MATCH_NOT_FOUND_LIMIT` is hit."""
    history = await get_history(db)
    row = _lookup(history, league, country)
    if row is None:
        return False
    now = datetime.now(timezone.utc).isoformat()
    await db[COLLECTION].update_one(
        {"betway_name": row["betway_name"],
         "country": row.get("country")},
        {"$set": {"auto_disabled": True,
                  "auto_disabled_reason": reason,
                  "auto_disabled_at": now,
                  "updated_at": now}},
    )
    _cache.pop("data", None)  # invalidate cache
    return True


async def filter_supported(
    db,
    items: List[Dict[str, Any]],
    *,
    league_key: str = "league_name",
    country_key: str = "league_country",
) -> Tuple[List[Dict[str, Any]], Dict[str, int]]:
    try:
        history = await get_history(db)
    except Exception as e:
        logger.warning(f"[betway-supported] history load failed: {e}; not filtering")
        return list(items), {}
    kept: List[Dict[str, Any]] = []
    removed: Dict[str, int] = {}
    for it in items:
        ok, why = verdict(history, it.get(league_key), it.get(country_key))
        if ok:
            kept.append(it)
        else:
            removed[why] = removed.get(why, 0) + 1
    return kept, removed


# ─── Seeding + CRUD helpers (used by admin routes) ───────────────────


async def seed_if_empty(db) -> Dict[str, int]:
    """Insert the full seed list idempotently.  Rows already present
    (matched by betway_name + country) are left untouched so the user's
    hand-edits survive deploys.
    """
    from betway_leagues_seed import all_seed_rows
    inserted = 0
    now = datetime.now(timezone.utc).isoformat()
    for s in all_seed_rows():
        existing = await db[COLLECTION].find_one(
            {"betway_name": s["betway_name"], "country": s.get("country")},
            {"_id": 1},
        )
        if existing:
            continue
        doc = {
            **s,
            "manually_disabled": False,
            "auto_disabled": False,
            "auto_disabled_reason": None,
            "auto_disabled_at": None,
            "created_at": now,
            "updated_at": now,
            "source": "seed",
        }
        await db[COLLECTION].insert_one(doc)
        inserted += 1
    _cache.pop("data", None)
    return {"inserted": inserted, "total_in_seed": len(all_seed_rows())}


async def seed_on_startup(db) -> Dict[str, Any]:
    """Seed the whitelist on boot, but ONLY into an empty collection.

    A fresh production database has no rows (the `/seed` admin route was
    only ever called in preview), and an empty whitelist removes every
    game.  A non-empty collection is left alone so leagues the user
    deleted from the admin page don't come back on every restart.
    """
    if await db[COLLECTION].count_documents({}, limit=1):
        return {"inserted": 0, "skipped": "not_empty"}
    res = await seed_if_empty(db)
    logger.info(f"[betway-supported] seeded empty whitelist on startup: {res}")
    return res


async def add_missing_intl_rows(db) -> Dict[str, Any]:
    """Iter 300 — grow the international whitelist WITHOUT touching
    anything the user may have edited.

    ``seed_on_startup`` is gated to EMPTY collections so a non-empty
    production whitelist never gets new rows even when we ship new
    confederation / qualifying competitions.  This helper
    independently inserts ONLY the INTL rows whose
    ``(betway_name, country)`` pair is missing — existing rows
    (including ``manually_disabled=True`` ones) are left exactly as
    they are.  New rows inherit the default enabled state.

    Returns ``{"inserted": N, "already_present": M, "skipped": [...]}``.
    """
    from betway_leagues_seed import INTL as INTL_ROWS
    inserted = 0
    already = 0
    skipped_names: List[str] = []
    now = datetime.now(timezone.utc).isoformat()

    # Iter 302 — fetch tombstones ONCE so we can skip rows the user
    # previously deleted.  Resurrecting them on every boot would
    # undo the admin's intent silently.
    try:
        tombstones = {
            (d["betway_name"], d.get("country")): True
            async for d in db[TOMBSTONE_COLLECTION].find(
                {}, {"_id": 0, "betway_name": 1, "country": 1},
            )
        }
    except Exception:
        tombstones = {}

    for s in INTL_ROWS:
        tomb_key = (s["betway_name"], s.get("country"))
        if tomb_key in tombstones:
            skipped_names.append(s["betway_name"] + " (user-deleted)")
            continue
        existing = await db[COLLECTION].find_one(
            {"betway_name": s["betway_name"], "country": s.get("country")},
            {"_id": 1, "manually_disabled": 1},
        )
        if existing is not None:
            already += 1
            if existing.get("manually_disabled"):
                skipped_names.append(s["betway_name"] + " (user-disabled)")
            continue
        doc = {
            **s,
            "manually_disabled": False,
            "auto_disabled": False,
            "auto_disabled_reason": None,
            "auto_disabled_at": None,
            "created_at": now,
            "updated_at": now,
            "source": "iter300_intl_backfill",
        }
        await db[COLLECTION].insert_one(doc)
        inserted += 1
    if inserted:
        _cache.pop("data", None)
        _cache.pop("at", None)
    return {
        "inserted": inserted,
        "already_present": already,
        "skipped": skipped_names,
    }


async def cleanup_whitelist(db) -> Dict[str, Any]:
    """2026-11 (whitelist-cleanup) — one-shot migration applied at
    startup after seeding.  Three cleanups:

      1. Delete every esports row (country OR league name match).
      2. Merge any duplicate Friendlies rows into a single
         international row with the union of app_aliases.
      3. Drop auto-grown rows that have no country (country-less
         rows that aren't international shouldn't exist; they came
         from early auto-grow bugs and pollute the lookup).

    Returns a stats dict for logging.  Idempotent — safe to re-run.
    """
    stats = {
        "esports_deleted": 0,
        "friendlies_merged": 0,
        "country_less_deleted": 0,
    }
    # 1) Esports deletion
    esports_rows: List[Dict[str, Any]] = []
    async for row in db[COLLECTION].find({}, {"_id": 1, "betway_name": 1,
                                               "country": 1, "app_aliases": 1}):
        if _row_is_esports(row):
            esports_rows.append(row)
    if esports_rows:
        ids = [r["_id"] for r in esports_rows]
        res = await db[COLLECTION].delete_many({"_id": {"$in": ids}})
        stats["esports_deleted"] = res.deleted_count
        logger.info(
            f"[betway-supported] cleanup: deleted {res.deleted_count} "
            f"esports row(s): {[r.get('betway_name') for r in esports_rows]}"
        )

    # 2) Friendlies merge — collect every row whose name key is
    # 'friendlies' (case/whitespace/alias-insensitive) and merge their
    # app_aliases into a single international row.  The canonical row
    # is the one with country=None and is_international=True; others
    # are deleted.
    friendlies_rows: List[Dict[str, Any]] = []
    async for row in db[COLLECTION].find({}, {"_id": 0, "betway_name": 1,
                                               "country": 1, "app_aliases": 1,
                                               "is_international": 1}):
        nk = _key(row.get("betway_name"))
        if nk == "friendlies":
            friendlies_rows.append(row)
    if len(friendlies_rows) > 1:
        # Merge union of aliases, prefer the intl row as canonical
        union_aliases: Set[str] = set()
        for r in friendlies_rows:
            union_aliases.add(r.get("betway_name") or "")
            for a in (r.get("app_aliases") or []):
                if a:
                    union_aliases.add(a)
        union_aliases = {a for a in union_aliases if a}
        now = datetime.now(timezone.utc).isoformat()
        # Keep one canonical intl row
        await db[COLLECTION].delete_many({
            "$or": [{"betway_name": r.get("betway_name"),
                     "country": r.get("country")} for r in friendlies_rows],
        })
        canonical = {
            "betway_name": "Friendlies",
            "country": None,
            "is_international": True,
            "app_aliases": sorted(union_aliases),
            "manually_disabled": False,
            "auto_disabled": False,
            "auto_disabled_reason": None,
            "auto_disabled_at": None,
            "created_at": now,
            "updated_at": now,
            "source": "merged",
        }
        await db[COLLECTION].insert_one(canonical)
        stats["friendlies_merged"] = len(friendlies_rows)
        logger.info(
            f"[betway-supported] cleanup: merged {len(friendlies_rows)} "
            f"Friendlies row(s) into one intl row with {len(union_aliases)} aliases"
        )

    # 3) Country-less non-international rows — auto-grown garbage.
    res2 = await db[COLLECTION].delete_many({
        "$and": [
            {"$or": [{"country": None}, {"country": ""}]},
            {"is_international": {"$ne": True}},
        ],
    })
    stats["country_less_deleted"] = res2.deleted_count
    if res2.deleted_count:
        logger.info(
            f"[betway-supported] cleanup: deleted {res2.deleted_count} "
            f"country-less non-intl row(s) (auto-grow garbage)"
        )

    if any(stats.values()):
        _cache.pop("data", None)
    return stats




async def list_whitelist(db) -> List[Dict[str, Any]]:
    out: List[Dict[str, Any]] = []
    async for doc in db[COLLECTION].find({}, {"_id": 0}).sort([
        ("is_international", -1), ("country", 1), ("betway_name", 1),
    ]):
        out.append(doc)
    return out


async def add_league(
    db, *, betway_name: str, country: Optional[str],
    is_international: bool = False, app_aliases: Optional[List[str]] = None,
) -> Dict[str, Any]:
    now = datetime.now(timezone.utc).isoformat()
    aliases = list({betway_name, *(app_aliases or [])})
    row = {
        "betway_name": betway_name.strip(),
        "country": (country or None),
        "is_international": bool(is_international),
        "app_aliases": aliases,
        "manually_disabled": False,
        "auto_disabled": False,
        "auto_disabled_reason": None,
        "auto_disabled_at": None,
        "created_at": now,
        "updated_at": now,
        "source": "user",
    }
    await db[COLLECTION].update_one(
        {"betway_name": row["betway_name"], "country": row["country"]},
        {"$set": row}, upsert=True,
    )
    _cache.pop("data", None)
    return row


async def update_league(
    db,
    *,
    league_id: str,
    betway_name: str,
    country: Optional[str],
    is_international: bool,
    app_aliases: Optional[List[str]] = None,
) -> Dict[str, Any]:
    """Admin edit of a whitelist row targeted by ``_id``.

    Editable fields: ``betway_name``, ``country``, ``is_international``,
    ``app_aliases``.  Preserves ``source``, ``manually_disabled``,
    ``auto_disabled``, ``auto_disabled_reason``, ``auto_disabled_at`` and
    ``created_at``.  Blocks the update if the new
    ``(betway_name, country)`` pair would collide with a different row.

    Returns the full post-update document.
    """
    from bson import ObjectId
    from bson.errors import InvalidId

    try:
        oid = ObjectId(league_id)
    except (InvalidId, TypeError):
        raise ValueError(f"invalid league id: {league_id!r}")

    current = await db[COLLECTION].find_one({"_id": oid})
    if not current:
        raise LookupError(f"league not found: {league_id}")

    new_name = (betway_name or "").strip()
    if not new_name:
        raise ValueError("betway_name required")
    new_country: Optional[str] = None if is_international else (country or "").strip() or None
    if is_international and country:
        raise ValueError("international competitions must have country=null")
    if not is_international and not new_country:
        raise ValueError("country required for non-international leagues")

    # Collision check — another row with the same (name, country).
    clash = await db[COLLECTION].find_one({
        "_id": {"$ne": oid},
        "betway_name": new_name,
        "country": new_country,
    })
    if clash:
        raise ValueError(
            f"another row already uses betway_name={new_name!r} "
            f"country={new_country!r}"
        )

    # App aliases — always include the canonical name itself; dedupe by
    # trimmed value while preserving order.
    aliases_in = [a.strip() for a in (app_aliases or []) if (a or "").strip()]
    seen: set = set()
    merged: List[str] = []
    for a in [new_name, *aliases_in]:
        if a not in seen:
            seen.add(a)
            merged.append(a)

    now = datetime.now(timezone.utc).isoformat()
    changes = {
        "betway_name": new_name,
        "country": new_country,
        "is_international": bool(is_international),
        "app_aliases": merged,
        "updated_at": now,
    }
    await db[COLLECTION].update_one({"_id": oid}, {"$set": changes})
    _cache.pop("data", None)
    return await db[COLLECTION].find_one({"_id": oid})


async def set_disabled(db, *, betway_name: str, country: Optional[str],
                       manually_disabled: Optional[bool] = None,
                       auto_disabled: Optional[bool] = None) -> int:
    changes: Dict[str, Any] = {"updated_at": datetime.now(timezone.utc).isoformat()}
    if manually_disabled is not None:
        changes["manually_disabled"] = bool(manually_disabled)
    if auto_disabled is not None:
        changes["auto_disabled"] = bool(auto_disabled)
        if not auto_disabled:
            changes["auto_disabled_reason"] = None
            changes["auto_disabled_at"] = None
    res = await db[COLLECTION].update_one(
        {"betway_name": betway_name, "country": country},
        {"$set": changes},
    )
    _cache.pop("data", None)
    return res.modified_count


async def delete_league(db, *, betway_name: str, country: Optional[str]) -> int:
    """Iter 302 — soft-delete: leave a tombstone so the startup
    backfill (``add_missing_intl_rows``) never resurrects the row
    on the next boot.

    The tombstone collection is keyed by ``(betway_name, country)``
    so the user's choice survives across restarts and across intl
    seed-row updates.  A subsequent "add" via the admin page still
    recreates the row (and clears the tombstone) — see
    ``upsert_league``.
    """
    res = await db[COLLECTION].delete_one(
        {"betway_name": betway_name, "country": country},
    )
    try:
        now = datetime.now(timezone.utc).isoformat()
        await db[TOMBSTONE_COLLECTION].update_one(
            {"betway_name": betway_name, "country": country},
            {"$set": {
                "betway_name": betway_name,
                "country": country,
                "deleted_at": now,
            }},
            upsert=True,
        )
    except Exception as e:
        logger.warning(
            f"[betway-supported] tombstone write failed for "
            f"{betway_name!r} ({country!r}): {e}"
        )
    _cache.pop("data", None)
    return res.deleted_count


async def is_user_deleted(db, *, betway_name: str, country: Optional[str]) -> bool:
    """Iter 302 — True when a tombstone is present for
    ``(betway_name, country)``."""
    try:
        doc = await db[TOMBSTONE_COLLECTION].find_one(
            {"betway_name": betway_name, "country": country},
            {"_id": 1},
        )
        return doc is not None
    except Exception:
        return False


async def clear_tombstone(db, *, betway_name: str, country: Optional[str]) -> int:
    """Iter 302 — clear a tombstone (admin "add" re-enables a row
    the user previously deleted)."""
    try:
        res = await db[TOMBSTONE_COLLECTION].delete_one(
            {"betway_name": betway_name, "country": country},
        )
        return res.deleted_count
    except Exception:
        return 0
