"""
Iter 145bc — Auto-Settle Supervisor.

Background
----------
The existing `accuracy_tracker.update_results_for_finished_matches` walks
a broad set of candidate fixture_ids (recent matches + every archive
entry), capped at 500, and tries to grade each one.  In practice the cap
gets burned on already-settled rows + historical archive entries —
leaving genuinely-finished games perpetually un-graded.  Diagnostic on
preview (May 2026): **663 finished games in the last 5 days** had
predictions but no `prediction_results` doc.

This module is a DEDICATED supervisor that queries the actual gap
directly:

    matches WHERE status ∈ {FT, AET, PEN}, kickoff ≥ now - lookback_days
        AND predictions has a doc for that fixture_id
        AND prediction_results has NO doc for that fixture_id

Every match it returns *needs* grading.  No wasted slots.

It then hands the targeted fixture_ids to
`update_results_for_finished_matches(target_fixture_ids=…)` so the entire
already-battle-tested grading + nudge-tracking + HT-merge pipeline runs
unchanged.

Cron registration
-----------------
Wired in `cron_jobs.py` as `auto-settle-supervisor@every-5m`.  Every 5
minutes the loop:
  1. finds the gap,
  2. grades up to `max_per_run` (default 200) fixtures,
  3. mirrors HT-betslip + Daily-Double picks for the dates touched,
  4. records the run in `db.auto_settle_supervisor_history`.

Self-healing: if any new game finishes, the next tick picks it up.  If
the cron loop crashes, `_interval_loop` restarts it after 60s.

Operator interface
------------------
* `GET  /api/admin/auto-settle/status` — current gap size + last 10 runs.
* `POST /api/admin/auto-settle/run`    — force a pass with custom params.
"""
from __future__ import annotations

import logging
from datetime import datetime, timezone, timedelta
from typing import Any, Dict, List, Optional

logger = logging.getLogger(__name__)

_FINISHED_STATUSES = ("FT", "AET", "PEN")


async def find_settlement_gap(
    db,
    lookback_days: int = 5,
    limit: Optional[int] = None,
) -> List[Dict[str, Any]]:
    """Return the list of fixtures that finished within `lookback_days`,
    have a prediction, and are NOT yet in `prediction_results`.

    Sorted by kickoff DESC so the newest unsettled fixtures grade first
    (better UX — users care most about today's results).
    """
    now = datetime.now(timezone.utc)
    cutoff_ts = int((now - timedelta(days=lookback_days)).timestamp())

    candidates: Dict[int, Dict[str, Any]] = {}
    async for m in db.matches.find(
        {
            "status": {"$in": list(_FINISHED_STATUSES)},
            "timestamp": {"$gte": cutoff_ts},
        },
        {"_id": 0, "fixture_id": 1, "date": 1, "status": 1, "timestamp": 1},
    ):
        fid = m.get("fixture_id")
        if fid is None:
            continue
        candidates[int(fid)] = m

    if not candidates:
        return []

    settled_fids: set = set()
    fids_list = list(candidates.keys())
    async for r in db.prediction_results.find(
        {"fixture_id": {"$in": fids_list}},
        {"_id": 0, "fixture_id": 1},
    ):
        fid = r.get("fixture_id")
        if fid is not None:
            settled_fids.add(int(fid))

    unsettled_fids = [fid for fid in fids_list if fid not in settled_fids]
    if not unsettled_fids:
        return []

    with_pred_fids: set = set()
    async for p in db.predictions.find(
        {"fixture_id": {"$in": unsettled_fids}},
        {"_id": 0, "fixture_id": 1},
    ):
        fid = p.get("fixture_id")
        if fid is not None:
            with_pred_fids.add(int(fid))

    gap = [candidates[fid] for fid in unsettled_fids if fid in with_pred_fids]
    gap.sort(key=lambda m: m.get("timestamp") or 0, reverse=True)
    if limit:
        gap = gap[:limit]
    return gap


async def get_current_gap_size(db, lookback_days: int = 5) -> int:
    """Cheap helper for dashboards / health endpoints."""
    gap = await find_settlement_gap(db, lookback_days=lookback_days, limit=None)
    return len(gap)


async def run_supervisor_pass(
    db,
    api_key: str,
    lookback_days: int = 5,
    max_per_run: int = 200,
) -> Dict[str, Any]:
    """One full supervisor pass.  Returns a summary dict persisted to
    `db.auto_settle_supervisor_history` for trend graphs."""
    from accuracy_tracker import update_results_for_finished_matches

    started_at = datetime.now(timezone.utc)
    gap = await find_settlement_gap(db, lookback_days=lookback_days, limit=max_per_run)

    if not gap:
        summary = _build_summary(
            started_at, gap_size_before=0, graded_result=None,
        )
        return summary

    fids = [int(m["fixture_id"]) for m in gap]
    dates_touched: set = set()
    for m in gap:
        d = m.get("date") or ""
        if isinstance(d, str) and len(d) >= 10:
            dates_touched.add(d[:10])

    # Hand the targeted ids to the existing grader — no logic
    # duplication, full reuse of nudge tracking + HT merge.
    grade_result = await update_results_for_finished_matches(
        db, api_key,
        target_fixture_ids=fids,
        # lookback_hours is ignored in targeted mode but kept for shape
        lookback_hours=lookback_days * 24,
    )

    summary = _build_summary(
        started_at,
        gap_size_before=len(gap),
        graded_result=grade_result,
        dates_touched=dates_touched,
    )
    try:
        await db.auto_settle_supervisor_history.insert_one({**summary})
    except Exception as exc:
        logger.warning("[auto-settle] history insert failed: %s", exc)

    logger.info(
        "[auto-settle] pass complete: gap=%d processed=%d markets=%d api_errors=%d duration=%.1fs",
        summary["gap_size_before"], summary["processed"], summary["graded_markets"],
        summary["api_errors"], summary["duration_s"],
    )
    return summary


def _build_summary(
    started_at: datetime,
    gap_size_before: int,
    graded_result: Optional[Dict[str, Any]],
    dates_touched: Optional[set] = None,
) -> Dict[str, Any]:
    now = datetime.now(timezone.utc)
    g = graded_result or {}
    return {
        "run_at": started_at.isoformat(),
        "finished_at": now.isoformat(),
        "duration_s": (now - started_at).total_seconds(),
        "gap_size_before": gap_size_before,
        "processed": g.get("fixtures_processed", 0),
        "graded_markets": g.get("markets_settled_this_run", 0),
        "api_errors": g.get("api_errors", 0),
        "not_finished": g.get("not_finished_yet", 0),
        "no_prediction": g.get("no_prediction_record", 0),
        "dates_touched": sorted(dates_touched or []),
    }


async def get_recent_history(db, limit: int = 10) -> List[Dict[str, Any]]:
    out: List[Dict[str, Any]] = []
    async for h in db.auto_settle_supervisor_history.find(
        {}, {"_id": 0}
    ).sort("run_at", -1).limit(int(limit)):
        out.append(h)
    return out
