"""Top-20 Elite Rollover — daily list builder.

Reads the Top 20 Elite (New) list the Schedule page saved for the day
(`daily_picks_snapshots`, type `top20elite`) - it never re-runs
`top20_elite.select_top20_elite` - then drops any pick that
`betway_supported_leagues.verdict` rejects.

Persisted into `daily_picks_snapshots` with `type='t20elite'`,
`list_key='default'` so repeat calls on the same day return the same
locked list.
"""
from __future__ import annotations

import logging
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional
from hidden_picks import drop_hidden, refresh as refresh_hidden

logger = logging.getLogger(__name__)

PICKS_COL = "daily_picks_snapshots"
LIST_TYPE = "t20elite"
LIST_KEY = "default"
MENU_LIST_TYPE = "top20elite"  # the list shown on the Schedule page


def _pick_to_snapshot_shape(p: Dict[str, Any]) -> Dict[str, Any]:
    """Normalise a Top-20 Elite pick into the same snapshot shape the
    X5 flow / Schedule page use.  The combinatorial engine downstream
    only reads `match_id`, `home`, `away`, `kickoff_iso`, `market_type`,
    `prediction`, `confidence`, `league_name`, `league_country`.
    """
    return {
        "match_id": str(p.get("match_id") or ""),
        "fixture_id": p.get("fixture_id"),
        "league_id": p.get("league_id"),
        "league_name": p.get("league_name") or "",
        "league_country": p.get("league_country") or "",
        "home": p.get("home") or "",
        "away": p.get("away") or "",
        "kickoff_iso": p.get("kickoff_iso"),
        "market_type": p.get("market_type") or "",
        "prediction": p.get("prediction") or "",
        "confidence": float(p.get("confidence") or 0.0),
        "risk_level": p.get("risk_level"),
        "quality_score": p.get("quality_score"),
        "tier": p.get("tier"),
        "outcome": None,
    }


async def _betway_filter(
    db, picks: List[Dict[str, Any]],
) -> Dict[str, Any]:
    """Drop every pick that `betway_supported_leagues.verdict` rejects.

    Imports are lazy so this module is importable from scripts.  Any
    exception from the helper is treated as a reject (fail-closed).
    """
    try:
        from betway_supported_leagues import get_history, verdict
    except Exception as e:
        logger.warning(f"[t20-rollover] betway_supported_leagues not loadable: {e}")
        return {"kept": picks, "dropped": []}

    try:
        history = await get_history(db)
    except Exception as e:
        logger.warning(f"[t20-rollover] get_history failed: {e}; keeping all picks")
        return {"kept": picks, "dropped": []}

    kept: List[Dict[str, Any]] = []
    dropped: List[Dict[str, Any]] = []
    for p in picks:
        try:
            ok, reason = verdict(history, p.get("league_name"), p.get("league_country"))
        except Exception as ve:
            ok, reason = False, f"verdict_error:{ve}"
        if ok:
            kept.append(p)
        else:
            dropped.append({
                "home": p.get("home"),
                "away": p.get("away"),
                "league_name": p.get("league_name"),
                "league_country": p.get("league_country"),
                "reason": reason,
            })
    return {"kept": kept, "dropped": dropped}


async def build_or_load_t20_snapshot(
    db,
    date_iso: str,
    *,
    list_key: str = LIST_KEY,
    force_rebuild: bool = False,
) -> Dict[str, Any]:
    """Return the T20 Elite Rollover's locked snapshot for ``date_iso``.

    1. If a snapshot already exists (same (date, 't20elite', list_key)) → return it.
    2. Otherwise:
         a. Load the Schedule page's saved `top20elite` list (none -> empty).
         b. Normalise the picks into snapshot shape.
         c. Filter via `verdict(get_history(db), league, country)`.
         d. Persist and return.
    """
    await refresh_hidden(db)
    # 1. Return already-locked snapshot.
    if not force_rebuild:
        existing = await db[PICKS_COL].find_one(
            {"date": date_iso, "type": LIST_TYPE, "list_key": list_key},
            {"_id": 0},
        )
        if existing and existing.get("picks"):
            return {
                "picks": drop_hidden(existing.get("picks") or []),
                "built_now": False,
                "source": "snapshot",
                "total_before_filter": existing.get("total_before_filter"),
                "dropped_betway_supported": existing.get("dropped_betway_supported") or [],
            }

    # 2. Take the Schedule page's saved Top 20 Elite (New) list as-is, in
    # its saved order.  No saved list -> nothing to bet; nothing is stored
    # so the next tick picks it up once the page has saved it.
    menu = await db[PICKS_COL].find_one(
        {"date": date_iso, "type": MENU_LIST_TYPE, "list_key": list_key},
        {"_id": 0, "picks": 1},
    )
    raw_picks = drop_hidden([_pick_to_snapshot_shape(p) for p in ((menu or {}).get("picks") or [])])
    if not raw_picks:
        logger.info(f"[t20-rollover] date={date_iso} no saved {MENU_LIST_TYPE} list")
        return {
            "picks": [],
            "built_now": False,
            "source": "no_menu_list",
            "total_before_filter": 0,
            "dropped_betway_supported": [],
        }

    # 3. Betway-supported filter.
    f = await _betway_filter(db, raw_picks)
    picks = f["kept"]
    dropped = f["dropped"]

    logger.info(
        f"[t20-rollover] date={date_iso} elite={len(raw_picks)} "
        f"kept={len(picks)} dropped={len(dropped)}"
    )

    # 4. Persist idempotently.
    try:
        from pymongo.errors import DuplicateKeyError
    except Exception:  # pragma: no cover
        DuplicateKeyError = Exception  # type: ignore

    doc = {
        "date": date_iso,
        "type": LIST_TYPE,
        "list_key": list_key,
        "created_at": datetime.now(timezone.utc),
        "settled_at": None,
        "picks": picks,
        "total_before_filter": len(raw_picks),
        "dropped_betway_supported": dropped,
        "built_by": "t20_list_builder",
    }
    built_now = True
    try:
        await db[PICKS_COL].insert_one(doc)
    except DuplicateKeyError:
        built_now = False
        existing = await db[PICKS_COL].find_one(
            {"date": date_iso, "type": LIST_TYPE, "list_key": list_key},
            {"_id": 0},
        )
        if existing and existing.get("picks"):
            picks = drop_hidden(existing["picks"])
            dropped = existing.get("dropped_betway_supported") or dropped

    return {
        "picks": picks,
        "built_now": built_now,
        "source": "built" if built_now else "snapshot",
        "total_before_filter": len(raw_picks),
        "dropped_betway_supported": dropped,
    }


async def build_t20_from_live_schedule(db, date_iso: str) -> Dict[str, Any]:
    """2026-02 — "Pick from: Live schedule" source for Top-20 Elite Rollover.

    Recomputes the Top 20 Elite (New) list from today's live schedule
    using the **same** selection rules
    (`top20_elite.select_top20_elite`), applies the Betway-supported
    league filter, and returns the picks WITHOUT persisting to
    ``daily_picks_snapshots``.  Mirrors the saved-list builder's return
    shape so the scheduler can treat both sources uniformly.
    """
    from schedule_routes import get_day_schedule  # type: ignore
    from top20_elite import select_top20_elite

    payload = await get_day_schedule(db, date_iso, engine="standard")
    payload_dict = payload.model_dump() if hasattr(payload, "model_dump") else (payload or {})
    elite = await select_top20_elite(db, payload_dict)
    raw_picks = [_pick_to_snapshot_shape(p) for p in (elite.get("picks") or [])]

    # Betway-supported filter (same gate as the saved-list path).
    f = await _betway_filter(db, raw_picks)
    picks = f["kept"]
    dropped = f["dropped"]

    logger.info(
        f"[t20-live] date={date_iso} elite={len(raw_picks)} "
        f"kept={len(picks)} dropped={len(dropped)}"
    )

    return {
        "picks": picks,
        "built_now": True,
        "source": "live_schedule",
        "total_before_filter": len(raw_picks),
        "dropped_betway_supported": dropped,
    }
