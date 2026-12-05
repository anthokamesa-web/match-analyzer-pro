"""2026-12-II — Admin-only Autopilot slip explorer.

Mounted at ``/api/admin/autopilot/*``.  Gives admins a read-only
cross-user view of today's Autopilot slips so support can diagnose
"why didn't my parlay place?" tickets without digging through Mongo.

Endpoints
---------
* ``GET  /admin/autopilot/slips``                — filtered list +
                                                   per-state and
                                                   per-user summary
                                                   counts for the
                                                   chosen UTC day
* ``GET  /admin/autopilot/slips/{slip_id}``      — full slip (legs
                                                   included)

Security
--------
Every route is gated by ``build_admin_dep(db)`` — non-admin callers
receive HTTP 403.  All endpoints are read-only (GET only); the admin
page NEVER places, reruns or mutates a slip.
"""
from __future__ import annotations

import logging
from datetime import datetime, timezone, timedelta
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, Depends, HTTPException, Query

from auth import build_admin_dep

logger = logging.getLogger(__name__)

SLIPS_COL = "auto_parlay_slips"
USERS_COL = "users"
MATCHES_COL = "matches"

# States that count as "needs review" for the summary tile.  Mirrors
# the AutoBetState enum but we duplicate the string values here so
# this module stays importable even if auto_bet_engine isn't loaded.
_PLACED_STATES = {"placed", "settled"}
_FAILED_STATES = {"failed", "rejected", "error",
                   "slip_verify_failed", "slip_build_failed"}
_NEEDS_REVIEW_STATES = {"needs_review", "name_review"}


def _utc_day_bounds(date_str: str) -> tuple[str, str]:
    """``'2026-12-08' → ('2026-12-08T00:00:00+00:00',
                           '2026-12-09T00:00:00+00:00')``.
    Fails fast on a malformed date rather than silently matching
    everything — a wrong filter is worse than an explicit error.
    """
    try:
        d = datetime.strptime(date_str, "%Y-%m-%d").replace(tzinfo=timezone.utc)
    except Exception:
        raise HTTPException(400, f"bad date (expected YYYY-MM-DD): {date_str!r}")
    start = d.isoformat()
    end = (d + timedelta(days=1)).isoformat()
    return start, end


def _classify(state: Optional[str]) -> str:
    """Bucket a slip state into one of {placed, failed, needs_review, other}
    for the summary tiles.  Unknown states fall into 'other' rather
    than being silently counted as failed."""
    s = (state or "").lower()
    if s in _PLACED_STATES:
        return "placed"
    if s in _FAILED_STATES:
        return "failed"
    if s in _NEEDS_REVIEW_STATES:
        return "needs_review"
    return "other"


def build_admin_autopilot_slips_router(db) -> APIRouter:
    router = APIRouter(prefix="/admin/autopilot", tags=["admin-autopilot"])
    require_admin = build_admin_dep(db)

    @router.get("/slips")
    async def list_slips(
        date: Optional[str] = Query(
            None, description="UTC day in YYYY-MM-DD; defaults to today"),
        user: Optional[str] = Query(
            None, description="Substring email OR exact user_id"),
        state: Optional[str] = Query(None),
        stage: Optional[str] = Query(None),
        min_legs: int = Query(0, ge=0),
        limit: int = Query(50, ge=1, le=200),
        cursor: Optional[str] = Query(
            None, description="Pass the last row's created_at to page back"),
        _admin=Depends(require_admin),
    ) -> Dict[str, Any]:
        """Cross-user Autopilot slip list for a single UTC day.

        Result shape::

            {
              "date": "YYYY-MM-DD",
              "slips": [ {…slip row, user joined…} ],
              "summary": {
                "total":        N,
                "placed":       N,
                "failed":       N,
                "needs_review": N,
                "other":        N,
                "by_user": [ {user_id, email, name, total,
                              placed, failed, needs_review} ]
              },
              "next_cursor": "<iso>"|null,
            }
        """
        # Default: today UTC.
        if not date:
            date = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        start, end = _utc_day_bounds(date)

        q: Dict[str, Any] = {
            "created_at": {"$gte": start, "$lt": end},
        }
        # Cursor overrides the upper bound (page BACK through the day).
        if cursor:
            q["created_at"] = {"$gte": start, "$lt": cursor}

        if state:
            if state == "failed":
                q["state"] = {"$in": sorted(_FAILED_STATES)}
            elif state == "placed":
                q["state"] = {"$in": sorted(_PLACED_STATES)}
            elif state == "needs_review":
                q["state"] = {"$in": sorted(_NEEDS_REVIEW_STATES)}
            else:
                q["state"] = state
        if stage:
            q["stage"] = stage
        if min_legs and min_legs > 0:
            # Mongo expression form — works on both real Motor and
            # mongomock_motor (both support $expr + $size).
            q["$expr"] = {"$gte": [{"$size": {"$ifNull": ["$legs", []]}},
                                      int(min_legs)]}

        # Resolve the ``user`` filter: exact user_id match OR regex
        # email match.  Email search hits ``users`` first so we don't
        # pull every slip into memory when the admin is hunting for
        # one person.
        if user:
            user = user.strip()
            matching_ids: List[str] = []
            # Exact user_id? (uuid-ish length check)
            if len(user) >= 20 and " " not in user:
                exact = await db[USERS_COL].find_one(
                    {"id": user}, {"_id": 0, "id": 1})
                if exact:
                    matching_ids = [user]
            if not matching_ids:
                async for u in db[USERS_COL].find(
                    {"email": {"$regex": user, "$options": "i"}},
                    {"_id": 0, "id": 1},
                ):
                    matching_ids.append(u["id"])
            # No matches → return empty immediately, no need to hit slips.
            if not matching_ids:
                return {
                    "date": date,
                    "slips": [],
                    "summary": {"total": 0, "placed": 0, "failed": 0,
                                 "needs_review": 0, "other": 0, "by_user": []},
                    "next_cursor": None,
                }
            q["user_id"] = {"$in": matching_ids}

        # Fetch one page of slips (newest first).  ``screenshot_b64``
        # is never stored on auto_parlay_slips today but we exclude
        # it defensively so a future schema addition doesn't leak
        # megabytes through the admin UI.
        proj = {
            "_id": 0, "screenshot_b64": 0,
            # Trim obviously-heavy audit fields that the list view
            # doesn't render.  The detail endpoint returns the full
            # doc for ops drilldown.
            "timeline": 0,
            "attempts": 0,
            "raw_slip_text": 0,
            "slip_failure_artifacts": 0,
        }
        rows_cursor = (db[SLIPS_COL]
                        .find(q, proj)
                        .sort("created_at", -1)
                        .limit(limit + 1))   # +1 to compute next_cursor
        rows = [r async for r in rows_cursor]
        has_more = len(rows) > limit
        rows = rows[:limit]

        # Attach email + name by joining to ``users`` in ONE $in query.
        user_ids = sorted({r.get("user_id") for r in rows if r.get("user_id")})
        user_map: Dict[str, Dict[str, Any]] = {}
        if user_ids:
            async for u in db[USERS_COL].find(
                {"id": {"$in": user_ids}},
                {"_id": 0, "id": 1, "email": 1, "name": 1, "is_admin": 1},
            ):
                user_map[u["id"]] = u

        slips_out: List[Dict[str, Any]] = []
        for r in rows:
            uid = r.get("user_id")
            u = user_map.get(uid) or {}
            legs = r.get("legs") or []
            slip_odds = r.get("slip_odds") or {}
            combined = None
            if isinstance(slip_odds, dict):
                combined = (slip_odds.get("combined_decimal")
                             or slip_odds.get("combined_odds"))
            if combined is None:
                combined = r.get("combined_decimal") or r.get("combined_odds")
            slips_out.append({
                "id": r.get("id"),
                "user_id": uid,
                "user_email": u.get("email"),
                "user_name": u.get("name"),
                "user_is_admin": bool(u.get("is_admin", False)),
                "state": r.get("state"),
                "stage": r.get("stage"),
                "message": r.get("message"),
                "legs_count": len(legs),
                "stake": r.get("stake"),
                "combined_odds": combined,
                "created_at": r.get("created_at"),
                "placed_at": r.get("placed_at"),
                "placed_bet_id": r.get("placed_bet_id"),
                "trigger": r.get("trigger"),
                "parent_slip_id": r.get("parent_slip_id"),
            })

        # ── Summary counts — run the same ``q`` without pagination.
        # Use an aggregation so we don't have to pull the whole day
        # into Python.  Total matches + per-state + per-user counts.
        summary = {"total": 0, "placed": 0, "failed": 0,
                    "needs_review": 0, "other": 0, "by_user": []}

        async for doc in db[SLIPS_COL].aggregate([
            {"$match": q},
            {"$group": {
                "_id": {"state": "$state", "user_id": "$user_id"},
                "n": {"$sum": 1},
            }},
        ]):
            k = doc["_id"]
            n = int(doc.get("n", 0))
            state_val = k.get("state")
            uid = k.get("user_id")
            bucket = _classify(state_val)
            summary["total"] += n
            summary[bucket] = summary.get(bucket, 0) + n
            # Per-user tally
            by_user_idx = next(
                (i for i, x in enumerate(summary["by_user"])
                    if x["user_id"] == uid),
                None,
            )
            if by_user_idx is None:
                u = user_map.get(uid) or {}
                summary["by_user"].append({
                    "user_id": uid,
                    "email": u.get("email"),
                    "name": u.get("name"),
                    "total": 0, "placed": 0,
                    "failed": 0, "needs_review": 0,
                })
                by_user_idx = len(summary["by_user"]) - 1
            summary["by_user"][by_user_idx]["total"] += n
            if bucket in ("placed", "failed", "needs_review"):
                summary["by_user"][by_user_idx][bucket] += n

        # Some user_ids may not have been in the paginated page but
        # appear in the summary → hydrate email/name now.
        missing = [b["user_id"] for b in summary["by_user"]
                    if b["user_id"] and not b.get("email")]
        if missing:
            async for u in db[USERS_COL].find(
                {"id": {"$in": missing}},
                {"_id": 0, "id": 1, "email": 1, "name": 1},
            ):
                for b in summary["by_user"]:
                    if b["user_id"] == u["id"]:
                        b["email"] = u.get("email")
                        b["name"] = u.get("name")
        # Sort descending by total for readability.
        summary["by_user"].sort(key=lambda x: (-x["total"],
                                                 x.get("email") or ""))

        next_cursor = rows[-1].get("created_at") if (has_more and rows) else None

        return {
            "date": date,
            "slips": slips_out,
            "summary": summary,
            "next_cursor": next_cursor,
        }

    @router.get("/slips/{slip_id}")
    async def get_slip(
        slip_id: str,
        _admin=Depends(require_admin),
    ) -> Dict[str, Any]:
        """Full slip with legs, kickoff-enriched the same way the
        user-facing Slip History endpoint enriches them.
        Read-only — the admin view never mutates a slip."""
        doc = await db[SLIPS_COL].find_one(
            {"id": slip_id},
            # screenshot_b64 excluded defensively (see /slips rationale).
            {"_id": 0, "screenshot_b64": 0},
        )
        if not doc:
            raise HTTPException(404, "slip not found")

        raw_legs = doc.get("legs") or []
        match_ids = [lg.get("match_id") for lg in raw_legs if lg.get("match_id")]
        match_rows: Dict[str, Dict[str, Any]] = {}
        if match_ids:
            async for m in db[MATCHES_COL].find(
                {"id": {"$in": match_ids}},
                {"_id": 0, "id": 1, "kickoff_utc": 1, "date": 1,
                 "status": 1, "fixture_id": 1},
            ):
                match_rows[m["id"]] = m

        now = datetime.now(timezone.utc).isoformat()
        legs_out: List[Dict[str, Any]] = []
        for lg in raw_legs:
            mid = lg.get("match_id")
            m = match_rows.get(mid) or {}
            ko = (lg.get("kickoff_utc") or m.get("kickoff_utc")
                   or m.get("date"))
            started = False
            if ko:
                try:
                    started = (str(ko) <= now) or bool(
                        m.get("status") and m["status"] != "NS"
                    )
                except Exception:
                    started = False
            legs_out.append({
                "match_id": mid,
                "fixture_id": lg.get("fixture_id") or m.get("fixture_id"),
                "home_team": lg.get("home_team"),
                "away_team": lg.get("away_team"),
                "league": lg.get("league"),
                "country": lg.get("country"),
                "market_label": lg.get("market_label")
                    or lg.get("market_type"),
                "pick": lg.get("pick"),
                "line": lg.get("line"),
                "odds": lg.get("placed_odds") or lg.get("odds"),
                "confidence": (lg.get("confidence")
                                if lg.get("confidence") is not None
                                else lg.get("quantum_confidence")),
                "kickoff_utc": ko,
                "started": bool(started),
                "match_status": m.get("status"),
                "failure_reason": lg.get("failure_reason"),
                "outcome": lg.get("outcome"),
                "miss_reason": lg.get("miss_reason"),
            })

        # Join the owning user for display.
        owner: Dict[str, Any] = {}
        if doc.get("user_id"):
            u = await db[USERS_COL].find_one(
                {"id": doc["user_id"]},
                {"_id": 0, "id": 1, "email": 1, "name": 1},
            )
            if u:
                owner = {"id": u.get("id"), "email": u.get("email"),
                          "name": u.get("name")}

        slip_odds = doc.get("slip_odds") or {}
        combined = None
        if isinstance(slip_odds, dict):
            combined = (slip_odds.get("combined_decimal")
                         or slip_odds.get("combined_odds"))
        if combined is None:
            combined = doc.get("combined_decimal") or doc.get("combined_odds")

        return {
            "id": doc.get("id"),
            "user": owner,
            "state": doc.get("state"),
            "stage": doc.get("stage"),
            "message": doc.get("message"),
            "stake": doc.get("stake"),
            "combined_odds": combined,
            "created_at": doc.get("created_at"),
            "placed_at": doc.get("placed_at"),
            "placed_bet_id": doc.get("placed_bet_id"),
            "trigger": doc.get("trigger"),
            "parent_slip_id": doc.get("parent_slip_id"),
            # The full timeline is valuable here for support — it
            # records every state transition plus the stage note.
            "timeline": doc.get("timeline") or [],
            "attempts": doc.get("attempts") or [],
            "skipped_selections": doc.get("skipped_selections") or [],
            "legs": legs_out,
        }

    return router
