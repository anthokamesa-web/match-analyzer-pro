"""
Daily archive — snapshot today's compiled predictions + their outcomes so a
user can later review "what we said vs what actually happened".

Iter 145bm — Retention extended from 3 days → **forever**.  The TTL
index is now opportunistically REMOVED on backend boot so existing
docs stop expiring, and new snapshots no longer carry an
`expires_at` field.  Halftime betslip history, schedule history, and
the Track Record share-page all depend on this archive — they were
silently losing data after 72 hours.
"""

from __future__ import annotations
import logging
from datetime import datetime, timezone, timedelta
from typing import Dict, List, Optional

logger = logging.getLogger(__name__)

# Kept for compatibility — used by older code paths that still
# materialise an expires_at field.  Set high enough that nothing
# meaningful expires within the lifetime of the app.
ARCHIVE_DAYS = 365 * 10  # 10 years — effectively forever


def _iso_date(d: datetime) -> str:
    return d.strftime("%Y-%m-%d")


async def ensure_ttl_index(db) -> None:
    """Iter 145bm — DROPS the legacy TTL index so docs persist forever.

    Older builds created a TTL on `expires_at` with a 3-day window.
    The user now wants the halftime/schedule/Track-Record archive kept
    forever, so on boot we:
      1. Drop the TTL index if it exists.
      2. Also unset `expires_at` on every existing doc so Mongo
         doesn't apply a residual TTL during the index transition.
    Idempotent — safe to call repeatedly.
    """
    try:
        existing = await db.daily_archive.index_information()
        if "expires_at_1" in existing:
            await db.daily_archive.drop_index("expires_at_1")
            logger.info("[archive] dropped legacy 3-day TTL index — history is now permanent")
    except Exception as e:
        logger.warning("[archive] TTL drop skipped: %s", e)
    # Strip residual expires_at from every existing doc so the
    # background TTL monitor stops culling them mid-transition.
    try:
        res = await db.daily_archive.update_many(
            {"expires_at": {"$exists": True}},
            {"$unset": {"expires_at": ""}},
        )
        if res.modified_count:
            logger.info("[archive] cleared expires_at on %d historical docs", res.modified_count)
    except Exception as e:
        logger.warning("[archive] expires_at cleanup skipped: %s", e)


async def snapshot_day(db, day_key: str, date_iso: str, predictions: List[Dict]) -> Dict:
    """
    Store the list of predictions for a given day (today/tomorrow) keyed by
    (date, day_key). Idempotent: overwrites existing snapshot so we always
    reflect the latest compile for the day. Includes light denormalised
    fields for fast rendering.
    """
    if not predictions:
        return {"stored": 0}

    now = datetime.now(timezone.utc)

    compact = []
    for p in predictions:
        m = p.get("match") or {}
        compact.append({
            "match_id": m.get("id"),
            "fixture_id": m.get("fixture_id"),
            "home_team": m.get("home_team", {}).get("name"),
            "away_team": m.get("away_team", {}).get("name"),
            "home_logo": m.get("home_team", {}).get("logo"),
            "away_logo": m.get("away_team", {}).get("logo"),
            "league_name": m.get("league", {}).get("name"),
            "league_country": m.get("league", {}).get("country"),
            "kickoff": m.get("date"),
            "markets": p.get("top_predictions") or p.get("markets") or [],
        })

    # Iter 145bm — Archive is now kept forever; no expires_at field.
    await db.daily_archive.update_one(
        {"date": date_iso, "day_key": day_key},
        {
            "$set": {
                "date": date_iso,
                "day_key": day_key,
                "snapshot_at": now.isoformat(),
                "predictions": compact,
                "count": len(compact),
            },
            "$unset": {"expires_at": ""},
        },
        upsert=True,
    )
    return {"stored": len(compact), "date": date_iso, "day_key": day_key}


async def list_archive_days(db, max_days: int = 1825) -> List[Dict]:
    """All archived dates currently in store (newest first).

    Iter 145k — Default lookback expanded from 30 days to 1,825 days
    (5 years) so the History page surfaces the entire model track
    record, not just the rolling 30-day window.  The user requested
    "forever archive — no date limit".  In practice the corpus is
    bounded by however far back `db.prediction_results.settled_at`
    goes, which today is mid-April 2026 but will grow as the platform
    runs.
    """
    rows_by_date: Dict[str, Dict] = {}
    today_iso = datetime.now(timezone.utc).strftime("%Y-%m-%d")

    # 1. Existing daily_archive docs.  Iter 145j — de-dupe by date
    # (keep the row with the largest count, ignoring the now-stale
    # `day_key` which was written when the doc was first snapshotted).
    cursor = db.daily_archive.find(
        {}, {"_id": 0, "date": 1, "day_key": 1, "count": 1, "snapshot_at": 1},
    )
    for r in await cursor.to_list(None):
        d = r.get("date")
        if not d or d > today_iso:
            continue  # future dates belong to /schedule, not /history
        existing = rows_by_date.get(d)
        if not existing or (r.get("count") or 0) > (existing.get("count") or 0):
            rows_by_date[d] = {**r}

    # 2. Derive from db.predictions ⨝ db.matches.
    #    Use a 30-day lookback window so the list isn't unbounded.
    cutoff_dt = datetime.now(timezone.utc) - timedelta(days=max_days)
    cutoff_ts = int(cutoff_dt.timestamp())
    today_end_ts = int(
        (datetime.now(timezone.utc).replace(hour=23, minute=59, second=59))
        .timestamp()
    )
    # Collect predictions.fixture_id (or match_id) → date via matches.
    pipeline = [
        {"$match": {"timestamp": {"$gte": cutoff_ts, "$lte": today_end_ts}}},
        {"$project": {
            "_id": 0,
            "fixture_id": 1,
            "date_day": {"$substr": ["$date", 0, 10]},
        }},
        {"$lookup": {
            "from": "predictions",
            "localField": "fixture_id",
            "foreignField": "fixture_id",
            "as": "preds",
        }},
        {"$match": {"preds.0": {"$exists": True}}},
        {"$group": {
            "_id": "$date_day",
            "count": {"$sum": 1},
        }},
        {"$sort": {"_id": -1}},
    ]
    try:
        async for r in db.matches.aggregate(pipeline, allowDiskUse=True):
            d = r.get("_id")
            if not d or d > today_iso:
                continue
            existing = rows_by_date.get(d, {})
            new_count = int(r.get("count") or 0)
            old_count = int(existing.get("count") or 0)
            existing.update({
                "date": d,
                "count": max(new_count, old_count),  # prefer larger count
                "day_key": existing.get("day_key") or _classify_day_key(d),
                "snapshot_at": existing.get("snapshot_at"),
            })
            rows_by_date[d] = existing
    except Exception as exc:
        logger.warning("list_archive_days aggregate failed: %s", exc)

    # 3. Iter 145j — Past dates where db.matches has already been
    # pruned but db.prediction_results still carries the settled history.
    # Without this fallback, anything older than the rolling
    # `sync_fixtures` window drops off the History list.
    #
    # Iter 74 — Exclude historical-backfill baseline docs from the
    # History list count.  Those fixtures were re-derived from
    # API-Sports for the profile aggregator, not shown to end users.
    pr_pipeline = [
        {"$match": {
            "settled_at": {"$gte": cutoff_dt.isoformat()},
            "origin": {"$ne": "historical_backfill"},
        }},
        {"$project": {
            "_id": 0,
            "fixture_id": 1,
            "settled_day": {"$substr": ["$settled_at", 0, 10]},
            "results": 1,
        }},
        {"$group": {
            "_id": "$settled_day",
            "fixtures": {"$sum": 1},
        }},
        {"$sort": {"_id": -1}},
    ]
    try:
        async for r in db.prediction_results.aggregate(pr_pipeline):
            d = r.get("_id")
            if not d or d > today_iso:
                continue
            existing = rows_by_date.get(d, {})
            pr_count = int(r.get("fixtures") or 0)
            old_count = int(existing.get("count") or 0)
            existing.update({
                "date": d,
                # Use the larger of (db.matches join count) and
                # (settled-fixture count) so even pruned days surface.
                "count": max(pr_count, old_count),
                "day_key": existing.get("day_key") or _classify_day_key(d),
                "snapshot_at": existing.get("snapshot_at"),
            })
            rows_by_date[d] = existing
    except Exception as exc:
        logger.warning("list_archive_days prediction_results aggregate failed: %s", exc)

    rows = sorted(rows_by_date.values(), key=lambda r: r.get("date") or "", reverse=True)
    # Iter 145j — Refresh every row's day_key based on the CURRENT
    # calendar.  Previously snapshotted docs were keyed when they were
    # written ("today" on May-18) so a week later they still claim
    # day_key=today even though the doc is for a date 7 days in the past.
    # Re-classify so the History UI's "Today / Yesterday / Archive" tabs
    # land on the right day.
    for r in rows:
        d = r.get("date")
        if d:
            r["day_key"] = _classify_day_key(d)
    return rows


def _classify_day_key(date_iso: str) -> str:
    try:
        today_iso = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        yesterday_iso = (datetime.now(timezone.utc) - timedelta(days=1)).strftime("%Y-%m-%d")
        tomorrow_iso = (datetime.now(timezone.utc) + timedelta(days=1)).strftime("%Y-%m-%d")
        if date_iso == today_iso:
            return "today"
        if date_iso == yesterday_iso:
            return "yesterday"
        if date_iso == tomorrow_iso:
            return "tomorrow"
    except Exception:
        pass
    return "archive"


async def backfill_day_from_predictions(db, date_iso: str, day_key: str = "yesterday") -> Dict:
    """Build (or rebuild) an archive snapshot for a given date by scanning the
    `predictions` + `matches` collections.

    Iter 145f — Now used for ALL day-views (not just yesterday) so the
    History page surfaces every schedule-page prediction, not just the
    top-15 homepage compile.  Uses a `timestamp` range filter on
    `db.matches` so it stays cheap even with hundreds of thousands of
    fixtures.
    """
    day_start = datetime.fromisoformat(f"{date_iso}T00:00:00+00:00")
    day_end = day_start + timedelta(days=1)
    ts_low = int(day_start.timestamp())
    ts_high = int(day_end.timestamp())

    # Find matches kicking off that day (cheap, indexed timestamp range)
    wanted_matches: Dict[str, Dict] = {}
    fixture_ids: List[int] = []
    cursor = db.matches.find(
        {"timestamp": {"$gte": ts_low, "$lt": ts_high}},
        {"_id": 0},
    )
    async for m in cursor:
        key = m.get("id") or str(m.get("fixture_id"))
        wanted_matches[key] = m
        fid = m.get("fixture_id")
        if fid is not None:
            fixture_ids.append(fid)

    if not wanted_matches:
        # Iter 145j — db.matches may have been pruned for older dates,
        # but db.prediction_results still carries the settled fixture
        # snapshots.  Fall through to a results-based reconstruction so
        # the History page still shows past archive days.
        pr_compact = []
        async for r in db.prediction_results.find(
            {
                "settled_at": {"$regex": f"^{date_iso}"},
                "origin": {"$ne": "historical_backfill"},
            },
            {"_id": 0},
        ):
            fid = r.get("fixture_id")
            if fid is None:
                continue
            # Try latest prediction for this fixture (may itself be missing).
            p = await db.predictions.find_one(
                {"fixture_id": fid}, {"_id": 0, "markets": 1, "top_predictions": 1}
            )
            markets = (p or {}).get("markets") or (p or {}).get("top_predictions") or []
            # If no markets stored we still want the row to surface
            # outcome history; reconstruct minimal market shape from results.
            if not markets:
                markets = [
                    {
                        "market_type": x.get("market_type"),
                        "prediction": x.get("prediction"),
                        "confidence": x.get("confidence", 0),
                    }
                    for x in (r.get("results") or [])
                    if x.get("market_type") and x.get("prediction")
                ]
            pr_compact.append({
                "match_id": r.get("match_id") or str(fid),
                "fixture_id": fid,
                "home_team": r.get("home_team"),
                "away_team": r.get("away_team"),
                "home_logo": None,
                "away_logo": None,
                "league_name": r.get("league_name"),
                "league_country": r.get("country"),
                "kickoff": r.get("kickoff") or r.get("settled_at"),
                "markets": markets,
            })

        if not pr_compact:
            return {"stored": 0, "date": date_iso, "day_key": day_key, "reason": "no_matches_that_day"}

        now = datetime.now(timezone.utc)
        # Iter 145bm — Archive kept forever; no expires_at.
        await db.daily_archive.update_one(
            {"date": date_iso, "day_key": day_key},
            {"$set": {
                "date": date_iso,
                "day_key": day_key,
                "snapshot_at": now.isoformat(),
                "predictions": pr_compact,
                "count": len(pr_compact),
                "backfilled": True,
                "source": "prediction_results_fallback",
            }, "$unset": {"expires_at": ""}},
            upsert=True,
        )
        return {
            "stored": len(pr_compact),
            "date": date_iso,
            "day_key": day_key,
            "backfilled": True,
            "source": "prediction_results_fallback",
        }

    # Find latest prediction per fixture_id.  Iter 145f — we used to
    # join via `predictions.match_id ↔ matches.id`, but every upsert in
    # `upsert_match_from_fixture` mints a fresh UUID, so older
    # predictions reference dangling match_id values.  `fixture_id` is
    # stable across upserts, so we join on that.
    preds_by_fid: Dict[int, Dict] = {}
    async for p in db.predictions.find(
        {"fixture_id": {"$in": fixture_ids}},
        {"_id": 0},
    ).sort("generated_at", -1):
        fid = p.get("fixture_id")
        if fid is not None and fid not in preds_by_fid:
            preds_by_fid[fid] = p

    if not preds_by_fid:
        return {"stored": 0, "date": date_iso, "day_key": day_key, "reason": "no_predictions_for_those_matches"}

    # Build a fixture_id → match lookup for the compact payload.
    matches_by_fid: Dict[int, Dict] = {}
    for m in wanted_matches.values():
        fid = m.get("fixture_id")
        if fid is not None:
            matches_by_fid[fid] = m

    compact = []
    for fid, pred in preds_by_fid.items():
        m = matches_by_fid.get(fid) or {}
        compact.append({
            "match_id": m.get("id") or pred.get("match_id"),
            "fixture_id": fid,
            "home_team": (m.get("home_team") or {}).get("name"),
            "away_team": (m.get("away_team") or {}).get("name"),
            "home_logo": (m.get("home_team") or {}).get("logo"),
            "away_logo": (m.get("away_team") or {}).get("logo"),
            "league_name": (m.get("league") or {}).get("name"),
            "league_country": (m.get("league") or {}).get("country"),
            "kickoff": m.get("date"),
            "markets": pred.get("markets") or [],
        })

    now = datetime.now(timezone.utc)
    # Iter 145bm — Archive kept forever; no expires_at.
    await db.daily_archive.update_one(
        {"date": date_iso, "day_key": day_key},
        {"$set": {
            "date": date_iso,
            "day_key": day_key,
            "snapshot_at": now.isoformat(),
            "predictions": compact,
            "count": len(compact),
            "backfilled": True,
        }, "$unset": {"expires_at": ""}},
        upsert=True,
    )
    return {"stored": len(compact), "date": date_iso, "day_key": day_key, "backfilled": True}


async def backfill_yesterday(db) -> Dict:
    """Convenience wrapper — backfill whichever date is 'yesterday' in UTC."""
    yesterday = datetime.now(timezone.utc).date() - timedelta(days=1)
    return await backfill_day_from_predictions(
        db, date_iso=yesterday.strftime("%Y-%m-%d"), day_key="yesterday"
    )


async def _attach_outcomes(db, predictions: List[Dict]) -> List[Dict]:
    """Overlay actual result from prediction_results onto each market.

    Iter 209f — distinguish between three states so the Prediction
    Archive UI stops labelling everything ``None`` as "pending":
      * ``"won"`` / ``"lost"``        — outcome ∈ {True, False}
      * ``"void"``                    — fixture is graded but this
        specific market ended in a push (e.g. DNB on a draw, AH at
        exact line, or Cards/Corners with no stats data).
      * ``"pending"``                 — fixture has no
        ``prediction_results`` row yet (game hasn't finished, or the
        settler hasn't picked it up).
    The previous code just left ``outcome = None`` which the UI rendered
    as "pending" for ALL ungradable cases, including legitimate pushes.
    """
    fids = [p["fixture_id"] for p in predictions if p.get("fixture_id")]
    if not fids:
        return predictions
    by_fid: Dict[int, Dict] = {}
    async for doc in db.prediction_results.find({"fixture_id": {"$in": fids}}, {"_id": 0}):
        by_fid[doc["fixture_id"]] = doc

    enriched = []
    for p in predictions:
        result_doc = by_fid.get(p.get("fixture_id"))
        actual = (result_doc or {}).get("actual_score")
        # Build keyed lookup that distinguishes "key present, outcome None"
        # (a push/void) from "key absent" (no row stored at all → pending).
        graded_markets: Dict = {}
        for r in (result_doc or {}).get("results", []) or []:
            key = (r.get("market_type"), r.get("prediction"))
            graded_markets[key] = r.get("outcome")
        enriched_markets = []
        fixture_is_settled = result_doc is not None
        for mk in p.get("markets") or []:
            key = (mk.get("market_type"), mk.get("prediction"))
            if key in graded_markets:
                raw_outcome = graded_markets[key]
                if raw_outcome is True:
                    outcome_state = "won"
                elif raw_outcome is False:
                    outcome_state = "lost"
                else:
                    outcome_state = "void"  # graded but ungradable / push
            elif fixture_is_settled:
                # Fixture is graded but this market never made it into the
                # settled set (legacy slim-prediction overwrite issue).
                # Iter 209f's UNION fix prevents this going forward, but
                # historical rows surface here.
                raw_outcome = None
                outcome_state = "void"
            else:
                raw_outcome = None
                outcome_state = "pending"
            enriched_markets.append({
                **mk,
                "outcome": raw_outcome,           # back-compat: True / False / None
                "outcome_state": outcome_state,   # new explicit label
            })
        enriched.append({
            **p,
            "markets": enriched_markets,
            "actual_score": actual,
            "is_settled": fixture_is_settled,
        })
    return enriched


async def get_archive_day(db, date_iso: str, day_key: Optional[str] = None) -> Dict:
    """Full archive doc for `date_iso` with outcomes joined in.

    Iter 145f — Always re-derives the doc from `db.predictions +
    db.matches` so any new schedule-page predictions show up
    immediately.  Previously the archive doc was only the top-15 picks
    snapshotted by the homepage compile job, leaving the History page
    permanently blind to the weekly-predictor's output.
    """
    effective_key = day_key or _classify_day_key(date_iso)

    # Always rebuild from source-of-truth so the response includes
    # every prediction we have (homepage + schedule + admin recompiles).
    try:
        await backfill_day_from_predictions(db, date_iso=date_iso, day_key=effective_key)
    except Exception as exc:
        logger.warning("get_archive_day backfill failed for %s: %s", date_iso, exc)

    query = {"date": date_iso}
    if day_key:
        query["day_key"] = day_key
        doc = await db.daily_archive.find_one(query, {"_id": 0})
    else:
        # Iter 145ad — multiple daily_archive snapshots can exist for a
        # single date (the doc gets re-snapshotted as the day moves from
        # "tomorrow" → "today" → "yesterday").  Without a tie-breaker,
        # find_one returned whichever doc Mongo found first — often the
        # stale "tomorrow" snapshot with a partial pick set.  Pick the
        # snapshot with the largest `count` so the History page reflects
        # the most complete slate (matches the same de-dupe that
        # list_archive_days uses for the day-pill count).
        #
        # Two-step: scan only the lightweight {day_key, count} projection
        # to find the winner, then fetch the full doc.  Avoids loading
        # multiple heavy `predictions` arrays just to compare counts.
        winner_key: Optional[str] = None
        best_count = -1
        async for d in db.daily_archive.find(
            {"date": date_iso},
            {"_id": 0, "day_key": 1, "count": 1},
        ):
            c = int(d.get("count") or 0)
            if c > best_count:
                best_count = c
                winner_key = d.get("day_key")
        if winner_key is None:
            doc = None
        else:
            doc = await db.daily_archive.find_one(
                {"date": date_iso, "day_key": winner_key}, {"_id": 0}
            )
    if not doc:
        return {"date": date_iso, "day_key": effective_key, "predictions": [], "count": 0}

    enriched = await _attach_outcomes(db, doc.get("predictions", []))

    # Summary counters
    total_markets = 0
    correct = 0
    settled_fixtures = 0
    for p in enriched:
        if p.get("is_settled"):
            settled_fixtures += 1
        for mk in p.get("markets", []):
            oc = mk.get("outcome")
            if oc is True:
                correct += 1
                total_markets += 1
            elif oc is False:
                total_markets += 1

    return {
        **doc,
        "predictions": enriched,
        "summary": {
            "fixtures_total": len(enriched),
            "fixtures_settled": settled_fixtures,
            "markets_graded": total_markets,
            "markets_correct": correct,
            "hit_rate": round(correct / total_markets * 100, 1) if total_markets else None,
        },
    }
