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


def _parse_iso_to_utc(iso_str: Any) -> Optional[datetime]:
    """Parse an ISO-8601 kickoff string into an aware UTC datetime.

    Accepts the ``Z`` suffix and offsetless strings (treated as UTC).
    Returns ``None`` when parsing fails so callers can fall back to a
    permissive policy on garbage input.
    """
    if not isinstance(iso_str, str) or not iso_str:
        return None
    s = iso_str.strip()
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(s)
    except Exception:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _is_prospective_at(kickoff_iso: Any, now_utc: datetime) -> bool:
    """Iter 277 — selection-time eligibility (no result leakage).

    A market is prospective at ``now_utc`` iff its kickoff is strictly
    after ``now_utc``.  Markets whose kickoff has already passed cannot
    enter a new prospective list — they have either in-play state or a
    settled outcome, both of which are information the selector must
    not use.

    Unknown / unparseable kickoffs are treated as NOT prospective:
    without a verifiable future kickoff we cannot certify the pick is
    still forward-looking, so we refuse to admit it.
    """
    dt = _parse_iso_to_utc(kickoff_iso)
    if dt is None:
        return False
    return dt > now_utc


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


def _build_x5_legs(
    all_markets: List[Dict[str, Any]],
    *,
    now_utc: Optional[datetime] = None,
) -> Dict[str, Any]:
    """Pure selector — mirrors ``buildX5Parlay`` (frontend).

    Iter 277 — eligibility is strictly selection-time information:
    ``betway_eligible``, ``market_type``, ``confidence`` and ``kickoff_iso``.
    The prior ``outcome is not False`` filter was result leakage: it
    retained known winners while dropping known losers whenever this
    selector was re-run against already-settled data.  Replacing it
    with ``_is_prospective_at`` guarantees an as-of replay built at
    fixed ``now_utc`` with identical inputs produces the same list
    regardless of what outcome labels say.
    """
    if now_utc is None:
        now_utc = datetime.now(timezone.utc)

    pool = [
        m for m in all_markets
        if m.get("betway_eligible") is not False
        and m.get("market_type") in X5_MARKETS
        and _is_prospective_at(m.get("kickoff_iso"), now_utc)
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
    selection on a fresh build and on read for an already-stored
    snapshot.  A stored doc is never topped up or rewritten.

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
            if only_betway_supported:
                from betway_supported_leagues import filter_supported
                # Legs the filter drops are simply gone: the stored list is
                # never extended or rewritten, so the rollover only ever bets
                # games from the list that was saved for the day.  Too few
                # left means the scheduler skips the day.
                stored, removed = await filter_supported(db, stored)
            return {
                "picks": stored,
                "built_now": False,
                "source": "snapshot",
                "total_markets_considered": None,
                "pool_size": None,
                "product": round(_picks_product(stored), 4) if stored else None,
                "betway_filter_removed": removed,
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


async def build_x5_from_live_schedule(
    db,
    date_iso: str,
    *,
    only_betway_supported: bool = True,
) -> Dict[str, Any]:
    """2026-02 — "Pick from: Live schedule" source.

    Recomputes the X5 Odds (DC + HT) list from today's live schedule
    using the **same** selection rules as ``build_or_load_x5_snapshot``
    (same `X5_MARKETS`, same confidence sort, same TARGET_PARLAY_ODDS,
    same MAX_LEGS cap).  Difference:

      * NEVER reads or writes ``daily_picks_snapshots``.  The caller
        (scheduler) freezes the chosen slip into the per-day doc; the
        shared Schedule snapshot stays untouched.
      * No idempotency / dedup against saved lists.  Each call is a
        fresh view of the schedule at ``date_iso``.

    Returns the same envelope shape as ``build_or_load_x5_snapshot``
    (``picks``, ``source="live_schedule"``, ``pool_size``, ``product``,
    ``betway_filter_removed``) so the scheduler can treat both sources
    uniformly.
    """
    from schedule_routes import get_day_schedule  # type: ignore
    payload = await get_day_schedule(db, date_iso, engine="standard")
    all_markets = _flatten_markets(payload)
    removed: Dict[str, int] = {}
    pool_markets = all_markets
    if only_betway_supported:
        from betway_supported_leagues import filter_supported
        pool_markets, removed = await filter_supported(db, all_markets)
        if removed:
            logger.info(
                f"[x5-live] {date_iso}: betway-supported filter removed {removed}"
            )
    built = _build_x5_legs(pool_markets)
    legs = built["legs"]
    picks = [_leg_to_snapshot_pick(l) for l in legs]
    return {
        "picks": picks,
        "built_now": True,
        "source": "live_schedule",
        "total_markets_considered": len(all_markets),
        "pool_size": len(legs),
        "product": round(float(built["product"]), 4),
        "betway_filter_removed": removed,
    }
