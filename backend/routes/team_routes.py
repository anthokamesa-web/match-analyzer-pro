"""
Shareable team pages — `/api/team/{slug}` returns the team's hero meta,
season-long accuracy strip, upcoming + recent feed.

Slug = `lowercase + dash + diacritic-stripped` of the team name (e.g.
'arsenal', 'atletico-madrid', 'manchester-united').  Reverse lookup:
match `db.matches` rows where home_team.name OR away_team.name's
slug equals the requested slug.

Accuracy strip aggregates `db.prediction_results` rows:
    Wins  = matches where prediction.outcome == 'WIN'
    Losses = matches where prediction.outcome == 'LOSS'
    Pushes/Voids = treated as N/A (excluded from W/L count)

Window = last 30 days by default.
"""

import logging
import re
import unicodedata
from datetime import datetime, timezone, timedelta
from typing import Dict, Any, Optional, List

from fastapi import APIRouter, HTTPException, Query

logger = logging.getLogger(__name__)


def _slugify(name: str) -> str:
    if not name:
        return ""
    n = unicodedata.normalize("NFKD", name)
    n = "".join(c for c in n if not unicodedata.combining(c))
    n = n.lower().strip()
    n = re.sub(r"[^a-z0-9]+", "-", n).strip("-")
    return n


def _name_matches_slug(name: str, slug: str) -> bool:
    return _slugify(name) == slug


async def _resolve_team(db, slug: str) -> Optional[Dict[str, Any]]:
    """
    Find a canonical team record matching the slug.  We don't have a
    `teams` collection; pull the most recent `db.matches` row mentioning
    this team and use its team payload.
    """
    # Brute-force scan recent matches.  Index on (home_team.name, timestamp)
    # makes this fast even at 3.5k matches.
    cursor = db.matches.find({}, {"_id": 0, "home_team": 1, "away_team": 1}).sort("timestamp", -1).limit(2000)
    async for m in cursor:
        for side_key in ("home_team", "away_team"):
            t = m.get(side_key) or {}
            if _name_matches_slug(t.get("name", ""), slug):
                return {
                    "id": t.get("id"),
                    "name": t.get("name"),
                    "logo": t.get("logo"),
                    "slug": slug,
                }
    return None


async def _accuracy_strip(db, team_name: str, days: int = 30) -> Dict[str, Any]:
    """
    Aggregate hit/miss across the last `days` days for fixtures where
    this team is home OR away.  Reads `db.prediction_results` rows that
    carry the settled market outcomes.
    """
    now = datetime.now(timezone.utc)
    ts_low = int((now - timedelta(days=days)).timestamp())

    cursor = db.prediction_results.find(
        {
            "$or": [
                {"home_team": team_name},
                {"away_team": team_name},
            ],
            "timestamp": {"$gte": ts_low},
        },
        {"_id": 0, "market_outcomes": 1, "markets": 1, "fixture_id": 1, "settled_at": 1},
    )

    wins = losses = voids = 0
    sample_recent: List[Dict[str, Any]] = []
    async for row in cursor:
        outcomes = row.get("market_outcomes") or row.get("markets") or []
        for o in outcomes:
            verdict = (o.get("outcome") or o.get("verdict") or "").upper()
            if verdict in ("WIN", "WON", "HIT"):
                wins += 1
            elif verdict in ("LOSS", "LOST", "MISS"):
                losses += 1
            elif verdict in ("VOID", "PUSH", "N/A"):
                voids += 1
        if len(sample_recent) < 5:
            sample_recent.append({"fixture_id": row.get("fixture_id"), "settled_at": row.get("settled_at")})

    total = wins + losses
    hit_rate = round(100 * wins / total, 1) if total else None

    return {
        "window_days": days,
        "wins": wins,
        "losses": losses,
        "voids": voids,
        "total_settled": total,
        "hit_rate_pct": hit_rate,
        "sample_recent": sample_recent,
    }


async def _team_fixtures(db, team_name: str, days_back: int, days_ahead: int) -> Dict[str, List[Dict]]:
    """Return upcoming + recent fixtures for the team."""
    now = datetime.now(timezone.utc)
    ts_now = int(now.timestamp())
    ts_low = int((now - timedelta(days=days_back)).timestamp())
    ts_high = int((now + timedelta(days=days_ahead)).timestamp())

    cursor = db.matches.find(
        {
            "$or": [{"home_team.name": team_name}, {"away_team.name": team_name}],
            "timestamp": {"$gte": ts_low, "$lte": ts_high},
        },
        {"_id": 0},
    ).sort("timestamp", 1).limit(80)

    raw = await cursor.to_list(80)
    upcoming, recent = [], []
    for m in raw:
        ts = m.get("timestamp") or 0
        status = (m.get("status") or "").upper()
        if status in {"FT", "AET", "PEN"} or ts < ts_now:
            recent.append(m)
        else:
            upcoming.append(m)

    upcoming.sort(key=lambda x: x.get("timestamp", 0))
    recent.sort(key=lambda x: x.get("timestamp", 0), reverse=True)

    # Attach cached predictions
    for bucket in (upcoming, recent):
        for m in bucket:
            fid = m.get("fixture_id") or m.get("id")
            if fid:
                pred = await db.predictions.find_one({"fixture_id": fid}, {"_id": 0})
                if pred:
                    m["prediction"] = {
                        "top_predictions": pred.get("top_predictions") or [],
                    }

    return {"upcoming": upcoming, "recent": recent}


def build_team_router(db) -> APIRouter:
    router = APIRouter(prefix="/team", tags=["team"])

    @router.get("/{slug}")
    async def team_page(
        slug: str,
        days_back: int = Query(7, ge=0, le=30),
        days_ahead: int = Query(30, ge=1, le=60),
        accuracy_window_days: int = Query(30, ge=7, le=180),
    ):
        slug = _slugify(slug)
        if not slug:
            raise HTTPException(status_code=400, detail="Invalid team slug")
        team = await _resolve_team(db, slug)
        if not team:
            raise HTTPException(status_code=404, detail=f"Team '{slug}' not found")

        accuracy = await _accuracy_strip(db, team["name"], days=accuracy_window_days)
        feeds = await _team_fixtures(db, team["name"], days_back=days_back, days_ahead=days_ahead)

        return {
            "team": team,
            "accuracy": accuracy,
            "upcoming": feeds["upcoming"],
            "recent": feeds["recent"],
            "share": {
                "title": f"NDAKUBET predictions for {team['name']}",
                "description": (
                    f"AI football predictions for {team['name']}: "
                    f"{accuracy['wins']}W-{accuracy['losses']}L over the last "
                    f"{accuracy['window_days']} days "
                    f"({accuracy['hit_rate_pct']}% hit rate)."
                    if accuracy["total_settled"]
                    else f"AI football predictions for {team['name']}: upcoming fixtures + recent results."
                ),
                "canonical_url": f"/team/{slug}",
            },
        }

    return router
