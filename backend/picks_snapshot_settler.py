"""Iter 275 — Auto-settle daily_picks_snapshots (x5 / top20 / easywin).

The Schedule page snapshots the user's daily x5, top20 and easywin
lists on lock so their hit-rate history stays stable.  Outcomes on
each snapshotted pick are lazily resolved:

  1. The 15-min accuracy cron settles fixtures into
     `db.prediction_results.results[].outcome`.
  2. This module walks recent snapshots and re-stamps every pick's
     `outcome` from those settled results — the missing link that was
     causing the "96 pending" state on the Last 7d panel.

Idempotent: only writes when at least one pick's outcome actually
changed, so it's safe to schedule as often as the cron runs.
"""
from __future__ import annotations

import logging
from datetime import datetime, timezone, timedelta
from typing import Any, Dict, List, Optional, Tuple

logger = logging.getLogger(__name__)

PICKS_COL = "daily_picks_snapshots"


async def settle_snapshots_for_date_range(
    db,
    *,
    lookback_days: int = 14,
    snap_types: Optional[List[str]] = None,
) -> Dict[str, Any]:
    """Re-stamp `outcome` on every snapshot pick in the last N days.

    Reads outcomes from `db.prediction_results.results[]` keyed by
    `(fixture_id | match_id, market_type, prediction)` so it works
    even when `db.matches` has been purged for the day.
    """
    snap_types = snap_types or [
        "x5", "top20", "easywin", "top20elite", "x5elite",
        # Iter 276 — Master Week list keyed by Monday-of-week. Each
        # pick holds its own fixture_id/match_id, so settlement here
        # resolves per-pick (not per-snapshot-date) just like the
        # daily types — the weekly Monday key is only a snapshot
        # identifier, never a kickoff assumption.
        "top20master",
    ]
    cutoff = (datetime.now(timezone.utc) - timedelta(days=lookback_days)).strftime("%Y-%m-%d")

    cursor = db[PICKS_COL].find({
        "type": {"$in": snap_types},
        "date": {"$gte": cutoff},
    })

    snapshots: List[Dict[str, Any]] = []
    async for s in cursor:
        picks = s.get("picks") or []
        pending = sum(1 for p in picks if p.get("outcome") is None)
        if pending > 0:
            snapshots.append(s)

    if not snapshots:
        return {"snapshots_scanned": 0, "picks_flipped": 0, "snapshots_updated": 0}

    # Collect the union of match_ids we care about so we do a single
    # bulk lookup against db.matches → fixture_id.
    all_match_ids: List[str] = []
    for s in snapshots:
        for p in s.get("picks") or []:
            mid = str(p.get("match_id") or "")
            if mid and p.get("outcome") is None:
                all_match_ids.append(mid)
    all_match_ids = list({m for m in all_match_ids if m})

    # match_id → fixture_id lookup (bulk).
    mid_to_fid: Dict[str, int] = {}
    if all_match_ids:
        async for m in db.matches.find(
            {"id": {"$in": all_match_ids}},
            {"_id": 0, "id": 1, "fixture_id": 1},
        ):
            fid = m.get("fixture_id")
            if fid is not None:
                mid_to_fid[str(m["id"])] = int(fid)

    # fixture_id → outcome_map lookup (bulk).
    all_fids = list({v for v in mid_to_fid.values()})
    outcomes_by_fid: Dict[int, Dict[Tuple[str, str], Optional[bool]]] = {}
    if all_fids:
        async for r in db.prediction_results.find(
            {"fixture_id": {"$in": all_fids}},
            {"_id": 0, "fixture_id": 1, "results": 1},
        ):
            fid = r.get("fixture_id")
            if fid is None:
                continue
            lookup: Dict[Tuple[str, str], Optional[bool]] = {}
            for entry in r.get("results", []) or []:
                key = (
                    str(entry.get("market_type") or ""),
                    str(entry.get("prediction") or ""),
                )
                lookup[key] = entry.get("outcome")
            outcomes_by_fid[int(fid)] = lookup

    # Walk snapshots, flip outcomes.
    picks_flipped = 0
    snapshots_updated = 0
    for s in snapshots:
        flips_here = 0
        picks = s.get("picks") or []
        for p in picks:
            if p.get("outcome") is not None:
                continue
            mid = str(p.get("match_id") or "")
            fid = mid_to_fid.get(mid)
            if fid is None:
                continue
            lookup = outcomes_by_fid.get(fid)
            if not lookup:
                continue
            new_oc = lookup.get(
                (str(p.get("market_type") or ""), str(p.get("prediction") or ""))
            )
            if new_oc is None:
                continue
            p["outcome"] = bool(new_oc)
            flips_here += 1
        if flips_here:
            await db[PICKS_COL].update_one(
                {"_id": s["_id"]},
                {"$set": {
                    "picks": s["picks"],
                    "settled_at": datetime.now(timezone.utc),
                }},
            )
            picks_flipped += flips_here
            snapshots_updated += 1

    return {
        "snapshots_scanned": len(snapshots),
        "snapshots_updated": snapshots_updated,
        "picks_flipped": picks_flipped,
        "types": snap_types,
        "lookback_days": lookback_days,
    }


async def purge_future_x5_snapshots(db, *, keep_from: Optional[str] = None) -> Dict[str, Any]:
    """Iter 275 — Delete locked x5/top20/easywin snapshots for `date > today (UTC)`.

    Required after enabling the Betway-only league filter on the x5,
    Top 20 Picks and Easy Wins sub-views so tomorrow's slates rebuild
    under the new filter (locked snapshots take priority over live
    rebuilds, per the client contract).

    `keep_from` (YYYY-MM-DD) is the earliest date that will be purged —
    defaults to (today UTC + 1) so already-locked past days stay intact.
    Idempotent per snapshot-type: uses a per-type marker in
    `system_config` so a re-purge only fires when a new type is added.
    """
    if keep_from is None:
        tomorrow = (datetime.now(timezone.utc) + timedelta(days=1)).strftime("%Y-%m-%d")
    else:
        tomorrow = keep_from

    types_to_purge = ["x5", "top20", "easywin", "top20elite", "x5elite"]
    marker_key = "picks_betway_filter_purge_v2"

    try:
        marker = await db.system_config.find_one({"key": marker_key})
        if marker and marker.get("done") and set(marker.get("types") or []) >= set(types_to_purge):
            return {"skipped": "already_purged", "purge_marker": marker_key}
    except Exception:
        marker = None

    res = await db[PICKS_COL].delete_many({
        "type": {"$in": types_to_purge},
        "date": {"$gte": tomorrow},
    })

    try:
        await db.system_config.update_one(
            {"key": marker_key},
            {"$set": {
                "key": marker_key,
                "done": True,
                "types": types_to_purge,
                "purged_from": tomorrow,
                "purged_count": res.deleted_count,
                "purged_at": datetime.now(timezone.utc).isoformat(),
            }},
            upsert=True,
        )
    except Exception as e:
        logger.warning("[picks-purge] marker write skipped: %s", e)

    return {
        "purged_from": tomorrow,
        "purged_count": res.deleted_count,
        "purged_types": types_to_purge,
        "purge_marker": marker_key,
    }
