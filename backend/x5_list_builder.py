"""Server-side port of `buildX5Parlay` from ScheduleSubViews.js.

Builds the daily X5 Odds Accumulator list on the server so the X5
Rollover autopilot does NOT depend on anyone opening the Schedule
page.  Same output format as the frontend-authored snapshots so the
Schedule page still works unchanged.

Mirrors the frontend logic exactly:

    const X5_MARKETS = new Set(["Double Chance", "HT BTTS", "HT O/U 0.5"]);
    const TARGET_PARLAY_ODDS = 5.0;
    const MAX_LEGS = 25;

    const buildX5Parlay = (allMarkets) => {
      const pool = allMarkets
        .filter((m) => m.betway_eligible !== false)
        .filter((m) => X5_MARKETS.has(m.market_type))
        .filter((m) => m.outcome !== false)
        .sort((a, b) => (b.confidence || 0) - (a.confidence || 0));
      const used = new Set();
      const legs = [];
      let product = 1.0;
      for (const m of pool) {
        if (legs.length >= MAX_LEGS) break;
        if (used.has(m.match_id)) continue;
        const o = impliedOdds(m.confidence);
        used.add(m.match_id);
        legs.push({ ...m, implied_odds: o });
        product *= o;
        if (product >= TARGET_PARLAY_ODDS) break;
      }
      return { legs, product };
    };

The snapshot is persisted in ``daily_picks_snapshots`` with
``type='x5'``, ``list_key='default'`` — the same (date, type, list_key)
unique index the picks snapshot router uses, so the Schedule page's
`fetchSnapshot(date, "x5")` call hits the exact doc we wrote.
"""
from __future__ import annotations

import logging
from datetime import datetime, timezone
from typing import Tuple, Any, Dict, List, Optional

logger = logging.getLogger(__name__)

PICKS_COL = "daily_picks_snapshots"

X5_MARKETS = {"Double Chance", "HT BTTS", "HT O/U 0.5"}
TARGET_PARLAY_ODDS = 5.0
MAX_LEGS = 25
MIN_CONFIDENCE = 2.0
MAX_CONFIDENCE = 99.0


def implied_odds(confidence_pct: float) -> float:
    """Exact port of frontend ``impliedOdds``."""
    try:
        c = float(confidence_pct)
    except Exception:
        c = 0.0
    c = max(MIN_CONFIDENCE, min(MAX_CONFIDENCE, c))
    return max(1.05, min(50.0, 100.0 / c))


def _flatten_markets(schedule_payload: Any) -> List[Dict[str, Any]]:
    """Exact port of frontend ``flattenMarkets``.  Accepts both a
    Pydantic ScheduleDayDTO (via ``model_dump``) and a plain dict."""
    if hasattr(schedule_payload, "model_dump"):
        data = schedule_payload.model_dump()
    else:
        data = schedule_payload or {}
    out: List[Dict[str, Any]] = []
    for lg in data.get("leagues") or []:
        for f in lg.get("fixtures") or []:
            if not f.get("has_prediction"):
                continue
            for m in f.get("markets") or []:
                out.append({
                    "match_id": f.get("match_id"),
                    "fixture_id": f.get("fixture_id"),
                    "league_id": lg.get("league_id"),
                    "league_name": lg.get("league_name"),
                    "league_country": lg.get("league_country"),
                    "betway_eligible": lg.get("betway_eligible") is not False,
                    "home": (f.get("home_team") or {}).get("name"),
                    "away": (f.get("away_team") or {}).get("name"),
                    "kickoff_iso": f.get("kickoff_iso"),
                    "market_type": m.get("market_type"),
                    "prediction": m.get("prediction"),
                    "confidence": m.get("confidence") or 0,
                    "risk_level": m.get("risk_level"),
                    "outcome": m.get("outcome"),
                    "rationale": m.get("rationale"),
                })
    return out


def _build_x5_legs(all_markets: List[Dict[str, Any]]) -> Dict[str, Any]:
    """Pure selector — mirrors ``buildX5Parlay``."""
    pool = [
        m for m in all_markets
        if m.get("betway_eligible") is not False
        and m.get("market_type") in X5_MARKETS
        and m.get("outcome") is not False
    ]
    pool.sort(key=lambda m: float(m.get("confidence") or 0.0), reverse=True)

    used: set = set()
    legs: List[Dict[str, Any]] = []
    product = 1.0
    for m in pool:
        if len(legs) >= MAX_LEGS:
            break
        mid = m.get("match_id")
        if mid is None or mid in used:
            continue
        o = implied_odds(m.get("confidence") or 0.0)
        used.add(mid)
        leg = dict(m)
        leg["implied_odds"] = o
        legs.append(leg)
        product *= o
        if product >= TARGET_PARLAY_ODDS:
            break
    return {"legs": legs, "product": product}


def _picks_product(picks: List[Dict[str, Any]]) -> float:
    prod = 1.0
    for p in picks:
        prod *= implied_odds(p.get("confidence") or 0.0)
    return prod


def extend_to_target(
    kept: List[Dict[str, Any]], pool_markets: List[Dict[str, Any]],
) -> Dict[str, Any]:
    """Top up ``kept`` snapshot picks from ``pool_markets`` until the
    combined implied odds reach ``TARGET_PARLAY_ODDS`` (or MAX_LEGS).

    Pure.  Kept legs are never dropped or reordered, and a fixture already
    on the list is never added twice.  Added legs follow the same selection
    rules as ``_build_x5_legs`` (best confidence first, one leg per match).
    """
    used = {str(p.get("match_id")) for p in kept if p.get("match_id") is not None}
    product = _picks_product(kept)
    added: List[Dict[str, Any]] = []
    if product < TARGET_PARLAY_ODDS and len(kept) < MAX_LEGS:
        pool = [
            m for m in pool_markets
            if m.get("betway_eligible") is not False
            and m.get("market_type") in X5_MARKETS
            and m.get("outcome") is not False
            and m.get("match_id") is not None
            and str(m.get("match_id")) not in used
        ]
        pool.sort(key=lambda m: float(m.get("confidence") or 0.0), reverse=True)
        for m in pool:
            if len(kept) + len(added) >= MAX_LEGS or product >= TARGET_PARLAY_ODDS:
                break
            mid = str(m.get("match_id"))
            if mid in used:
                continue
            used.add(mid)
            added.append(_leg_to_snapshot_pick(m))
            product *= implied_odds(m.get("confidence") or 0.0)
    return {"picks": list(kept) + added, "added": added, "product": product}


def _leg_to_snapshot_pick(leg: Dict[str, Any]) -> Dict[str, Any]:
    """Match the shape ``PickIn`` / Schedule frontend expects."""
    return {
        "match_id": str(leg.get("match_id") or ""),
        "fixture_id": leg.get("fixture_id"),
        "league_id": leg.get("league_id"),
        "league_name": leg.get("league_name") or "",
        "league_country": leg.get("league_country") or "",
        "home": leg.get("home") or "",
        "away": leg.get("away") or "",
        "kickoff_iso": leg.get("kickoff_iso"),
        "market_type": leg.get("market_type") or "",
        "prediction": leg.get("prediction") or "",
        "confidence": float(leg.get("confidence") or 0.0),
        "risk_level": leg.get("risk_level"),
        "outcome": leg.get("outcome") if leg.get("outcome") is not None else None,
    }


async def top_up_supported(
    db, date_iso: str, kept: List[Dict[str, Any]],
) -> List[Dict[str, Any]]:
    """Top up a filtered x5 list from the day's *supported* games until it
    reaches ``TARGET_PARLAY_ODDS``.  Used before a new snapshot is stored,
    so a list the filter thinned out is not locked in thin (ticket 288530:
    2 legs stored for 2026-10-28).  Any failure returns ``kept``.
    """
    if _picks_product(kept) >= TARGET_PARLAY_ODDS:
        return kept
    try:
        from schedule_routes import get_day_schedule  # type: ignore
        from betway_supported_leagues import filter_supported
        payload = await get_day_schedule(db, date_iso, engine="standard")
        pool, _ = await filter_supported(db, _flatten_markets(payload))
        grown = extend_to_target(kept, pool)
    except Exception as e:
        logger.warning(f"[x5-list] {date_iso}: top-up before store failed: {e}")
        return kept
    if grown["added"]:
        logger.info(
            f"[x5-list] {date_iso}: filter left {len(kept)} leg(s); added "
            f"{len(grown['added'])} supported leg(s) before store, "
            f"product now {grown['product']:.2f}"
        )
    return grown["picks"]


async def _rebuild_after_filter(
    db, date_iso: str, list_key: str, existing: Dict[str, Any],
    kept: List[Dict[str, Any]],
) -> Tuple[List[Dict[str, Any]], int]:
    """The betway-supported filter removed legs from a stored snapshot.

    If what is left still reaches ``TARGET_PARLAY_ODDS`` nothing changes.
    Otherwise top it up from the live schedule's *supported* games and
    persist the result (previous list kept in ``previous_picks``).  Any
    failure leaves the plain filtered list, i.e. the old behaviour.
    Returns ``(picks, number_added)``.
    """
    if _picks_product(kept) >= TARGET_PARLAY_ODDS:
        return kept, 0
    try:
        from schedule_routes import get_day_schedule  # type: ignore
        from betway_supported_leagues import filter_supported
        payload = await get_day_schedule(db, date_iso, engine="standard")
        pool, _ = await filter_supported(db, _flatten_markets(payload))
        grown = extend_to_target(kept, pool)
    except Exception as e:
        logger.warning(f"[x5-list] {date_iso}: rebuild after filter failed: {e}")
        return kept, 0
    if not grown["added"]:
        return kept, 0
    try:
        await db[PICKS_COL].update_one(
            {"date": date_iso, "type": "x5", "list_key": list_key},
            {"$set": {
                "picks": grown["picks"],
                "previous_picks": existing.get("picks") or [],
                "rebuilt_at": datetime.now(timezone.utc),
                "rebuilt_reason": "betway_filter_removed_legs",
            }},
        )
    except Exception as e:  # still return the grown list for this run
        logger.warning(f"[x5-list] {date_iso}: could not persist rebuilt list: {e}")
    logger.info(
        f"[x5-list] {date_iso}: filter left {len(kept)} leg(s); added "
        f"{len(grown['added'])} supported leg(s), product now {grown['product']:.2f}"
    )
    return grown["picks"], len(grown["added"])


async def build_or_load_x5_snapshot(
    db,
    date_iso: str,
    *,
    list_key: str = "default",
    force_rebuild: bool = False,
    only_betway_supported: bool = True,
) -> Dict[str, Any]:
    """Return the locked x5 snapshot picks for ``date_iso``.

    1. If a snapshot already exists (same (date, 'x5', list_key)) → return it.
    2. Otherwise build the list via ``get_day_schedule(db, date_iso)``,
       persist it with the same shape the picks-snapshot router writes,
       and return it.  Idempotent — a race between this call and the
       frontend's `postSnapshotAndReturn` is safe because of the unique
       index on (date, type, list_key).

    With ``only_betway_supported`` (default) picks from leagues
    ``betway_supported_leagues.verdict`` rejects are dropped: before
    selection on a fresh build (so the list still reaches the target
    odds from supported games) and on read for an already-stored
    snapshot (the stored doc is left as-is).

    Returns:
        {"picks": [...], "built_now": bool, "source": "snapshot"|"built",
         "total_markets_considered": int, "pool_size": int,
         "product": float|None}
    """
    # 1. Load existing snapshot
    if not force_rebuild:
        existing = await db[PICKS_COL].find_one(
            {"date": date_iso, "type": "x5", "list_key": list_key},
            {"_id": 0},
        )
        if existing and existing.get("picks"):
            stored = existing.get("picks") or []
            removed: Dict[str, int] = {}
            rebuilt_added = 0
            if only_betway_supported:
                from betway_supported_leagues import filter_supported
                stored, removed = await filter_supported(db, stored)
                if removed:
                    # Dropping legs can leave the list below the target
                    # odds / too thin; top it up from supported games.
                    stored, rebuilt_added = await _rebuild_after_filter(
                        db, date_iso, list_key, existing, stored,
                    )
            return {
                "picks": stored,
                "built_now": False,
                "source": "snapshot",
                "total_markets_considered": None,
                "pool_size": None,
                "product": round(_picks_product(stored), 4) if stored else None,
                "betway_filter_removed": removed,
                "rebuilt": rebuilt_added > 0,
                "rebuilt_added": rebuilt_added,
            }

    # 2. Build from the live schedule payload.  Imported lazily so this
    # module can be imported from scripts without pulling in FastAPI.
    from schedule_routes import get_day_schedule  # type: ignore
    payload = await get_day_schedule(db, date_iso, engine="standard")
    all_markets = _flatten_markets(payload)
    removed = {}
    pool_markets = all_markets
    if only_betway_supported:
        from betway_supported_leagues import filter_supported
        pool_markets, removed = await filter_supported(db, all_markets)
        if removed:
            logger.info(f"[x5-list] {date_iso}: betway-supported filter removed {removed}")
    built = _build_x5_legs(pool_markets)
    legs = built["legs"]
    picks = [_leg_to_snapshot_pick(l) for l in legs]

    # 3. Persist (idempotent — the picks-snapshot router guarantees the
    # unique index; we try insert, swallow DuplicateKeyError and reload).
    try:
        from pymongo.errors import DuplicateKeyError
    except Exception:  # pragma: no cover
        DuplicateKeyError = Exception  # type: ignore

    try:
        await db[PICKS_COL].insert_one({
            "date": date_iso,
            "type": "x5",
            "list_key": list_key,
            "created_at": datetime.now(timezone.utc),
            "settled_at": None,
            "picks": picks,
            "built_by": "server_x5_list_builder",
        })
        built_now = True
    except DuplicateKeyError:
        built_now = False
        existing = await db[PICKS_COL].find_one(
            {"date": date_iso, "type": "x5", "list_key": list_key},
            {"_id": 0, "picks": 1},
        )
        if existing and existing.get("picks"):
            picks = existing["picks"]
            if only_betway_supported:
                from betway_supported_leagues import filter_supported
                picks, removed = await filter_supported(db, picks)

    return {
        "picks": picks,
        "built_now": built_now,
        "source": "built" if built_now else "snapshot",
        "total_markets_considered": len(all_markets),
        "pool_size": len(legs),
        "product": round(float(built["product"]), 4),
        "betway_filter_removed": removed,
    }
