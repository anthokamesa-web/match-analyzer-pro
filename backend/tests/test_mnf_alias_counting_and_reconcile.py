"""2026-11-13 — Tests for Bug C (MNF counting across country aliases),
the dedup_key import fix, and the ledger / extensions reconcile
helpers.

Specifically pins:

* Two match-not-found tickets logged with ``country='USA'`` and
  ``league='La Liga'`` AGAINST a whitelist row with
  ``country='United States'`` / ``betway_name='MLS'`` (via alias)
  now count toward ONE canonical bucket; previously one would key
  on ``('usa','laliga')`` and the next on ``('unitedstates','mls')``
  and the ``_MATCH_NOT_FOUND_LIMIT=2`` guard never fired.

* The ledger reconcile merges legacy ``country_normalized='usa'``
  rows into their ``'unitedstates'`` twin, keeping the EARLIER
  ``first_seen_at`` and the LATER ``last_seen_at``.

* The catalog reconcile preserves ``disabled`` /
  ``manually_disabled`` / ``disable_reason`` on merge.
"""
from __future__ import annotations

import os
from collections import Counter
from datetime import datetime, timezone, timedelta
from types import SimpleNamespace
from typing import Any, Dict, List, Optional, Tuple
from unittest.mock import AsyncMock, MagicMock

os.environ.setdefault("FERNET_KEY", "x" * 43 + "=")

import pytest

from betway_supported_leagues import (
    _country_key,
    _key,
    _load_mnf_counts,
    _lookup_from_index,
    verdict,
)


def _ok_update_result(matched: int = 1, modified: int = 1):
    """Shim for :func:`motor.motor_asyncio.AsyncIOMotorCollection.update_one`
    return value — the hardened apply reads ``matched_count`` to
    detect write failures.  Tests that use plain ``AsyncMock``
    side-effects must return a result object with this attribute,
    otherwise the apply will treat every write as "matched=0".
    """
    return SimpleNamespace(matched_count=matched, modified_count=modified,
                           upserted_id=None)


def _ok_delete_result(deleted: int = 1):
    return SimpleNamespace(deleted_count=deleted)


# ─── Fixtures ─────────────────────────────────────────────────────


def _mk_history(
    rows: List[Dict[str, Any]],
    mnf_counts: Optional[Dict[Tuple[str, str], int]] = None,
    seen_pairs: Optional[set] = None,
) -> Dict[str, Any]:
    """Build the history dict ``verdict`` consumes."""
    by_country: Dict[Tuple[str, str], Dict[str, Any]] = {}
    intl: Dict[str, Dict[str, Any]] = {}
    for row in rows:
        is_intl = bool(row.get("is_international"))
        name_key = _key(row.get("betway_name"))
        country_key = _country_key(row.get("country"))
        aliases = row.get("app_aliases") or []
        if is_intl:
            intl[name_key] = row
            for a in aliases:
                intl[_key(a)] = row
        else:
            by_country[(country_key, name_key)] = row
            for a in aliases:
                by_country[(country_key, _key(a))] = row
    return {
        "by_country": by_country,
        "intl": intl,
        "mnf": Counter(mnf_counts or {}),
        "seen": seen_pairs or set(),
        "extensions": set(),
    }


class _AsyncCursor:
    """Thin async-iterable wrapper over a list of docs."""
    def __init__(self, docs: List[Dict[str, Any]]):
        self._docs = docs
    def __aiter__(self):
        async def _gen():
            for d in self._docs:
                yield d
        return _gen()


def _mk_db_with_tickets(tickets: List[Dict[str, Any]]) -> Any:
    """Build a mock db whose ``auto_bet_tickets.find`` returns an
    async iterator over the supplied list, matching what the live
    loader reads with projection."""
    coll = MagicMock()
    coll.find = MagicMock(return_value=_AsyncCursor(tickets))
    db = MagicMock()
    db.auto_bet_tickets = coll
    return db


# ─── Bug C — MNF counting across country aliases ─────────────────


@pytest.mark.asyncio
async def test_mnf_counts_usa_and_united_states_into_one_bucket():
    """Two failures — one ticket keyed to 'USA', one to 'United
    States' — against a whitelist row with
    ``country='United States'`` + ``betway_name='MLS'`` and alias
    ``'Major League Soccer'`` must land in a SINGLE canonical
    bucket, tripping ``_MATCH_NOT_FOUND_LIMIT=2`` on the second
    failure."""
    row = {
        "country": "United States",
        "betway_name": "MLS",
        "app_aliases": ["Major League Soccer"],
        "is_international": False,
    }
    wl_index = _mk_history([row])  # same shape _load_whitelist returns

    tickets = [
        # Ticket A — provider sent "USA" / "Major League Soccer".
        {"state": "FAILED",
         "skipped_selections": [{"reason": "match_not_found: no fixture"}],
         "request": {"country": "USA", "league": "Major League Soccer"}},
        # Ticket B — provider sent "United States" / "MLS"
        # (canonical form).
        {"state": "FAILED",
         "skipped_selections": [{"reason": "match_not_found: no fixture"}],
         "request": {"country": "United States", "league": "MLS"}},
    ]
    db = _mk_db_with_tickets(tickets)

    mnf = await _load_mnf_counts(db, whitelist_index=wl_index)

    # Both tickets resolved to the canonical identity — single bucket.
    canonical_nk = _key("MLS")               # "mls"
    canonical_ck = _country_key("United States")  # "unitedstates"
    assert mnf[(canonical_nk, canonical_ck)] == 2

    # And NOTHING in the alias-form bucket.
    assert mnf.get(("majorleaguesoccer", "usa"), 0) == 0

    # The verdict read must use the same canonical pair and trip the
    # limit — regardless of which spelling the next request uses.
    hist = _mk_history([row], mnf_counts=dict(mnf),
                       seen_pairs={("unitedstates", "mls")})
    for (country, league) in [("USA", "Major League Soccer"),
                              ("United States", "MLS"),
                              ("U.S.A.", "MLS")]:
        ok, why = verdict(hist, league, country)
        assert ok is False, f"{country}/{league} should be auto-disabled"
        assert why == "match_not_found_repeatedly"


@pytest.mark.asyncio
async def test_mnf_counts_split_across_different_leagues_do_not_merge():
    """Sanity — two failures for DIFFERENT leagues (even in the
    same country) still live in separate buckets so the limit
    doesn't fire prematurely."""
    rows = [
        {"country": "United States", "betway_name": "MLS",
         "app_aliases": [], "is_international": False},
        {"country": "United States", "betway_name": "USL Championship",
         "app_aliases": [], "is_international": False},
    ]
    wl_index = _mk_history(rows)
    tickets = [
        {"state": "FAILED",
         "skipped_selections": [{"reason": "match_not_found: no fixture"}],
         "request": {"country": "USA", "league": "MLS"}},
        {"state": "FAILED",
         "skipped_selections": [{"reason": "match_not_found: no fixture"}],
         "request": {"country": "USA", "league": "USL Championship"}},
    ]
    db = _mk_db_with_tickets(tickets)
    mnf = await _load_mnf_counts(db, whitelist_index=wl_index)

    assert mnf[("mls", "unitedstates")] == 1
    assert mnf[("uslchampionship", "unitedstates")] == 1


@pytest.mark.asyncio
async def test_mnf_counts_successful_ticket_clears_prior_misses():
    """A successful arrival for the same identity resets the counter
    to 0 — fresh evidence overrides stale history."""
    row = {"country": "United States", "betway_name": "MLS",
           "app_aliases": [], "is_international": False}
    wl_index = _mk_history([row])
    tickets = [
        {"state": "FAILED",
         "skipped_selections": [{"reason": "match_not_found"}],
         "request": {"country": "USA", "league": "MLS"}},
        {"state": "placed",
         "skipped_selections": [],
         "request": {"country": "USA", "league": "MLS"}},
    ]
    db = _mk_db_with_tickets(tickets)
    mnf = await _load_mnf_counts(db, whitelist_index=wl_index)
    assert mnf[("mls", "unitedstates")] == 0


# ─── _lookup_from_index helper correctness ───────────────────────


def test_lookup_from_index_resolves_alias():
    rows = [{"country": "United States", "betway_name": "MLS",
             "app_aliases": ["Major League Soccer"],
             "is_international": False}]
    wl = _mk_history(rows)
    # Canonical input.
    assert _lookup_from_index(wl, "MLS", "United States") is not None
    # Alias input.
    assert _lookup_from_index(wl, "Major League Soccer", "USA") is not None
    # Wrong country — must NOT resolve.
    assert _lookup_from_index(wl, "MLS", "Canada") is None
    # Empty inputs.
    assert _lookup_from_index(wl, None, "USA") is None
    assert _lookup_from_index(wl, "MLS", None) is None


# ─── Ledger reconcile — timestamps preserved ─────────────────────


@pytest.mark.asyncio
async def test_ledger_reconcile_merges_legacy_country_keys():
    """Rows with legacy ``country_normalized='usa'`` are merged
    into their ``'unitedstates'`` twin, keeping the earliest
    ``first_seen_at`` and the latest ``last_seen_at``."""
    from betway_league_last_seen import reconcile_stored_keys

    old = datetime(2026, 11, 10, 10, tzinfo=timezone.utc)
    newer = datetime(2026, 11, 12, 12, tzinfo=timezone.utc)
    oldest = datetime(2026, 11, 1, 1, tzinfo=timezone.utc)

    docs: List[Dict[str, Any]] = [
        # Legacy row — pre-dates the canonical row.
        {"country_normalized": "usa", "normalized": "mls",
         "display_country": "USA", "display_name": "MLS",
         "first_seen_at": oldest, "last_seen_at": old,
         "source": "legacy"},
        # Canonical row — newer last_seen.
        {"country_normalized": "unitedstates", "normalized": "mls",
         "display_country": "United States", "display_name": "MLS",
         "first_seen_at": old, "last_seen_at": newer,
         "source": "refresh"},
        # Row that already has the canonical key — reconcile must
        # leave it alone (skipped counter).
        {"country_normalized": "england", "normalized": "eflcup",
         "display_country": "England", "display_name": "EFL Cup",
         "first_seen_at": old, "last_seen_at": newer,
         "source": "refresh"},
    ]

    # Build a mock collection with find/find_one/update_one/delete_one.
    merged_updates: List[Dict[str, Any]] = []
    deleted: List[Dict[str, Any]] = []
    renamed: List[Dict[str, Any]] = []

    async def find_one(q, proj=None):
        for d in docs:
            if (d["country_normalized"] == q["country_normalized"]
                    and d["normalized"] == q["normalized"]):
                return d
        return None

    async def update_one(q, ops):
        set_doc = ops.get("$set") or {}
        # Mutate the matching doc so the next pass of the test can
        # see the effect.
        for d in docs:
            if (d["country_normalized"] == q["country_normalized"]
                    and d["normalized"] == q["normalized"]):
                if "country_normalized" in set_doc:
                    renamed.append({"from": dict(d), "to_ck": set_doc["country_normalized"]})
                    d["country_normalized"] = set_doc["country_normalized"]
                else:
                    merged_updates.append(set_doc)
                    d.update(set_doc)
                return _ok_update_result()
        return _ok_update_result(matched=0, modified=0)

    async def delete_one(q):
        for i, d in enumerate(docs):
            if (d["country_normalized"] == q["country_normalized"]
                    and d["normalized"] == q["normalized"]):
                deleted.append(docs.pop(i))
                return _ok_delete_result()
        return _ok_delete_result(deleted=0)

    coll = MagicMock()
    coll.find = MagicMock(return_value=_AsyncCursor(list(docs)))
    coll.find_one = AsyncMock(side_effect=find_one)
    coll.update_one = AsyncMock(side_effect=update_one)
    coll.delete_one = AsyncMock(side_effect=delete_one)
    coll.create_index = AsyncMock()

    db = MagicMock()
    db.__getitem__.return_value = coll

    result = await reconcile_stored_keys(db)

    assert result["scanned"] == 1  # only the legacy 'usa' row is in plan
    assert result["merged"] == 1       # usa → unitedstates (both existed)
    assert result["migrated"] == 0     # no rename-only case here
    # New hardened apply reports skipped_* explicitly; the earlier
    # plan-level "already canonical" rows never enter the apply plan
    # at all (build_reconcile_plan filters them out), so no
    # per-apply skip is counted for them.
    assert result["skipped_no_backup"] == 0
    assert result["skipped_stale"] == 0
    assert result["failed"] == 0
    assert result["status"] == "ok"

    # The merged canonical row kept the EARLIEST first_seen and the
    # LATEST last_seen.
    canonical = next(d for d in docs
                     if d["country_normalized"] == "unitedstates"
                     and d["normalized"] == "mls")
    assert canonical["first_seen_at"] == oldest   # from the legacy row
    assert canonical["last_seen_at"] == newer     # unchanged
    # Legacy row deleted.
    assert not any(d["country_normalized"] == "usa" for d in docs)


# ─── Catalog reconcile — manual-disable preserved ────────────────


@pytest.mark.asyncio
async def test_catalog_reconcile_preserves_manual_disable():
    """When the legacy and canonical catalog rows are merged, a
    manual-disable flag on EITHER side survives."""
    from betway_catalog_sync import reconcile_stored_keys

    rows = [
        # Legacy row — manually disabled by the operator.
        {"country_normalized": "usa", "normalized": "mls",
         "country": "USA", "name": "MLS",
         "country_slug": "usa", "slug": "mls",
         "first_seen_at": datetime(2026, 1, 1, tzinfo=timezone.utc),
         "last_seen_at": datetime(2026, 11, 10, tzinfo=timezone.utc),
         "manually_disabled": True,
         "disable_reason": "operator paused during cup final"},
        # Canonical row — auto-grown, not disabled.
        {"country_normalized": "unitedstates", "normalized": "mls",
         "country": "United States", "name": "MLS",
         "country_slug": "usa", "slug": "mls",
         "first_seen_at": datetime(2026, 2, 1, tzinfo=timezone.utc),
         "last_seen_at": datetime(2026, 11, 13, tzinfo=timezone.utc)},
    ]

    async def find_one(q, proj=None):
        for d in rows:
            if (d["country_normalized"] == q["country_normalized"]
                    and d["normalized"] == q["normalized"]):
                return d
        return None

    async def update_one(q, ops):
        for d in rows:
            if (d["country_normalized"] == q["country_normalized"]
                    and d["normalized"] == q["normalized"]):
                d.update(ops.get("$set") or {})
                return _ok_update_result()
        return _ok_update_result(matched=0, modified=0)

    async def delete_one(q):
        for i, d in enumerate(rows):
            if (d["country_normalized"] == q["country_normalized"]
                    and d["normalized"] == q["normalized"]):
                rows.pop(i)
                return _ok_delete_result()
        return _ok_delete_result(deleted=0)

    coll = MagicMock()
    coll.find = MagicMock(return_value=_AsyncCursor(list(rows)))
    coll.find_one = AsyncMock(side_effect=find_one)
    coll.update_one = AsyncMock(side_effect=update_one)
    coll.delete_one = AsyncMock(side_effect=delete_one)

    db = MagicMock()
    db.__getitem__.return_value = coll

    result = await reconcile_stored_keys(db)

    assert result["merged"] == 1
    canonical = next(d for d in rows
                     if d["country_normalized"] == "unitedstates")
    # Manual-disable preference MUST survive the merge.
    assert canonical.get("manually_disabled") is True
    assert canonical.get("disable_reason") == "operator paused during cup final"
    # Timestamps — earliest first_seen, latest last_seen.
    assert canonical["first_seen_at"] == datetime(2026, 1, 1, tzinfo=timezone.utc)
    assert canonical["last_seen_at"] == datetime(2026, 11, 13, tzinfo=timezone.utc)


@pytest.mark.asyncio
async def test_ledger_reconcile_is_idempotent():
    """Running reconcile twice is safe — the second pass finds
    nothing to migrate."""
    from betway_league_last_seen import reconcile_stored_keys

    docs: List[Dict[str, Any]] = [
        {"country_normalized": "unitedstates", "normalized": "mls",
         "display_country": "United States", "display_name": "MLS",
         "first_seen_at": datetime(2026, 1, 1, tzinfo=timezone.utc),
         "last_seen_at": datetime(2026, 11, 1, tzinfo=timezone.utc),
         "source": "refresh"},
    ]

    async def find_one(q, proj=None):
        return None

    async def update_one(q, ops):
        for d in docs:
            if (d["country_normalized"] == q["country_normalized"]
                    and d["normalized"] == q["normalized"]):
                d.update(ops.get("$set") or {})
                return _ok_update_result()
        return _ok_update_result(matched=0, modified=0)

    async def delete_one(q):
        return _ok_delete_result(deleted=0)

    coll = MagicMock()
    coll.find = MagicMock(side_effect=lambda *a, **kw: _AsyncCursor(list(docs)))
    coll.find_one = AsyncMock(side_effect=find_one)
    coll.update_one = AsyncMock(side_effect=update_one)
    coll.delete_one = AsyncMock(side_effect=delete_one)
    coll.create_index = AsyncMock()

    db = MagicMock()
    db.__getitem__.return_value = coll

    first = await reconcile_stored_keys(db)
    second = await reconcile_stored_keys(db)
    assert first["migrated"] == 0 and first["merged"] == 0
    assert second["migrated"] == 0 and second["merged"] == 0


# ─── Candidate.dedup_key attribute — confirms import fix ─────────


def test_candidate_dedup_key_is_an_attribute_not_a_helper():
    """Lock in the fact that ``dedup_key`` is a dataclass field on
    Candidate, not a module-level helper — the previous diagnose
    code imported ``_dedup_key`` from ``autopilot_engine`` which
    does not exist and would raise ImportError at the first
    simulation attempt."""
    import autopilot_engine as ae
    assert not hasattr(ae, "_dedup_key"), (
        "If a _dedup_key helper is reintroduced, update the diagnose "
        "sim to use it instead of the Candidate.dedup_key attribute."
    )
    assert "dedup_key" in ae.Candidate.__dataclass_fields__
