"""
Iter 233 — Daily picks snapshots + hit/miss performance tracker.

Mounted at ``/api/picks/*``.  Persists the "Top 20 Picks" and
"x5 Odds Accumulator" lists the user composes from the Schedule
page so we can settle hit/miss outcomes against the live fixture
data and roll up rolling N-day performance.

Endpoints
---------

* ``POST /picks/snapshot``        — idempotent upsert of a single
                                    daily list (top20 | x5).  Body:
                                    {date, type, list_key, picks[]}.
                                    Same (date, type, list_key) is
                                    only ever stored once — repeat
                                    POSTs return the existing snapshot
                                    so the UI can call it cheaply on
                                    every mount.
* ``GET  /picks/snapshot/{type}/{date}``
                                  — return the snapshot for a given
                                    day + type (or {} when none).
* ``GET  /picks/performance``     — rolling N-day hit/miss summary
                                    based on persisted snapshots
                                    cross-referenced against current
                                    fixture outcomes.

Schema
------

Collection ``daily_picks_snapshots``::

    {
      "_id"           : ObjectId,
      "date"          : "2026-06-22",
      "type"          : "top20" | "x5",
      "list_key"      : "default" | sha256 of filter set,
      "created_at"    : datetime (UTC),
      "settled_at"    : datetime | None,
      "picks"         : [
        {
          "match_id"      : str,
          "league_id"     : int | str | None,
          "league_name"   : str,
          "home"          : str,
          "away"          : str,
          "kickoff_iso"   : str | None,
          "market_type"   : str,
          "prediction"    : str,
          "confidence"    : float,
          "risk_level"    : str,
          "outcome"       : True | False | None,   # filled in by settle
        }, ...
      ]
    }
"""
from __future__ import annotations

import hashlib
import json
import logging
from datetime import datetime, timezone, timedelta
from typing import Any, Dict, List, Literal, Optional

from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel, ConfigDict, Field

logger = logging.getLogger(__name__)

PICKS_COL = "daily_picks_snapshots"

# Iter 276 — snapshot schema version.  Older docs that predate this
# field are treated as v1 and read unchanged (no migration needed).
# Incrementing this is the signal that scoring metadata may have
# changed shape.
PICKS_SCHEMA_VERSION = 2

SnapshotType = Literal[
    "top20", "x5", "easywin", "top20elite", "x5elite",
    # Iter 276 — Master Week list keyed by Monday-of-week; fixtures
    # span multiple days inside a single snapshot (unlike the daily
    # types above). Settlement must look up each pick's own fixture
    # (see `picks_snapshot_settler.settle_snapshots_for_date_range`
    # and `refresh_outcomes` below).
    "top20master",
]


# ── Pydantic ───────────────────────────────────────────────────────────


class PickIn(BaseModel):
    # Iter 276 — forward-compatible: Elite/Master/x5-Elite selectors
    # stamp scoring metadata (tier, quality_score, historical_accuracy,
    # recent_N_accuracy, sample_size, red_flags, composite_score, …)
    # per pick and we want that metadata to round-trip through
    # POST → GET untouched so the canonical saved list shows the same
    # badges as the live computation.  New keys never break.
    model_config = ConfigDict(extra="allow")

    match_id: str
    fixture_id: Optional[int] = None  # Iter 275h — live-tracker lookup
    league_id: Optional[int | str] = None
    league_name: str = ""
    league_country: Optional[str] = None
    home: str = ""
    away: str = ""
    kickoff_iso: Optional[str] = None
    market_type: str
    prediction: str
    confidence: float = Field(ge=0.0, le=100.0)
    risk_level: Optional[str] = None
    outcome: Optional[bool] = None  # Already-settled outcome, if any


class SnapshotIn(BaseModel):
    date: str = Field(min_length=8, max_length=10, description="YYYY-MM-DD")
    type: SnapshotType
    list_key: str = "default"
    picks: List[PickIn]


def _filters_to_list_key(filters: Optional[Dict[str, Any]]) -> str:
    """Stable hash of a filter dict so the same filter set always
    produces the same list_key.  None / empty / {} → 'default'."""
    if not filters:
        return "default"
    canon = json.dumps(filters, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canon.encode("utf-8")).hexdigest()[:16]


def _today_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d")


def _is_historical_date(date_iso: str) -> bool:
    """True when `date_iso` is strictly before today (UTC).

    Used to guarantee we never newly archive a past-date computation
    as a prospective forecast — canonical membership is only created
    for today / future dates.
    """
    try:
        return date_iso < _today_iso()
    except Exception:
        return False


def build_picks_router(db) -> APIRouter:
    router = APIRouter(prefix="/picks", tags=["picks-snapshots"])

    # ── POST /picks/snapshot ─────────────────────────────────────────

    @router.post("/snapshot")
    async def upsert_snapshot(body: SnapshotIn) -> Dict[str, Any]:
        """Idempotent: same (date, type, list_key) tuple is stored at
        most once.  Subsequent calls return the existing snapshot
        unchanged — scoring metadata + picks[] membership are
        preserved verbatim even if the caller resends a different
        live computation.

        Iter 276 — historical guard: if the target date is strictly
        before today (UTC) AND no snapshot exists yet, we refuse to
        archive it — reconstructing a past-day forecast after the
        fact is never a verified prospective pick.  The frontend
        surfaces this via `reason == "historical_no_prospective_snapshot"`
        and labels the UI as a reconstruction.

        Returns
        -------
        { "snapshot": <doc or None>, "created": bool,
          "reason": Optional[str], "schema_version": int }
        """
        existing = await db[PICKS_COL].find_one(
            {"date": body.date, "type": body.type, "list_key": body.list_key}
        )
        if existing:
            existing["_id"] = str(existing["_id"])
            return {
                "snapshot": existing,
                "created": False,
                "schema_version": existing.get("schema_version", 1),
            }

        if _is_historical_date(body.date):
            return {
                "snapshot": None,
                "created": False,
                "reason": "historical_no_prospective_snapshot",
                "date": body.date,
                "type": body.type,
                "schema_version": PICKS_SCHEMA_VERSION,
            }

        # Dump each pick preserving extra scoring metadata (ConfigDict
        # extra="allow") so tier / quality_score / historical_accuracy
        # round-trip through POST → GET untouched.
        picks_to_store = [p.model_dump() for p in body.picks]
        if body.type == "x5":
            # The Schedule page builds its own x5 list when none is
            # stored; keep Betway-unsupported leagues out of that write.
            from betway_supported_leagues import filter_supported
            picks_to_store, _removed = await filter_supported(db, picks_to_store)
        doc = {
            "date": body.date,
            "type": body.type,
            "list_key": body.list_key,
            "schema_version": PICKS_SCHEMA_VERSION,
            "source": "prospective",
            "created_at": datetime.now(timezone.utc),
            "settled_at": None,
            "picks": picks_to_store,
        }
        ins = await db[PICKS_COL].insert_one(doc)
        doc["_id"] = str(ins.inserted_id)
        return {
            "snapshot": doc,
            "created": True,
            "schema_version": PICKS_SCHEMA_VERSION,
        }

    # ── GET /picks/snapshot/{type}/{date} ────────────────────────────

    @router.get("/snapshot/{snap_type}/{date}")
    async def get_snapshot(
        snap_type: SnapshotType,
        date: str,
        list_key: str = Query("default"),
        betway_supported: bool = Query(True),
    ) -> Dict[str, Any]:
        snap = await db[PICKS_COL].find_one(
            {"date": date, "type": snap_type, "list_key": list_key}
        )
        if not snap:
            # Iter 276 — surface the historical-unavailable reason so
            # the frontend can label past dates with no prospective
            # snapshot as reconstruction rather than silently reshowing
            # a freshly-computed list.
            if _is_historical_date(date):
                return {
                    "snapshot": None,
                    "reason": "no_prospective_snapshot",
                    "date": date,
                    "type": snap_type,
                }
            return {"snapshot": None}
        snap["_id"] = str(snap["_id"])
        snap.setdefault("schema_version", 1)  # legacy docs → v1 implicit
        if snap_type == "x5" and betway_supported:
            # Already-stored lists may predate the filter; hide
            # unsupported leagues on read (pass betway_supported=false
            # for the raw list).
            from betway_supported_leagues import filter_supported
            snap["picks"], _removed = await filter_supported(db, snap.get("picks") or [])
            if _removed:
                snap["betway_filter_removed"] = _removed

        # Iter 275h — enrich each pick with `fixture_id` so the
        # frontend live-tracker (LivePickTracker) can look up
        # in-play minute/score.  Older snapshots don't persist
        # fixture_id inline; resolve it via `db.matches` in one bulk
        # query.  New picks POSTed after this iter can pass it
        # through directly (see `PickItem` schema).
        picks = snap.get("picks") or []
        missing_fid = [
            str(p.get("match_id"))
            for p in picks
            if p.get("fixture_id") in (None, 0, "") and p.get("match_id")
        ]
        if missing_fid:
            fid_map: Dict[str, int] = {}
            async for m in db.matches.find(
                {"id": {"$in": list(set(missing_fid))}},
                {"_id": 0, "id": 1, "fixture_id": 1},
            ):
                if m.get("fixture_id") is not None:
                    fid_map[str(m["id"])] = int(m["fixture_id"])
            for p in picks:
                if p.get("fixture_id") in (None, 0, ""):
                    mid = str(p.get("match_id") or "")
                    if mid in fid_map:
                        p["fixture_id"] = fid_map[mid]
        return {"snapshot": snap}

    # ── GET /picks/performance ───────────────────────────────────────

    @router.get("/performance")
    async def get_performance(
        type: SnapshotType = Query(...),
        list_key: str = Query("default"),
        days: int = Query(7, ge=1, le=365),
    ) -> Dict[str, Any]:
        """Roll up hits/misses across the last N daily snapshots.

        We trust the ``outcome`` field on each pick (set by the
        Schedule day endpoint based on actual fixture results — see
        ``server.py:_compute_market_outcome``).  When a fresh snapshot
        is requested for an in-progress day, picks with ``outcome ==
        None`` are reported as ``pending``.

        Returns daily rows + aggregate.
        """
        today_iso = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        cutoff_dt = datetime.now(timezone.utc) - timedelta(days=days)
        cutoff_iso = cutoff_dt.strftime("%Y-%m-%d")

        cursor = db[PICKS_COL].find({
            "type": type,
            "list_key": list_key,
            "date": {"$gte": cutoff_iso},
        }).sort("date", -1)

        rows: List[Dict[str, Any]] = []
        total_hits = total_misses = total_pending = 0

        async for snap in cursor:
            picks = snap.get("picks") or []
            hits = sum(1 for p in picks if p.get("outcome") is True)
            misses = sum(1 for p in picks if p.get("outcome") is False)
            pending = sum(1 for p in picks if p.get("outcome") is None)
            settled = hits + misses
            hit_rate = round((hits / settled) * 100, 1) if settled else None

            rows.append({
                "date": snap["date"],
                "is_today": snap["date"] == today_iso,
                "total_picks": len(picks),
                "hits": hits,
                "misses": misses,
                "pending": pending,
                "hit_rate_pct": hit_rate,
            })
            total_hits += hits
            total_misses += misses
            total_pending += pending

        settled_all = total_hits + total_misses
        agg_hit_rate = round((total_hits / settled_all) * 100, 1) if settled_all else None
        return {
            "type": type,
            "list_key": list_key,
            "days": days,
            "rows": rows,
            "aggregate": {
                "total_picks": total_hits + total_misses + total_pending,
                "hits": total_hits,
                "misses": total_misses,
                "pending": total_pending,
                "hit_rate_pct": agg_hit_rate,
            },
        }

    # ── POST /picks/refresh-outcomes/{date} ──────────────────────────

    @router.post("/refresh-outcomes/{date}")
    async def refresh_outcomes(date: str) -> Dict[str, Any]:
        """Re-stamp the ``outcome`` field on every snapshot pick for
        ``date`` by re-reading the current /schedule/day payload.

        For daily snapshots (top20, x5, easywin, …) every pick kicks
        off on ``date`` so one schedule fetch covers them all.  For
        the weekly ``top20master`` snapshot, ``date`` is Monday-of-
        week while the picks themselves span the whole week — we
        therefore fetch the schedule for each distinct pick-kickoff
        day and look each pick up against ITS OWN day.  Picks whose
        ``kickoff_iso`` is missing fall back to the snapshot ``date``
        so the daily behaviour is unchanged.

        Idempotent — safe to call as often as the UI wants.  Returns
        a count of picks that flipped from pending → settled, so the
        UI can decide whether to re-paint.
        """
        try:
            from schedule_routes import get_day_schedule  # type: ignore
        except Exception as imp_err:
            logger.error(f"picks.refresh: schedule helper import failed — {imp_err}")
            raise HTTPException(500, "Schedule helper unavailable")

        def _pick_day(p: Dict[str, Any], fallback: str) -> str:
            k = p.get("kickoff_iso")
            if isinstance(k, str) and len(k) >= 10:
                return k[:10]
            return fallback

        # Walk every snapshot for this date up-front so we know which
        # kickoff-days we need to fetch.  Daily snapshots → just {date};
        # weekly top20master → {date, date+1, …} depending on picks.
        snapshots: List[Dict[str, Any]] = []
        async for snap in db[PICKS_COL].find({"date": date}):
            snapshots.append(snap)

        wanted_days: set = {date}
        for snap in snapshots:
            for p in snap.get("picks") or []:
                wanted_days.add(_pick_day(p, date))

        # Fetch /schedule/day once per distinct kickoff-day.
        outcome_map: Dict[tuple, Optional[bool]] = {}
        for day_iso in sorted(wanted_days):
            try:
                dto = await get_day_schedule(db, day_iso, app_tz=True)
                day_payload = dto.model_dump() if hasattr(dto, "model_dump") else dict(dto)
            except Exception as e:
                logger.warning(
                    f"picks.refresh: failed to fetch schedule for {day_iso} — {e}"
                )
                # Keep going — picks on OTHER days may still settle.
                continue
            for lg in day_payload.get("leagues", []):
                for f in lg.get("fixtures", []):
                    mid = str(f.get("match_id") or "")
                    for m in f.get("markets", []):
                        outcome_map[(mid, m.get("market_type"), m.get("prediction"))] = m.get("outcome")

        # Update every snapshot for this date.
        n_snapshots = n_flips = 0
        for snap in snapshots:
            n_snapshots += 1
            flips = 0
            for p in snap.get("picks", []):
                key = (str(p.get("match_id") or ""), p.get("market_type"), p.get("prediction"))
                new_oc = outcome_map.get(key)
                if p.get("outcome") != new_oc:
                    p["outcome"] = new_oc
                    flips += 1
            if flips:
                await db[PICKS_COL].update_one(
                    {"_id": snap["_id"]},
                    {"$set": {"picks": snap["picks"], "settled_at": datetime.now(timezone.utc)}},
                )
                n_flips += flips

        return {
            "date": date,
            "snapshots_scanned": n_snapshots,
            "picks_updated": n_flips,
            "days_scanned": sorted(wanted_days),
        }

    return router
