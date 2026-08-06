"""Iter 209d — Per-market admin enable/disable toggle (soft off).

Stores enable/disable flags per (engine, market_type) tuple so admins
can hide an under-performing market from accuracy reporting + calibration
WITHOUT stopping the engine from generating it (so we can keep shadow-
monitoring it for recovery).

Usage:
  * `get_disabled_markets(db, engine)` — fast in-memory lookup helper
    cached for ``CACHE_TTL_S`` seconds.
  * `set_market_enabled(db, market_type, engine, enabled, ...)`
  * `list_settings(db)` — return ALL stored settings for the admin panel.

The reporting consumers (`rebuild_accuracy_summary`, `get_track_record`,
`rebuild_calibration_table`, Quantum equivalents) call
`get_disabled_markets` and skip matching rows.
"""
from __future__ import annotations

import time
from datetime import datetime, timezone
from typing import Optional, Set, Dict, List

CACHE_TTL_S = 30
_cache: Dict[str, Dict] = {}  # {engine: {"markets": set(), "loaded_at": ts}}

VALID_ENGINES = {"classic", "quantum"}


async def get_disabled_markets(db, engine: str) -> Set[str]:
    """Return the set of market_type strings that are currently disabled
    for the given engine.  Cached for ``CACHE_TTL_S`` seconds.
    """
    engine = (engine or "").lower()
    if engine not in VALID_ENGINES:
        return set()
    now = time.time()
    entry = _cache.get(engine)
    if entry and (now - entry["loaded_at"]) < CACHE_TTL_S:
        return entry["markets"]
    disabled: Set[str] = set()
    cur = db.market_settings.find(
        {"engine": engine, "enabled": False},
        {"_id": 0, "market_type": 1},
    )
    async for d in cur:
        mt = d.get("market_type")
        if mt:
            disabled.add(mt)
    _cache[engine] = {"markets": disabled, "loaded_at": now}
    return disabled


def invalidate_cache(engine: Optional[str] = None) -> None:
    if engine is None:
        _cache.clear()
    else:
        _cache.pop((engine or "").lower(), None)


async def set_market_enabled(
    db,
    market_type: str,
    engine: str,
    enabled: bool,
    reason: Optional[str] = None,
    admin_email: Optional[str] = None,
) -> Dict:
    """Set ``enabled`` for the (engine, market_type) tuple.  Idempotent."""
    engine = (engine or "").lower()
    if engine not in VALID_ENGINES:
        raise ValueError(f"engine must be one of {VALID_ENGINES}")
    if not market_type:
        raise ValueError("market_type is required")
    now = datetime.now(timezone.utc).isoformat()
    update: Dict = {
        "engine": engine,
        "market_type": market_type,
        "enabled": bool(enabled),
        "updated_at": now,
        "updated_by": admin_email or "system",
    }
    if not enabled:
        update["disabled_at"] = now
        update["disabled_reason"] = reason or "Underperforming"
        update["disabled_by"] = admin_email or "system"
    else:
        # Re-enable clears the legacy disable metadata.
        update["disabled_at"] = None
        update["disabled_reason"] = None
        update["disabled_by"] = None
    await db.market_settings.update_one(
        {"engine": engine, "market_type": market_type},
        {"$set": update},
        upsert=True,
    )
    invalidate_cache(engine)
    return update


async def list_settings(db) -> List[Dict]:
    out: List[Dict] = []
    async for d in db.market_settings.find({}, {"_id": 0}):
        out.append(d)
    out.sort(key=lambda r: (r.get("engine", ""), r.get("market_type", "")))
    return out
