"""
Iter 142 — "Schedule" page: full daily prediction catalogue grouped by league.
=============================================================================

This module powers a new page where the user picks any day (yesterday →
~10 days out) and sees EVERY fixture we have a real-form-backed
prediction for, grouped by league, with all markets per fixture.

Endpoints
---------
GET  /api/schedule/day?date=YYYY-MM-DD
        Returns the day's catalogue.  Filters to fixtures whose
        `db.predictions` doc exists (i.e. real form data was available
        — strict no-fabrication compliance, Iter 134i/j).

GET  /api/schedule/league-accuracy?league_id=<id>&days=30
        Computes per-market hit rate for a league over the last N days
        of settled results.  Returns the top markets so the UI can
        surface "Best-hit market in <league>: BTTS — 73% (38 settled)".

POST /api/schedule/click  { match_id, league_id }
        Logs a click into `db.schedule_clicks` so we can drive ingestion
        priority decisions from real engagement data.  Anonymous-OK;
        each (user_or_session, match_id) pair is recorded as one click.

All routes are mounted under `/api`.
"""
from __future__ import annotations

import logging
import os
from datetime import datetime, timedelta, timezone
import asyncio
import json
from typing import Any, AsyncIterator, Dict, List, Optional, Tuple
from hidden_picks import mongo_row_filter as hidden_row_filter

from fastapi import APIRouter, Body, HTTPException, Query
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field

logger = logging.getLogger(__name__)

# Settable cap so a single bad day can't blow up the response.  ~5000
# is enough for the busiest international match days (~1.5x the largest
# recorded `eventsday.php` count of ~1100 soccer events) while keeping
# the JSON payload under a few MB.
_MAX_FIXTURES_PER_DAY = 5000


# ---------------------------------------------------------------------------
# Pydantic models
# ---------------------------------------------------------------------------
class MarketDTO(BaseModel):
    market_type: str
    prediction: str
    confidence: float
    risk_level: Optional[str] = None
    rationale: Optional[str] = None
    odds: Optional[float] = None
    edge: Optional[float] = None
    # Iter 145g — graded outcome (True = correct, False = wrong,
    # None = pending / not gradable yet).  Populated by joining
    # `db.prediction_results.results[].outcome` when the fixture is
    # finished.
    outcome: Optional[bool] = None
    # Iter 145l — Inline calibration tuner explainability:
    #   raw_confidence  — model's pre-calibration confidence
    #   calibration_pp  — signed pp adjustment the auto-tuner applied
    # Surfaced on the schedule card as a small "+3.2pp" pill when
    # non-zero, so users see how the platform self-corrects.
    raw_confidence: Optional[float] = None
    calibration_pp: Optional[float] = None
    # Iter 85c — Quantum overlay engine badge + compare payload.
    # `engine` = "quantum" | "classic" (which engine drove this row).
    # `classic_alt` = classic's opinion when quantum won the routing.
    # `quantum_alt` = quantum's opinion when classic won the routing.
    # Emitted as camelCase to satisfy the Pydantic-model contract with
    # the React UI which reads the same names client-side.
    engine: Optional[str] = None
    classic_alt: Optional[Dict[str, Any]] = None
    quantum_alt: Optional[Dict[str, Any]] = None


class FixtureLiveDTO(BaseModel):
    """Iter 145g — Live state surfaced for in-progress fixtures so the
    Schedule page can render LIVE badge + score + minute without each
    card needing a separate API call."""
    is_live: bool = False
    is_finished: bool = False
    status_short: Optional[str] = None  # NS / 1H / HT / 2H / FT / etc.
    minute: Optional[int] = None
    home_score: Optional[int] = None
    away_score: Optional[int] = None
    # Iter 145w — Halftime split, so the schedule chip can read
    # "LIVE · 67' · 1-1 (HT 0-1)" and HT-market settlement context
    # is obvious before the user opens the live page.
    ht_home: Optional[int] = None
    ht_away: Optional[int] = None


class FixtureHitDTO(BaseModel):
    """Iter 145g — Per-fixture hit-rate snapshot.  Counts settled
    markets only (pending markets are excluded so the rate doesn't
    decay while a match is still in progress)."""
    settled: int = 0
    won: int = 0
    hit_rate: Optional[float] = None  # 0..100


class FixtureDTO(BaseModel):
    match_id: str
    fixture_id: Optional[int] = None
    kickoff_iso: Optional[str] = None
    status: Optional[str] = None
    home_team: Dict[str, Any]
    away_team: Dict[str, Any]
    # Iter 144 — markets list is now optional.  When the prediction
    # generator hasn't run yet (or returned None because real form data
    # wasn't available at the time), we still include the fixture in the
    # response so the UI can show "Predictions pending — gathering form
    # data" instead of hiding the fixture entirely.
    has_prediction: bool = False
    markets: List[MarketDTO] = Field(default_factory=list)
    # Iter 145g — live state + hit tracking
    live: Optional[FixtureLiveDTO] = None
    hit: Optional[FixtureHitDTO] = None


class LeagueGroupDTO(BaseModel):
    league_id: Optional[int] = None
    league_name: str
    league_country: Optional[str] = None
    league_logo: Optional[str] = None
    league_flag: Optional[str] = None
    # Iter 275 — True when the league is listed on Betway.  Used by the
    # Schedule x5 Odds (DC + HT) builder to keep the accumulator
    # restricted to leagues the user can actually bet on.  Other
    # sub-views (All Leagues / Top 20 / Easy Wins) ignore this flag.
    betway_eligible: bool = False
    fixtures: List[FixtureDTO]


class ScheduleDayDTO(BaseModel):
    date: str
    total_fixtures: int
    total_leagues: int
    leagues: List[LeagueGroupDTO]


class MarketAccuracyEntry(BaseModel):
    market_type: str
    settled: int
    won: int
    hit_rate: float


class LeagueAccuracyDTO(BaseModel):
    league_id: int
    league_name: Optional[str] = None
    days: int
    total_settled: int
    best_market: Optional[MarketAccuracyEntry] = None
    by_market: List[MarketAccuracyEntry] = Field(default_factory=list)


class ClickInput(BaseModel):
    match_id: str
    league_id: Optional[int] = None


# Iter 145 — Confidence trend & cold-start league finder DTOs ----------------
class TrendPoint(BaseModel):
    date: str            # YYYY-MM-DD
    settled: int         # number of settled markets on that day
    won: int
    hit_rate: float      # 0..100
    avg_confidence: float  # 0..100, average over settled markets that day


class ConfidenceTrendDTO(BaseModel):
    league_id: int
    league_name: Optional[str] = None
    days: int
    total_settled: int
    overall_hit_rate: float
    overall_avg_confidence: float
    points: List[TrendPoint] = Field(default_factory=list)


class LeagueTrendSummary(BaseModel):
    league_id: int
    league_name: Optional[str] = None
    country: Optional[str] = None
    days: int
    total_settled: int
    overall_hit_rate: float
    recent_hit_rate: float       # last 7 days
    drift_pp: float              # recent - overall (signed pp)
    avg_confidence: float
    points: List[TrendPoint] = Field(default_factory=list)


class AnalyticsTrendDTO(BaseModel):
    days: int
    leagues: List[LeagueTrendSummary] = Field(default_factory=list)


class ColdStartLeagueEntry(BaseModel):
    league_id: Optional[int] = None
    league_name: Optional[str] = None
    country: Optional[str] = None
    clicks: int
    unique_match_clicks: int
    settled_markets: int
    gap_score: float    # higher = larger ingestion gap (clicks / (settled+1))
    # Iter 145b — auto-sync metadata
    last_synced_at: Optional[str] = None
    last_sync_result: Optional[Dict[str, Any]] = None
    auto_sync_fired: bool = False


class ColdStartLeaguesDTO(BaseModel):
    days: int
    total_clicks: int
    total_leagues: int
    auto_sync_threshold: float = 2.0
    auto_sync_fired_count: int = 0
    leagues: List[ColdStartLeagueEntry] = Field(default_factory=list)


class ColdStartSyncDTO(BaseModel):
    league_id: int
    triggered: bool
    result: Optional[Dict[str, Any]] = None
    reason: Optional[str] = None
    cooldown_remaining_h: Optional[float] = None




# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------
def _parse_day(date_iso: str) -> datetime:
    try:
        return datetime.strptime(date_iso, "%Y-%m-%d").replace(tzinfo=timezone.utc)
    except Exception:
        raise HTTPException(status_code=400, detail="date must be YYYY-MM-DD (UTC)")


def _market_dto(m: Dict[str, Any]) -> MarketDTO:
    raw_c = m.get("raw_confidence")
    cal_pp = m.get("calibration_pp")
    return MarketDTO(
        market_type=str(m.get("market_type") or ""),
        prediction=str(m.get("prediction") or ""),
        confidence=float(m.get("confidence") or 0),
        risk_level=m.get("risk_level"),
        rationale=m.get("rationale"),
        odds=m.get("odds"),
        edge=m.get("edge"),
        raw_confidence=float(raw_c) if raw_c is not None else None,
        calibration_pp=float(cal_pp) if cal_pp is not None else None,
        # Iter 85c — surface engine badge + compare payload.
        engine=m.get("_engine") or m.get("engine"),
        classic_alt=m.get("classic_alt"),
        quantum_alt=m.get("quantum_alt"),
    )


_LIVE_STATUSES = {"1H", "HT", "2H", "ET", "BT", "P", "LIVE", "INT"}
_FINISHED_STATUSES = {"FT", "AET", "PEN"}


def _coerce_int(v: Any) -> Optional[int]:
    if v is None:
        return None
    try:
        return int(v)
    except (TypeError, ValueError):
        return None


def _build_live_dto(match: Dict[str, Any], actual: Optional[Dict[str, Any]] = None) -> Optional[FixtureLiveDTO]:
    """Iter 145g — Compose the FixtureLiveDTO from whichever score/
    minute fields the upstream provider populated.  Falls back to
    `db.prediction_results.actual_score` for finished games where the
    raw match doc didn't capture the final score."""
    status = match.get("status")
    is_live = status in _LIVE_STATUSES
    is_finished = status in _FINISHED_STATUSES

    if not is_live and not is_finished:
        return None  # NS / TBD / POSTP — no useful live data yet

    # API-Sports stores score in `goals` dict or `goals_home`/`goals_away`.
    home_score = _coerce_int(match.get("goals_home"))
    away_score = _coerce_int(match.get("goals_away"))
    if home_score is None or away_score is None:
        g = match.get("goals") or {}
        if home_score is None:
            home_score = _coerce_int(g.get("home"))
        if away_score is None:
            away_score = _coerce_int(g.get("away"))
    if (home_score is None or away_score is None) and actual:
        if home_score is None:
            home_score = _coerce_int(actual.get("home"))
        if away_score is None:
            away_score = _coerce_int(actual.get("away"))

    minute = _coerce_int(match.get("minute")) or _coerce_int(match.get("elapsed"))

    # Iter 145w — HT split: from the persisted ht_home/ht_away, OR
    # derived from API-Sports `score.halftime`, OR — while we're still
    # in 1H — the running score (which == HT-so-far).
    ht_home = _coerce_int(match.get("ht_home"))
    ht_away = _coerce_int(match.get("ht_away"))
    score_obj = match.get("score")
    if (ht_home is None or ht_away is None) and isinstance(score_obj, dict):
        hb = score_obj.get("halftime") if isinstance(score_obj.get("halftime"), dict) else None
        if hb:
            if ht_home is None:
                ht_home = _coerce_int(hb.get("home"))
            if ht_away is None:
                ht_away = _coerce_int(hb.get("away"))
    if status == "1H" and ht_home is None and ht_away is None:
        ht_home, ht_away = home_score, away_score

    return FixtureLiveDTO(
        is_live=is_live,
        is_finished=is_finished,
        status_short=status,
        minute=minute,
        home_score=home_score,
        away_score=away_score,
        ht_home=ht_home,
        ht_away=ht_away,
    )




def _day_bounds(date_iso: str, app_tz: bool) -> tuple:
    """Unix ``[low, high)`` for ``date_iso``: the app-timezone day, or the UTC day."""
    if app_tz:
        try:
            from app_time import app_day_window
            return app_day_window(date_iso)
        except ValueError:
            raise HTTPException(status_code=400, detail="date must be YYYY-MM-DD")
    day_start = _parse_day(date_iso)
    return int(day_start.timestamp()), int((day_start + timedelta(days=1)).timestamp())


async def _build_live_snapshot(db, date_iso: str, app_tz: bool = False) -> Dict[str, Any]:
    """Iter 145l — Compact live delta payload used by the SSE stream.
    Returns only the fields that change tick-to-tick (score, minute,
    status, hit summary, market outcomes) keyed by fixture_id.  Saves
    ~95% of bandwidth vs re-pushing the full /schedule/day payload."""
    ts_low, ts_high = _day_bounds(date_iso, app_tz)

    fixtures: Dict[int, Dict[str, Any]] = {}
    cursor = db.matches.find(
        {"timestamp": {"$gte": ts_low, "$lt": ts_high}},
        {
            "_id": 0, "fixture_id": 1, "status": 1,
            "goals_home": 1, "goals_away": 1, "goals": 1,
            "minute": 1, "elapsed": 1,
        },
    )
    fids: List[int] = []
    async for m in cursor:
        fid = m.get("fixture_id")
        if fid is None:
            continue
        live = _build_live_dto(m, None)
        if live is None:
            continue
        fixtures[fid] = {
            "fixture_id": fid,
            "status": live.status_short,
            "is_live": live.is_live,
            "is_finished": live.is_finished,
            "minute": live.minute,
            "home_score": live.home_score,
            "away_score": live.away_score,
        }
        fids.append(fid)

    if fids:
        # Iter 145v — Enrich each live fixture with the freshest `minute`
        # (and score) from `db.live_match_state`, which the every-60s
        # web-push tracker keeps current.  `db.matches.minute` is only
        # refreshed by the 6-hourly fixtures sync so it's effectively
        # always stale during an in-play game.
        async for st in db.live_match_state.find(
            {"fixture_id": {"$in": fids}},
            {"_id": 0, "fixture_id": 1, "minute": 1, "status": 1, "score": 1, "ht_score": 1},
        ):
            fid = st.get("fixture_id")
            if fid not in fixtures:
                continue
            f = fixtures[fid]
            mn = st.get("minute")
            if mn is not None:
                f["minute"] = mn
            sc = st.get("score") or {}
            if sc.get("home") is not None and f.get("home_score") is None:
                f["home_score"] = sc["home"]
            if sc.get("away") is not None and f.get("away_score") is None:
                f["away_score"] = sc["away"]
            ht = st.get("ht_score") or {}
            if ht.get("home") is not None:
                f["ht_home"] = ht["home"]
            if ht.get("away") is not None:
                f["ht_away"] = ht["away"]
            stt = st.get("status")
            if stt and not f.get("status"):
                f["status"] = stt

        outcome_cursor = db.prediction_results.find(
            {"fixture_id": {"$in": fids}},
            {"_id": 0, "fixture_id": 1, "results": 1},
        )
        async for r in outcome_cursor:
            fid = r.get("fixture_id")
            if fid not in fixtures:
                continue
            settled = 0
            won = 0
            outcomes: List[Dict[str, Any]] = []
            for entry in r.get("results", []) or []:
                oc = entry.get("outcome")
                outcomes.append({
                    "market_type": entry.get("market_type"),
                    "prediction": entry.get("prediction"),
                    "outcome": oc,
                })
                if oc is True:
                    settled += 1
                    won += 1
                elif oc is False:
                    settled += 1
            fixtures[fid]["outcomes"] = outcomes
            if settled:
                fixtures[fid]["hit"] = {
                    "settled": settled, "won": won,
                    "hit_rate": round(won * 100.0 / settled, 1),
                }

    live_count = sum(1 for f in fixtures.values() if f.get("is_live"))
    finished_count = sum(1 for f in fixtures.values() if f.get("is_finished"))

    return {
        "date": date_iso,
        "ts": datetime.now(timezone.utc).isoformat(),
        "live_count": live_count,
        "finished_count": finished_count,
        "fixtures": list(fixtures.values()),
    }


async def ensure_indexes(db) -> None:
    try:
        await db.schedule_clicks.create_index(
            "created_at", expireAfterSeconds=60 * 60 * 24 * 90, name="schedule_clicks_ttl_90d"
        )
        await db.schedule_clicks.create_index([("match_id", 1)], name="schedule_clicks_match")
        await db.schedule_clicks.create_index([("league_id", 1)], name="schedule_clicks_league")
    except Exception as exc:  # pragma: no cover
        logger.warning("schedule_clicks index creation failed: %s", exc)

    # Iter 145aw — Hot-path indexes for /api/schedule/day.  Without
    # these, every page-load triggers a full collection scan on each
    # of these collections (12-56s response times on mobile, leading
    # to "Couldn't load schedule" toasts when the request times out).
    for coll, spec, name in (
        (db.matches,             [("timestamp", 1)],   "matches_timestamp_1"),
        (db.matches,             [("fixture_id", 1)],  "matches_fixture_id_1"),
        (db.predictions,         [("fixture_id", 1)],  "predictions_fixture_id_1"),
        # Iter 145bb — Compound index for the bulk predictions fetch
        # in `get_day_schedule` which sorts by `generated_at` desc per
        # fixture_id.  Without the compound index, Mongo has to fetch
        # candidate docs by fixture_id and then re-sort in memory.
        (db.predictions,         [("fixture_id", 1), ("generated_at", -1)],
                                 "predictions_fixture_id_generated_at_-1"),
        (db.prediction_results,  [("fixture_id", 1)],  "prediction_results_fixture_id_1"),
        # Ticket #288530 - parlay_tracker looks legs up by match_id / id.
        (db.matches,             [("id", 1)],          "matches_id_1"),
        (db.prediction_results,  [("match_id", 1)],    "prediction_results_match_id_1"),
        (db.live_match_state,    [("fixture_id", 1)],  "live_match_state_fixture_id_1"),
    ):
        try:
            await coll.create_index(spec, name=name)
        except Exception as exc:  # pragma: no cover
            logger.warning("hot-path index %s creation failed: %s", name, exc)


# ---------------------------------------------------------------------------
# Service functions
# ---------------------------------------------------------------------------
async def _reconstruct_matches_from_archive(db, date_iso: str) -> List[Dict[str, Any]]:
    """Iter 145ba — Rebuild `db.matches`-shaped rows from `db.daily_archive`
    for past dates whose raw fixtures were purged by the old retention
    policy.  Returns the same shape the `get_day_schedule` first stage
    expects so the rest of the pipeline runs unchanged.
    """
    import uuid
    archive = await db.daily_archive.find_one(
        {"date": date_iso},
        {"_id": 0, "predictions": 1},
    )
    if not archive:
        return []

    out: List[Dict[str, Any]] = []
    for p in archive.get("predictions") or []:
        fid = p.get("fixture_id")
        if fid is None:
            continue
        kickoff_iso = p.get("kickoff") or ""
        try:
            ts = int(datetime.fromisoformat(kickoff_iso.replace("Z", "+00:00")).timestamp())
        except Exception:
            ts = 0
        out.append({
            "id": p.get("match_id") or str(uuid.uuid4()),
            "fixture_id": fid,
            "date": kickoff_iso,
            "timestamp": ts,
            "status": "FT",  # archive entries represent settled past slates
            "league": {
                "id": p.get("league_id"),
                "name": p.get("league_name") or "Unknown",
                "country": p.get("league_country") or "",
                "logo": p.get("league_logo"),
            },
            "home_team": {
                "id": p.get("home_team_id"),
                "name": p.get("home_team"),
                "logo": p.get("home_logo"),
            },
            "away_team": {
                "id": p.get("away_team_id"),
                "name": p.get("away_team"),
                "logo": p.get("away_logo"),
            },
            # Markets for this fixture — pre-loaded so the main pipeline
            # doesn't need to query `db.predictions` (which may also
            # have been rotated out for very old dates).
            "_markets": p.get("markets") or [],
            "_has_pred": bool(p.get("markets")),
            "_from_archive": True,
        })
    return out


async def _override_with_gold_markets(db, enriched: List[Dict[str, Any]]) -> None:
    """Iter 263 — swap standard `_markets` with GOLD ensemble output for
    each fixture with valid team ids.  Uses `gold_schedule_market_cache`
    (fixture_id → {markets, generated_at}) with a 6-hour TTL to keep
    schedule requests responsive."""
    import asyncio as _aio
    from datetime import datetime as _dt, timezone as _tz, timedelta as _td
    try:
        from full_market_predictor import (
            predict_all_markets, flatten_gold_to_schedule_markets,
        )
    except Exception as exc:
        logger.warning("[gold-engine-schedule] import failed: %s", exc)
        return

    cache_col = db["gold_schedule_market_cache"]
    now = _dt.now(_tz.utc)
    fresh_cutoff = now - _td(hours=6)

    # 1) Read cached markets in bulk.
    fids = [m.get("fixture_id") for m in enriched if m.get("fixture_id") is not None]
    cached_by_fid: Dict[int, List[Dict[str, Any]]] = {}
    if fids:
        async for c in cache_col.find(
            {"fixture_id": {"$in": [int(x) for x in fids]},
             "generated_at": {"$gte": fresh_cutoff.isoformat()}},
            {"_id": 0, "fixture_id": 1, "markets": 1},
        ):
            cached_by_fid[int(c["fixture_id"])] = c.get("markets") or []

    # 2) Determine cache misses that still have valid team ids.
    misses: List[Dict[str, Any]] = []
    for m in enriched:
        fid = m.get("fixture_id")
        if fid is None:
            continue
        if int(fid) in cached_by_fid:
            continue
        home = (m.get("home_team") or {})
        away = (m.get("away_team") or {})
        league = (m.get("league") or {})
        hid, aid, lid = home.get("id"), away.get("id"), league.get("id")
        if not (hid and aid):
            continue
        misses.append({"fid": int(fid), "hid": int(hid), "aid": int(aid),
                        "lid": int(lid) if lid else 0,
                        "ref": (m.get("referee") if isinstance(m, dict) else None),
                        "ko": (m.get("date") if isinstance(m, dict) else None)})

    # 3) Compute misses in parallel with a bounded semaphore.
    sem = _aio.Semaphore(12)

    async def _one(item):
        async with sem:
            try:
                pred = await predict_all_markets(
                    db, item["fid"], item["lid"], item["hid"], item["aid"],
                    referee=item.get("ref"),
                    kickoff_iso=item.get("ko"),
                )
            except Exception as e:
                logger.warning("[gold-engine-schedule] predict_all_markets fid=%s failed: %s", item["fid"], e)
                return
            try:
                markets = flatten_gold_to_schedule_markets(pred)
            except Exception as e:
                logger.warning("[gold-engine-schedule] flatten fid=%s failed: %s (pred keys: %s)",
                                item["fid"], e, list((pred or {}).keys()))
                return
            cached_by_fid[item["fid"]] = markets
            try:
                await cache_col.update_one(
                    {"fixture_id": item["fid"]},
                    {"$set": {"fixture_id": item["fid"], "markets": markets,
                                "generated_at": now.isoformat(),
                                "engine": "full_market_ensemble_v1"}},
                    upsert=True,
                )
            except Exception as e:
                logger.warning("[gold-engine-schedule] cache_upsert fid=%s: %s", item["fid"], e)

    if misses:
        await _aio.gather(*[_one(x) for x in misses])

    # 4) Apply cached GOLD markets back onto enriched rows.
    for m in enriched:
        fid = m.get("fixture_id")
        if fid is None:
            continue
        gold_markets = cached_by_fid.get(int(fid))
        if gold_markets:
            m["_markets"] = gold_markets
            m["_has_pred"] = True


async def get_day_schedule(db, date_iso: str, engine: str = "standard",
                           *, app_tz: bool = False) -> ScheduleDayDTO:
    """``app_tz=True`` groups fixtures by the app-timezone calendar day (the
    Schedule page's HTTP routes); the default keeps the UTC day that the
    rollover / autopilot callers key on.

    Iter 263 — `engine="gold"` swaps in the GOLD full-market ensemble
    predictions per fixture instead of the standard cached predictions.
    Cached per fixture in `gold_schedule_market_cache` with a 6-hour TTL
    so consecutive schedule loads are fast.
    """
    ts_low, ts_high = _day_bounds(date_iso, app_tz)
    from hidden_picks import refresh as _hp_refresh, is_hidden as _hp_hidden
    await _hp_refresh(db)

    # 1. Fetch all fixtures for the day.
    matches: List[Dict[str, Any]] = []
    cursor = db.matches.find(
        {"timestamp": {"$gte": ts_low, "$lt": ts_high}},
        {
            "_id": 0,
            "id": 1, "fixture_id": 1, "date": 1, "timestamp": 1, "status": 1,
            "league": 1, "home_team": 1, "away_team": 1,
            # Iter 145g — score + minute for live cards.
            "goals_home": 1, "goals_away": 1, "minute": 1, "elapsed": 1,
            "score": 1, "goals": 1,
        },
    ).limit(_MAX_FIXTURES_PER_DAY)
    async for m in cursor:
        matches.append(m)

    # Iter 145ba — Past-date fallback: if `db.matches` was purged (used
    # to retain only today + yesterday before the 90d retention bump),
    # rebuild the per-fixture rows from `db.daily_archive` for that
    # date.  Lets users browse the Schedule for any historical day
    # whose predictions were ever compiled, even if the raw fixture
    # rows are long gone.
    if not matches:
        matches = await _reconstruct_matches_from_archive(db, date_iso)

    if not matches:
        return ScheduleDayDTO(date=date_iso, total_fixtures=0, total_leagues=0, leagues=[])

    # Iter 145v — Enrich live fixtures with the freshest `minute` from
    # `db.live_match_state`.  The base `db.matches.minute` is only
    # refreshed by the 6-hourly fixtures sync and is therefore stale
    # the moment a game actually kicks off — the schedule cards were
    # showing "LIVE · 1H" with no minute as a result.
    fixture_ids_pre = [m.get("fixture_id") for m in matches if m.get("fixture_id") is not None]
    if fixture_ids_pre:
        live_state_by_fid: Dict[int, Dict[str, Any]] = {}
        async for st in db.live_match_state.find(
            {"fixture_id": {"$in": fixture_ids_pre}},
            {"_id": 0, "fixture_id": 1, "minute": 1, "status": 1, "score": 1, "ht_score": 1},
        ):
            fid = st.get("fixture_id")
            if fid is not None:
                live_state_by_fid[fid] = st
        for m in matches:
            st = live_state_by_fid.get(m.get("fixture_id"))
            if not st:
                continue
            mn = st.get("minute")
            if mn is not None:
                m["minute"] = mn
            sc = st.get("score") or {}
            if sc.get("home") is not None and m.get("goals_home") in (None, 0):
                m["goals_home"] = sc["home"]
            if sc.get("away") is not None and m.get("goals_away") in (None, 0):
                m["goals_away"] = sc["away"]
            ht_sc = st.get("ht_score") or {}
            if ht_sc.get("home") is not None:
                m["ht_home"] = ht_sc["home"]
            if ht_sc.get("away") is not None:
                m["ht_away"] = ht_sc["away"]
            stt = st.get("status")
            if stt:
                m["status"] = stt

    # 2. Bulk-fetch predictions for those matches.  Iter 145g — join on
    # `fixture_id` (stable across upserts) instead of `match_id` (the
    # UUID is re-minted on every `upsert_match_from_fixture` call, so
    # older predictions referenced dangling match_id values — same bug
    # we already fixed in `daily_archive.backfill_day_from_predictions`).
    fixture_ids = [m["fixture_id"] for m in matches if m.get("fixture_id") is not None]
    preds_by_fid: Dict[int, List[Dict[str, Any]]] = {}
    if fixture_ids:
        cursor = db.predictions.find(
            {"fixture_id": {"$in": fixture_ids}},
            {"_id": 0, "fixture_id": 1, "markets": 1, "top_predictions": 1, "generated_at": 1},
        ).sort("generated_at", -1)
        async for p in cursor:
            fid = p.get("fixture_id")
            if fid is None or fid in preds_by_fid:
                continue
            # The legacy schema sometimes used `top_predictions`; the new
            # schema uses `markets`.  Coalesce here so callers see one shape.
            markets = p.get("markets") or p.get("top_predictions") or []
            if markets:
                preds_by_fid[fid] = markets

    # Iter 85c — Quantum-primary overlay.  The Schedule payload reads
    # from `db.predictions` (raw classic output) instead of the
    # merged `db.prediction_cache`, so it was showing Classic picks
    # as headlines even after the Iter 85 routing flip.  Overlay
    # here so every fixture card on the schedule matches the same
    # Quantum-primary rules as the dossier/homepage.
    try:
        from quantum_overlay import overlay_quantum_on_markets_map
        preds_by_fid = await overlay_quantum_on_markets_map(db, preds_by_fid)
    except Exception as exc:
        logger.warning("[schedule/day] quantum overlay skipped: %s", exc)

    # 2b. Iter 145g — bulk-fetch settled outcomes for those same
    # fixtures so each market can be tagged with its actual hit/miss.
    # Pending fixtures simply won't have a doc and stay outcome=None.
    results_by_fid: Dict[int, Dict[Tuple[str, str], bool]] = {}
    actual_scores: Dict[int, Dict[str, Any]] = {}
    if fixture_ids:
        cursor = db.prediction_results.find(
            {"fixture_id": {"$in": fixture_ids}},
            {"_id": 0, "fixture_id": 1, "results": 1, "actual_score": 1},
        )
        async for r in cursor:
            fid = r.get("fixture_id")
            if fid is None:
                continue
            lookup: Dict[Tuple[str, str], bool] = {}
            for entry in r.get("results", []) or []:
                key = (
                    str(entry.get("market_type") or ""),
                    str(entry.get("prediction") or ""),
                )
                lookup[key] = entry.get("outcome")
            results_by_fid[fid] = lookup
            if r.get("actual_score"):
                actual_scores[fid] = r["actual_score"]

    # 3. Iter 144 — include EVERY fixture, even those without a
    # prediction yet.  The frontend renders a "Predictions pending"
    # badge for un-predicted matches so the user sees full league
    # coverage instead of a deceptively short list.  The
    # `has_prediction` flag drives the UI branch.
    enriched: List[Dict[str, Any]] = []
    for m in matches:
        mid = m.get("id")
        if not mid:
            continue
        # Iter 145ba — archive-reconstructed rows already carry their
        # markets inline; only fall back to the live db.predictions
        # bulk-fetch for normal `db.matches` rows.
        if m.get("_from_archive"):
            markets = m.get("_markets") or []
        else:
            markets = preds_by_fid.get(m.get("fixture_id")) or []
        enriched.append({**m, "_markets": markets, "_has_pred": bool(markets)})

    # Iter 263 — GOLD engine override.  For every fixture with sufficient
    # metadata, run `predict_all_markets` and replace the standard cached
    # markets with the GOLD ensemble output.  Cached per fixture in
    # `gold_schedule_market_cache` (6h TTL) so hot paths are fast.
    if engine == "gold":
        await _override_with_gold_markets(db, enriched)

    # 4. Group by league_id, preserving league metadata + sorting.
    # Iter 145ba — when league.id is missing (common for archive-
    # reconstructed past days), fall back to a stable name-based key
    # so each league still gets its own group instead of all clumping
    # into id=0 / "Unknown".
    groups: Dict[Any, Dict[str, Any]] = {}
    for m in enriched:
        league = m.get("league") or {}
        lid_raw = league.get("id")
        lname = league.get("name") or "Unknown"
        group_key = lid_raw if lid_raw else f"name:{lname}"
        g = groups.setdefault(group_key, {
            "league_id": lid_raw,
            "league_name": lname,
            "league_country": league.get("country"),
            "league_logo": league.get("logo"),
            "league_flag": league.get("flag"),
            "fixtures": [],
        })
        fid = m.get("fixture_id")
        outcome_lookup = results_by_fid.get(fid, {}) if fid is not None else {}
        actual = actual_scores.get(fid) if fid is not None else None

        # Build market list with outcomes attached.
        market_dtos: List[MarketDTO] = []
        settled = 0
        won = 0
        for mk in (m.get("_markets") or []):
            dto = _market_dto(mk)
            if _hp_hidden(dto.market_type, dto.prediction):
                continue
            key = (dto.market_type, dto.prediction)
            oc = outcome_lookup.get(key)
            dto.outcome = oc
            if oc is True:
                settled += 1
                won += 1
            elif oc is False:
                settled += 1
            market_dtos.append(dto)

        hit_dto = None
        if settled > 0:
            hit_dto = FixtureHitDTO(
                settled=settled, won=won,
                hit_rate=round(won * 100.0 / settled, 1),
            )

        # Build live snapshot.
        live_dto = _build_live_dto(m, actual)

        g["fixtures"].append(FixtureDTO(
            match_id=str(m["id"]),
            fixture_id=fid,
            kickoff_iso=m.get("date"),
            status=m.get("status"),
            home_team=m.get("home_team") or {},
            away_team=m.get("away_team") or {},
            has_prediction=bool(m.get("_has_pred")),
            markets=market_dtos,
            live=live_dto,
            hit=hit_dto,
        ))

    # Sort fixtures within each league by kickoff; sort leagues by name.
    # Iter 275 — Attach Betway-eligible flag per league (used by the
    # Schedule x5 Odds (DC + HT) builder as an early-stage filter).
    try:
        from betway_league_filter import is_league_betway_eligible
    except Exception:
        is_league_betway_eligible = lambda *_a, **_kw: False  # noqa: E731

    leagues_out: List[LeagueGroupDTO] = []
    for lid, g in groups.items():
        g["fixtures"].sort(key=lambda f: f.kickoff_iso or "")
        try:
            g["betway_eligible"] = bool(is_league_betway_eligible(
                g.get("league_name"), g.get("league_country"),
            ))
        except Exception:
            g["betway_eligible"] = False
        leagues_out.append(LeagueGroupDTO(**g))
    leagues_out.sort(key=lambda lg: (lg.league_country or "ZZ", lg.league_name.lower()))

    total_fixtures = sum(len(lg.fixtures) for lg in leagues_out)
    return ScheduleDayDTO(
        date=date_iso,
        total_fixtures=total_fixtures,
        total_leagues=len(leagues_out),
        leagues=leagues_out,
    )


async def get_league_accuracy(db, league_id: int, days: int = 30) -> LeagueAccuracyDTO:
    if days <= 0 or days > 365:
        raise HTTPException(status_code=400, detail="days must be 1..365")
    cutoff = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat()
    pipeline = [
        {"$match": {"league_id": league_id, "settled_at": {"$gte": cutoff}}},
        {"$unwind": "$results"}, {"$match": hidden_row_filter()},
        {"$match": {"results.outcome": {"$in": [True, False]}}},
        {"$group": {
            "_id": "$results.market_type",
            "settled": {"$sum": 1},
            "won": {"$sum": {"$cond": [{"$eq": ["$results.outcome", True]}, 1, 0]}},
        }},
        {"$match": {"settled": {"$gte": 5}}},  # require enough samples
        {"$sort": {"settled": -1}},
    ]
    by_market: List[MarketAccuracyEntry] = []
    league_name: Optional[str] = None
    async for r in db.prediction_results.aggregate(pipeline):
        won = int(r["won"])
        settled = int(r["settled"])
        by_market.append(MarketAccuracyEntry(
            market_type=str(r["_id"] or ""),
            settled=settled,
            won=won,
            hit_rate=round(won * 100.0 / settled, 1) if settled else 0.0,
        ))
    # Best by hit_rate, ties broken by larger sample.
    by_market_sorted = sorted(by_market, key=lambda e: (-e.hit_rate, -e.settled))
    if not league_name:
        # Cheap lookup for display purposes.
        try:
            lg = await db.prediction_results.find_one(
                {"league_id": league_id}, {"_id": 0, "league_name": 1}
            )
            if lg:
                league_name = lg.get("league_name")
        except Exception:
            league_name = None
    return LeagueAccuracyDTO(
        league_id=league_id,
        league_name=league_name,
        days=days,
        total_settled=sum(e.settled for e in by_market),
        best_market=by_market_sorted[0] if by_market_sorted else None,
        by_market=by_market_sorted,
    )


# ---------------------------------------------------------------------------
# Iter 145 — Confidence trend & cold-start league finder service functions
# ---------------------------------------------------------------------------
async def _league_name_lookup(db, league_id: int) -> Optional[str]:
    try:
        lg = await db.prediction_results.find_one(
            {"league_id": league_id}, {"_id": 0, "league_name": 1}
        )
        if lg and lg.get("league_name"):
            return lg["league_name"]
    except Exception:
        pass
    try:
        m = await db.matches.find_one(
            {"league.id": league_id}, {"_id": 0, "league.name": 1}
        )
        if m and m.get("league"):
            return m["league"].get("name")
    except Exception:
        pass
    return None


async def get_league_confidence_trend(db, league_id: int, days: int = 30) -> ConfidenceTrendDTO:
    """Per-day aggregated hit-rate & avg confidence for one league over
    the last `days` days.  Builds a sparkline-ready trend payload.
    """
    if days <= 0 or days > 180:
        raise HTTPException(status_code=400, detail="days must be 1..180")
    cutoff_dt = datetime.now(timezone.utc) - timedelta(days=days)
    cutoff = cutoff_dt.isoformat()

    pipeline = [
        {"$match": {"league_id": league_id, "settled_at": {"$gte": cutoff}}},
        {"$unwind": "$results"}, {"$match": hidden_row_filter()},
        {"$match": {"results.outcome": {"$in": [True, False]}}},
        {"$group": {
            "_id": {"$substr": ["$settled_at", 0, 10]},
            "settled": {"$sum": 1},
            "won": {"$sum": {"$cond": [{"$eq": ["$results.outcome", True]}, 1, 0]}},
            "conf_sum": {"$sum": {"$ifNull": ["$results.confidence", 0]}},
        }},
        {"$sort": {"_id": 1}},
    ]

    points_by_date: Dict[str, TrendPoint] = {}
    total_settled = 0
    total_won = 0
    total_conf = 0.0
    async for r in db.prediction_results.aggregate(pipeline):
        day_iso = str(r.get("_id") or "")
        if not day_iso:
            continue
        settled = int(r["settled"])
        won = int(r["won"])
        conf_sum = float(r.get("conf_sum") or 0.0)
        hit_rate = round(won * 100.0 / settled, 1) if settled else 0.0
        avg_conf = round(conf_sum / settled, 1) if settled else 0.0
        points_by_date[day_iso] = TrendPoint(
            date=day_iso, settled=settled, won=won,
            hit_rate=hit_rate, avg_confidence=avg_conf,
        )
        total_settled += settled
        total_won += won
        total_conf += conf_sum

    # Densify: zero-fill every day in the window so the sparkline has
    # consistent x-axis spacing.
    points: List[TrendPoint] = []
    for i in range(days):
        d = (cutoff_dt + timedelta(days=i)).strftime("%Y-%m-%d")
        if d in points_by_date:
            points.append(points_by_date[d])
        else:
            points.append(TrendPoint(date=d, settled=0, won=0, hit_rate=0.0, avg_confidence=0.0))

    overall_hr = round(total_won * 100.0 / total_settled, 1) if total_settled else 0.0
    overall_ac = round(total_conf / total_settled, 1) if total_settled else 0.0

    return ConfidenceTrendDTO(
        league_id=league_id,
        league_name=await _league_name_lookup(db, league_id),
        days=days,
        total_settled=total_settled,
        overall_hit_rate=overall_hr,
        overall_avg_confidence=overall_ac,
        points=points,
    )


async def get_analytics_trend(db, days: int = 30, limit: int = 12) -> AnalyticsTrendDTO:
    """Top `limit` most-active leagues (by settled count over the
    window) each with their per-day trend.  Drift_pp surfaces leagues
    whose last-7-day hit-rate has drifted vs the full-window baseline —
    flags accuracy regression candidates.
    """
    if days <= 0 or days > 180:
        raise HTTPException(status_code=400, detail="days must be 1..180")
    if limit < 1 or limit > 50:
        raise HTTPException(status_code=400, detail="limit must be 1..50")

    cutoff = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat()

    # Top leagues by settled volume.
    top_leagues_pipeline = [
        {"$match": {"settled_at": {"$gte": cutoff}, "league_id": {"$ne": None}}},
        {"$unwind": "$results"}, {"$match": hidden_row_filter()},
        {"$match": {"results.outcome": {"$in": [True, False]}}},
        {"$group": {
            "_id": "$league_id",
            "league_name": {"$last": "$league_name"},
            "country": {"$last": "$country"},
            "settled": {"$sum": 1},
        }},
        {"$match": {"settled": {"$gte": 10}}},
        {"$sort": {"settled": -1}},
        {"$limit": limit},
    ]
    rows: List[Dict[str, Any]] = []
    async for r in db.prediction_results.aggregate(top_leagues_pipeline):
        rows.append(r)

    out: List[LeagueTrendSummary] = []
    for r in rows:
        lid = r["_id"]
        if lid is None:
            continue
        try:
            trend = await get_league_confidence_trend(db, int(lid), days=days)
        except Exception as exc:
            logger.warning("trend fetch failed for league=%s: %s", lid, exc)
            continue
        # Recent 7d window
        recent_pts = trend.points[-7:] if len(trend.points) >= 7 else trend.points
        recent_settled = sum(p.settled for p in recent_pts)
        recent_won = sum(p.won for p in recent_pts)
        recent_hr = round(recent_won * 100.0 / recent_settled, 1) if recent_settled else 0.0
        drift = round(recent_hr - trend.overall_hit_rate, 1) if recent_settled else 0.0
        out.append(LeagueTrendSummary(
            league_id=int(lid),
            league_name=trend.league_name or r.get("league_name"),
            country=r.get("country"),
            days=days,
            total_settled=trend.total_settled,
            overall_hit_rate=trend.overall_hit_rate,
            recent_hit_rate=recent_hr,
            drift_pp=drift,
            avg_confidence=trend.overall_avg_confidence,
            points=trend.points,
        ))

    return AnalyticsTrendDTO(days=days, leagues=out)


async def get_cold_start_leagues(
    db,
    days: int = 30,
    limit: int = 20,
    *,
    auto_sync: bool = True,
    auto_sync_threshold: float = 2.0,
    auto_sync_cooldown_h: int = 24,
    sync_fixtures_fn=None,
    api_key: Optional[str] = None,
) -> ColdStartLeaguesDTO:
    """Cold-start league finder: high user engagement (schedule clicks)
    vs low settled-prediction coverage.  gap_score = clicks / (settled+1)
    so leagues with strong demand but no ingestion bubble to the top.

    Iter 145b — When `auto_sync=True` and a `sync_fixtures_fn` is
    provided, any league whose gap_score crosses
    `auto_sync_threshold` (default 2.0) gets a fire-and-forget
    `sync_league_fixtures(league_id=X, next=50)` triggered, provided
    the per-league cooldown (default 24h) has elapsed.  The sync
    timestamp + result are persisted to `db.cold_start_sync_log` so
    repeated polls don't re-fire the same league.
    """
    if days <= 0 or days > 90:
        raise HTTPException(status_code=400, detail="days must be 1..90")
    if limit < 1 or limit > 100:
        raise HTTPException(status_code=400, detail="limit must be 1..100")

    cutoff = datetime.now(timezone.utc) - timedelta(days=days)

    # 1. Clicks aggregated per league.
    clicks_pipeline = [
        {"$match": {"created_at": {"$gte": cutoff}, "league_id": {"$ne": None}}},
        {"$group": {
            "_id": "$league_id",
            "clicks": {"$sum": 1},
            "unique_matches": {"$addToSet": "$match_id"},
        }},
        {"$project": {
            "clicks": 1,
            "unique_match_clicks": {"$size": "$unique_matches"},
        }},
        {"$sort": {"clicks": -1}},
    ]
    clicks_rows: Dict[int, Dict[str, Any]] = {}
    total_clicks = 0
    async for r in db.schedule_clicks.aggregate(clicks_pipeline):
        lid = r.get("_id")
        if lid is None:
            continue
        clicks_rows[int(lid)] = {
            "clicks": int(r.get("clicks") or 0),
            "unique_match_clicks": int(r.get("unique_match_clicks") or 0),
        }
        total_clicks += int(r.get("clicks") or 0)

    if not clicks_rows:
        return ColdStartLeaguesDTO(
            days=days, total_clicks=0, total_leagues=0,
            auto_sync_threshold=auto_sync_threshold, leagues=[],
        )

    # 2. Settled-prediction count per league (same window).
    cutoff_iso = cutoff.isoformat()
    settled_pipeline = [
        {"$match": {
            "settled_at": {"$gte": cutoff_iso},
            "league_id": {"$in": list(clicks_rows.keys())},
        }},
        {"$unwind": "$results"}, {"$match": hidden_row_filter()},
        {"$match": {"results.outcome": {"$in": [True, False]}}},
        {"$group": {
            "_id": "$league_id",
            "settled": {"$sum": 1},
            "league_name": {"$last": "$league_name"},
            "country": {"$last": "$country"},
        }},
    ]
    settled_by_league: Dict[int, Dict[str, Any]] = {}
    async for r in db.prediction_results.aggregate(settled_pipeline):
        lid = r.get("_id")
        if lid is None:
            continue
        settled_by_league[int(lid)] = {
            "settled": int(r.get("settled") or 0),
            "league_name": r.get("league_name"),
            "country": r.get("country"),
        }

    # 3. Pull existing sync-log so we know cooldown state per league.
    sync_log_by_league: Dict[int, Dict[str, Any]] = {}
    try:
        async for r in db.cold_start_sync_log.find(
            {"league_id": {"$in": list(clicks_rows.keys())}},
            {"_id": 0},
        ):
            lid = r.get("league_id")
            if lid is not None:
                sync_log_by_league[int(lid)] = r
    except Exception as exc:
        logger.warning("cold_start_sync_log read failed: %s", exc)

    # 4. Compose entries + gap score, fire auto-syncs.
    entries: List[ColdStartLeagueEntry] = []
    now = datetime.now(timezone.utc)
    auto_fired = 0
    for lid, click_info in clicks_rows.items():
        srow = settled_by_league.get(lid, {})
        settled = int(srow.get("settled") or 0)
        clicks = click_info["clicks"]
        gap_score = round(clicks / (settled + 1), 2)
        name = srow.get("league_name") or await _league_name_lookup(db, lid)

        log = sync_log_by_league.get(lid) or {}
        last_synced_at = log.get("last_synced_at")
        last_result = log.get("last_result")
        fired = False

        # Auto-sync gate: gap_score crossed AND cooldown elapsed AND
        # we have an api_key + sync function to call.
        if (
            auto_sync
            and gap_score >= auto_sync_threshold
            and sync_fixtures_fn is not None
            and api_key
        ):
            cooldown_ok = True
            if last_synced_at:
                try:
                    last_dt = datetime.fromisoformat(last_synced_at)
                    if last_dt.tzinfo is None:
                        last_dt = last_dt.replace(tzinfo=timezone.utc)
                    delta_h = (now - last_dt).total_seconds() / 3600.0
                    if delta_h < auto_sync_cooldown_h:
                        cooldown_ok = False
                except Exception:
                    pass
            if cooldown_ok:
                import asyncio as _asyncio

                async def _do_sync(_lid=lid, _name=name):
                    try:
                        res = await sync_fixtures_fn(db, api_key, _lid, 50)
                        # Persist the run.
                        await db.cold_start_sync_log.update_one(
                            {"league_id": _lid},
                            {"$set": {
                                "league_id": _lid,
                                "league_name": _name,
                                "last_synced_at": datetime.now(timezone.utc).isoformat(),
                                "last_result": res,
                                "auto_fired": True,
                            }},
                            upsert=True,
                        )
                        logger.info(
                            "[cold-start auto-sync] league=%s (%s) → %s",
                            _lid, _name, res,
                        )
                    except Exception as exc:
                        logger.warning("[cold-start auto-sync] failed for %s: %s", _lid, exc)

                _asyncio.create_task(_do_sync())
                fired = True
                auto_fired += 1
                # Optimistically reflect the fired state for the caller.
                last_synced_at = now.isoformat()

        entries.append(ColdStartLeagueEntry(
            league_id=lid,
            league_name=name,
            country=srow.get("country"),
            clicks=clicks,
            unique_match_clicks=click_info["unique_match_clicks"],
            settled_markets=settled,
            gap_score=gap_score,
            last_synced_at=last_synced_at,
            last_sync_result=last_result if not fired else None,
            auto_sync_fired=fired,
        ))

    # Highest gap first; require at least some real clicks so empty
    # tail isn't all showing up.
    entries.sort(key=lambda e: (-e.gap_score, -e.clicks))
    entries = entries[:limit]

    return ColdStartLeaguesDTO(
        days=days,
        total_clicks=total_clicks,
        total_leagues=len(clicks_rows),
        auto_sync_threshold=auto_sync_threshold,
        auto_sync_fired_count=auto_fired,
        leagues=entries,
    )


async def manual_sync_cold_start_league(
    db,
    league_id: int,
    *,
    sync_fixtures_fn,
    api_key: Optional[str],
    cooldown_h: int = 6,
) -> ColdStartSyncDTO:
    """Iter 145b — Admin-fired one-shot sync for a single league.
    Honours a shorter 6h cooldown (vs 24h auto-fire) so admins can
    re-trigger more aggressively than the background loop.
    """
    if not api_key:
        return ColdStartSyncDTO(
            league_id=league_id, triggered=False,
            reason="API key not configured",
        )

    log = await db.cold_start_sync_log.find_one(
        {"league_id": league_id}, {"_id": 0},
    )
    now = datetime.now(timezone.utc)
    if log and log.get("last_synced_at"):
        try:
            last_dt = datetime.fromisoformat(log["last_synced_at"])
            if last_dt.tzinfo is None:
                last_dt = last_dt.replace(tzinfo=timezone.utc)
            delta_h = (now - last_dt).total_seconds() / 3600.0
            if delta_h < cooldown_h:
                return ColdStartSyncDTO(
                    league_id=league_id, triggered=False,
                    reason=f"Cooldown active ({cooldown_h}h)",
                    cooldown_remaining_h=round(cooldown_h - delta_h, 1),
                )
        except Exception:
            pass

    res = await sync_fixtures_fn(db, api_key, league_id, 50)
    await db.cold_start_sync_log.update_one(
        {"league_id": league_id},
        {"$set": {
            "league_id": league_id,
            "last_synced_at": datetime.now(timezone.utc).isoformat(),
            "last_result": res,
            "auto_fired": False,
        }},
        upsert=True,
    )
    return ColdStartSyncDTO(league_id=league_id, triggered=True, result=res)


async def record_click(db, body: ClickInput, user_id: Optional[str], session_id: Optional[str]) -> Dict[str, Any]:
    if not body.match_id:
        raise HTTPException(status_code=400, detail="match_id required")
    now = datetime.now(timezone.utc)
    doc = {
        "match_id": body.match_id,
        "league_id": body.league_id,
        "user_id": user_id,
        "session_id": session_id,
        "created_at": now,
    }
    try:
        await db.schedule_clicks.insert_one(doc)
    except Exception as exc:
        logger.warning("schedule click insert failed: %s", exc)
    return {"ok": True}


# ---------------------------------------------------------------------------
# Router
# ---------------------------------------------------------------------------
def build_schedule_router(
    db,
    get_optional_user,
    get_admin_user=None,
    *,
    sync_league_fixtures_fn=None,
    api_key: Optional[str] = None,
):
    router = APIRouter()

    @router.get("/schedule/config")
    async def schedule_config():
        """App timezone + today/tomorrow in it, for the Schedule page's day strip."""
        from app_time import app_timezone_name, app_today_iso
        from datetime import date as _d
        today = app_today_iso()
        tomorrow = (_d.fromisoformat(today) + timedelta(days=1)).isoformat()
        return {"timezone": app_timezone_name(), "today": today, "tomorrow": tomorrow}

    @router.get("/schedule/day", response_model=ScheduleDayDTO)
    async def schedule_day(
        date: str = Query(..., description="YYYY-MM-DD (app timezone)"),
        engine: str = Query("standard", regex="^(standard|gold)$",
                             description="'standard' (default) or 'gold' — GOLD ensemble"),
    ):
        # Iter 145bb — Wrap the service call so a transient DB blip
        # surfaces as a clean 503 with an explanatory message instead
        # of a generic 500 / blank page on the frontend.
        try:
            return await get_day_schedule(db, date, engine=engine, app_tz=True)
        except HTTPException:
            raise
        except Exception as exc:
            logger.exception("[/api/schedule/day] %s failed: %s", date, exc)
            raise HTTPException(
                status_code=503,
                detail=(
                    "We couldn't load the schedule for that date right now. "
                    "Please retry in a moment — if it persists, our team has "
                    "been alerted."
                ),
            )

    # Iter 63 — Top 20 Elite selector.  Historical-market-driven,
    # tier-based, willing to return fewer than 20 when the corpus
    # doesn't support more.
    @router.get("/schedule/top20-elite")
    async def schedule_top20_elite(
        date: str = Query(..., description="YYYY-MM-DD (app timezone)"),
        engine: str = Query("standard", regex="^(standard|gold)$"),
    ):
        try:
            payload = await get_day_schedule(db, date, engine=engine, app_tz=True)
        except HTTPException:
            raise
        except Exception as exc:
            logger.exception("[/api/schedule/top20-elite] %s failed: %s", date, exc)
            raise HTTPException(status_code=503, detail="Elite selection unavailable — retry in a moment.")

        # Convert Pydantic DTO → dict for the pure-function selector.
        if hasattr(payload, "model_dump"):
            payload_dict = payload.model_dump()
        else:
            payload_dict = payload

        from top20_elite import select_top20_elite
        return await select_top20_elite(db, payload_dict)

    @router.get("/schedule/top20-elite/settings")
    async def schedule_top20_elite_get_settings():
        from top20_elite import get_settings
        return await get_settings(db)

    @router.post("/schedule/top20-elite/settings")
    async def schedule_top20_elite_update_settings(body: dict):
        from top20_elite import update_settings
        return await update_settings(
            db,
            betway_league_filter_enabled=bool(body.get("betway_league_filter_enabled", True)),
        )

    # Iter 79 — Weekly TOP 20 MASTER PICKS.  Approved-leagues gate +
    # week window (Mon → Sun) + tier-A/B floor + per-league cap.
    # Same Elite scoring engine underneath so every hardening rule
    # (Iter 66/72/73/75/77) applies uniformly.
    @router.get("/schedule/top20-master")
    async def schedule_top20_master(
        week_start: str = Query(None, description="YYYY-MM-DD (Monday, UTC). Defaults to current week."),
    ):
        try:
            from top20_master import select_top20_master
            return await select_top20_master(db, week_start)
        except HTTPException:
            raise
        except Exception as exc:
            logger.exception("[/api/schedule/top20-master] %s failed: %s", week_start, exc)
            raise HTTPException(status_code=503, detail="Master selection unavailable — retry in a moment.")

    # Iter 69 — x5 Elite selector.  Same Elite scoring engine restricted
    # to Double Chance + HT BTTS + HT O/U 0.5, targeting a cumulative
    # implied-odds product ≥ 5.0x.
    @router.get("/schedule/x5-elite")
    async def schedule_x5_elite(
        date: str = Query(..., description="YYYY-MM-DD (app timezone)"),
        engine: str = Query("standard", regex="^(standard|gold)$"),
    ):
        try:
            payload = await get_day_schedule(db, date, engine=engine, app_tz=True)
        except HTTPException:
            raise
        except Exception as exc:
            logger.exception("[/api/schedule/x5-elite] %s failed: %s", date, exc)
            raise HTTPException(status_code=503, detail="x5 Elite selection unavailable — retry in a moment.")

        if hasattr(payload, "model_dump"):
            payload_dict = payload.model_dump()
        else:
            payload_dict = payload

        from x5_elite import select_x5_elite
        return await select_x5_elite(db, payload_dict)

    # Iter 145l — SSE live-tick stream.  Pushes a compact live-only
    # delta payload every 15s so the SchedulePage can update score +
    # minute + outcome stripes without re-fetching the full
    # /schedule/day payload (which can be 100KB+ on busy days).
    @router.get("/schedule/live-stream")
    async def schedule_live_stream(
        date: str = Query(..., description="YYYY-MM-DD (app timezone)"),
        interval: int = Query(15, ge=5, le=60, description="emit cadence in seconds"),
        max_seconds: int = Query(1800, ge=30, le=3600, description="hard timeout for the stream"),
    ):
        async def _gen() -> AsyncIterator[bytes]:
            # Immediate snapshot on connect so the client doesn't wait
            # an interval for the first paint.
            elapsed = 0
            yield b"retry: 5000\n\n"  # tell EventSource to retry every 5s on disconnect
            while elapsed < max_seconds:
                try:
                    snapshot = await _build_live_snapshot(db, date, app_tz=True)
                except Exception as exc:
                    logger.warning("[live-stream] snapshot failed: %s", exc)
                    snapshot = {"error": "snapshot_failed"}
                payload = json.dumps(snapshot)
                yield f"event: tick\ndata: {payload}\n\n".encode("utf-8")
                # If the day has 0 live fixtures, stop streaming after
                # 2 minutes — no point holding the connection open.
                if snapshot.get("live_count", 0) == 0 and elapsed >= 120:
                    yield b"event: idle\ndata: {\"reason\":\"no_live_fixtures\"}\n\n"
                    return
                await asyncio.sleep(interval)
                elapsed += interval
            yield b"event: timeout\ndata: {}\n\n"

        return StreamingResponse(
            _gen(),
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-cache, no-transform",
                "X-Accel-Buffering": "no",  # disable nginx/ingress buffering
                "Connection": "keep-alive",
            },
        )

    @router.get("/schedule/league-accuracy", response_model=LeagueAccuracyDTO)
    async def schedule_league_accuracy(
        league_id: int = Query(..., ge=1),
        days: int = Query(30, ge=1, le=365),
    ):
        return await get_league_accuracy(db, league_id, days)

    # Iter 145 — confidence trend (per-league, per-day).
    @router.get(
        "/schedule/league/{league_id}/confidence-trend",
        response_model=ConfidenceTrendDTO,
    )
    async def schedule_league_confidence_trend(
        league_id: int,
        days: int = Query(30, ge=1, le=180),
    ):
        return await get_league_confidence_trend(db, league_id, days)

    # Iter 145 — analytics page (top-N leagues with drift detection).
    @router.get("/analytics/confidence-trend", response_model=AnalyticsTrendDTO)
    async def analytics_confidence_trend(
        days: int = Query(30, ge=1, le=180),
        limit: int = Query(12, ge=1, le=50),
    ):
        return await get_analytics_trend(db, days=days, limit=limit)

    from fastapi import Depends

    @router.post("/schedule/click")
    async def schedule_click(
        body: ClickInput = Body(...),
        user=Depends(get_optional_user),
    ):
        # Anonymous OK — get_optional_user returns None if unauthenticated.
        return await record_click(
            db,
            body,
            user_id=(user.get("id") if user else None),
            session_id=None,
        )

    # Iter 145 — Cold-start league finder (admin only).
    if get_admin_user is not None:
        @router.get(
            "/admin/cold-start-leagues",
            response_model=ColdStartLeaguesDTO,
        )
        async def admin_cold_start_leagues(
            days: int = Query(30, ge=1, le=90),
            limit: int = Query(20, ge=1, le=100),
            auto_sync: bool = Query(
                True,
                description="Fire sync_league_fixtures for any league whose gap_score crosses the threshold (default 2.0) when the 24h cooldown has elapsed.",
            ),
            threshold: float = Query(2.0, ge=0.5, le=20.0),
            admin=Depends(get_admin_user),
        ):
            return await get_cold_start_leagues(
                db,
                days=days,
                limit=limit,
                auto_sync=auto_sync,
                auto_sync_threshold=threshold,
                sync_fixtures_fn=sync_league_fixtures_fn,
                api_key=api_key,
            )

        # Iter 145b — manual one-shot trigger.
        @router.post(
            "/admin/cold-start-leagues/{league_id}/sync",
            response_model=ColdStartSyncDTO,
        )
        async def admin_cold_start_sync(
            league_id: int,
            admin=Depends(get_admin_user),
        ):
            if sync_league_fixtures_fn is None:
                raise HTTPException(
                    status_code=503,
                    detail="sync_league_fixtures function not wired",
                )
            return await manual_sync_cold_start_league(
                db,
                league_id,
                sync_fixtures_fn=sync_league_fixtures_fn,
                api_key=api_key,
            )

    return router
