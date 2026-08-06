"""Iter 145n — League hit-rate drift push alerts.

Sends Web Push notifications to opted-in users whenever a league's last-7-day
hit rate has drifted ≥ ±20pp vs the 30-day baseline.

- Sources data from `get_analytics_trend(db, days=30, limit=50)`.
- Idempotent: tracks already-sent alerts in `db.streak_alerts_sent` (TTL 7d
  via expireAfterSeconds index) so a hot streak doesn't spam followers
  every single day until the drift normalises.
- Per-user fan-out via `web_push.dispatch_push`.  Users with no push
  subscription are silently skipped.

Wired from `cron_jobs.py` as a daily `streak-alerts@07:30 UTC` task.
"""
from __future__ import annotations

import logging
from datetime import datetime, timezone, timedelta
from typing import Any, Dict, List

logger = logging.getLogger(__name__)

DRIFT_THRESHOLD_PP = 20.0
MIN_RECENT_SETTLED = 10          # need this many settled markets in last 7d
ALERT_DEDUP_TTL_HOURS = 72       # don't re-alert same (league, direction) within 3 days


async def _ensure_indexes(db) -> None:
    try:
        await db.streak_alerts_sent.create_index(
            "expires_at", expireAfterSeconds=0
        )
        await db.streak_alerts_sent.create_index(
            [("league_id", 1), ("direction", 1)], unique=True
        )
    except Exception as e:
        logger.debug("streak_alerts index create skipped: %s", e)


async def _was_recently_sent(db, league_id: int, direction: str) -> bool:
    doc = await db.streak_alerts_sent.find_one(
        {"league_id": int(league_id), "direction": direction},
        {"_id": 0, "sent_at": 1},
    )
    return doc is not None


async def _mark_sent(db, league_id: int, direction: str, payload: Dict[str, Any]) -> None:
    now = datetime.now(timezone.utc)
    expires = now + timedelta(hours=ALERT_DEDUP_TTL_HOURS)
    await db.streak_alerts_sent.update_one(
        {"league_id": int(league_id), "direction": direction},
        {"$set": {
            "league_id": int(league_id),
            "direction": direction,
            "payload": payload,
            "sent_at": now,
            "expires_at": expires,
        }},
        upsert=True,
    )


async def _dispatch_to_followers(db, payload: Dict[str, Any]) -> int:
    """Fan out to every user with a push subscription.  Returns count sent."""
    from web_push import dispatch_push
    sent = 0
    # Pull distinct user_ids from push_subscriptions.
    user_ids: List[str] = await db.push_subscriptions.distinct("user_id")
    for uid in user_ids:
        try:
            n = await dispatch_push(db, uid, payload)
            if n > 0:
                sent += n
        except Exception as e:
            logger.debug("streak alert dispatch failed user=%s: %s", uid, e)
    return sent


async def run_streak_alerts_pass(db) -> Dict[str, Any]:
    """Single pass — call from the daily cron."""
    from schedule_routes import get_analytics_trend  # avoid circular import at module load
    await _ensure_indexes(db)

    summary = await get_analytics_trend(db, days=30, limit=50)
    drifted: List[Dict[str, Any]] = []
    for L in summary.leagues:
        # Need enough recent samples for the 7-day window to be meaningful.
        recent_pts = L.points[-7:] if len(L.points) >= 7 else L.points
        recent_settled = sum(p.settled for p in recent_pts)
        if recent_settled < MIN_RECENT_SETTLED:
            continue
        if abs(L.drift_pp) < DRIFT_THRESHOLD_PP:
            continue
        direction = "up" if L.drift_pp > 0 else "down"
        if await _was_recently_sent(db, L.league_id, direction):
            continue
        drifted.append({
            "league_id": L.league_id,
            "league_name": L.league_name or f"League #{L.league_id}",
            "country": L.country,
            "direction": direction,
            "drift_pp": L.drift_pp,
            "recent_hr": L.recent_hit_rate,
            "overall_hr": L.overall_hit_rate,
        })

    dispatched_total = 0
    for d in drifted:
        if d["direction"] == "up":
            title = f"🔥 {d['league_name']} on a hot streak"
            body = (
                f"Last 7 days: {d['recent_hr']}% hit rate "
                f"(+{d['drift_pp']}pp vs 30-day average {d['overall_hr']}%)."
            )
        else:
            title = f"⚠️ {d['league_name']} cooling off"
            body = (
                f"Last 7 days: {d['recent_hr']}% hit rate "
                f"({d['drift_pp']}pp vs 30-day average {d['overall_hr']}%)."
            )
        payload = {
            "kind": "league_streak_alert",
            "title": title,
            "body": body,
            "url": f"/accuracy?league_id={d['league_id']}",
            "league_id": d["league_id"],
            "direction": d["direction"],
            "drift_pp": d["drift_pp"],
        }
        n = await _dispatch_to_followers(db, payload)
        await _mark_sent(db, d["league_id"], d["direction"], payload)
        dispatched_total += n
        logger.info(
            "streak alert: league=%s direction=%s drift=%s notified=%d",
            d["league_name"], d["direction"], d["drift_pp"], n,
        )

    return {
        "drifted_leagues": len(drifted),
        "alerts_dispatched": dispatched_total,
        "threshold_pp": DRIFT_THRESHOLD_PP,
        "alerts": drifted,
    }
