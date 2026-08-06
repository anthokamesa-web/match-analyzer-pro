"""
On-demand prediction search.

`GET /api/search/predictions?q=<query>&days_back=7&days_ahead=30`

Searches `db.matches` for fixtures matching the query against home_team.name,
away_team.name, league.name (case-insensitive substring + accent-insensitive).
Returns three sections:

  - `live`: matches currently in progress (status in {1H, HT, 2H, ET, P, BT})
  - `upcoming`: scheduled matches in the next `days_ahead` days
  - `recent`: matches finished within the last `days_back` days, with the
    actual score and the prediction-vs-result evaluation surfaced

For `upcoming`/`live` fixtures, top-15-shape predictions are inlined when
already cached (`db.predictions`).  We do NOT trigger fresh compiles inline
to keep search latency under 1s — the user can hit /match/{id} for
on-demand re-compile.

For `recent` fixtures, we look up `db.prediction_results` to attach the
hit/miss verdict.
"""
import logging
import re
import unicodedata
from datetime import datetime, timezone, timedelta
from typing import List, Dict, Any, Optional

from fastapi import APIRouter, HTTPException, Query

logger = logging.getLogger(__name__)

# Match statuses → bucket
LIVE_STATUSES = {"1H", "HT", "2H", "ET", "P", "BT", "LIVE"}
SCHEDULED_STATUSES = {"NS", "TBD", "POSTP"}
FINISHED_STATUSES = {"FT", "AET", "PEN"}


def _strip_accents(s: str) -> str:
    if not s:
        return ""
    n = unicodedata.normalize("NFKD", s)
    return "".join(c for c in n if not unicodedata.combining(c)).lower().strip()


def _build_query_filter(q: str) -> Dict[str, Any]:
    """Build a Mongo filter that searches home/away/league fields case-insensitively."""
    if not q:
        return {}
    # Escape regex metachars so user queries with ()/. don't blow up
    safe = re.escape(q.strip())
    rx = {"$regex": safe, "$options": "i"}
    return {
        "$or": [
            {"home_team.name": rx},
            {"away_team.name": rx},
            {"league.name": rx},
            {"league.country": rx},
        ]
    }


def _bucket_status(status: str) -> str:
    s = (status or "").upper()
    if s in LIVE_STATUSES:
        return "live"
    if s in FINISHED_STATUSES:
        return "recent"
    return "upcoming"


def _post_filter(matches: List[Dict], q: str) -> List[Dict]:
    """Accent-insensitive secondary filter — Mongo regex is byte-level so
    'Atletico' won't find 'Atlético'.  Re-test the query against
    accent-stripped versions of every name field."""
    if not q:
        return matches
    needle = _strip_accents(q)
    if not needle:
        return matches
    out = []
    for m in matches:
        haystack_parts = [
            (m.get("home_team") or {}).get("name", ""),
            (m.get("away_team") or {}).get("name", ""),
            (m.get("league") or {}).get("name", ""),
            (m.get("league") or {}).get("country", ""),
        ]
        haystack = " ".join(_strip_accents(p) for p in haystack_parts)
        if needle in haystack:
            out.append(m)
    return out


async def _attach_prediction(db, match: Dict) -> Optional[Dict]:
    """Look up the cached prediction (db.predictions) for this fixture by id."""
    fid = match.get("fixture_id") or match.get("id")
    if not fid:
        return None
    try:
        pred = await db.predictions.find_one({"fixture_id": fid}, {"_id": 0})
        if pred:
            return {
                "top_predictions": pred.get("top_predictions") or pred.get("markets") or [],
                "h2h": pred.get("h2h"),
                "team_form": pred.get("team_form"),
                "edge_score": pred.get("edge_score"),
            }
    except Exception as e:
        logger.debug(f"_attach_prediction: {e}")
    return None


async def _attach_result(db, match: Dict) -> Optional[Dict]:
    """Look up the settled outcome for a finished fixture."""
    fid = match.get("fixture_id") or match.get("id")
    if not fid:
        return None
    try:
        res = await db.prediction_results.find_one(
            {"fixture_id": fid}, {"_id": 0}
        )
        if res:
            return {
                "actual_score": res.get("actual_score"),
                "winner": res.get("winner"),
                "markets": res.get("market_outcomes") or res.get("markets"),
                "settled_at": res.get("settled_at"),
            }
    except Exception as e:
        logger.debug(f"_attach_result: {e}")
    return None


def build_search_router(db) -> APIRouter:
    router = APIRouter(prefix="/search", tags=["search"])

    @router.get("/predictions")
    async def search_predictions(
        q: str = Query(..., min_length=1, max_length=80, description="Team / league / country search"),
        days_back: int = Query(7, ge=0, le=30),
        days_ahead: int = Query(30, ge=1, le=60),
        limit: int = Query(40, ge=1, le=100),
    ):
        """Search fixtures by team / league / country, return live + upcoming + recent."""
        now = datetime.now(timezone.utc)
        ts_now = int(now.timestamp())
        ts_low = int((now - timedelta(days=days_back)).timestamp())
        ts_high = int((now + timedelta(days=days_ahead)).timestamp())

        base_filter = _build_query_filter(q)
        base_filter["timestamp"] = {"$gte": ts_low, "$lte": ts_high}

        try:
            cursor = db.matches.find(base_filter, {"_id": 0}).sort("timestamp", 1).limit(200)
            raw = await cursor.to_list(200)
        except Exception as e:
            logger.error(f"search.predictions mongo failed: {e}")
            raise HTTPException(status_code=500, detail="search_failed")

        # Accent-insensitive secondary filter (Mongo regex misses 'Atlético' for 'Atletico')
        raw = _post_filter(raw, q)

        # Bucket
        live: List[Dict] = []
        upcoming: List[Dict] = []
        recent: List[Dict] = []
        for m in raw:
            bucket = _bucket_status(m.get("status"))
            ts = m.get("timestamp") or 0
            if bucket == "live":
                live.append(m)
            elif bucket == "recent" or ts < ts_now:
                # Treat past-kickoff scheduled matches as recent for UX
                recent.append(m)
            else:
                upcoming.append(m)

        # Sort and cap
        live.sort(key=lambda x: x.get("timestamp", 0))
        upcoming.sort(key=lambda x: x.get("timestamp", 0))
        recent.sort(key=lambda x: x.get("timestamp", 0), reverse=True)

        live = live[:10]
        upcoming = upcoming[: min(limit, 50)]
        recent = recent[: min(20, days_back * 5 or 10)]

        # Attach predictions / results
        for m in upcoming + live:
            m["prediction"] = await _attach_prediction(db, m)
        for m in recent:
            m["result"] = await _attach_result(db, m)
            # Recent matches still benefit from showing the original prediction
            m["prediction"] = await _attach_prediction(db, m)

        return {
            "query": q,
            "now": now.isoformat(),
            "counts": {
                "live": len(live),
                "upcoming": len(upcoming),
                "recent": len(recent),
                "total": len(live) + len(upcoming) + len(recent),
            },
            "live": live,
            "upcoming": upcoming,
            "recent": recent,
        }

    @router.get("/teams")
    async def autocomplete_teams(
        q: str = Query(..., min_length=1, max_length=40),
        limit: int = Query(10, ge=1, le=25),
    ):
        """Lightweight team-name autocomplete — distinct home/away names matching `q`."""
        safe = re.escape(q.strip())
        rx = {"$regex": safe, "$options": "i"}
        try:
            home_names = await db.matches.distinct("home_team.name", {"home_team.name": rx})
            away_names = await db.matches.distinct("away_team.name", {"away_team.name": rx})
        except Exception as e:
            logger.error(f"autocomplete failed: {e}")
            raise HTTPException(status_code=500, detail="autocomplete_failed")

        # Merge + accent-aware re-rank
        needle = _strip_accents(q)
        merged = list({(n or "").strip() for n in (home_names + away_names) if n})
        merged = [n for n in merged if needle in _strip_accents(n)]
        # Prefer prefix matches, then substring; alpha tiebreak
        merged.sort(key=lambda n: (0 if _strip_accents(n).startswith(needle) else 1, n.lower()))
        return {"query": q, "results": merged[:limit]}

    return router
