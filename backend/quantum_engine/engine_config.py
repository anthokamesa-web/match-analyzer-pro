"""Engine Config — site-wide admin toggle for which engines run, plus
per-market routing of the "headline" prediction shown to end-users.

Storage: a single document in `db.system_config` with key="engine_config".
Cached in-process for 60s so config reads don't hit Mongo on every
prediction.
"""
from __future__ import annotations

import asyncio
from datetime import datetime, timezone, timedelta
from typing import Any, Dict, Optional

_CACHE: Dict[str, Any] = {"value": None, "expires_at": None}
_CACHE_LOCK = asyncio.Lock()

DEFAULT_CONFIG: Dict[str, Any] = {
    "engines": {
        "classic": True,    # legacy NDAKUBET engine — still runs in parallel for comparison
        "quantum": True,    # Iter 85 — Quantum is now the primary engine
    },
    # Iter 85 — Quantum promoted to primary.  Classic keeps running in
    # parallel for the side-by-side comparison view, but every headline
    # prediction the user sees now comes from Quantum by default.
    # Which engine drives the HEADLINE prediction (the one shown on
    # MatchDetailsPage / homepage carousels) per market.  Acceptable
    # values: "classic", "quantum", or "best" (highest-confidence wins).
    "headline_routing": {
        "default":                       "quantum",
        # Full-match markets ------------------------------------------
        "1X2":                           "quantum",
        "Double Chance":                 "quantum",
        "Draw No Bet (DNB)":             "quantum",
        "Both Teams to Score (BTTS)":    "quantum",
        "BTTS":                          "quantum",   # legacy alias
        "Over/Under 1.5":                "quantum",   # Iter 85 — user request
        "Over/Under 2.5":                "quantum",
        "Over/Under 3.5":                "quantum",   # Iter 85 — user request
        "Asian Handicap":                "quantum",   # Iter 85 — user request
        "Correct Score":                 "quantum",
        # Halftime markets --------------------------------------------
        "HT Result":                     "quantum",
        "HT BTTS":                       "quantum",
        "HT O/U 0.5":                    "quantum",   # Iter 85 — user request
        "HT O/U 1.5":                    "quantum",   # Iter 85 — user request
        # Specials ----------------------------------------------------
        "Goal Before 15'":               "quantum",   # Iter 85 — user request
        "Goal Before 30'":               "quantum",
    },
    # Parallel-run sampling rate.  1.0 = quantum runs on every match,
    # 0.5 = on half.  Lower if you need to economise API calls during
    # ramp-up.
    "parallel_sample_rate": 1.0,
    "updated_at": None,
    "updated_by": None,
}


async def get_engine_config(db) -> Dict[str, Any]:
    now = datetime.now(timezone.utc)
    cached = _CACHE.get("value")
    expires = _CACHE.get("expires_at")
    if cached and expires and now < expires:
        return cached
    async with _CACHE_LOCK:
        doc = await db.system_config.find_one({"key": "engine_config"}, {"_id": 0})
        if not doc:
            doc = {"key": "engine_config", **DEFAULT_CONFIG}
            await db.system_config.update_one(
                {"key": "engine_config"},
                {"$setOnInsert": doc},
                upsert=True,
            )
        # Backfill any keys missing from older saved configs.
        merged = {**DEFAULT_CONFIG, **{k: v for k, v in doc.items() if k != "key"}}
        if isinstance(doc.get("engines"), dict):
            merged["engines"] = {**DEFAULT_CONFIG["engines"], **doc["engines"]}
        if isinstance(doc.get("headline_routing"), dict):
            merged["headline_routing"] = {
                **DEFAULT_CONFIG["headline_routing"],
                **doc["headline_routing"],
            }
        _CACHE["value"] = merged
        _CACHE["expires_at"] = now + timedelta(seconds=60)
        return merged


async def update_engine_config(
    db,
    *,
    engines: Optional[Dict[str, bool]] = None,
    headline_routing: Optional[Dict[str, str]] = None,
    parallel_sample_rate: Optional[float] = None,
    updated_by: Optional[str] = None,
) -> Dict[str, Any]:
    cur = await get_engine_config(db)
    new_engines = {**cur.get("engines", {}), **(engines or {})}
    new_routing = {**cur.get("headline_routing", {}), **(headline_routing or {})}
    new_doc = {
        "engines": new_engines,
        "headline_routing": new_routing,
        "parallel_sample_rate": (
            float(parallel_sample_rate) if parallel_sample_rate is not None
            else cur.get("parallel_sample_rate", 1.0)
        ),
        "updated_at": datetime.now(timezone.utc).isoformat(),
        "updated_by": updated_by,
    }
    await db.system_config.update_one(
        {"key": "engine_config"},
        {"$set": new_doc},
        upsert=True,
    )
    # Invalidate cache
    _CACHE["value"] = None
    _CACHE["expires_at"] = None
    return await get_engine_config(db)


def is_engine_enabled(config: Dict[str, Any], engine: str) -> bool:
    return bool((config.get("engines") or {}).get(engine, False))


def headline_for_market(config: Dict[str, Any], market_type: str) -> str:
    routing = config.get("headline_routing") or {}
    return routing.get(market_type) or routing.get("default") or "classic"


# Convenience for the parallel-run hook
async def should_run_quantum(db) -> bool:
    cfg = await get_engine_config(db)
    if not is_engine_enabled(cfg, "quantum"):
        return False
    rate = float(cfg.get("parallel_sample_rate") or 1.0)
    if rate >= 1.0:
        return True
    import random
    return random.random() < rate
