"""
Iter 200 — Routes for the AI Live Next-Goal Prediction Engine.

Endpoints (all gated by `/api` prefix):

* ``GET /live/next-goal/matches``               — list every live match
                                                   with a compact next-goal
                                                   prediction card.
* ``GET /live/next-goal/{fixture_id}``          — full prediction payload
                                                   for one fixture (probs,
                                                   confidence, recommendation,
                                                   dominance, etc.).
* ``GET /live/next-goal/{fixture_id}/timeline`` — chronological snapshots
                                                   (momentum, pressure,
                                                   probabilities) for the
                                                   in-page graphs.
* ``GET /live/next-goal/alerts``                — pending high-probability
                                                   live alerts (prob ≥ 70%).
* ``POST /admin/live/next-goal/poll-now``       — manually fire the
                                                   background poller
                                                   (admin only).

Background poller refreshes live data every 15 s when *any* probability
≥ 70 %, otherwise every 30 s (adaptive cadence, per user choice "3d").
Snapshots are written to ``live_next_goal_snapshots`` for future ML
training.
"""
from __future__ import annotations

import asyncio
import logging
import os
import time
from datetime import datetime, timezone, timedelta
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, Depends, HTTPException

from live_next_goal_engine import MatchSnapshot, predict

logger = logging.getLogger(__name__)


SNAPSHOTS_COL = "live_next_goal_snapshots"
ALERTS_COL = "live_next_goal_alerts"
LAST_PRED_COL = "live_next_goal_last"
LIVE_BOARD_COL = "live_board_cache"
ALERT_THRESHOLD = 70.0
ADAPTIVE_FAST_SEC = 15
ADAPTIVE_SLOW_SEC = 30
SNAPSHOT_TTL_HOURS = 6
LIVE_STATUSES = {"1H", "HT", "2H", "ET", "BT", "P", "LIVE", "INT"}


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _board_row(fx: Dict[str, Any]) -> Dict[str, Any]:
    """Compact live-board row from a raw API-Sports live fixture object."""
    fixture = fx.get("fixture") or {}
    st = fixture.get("status") or {}
    league = fx.get("league") or {}
    teams = fx.get("teams") or {}
    goals = fx.get("goals") or {}
    return {
        "fixture_id": fixture.get("id"),
        "status": st.get("short") or "NS",
        "minute": st.get("elapsed") or 0,
        "minute_extra": st.get("extra"),
        "league_id": league.get("id"),
        "league_name": league.get("name"),
        "country": league.get("country"),
        "league_flag": league.get("flag"),
        "home_team": ((teams.get("home")) or {}).get("name"),
        "away_team": ((teams.get("away")) or {}).get("name"),
        "score_home": goals.get("home"),
        "score_away": goals.get("away"),
    }


def _light_next_goal(r: Dict[str, Any], prior_row: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """Iter 275 — light in-play next-goal estimate for fixtures without live
    stat coverage.  Score/minute Poisson window + pre-match GOLD Next-Goal
    prior + trailing-team push.  No API calls."""
    import math
    minute = int(r.get("minute") or 0)
    gh = int(r.get("score_home") or 0)
    ga = int(r.get("score_away") or 0)
    remaining = max(0, 96 - minute)
    window = min(15, max(5, remaining))
    rate = 2.65 / 90.0
    if minute >= 70:
        rate *= 1.25  # late-game goal intensity
    p_none = math.exp(-rate * window)

    share = 0.55  # home baseline scoring share
    if prior_row:
        conf = float(prior_row.get("confidence") or 0)
        pred = (prior_row.get("prediction") or "").lower()
        delta = max(0.0, min(0.15, (conf - 45.0) / 200.0))
        if "home" in pred:
            share = 0.53 + delta
        elif "away" in pred:
            share = 0.47 - delta
    if minute >= 55:  # trailing team pushes
        if gh < ga:
            share = min(0.72, share + 0.06)
        elif ga < gh:
            share = max(0.28, share - 0.06)

    home_pct = round((1 - p_none) * share * 100, 1)
    away_pct = round((1 - p_none) * (1 - share) * 100, 1)
    none_pct = round(p_none * 100, 1)
    if none_pct >= max(home_pct, away_pct):
        pick = {"label": "No goal (next 15 min)", "side": "none", "probability": none_pct}
    elif home_pct >= away_pct:
        pick = {"label": f"{r.get('home_team')} next goal", "side": "home", "probability": home_pct}
    else:
        pick = {"label": f"{r.get('away_team')} next goal", "side": "away", "probability": away_pct}
    return {
        "probabilities": {
            "home_next_goal_pct": home_pct,
            "away_next_goal_pct": away_pct,
            "no_goal_15min_pct": none_pct,
        },
        "primary_pick": pick,
        "confidence_grade": "C",
        "risk": "Medium" if pick["probability"] >= 50 else "High",
        "model": "light_v1",
    }


def _normalise_team_stats(raw: Dict[str, Any]) -> Dict[str, Any]:
    """Map API-Sports keys → engine keys (defensive lookups)."""
    def g(*keys, default=0):
        for k in keys:
            if k in raw and raw[k] is not None:
                return raw[k]
        return default

    return {
        "dangerous_attacks":  g("dangerous_attacks", default=0),
        "attacks":            g("attacks", default=0),
        "shots_on_target":    g("shots_on_goal", "shots_on_target", default=0),
        "shots_off_target":   g("shots_off_goal", "shots_off_target", default=0),
        "blocked_shots":      g("blocked_shots", default=0),
        "total_shots":        g("total_shots", default=0),
        "big_chances":        g("big_chances", default=0),
        "xg":                 float(g("expected_goals", "xg", default=0) or 0),
        "xg_recent":          0.0,                       # populated from history below
        "possession":         g("ball_possession", "possession", default=0),
        "passing_accuracy":   g("passes_%", "passing_accuracy", default=80),
        "corners":            g("corner_kicks", "corners", default=0),
        "free_kicks_attacking": g("free_kicks", default=0),
        "red_cards":          g("red_cards", default=0),
        "yellow_cards":       g("yellow_cards", default=0),
        "attacking_subs":     g("attacking_subs", default=0),
        "defensive_subs":     g("defensive_subs", default=0),
        "formation_changes":  g("formation_changes", default=0),
        "recent_form":        g("recent_form", default=50),
        "goals_scored_last10":   g("goals_scored_last10", default=0),
        "goals_conceded_last10": g("goals_conceded_last10", default=0),
        "h2h_scoring_rate":   g("h2h_scoring_rate", default=0.5),
    }


async def _build_snapshot(db, api_key: str, fx: Dict[str, Any]) -> Optional[MatchSnapshot]:
    """Convert one API-Sports live fixture object into a MatchSnapshot."""
    try:
        # Defer the heavy halftime_lmi import so test environments without
        # `requests` configured still load this module.
        from halftime_lmi import _fetch_fixture_statistics

        fx_id = fx["fixture"]["id"]
        status = (fx["fixture"]["status"] or {}).get("short") or "NS"
        minute = (fx["fixture"]["status"] or {}).get("elapsed") or 0
        # Iter 244 — referee-added stoppage minutes (45+x, 90+x).
        minute_extra = (fx["fixture"]["status"] or {}).get("extra")
        home_team = fx["teams"]["home"]
        away_team = fx["teams"]["away"]
        home_g = (fx.get("goals") or {}).get("home", 0) or 0
        away_g = (fx.get("goals") or {}).get("away", 0) or 0
        # Half-time score from API-Sports (populated from minute 45 onwards).
        ht_block = (fx.get("score") or {}).get("halftime") or {}
        try:
            ht_score = (
                {"home": int(ht_block["home"]), "away": int(ht_block["away"])}
                if ht_block.get("home") is not None and ht_block.get("away") is not None
                else None
            )
        except (TypeError, ValueError):
            ht_score = None

        # Iter 204h — Always fetch from BOTH data sources in parallel and
        # merge the per-key signals so we never miss a value that one
        # provider tracks but the other doesn't (e.g. API-Sports often
        # reports dangerous-attacks counts that BetsAPI lacks, while
        # BetsAPI gives us better SOT/xG coverage in lower tiers).
        async def _fetch_apisports():
            return await asyncio.to_thread(_fetch_fixture_statistics, api_key, fx_id)

        async def _fetch_betsapi():
            try:
                from betsapi_live_stats import fetch_live_stats_with_meta
                return await asyncio.to_thread(
                    fetch_live_stats_with_meta, home_team["name"], away_team["name"]
                )
            except Exception as _e:
                logger.debug(f"BetsAPI fetch errored for {fx_id}: {_e}")
                return None

        as_stats, bets_meta = await asyncio.gather(
            _fetch_apisports(), _fetch_betsapi(),
        )
        as_stats = as_stats or {}
        bets_stats: Dict[Any, Dict[str, Any]] = {}
        if bets_meta:
            b = bets_meta.get("stats") or {}
            # BetsAPI returns {0: home, 1: away} — remap onto API-Sports
            # team IDs so downstream merge can iterate by team id.
            bets_stats = {
                home_team["id"]: b.get(0, {}) or {},
                away_team["id"]: b.get(1, {}) or {},
            }

        # Merge per-team, per-key: take the richer (max) numeric value
        # from either provider so a 0 in one doesn't shadow a real value
        # in the other.  Non-numeric / unknown keys fall through unchanged.
        def _merge_per_side(a: Dict[str, Any], b: Dict[str, Any]) -> Dict[str, Any]:
            merged: Dict[str, Any] = dict(a or {})
            for k, v in (b or {}).items():
                if k not in merged or merged[k] in (None, 0, 0.0, "", "0"):
                    merged[k] = v
                    continue
                try:
                    fa = float(merged[k]) if merged[k] is not None else 0.0
                    fb = float(v) if v is not None else 0.0
                except (TypeError, ValueError):
                    continue  # non-numeric — keep the API-Sports value
                if fb > fa:
                    merged[k] = v
            return merged

        stats: Dict[Any, Dict[str, Any]] = {}
        if as_stats or bets_stats:
            stats[home_team["id"]] = _merge_per_side(
                as_stats.get(home_team["id"], {}),
                bets_stats.get(home_team["id"], {}),
            )
            stats[away_team["id"]] = _merge_per_side(
                as_stats.get(away_team["id"], {}),
                bets_stats.get(away_team["id"], {}),
            )

        # Promote BetsAPI HT score when API-Sports didn't supply one.
        if ht_score is None and bets_meta and bets_meta.get("ht_score") is not None:
            ht_score = bets_meta["ht_score"]

        # Tag the dominant source for the UI badge.  When both providers
        # contributed real signals we show "api_sports+betsapi".
        as_has_signal = any(any(v for v in (s or {}).values()) for s in as_stats.values())
        bets_has_signal = any(any(v for v in (s or {}).values()) for s in bets_stats.values())
        if as_has_signal and bets_has_signal:
            bets_source_tag = "api_sports+betsapi"
        elif bets_has_signal:
            bets_source_tag = "betsapi"
        else:
            bets_source_tag = "api_sports"

        # Iter 205b — Finnish fixtures are always surfaced; never drop them
        # for missing live stats (lower-tier Finnish leagues often ship
        # very sparse provider data, but the user still wants the card).
        try:
            from gold_finland_engine import is_finland_fixture as _is_fin
            _is_finland = _is_fin(fx)
        except Exception:
            _is_finland = False

        if not stats:
            if _is_finland:
                # Seed empty per-side blocks so downstream code keeps
                # working — the engine handles missing signals gracefully.
                stats[home_team["id"]] = {}
                stats[away_team["id"]] = {}
            else:
                logger.debug(
                    f"Live next-goal: skipping fixture {fx_id} ({home_team['name']} vs "
                    f"{away_team['name']}, {fx['league']['name']}) — neither API-Sports "
                    f"nor BetsAPI has live stats."
                )
                return None

        home_stats = _normalise_team_stats(stats.get(home_team["id"], {}) or {})
        away_stats = _normalise_team_stats(stats.get(away_team["id"], {}) or {})

        # Second guard: even if `stats` is non-empty, the league may only
        # ship a few keys (e.g. just possession) — verify we have at least
        # one real attacking signal before producing a prediction.
        def _signal_sum(s):
            return (
                float(s.get("dangerous_attacks") or 0)
                + float(s.get("shots_on_target") or 0)
                + float(s.get("total_shots") or 0)
                + float(s.get("attacks") or 0)
                + float(s.get("corners") or 0)
                + float(s.get("xg") or 0)
            )
        # At HT the API-Sports stats endpoint sometimes returns sparse
        # totals (the break "freezes" the counters); honour the H1 totals
        # we DO have rather than dropping the fixture.  Finnish fixtures
        # are NEVER dropped here — the user wants every Finland match
        # surfaced regardless of provider stat coverage.
        _is_ht = (status or "").upper() == "HT"
        if _is_finland or _is_ht:
            signal_floor = 0.0
        else:
            signal_floor = 1.0
        if _signal_sum(home_stats) + _signal_sum(away_stats) < signal_floor:
            logger.debug(
                f"Live next-goal: skipping fixture {fx_id} ({home_team['name']} vs "
                f"{away_team['name']}) — stats payload empty of attacking signals."
            )
            return None

        # Count red cards from events (the statistics endpoint often omits them).
        for ev in (fx.get("events") or []):
            if (ev.get("type") or "").lower() != "card":
                continue
            detail = (ev.get("detail") or "").lower()
            if "red" not in detail and "second yellow" not in detail:
                continue
            tid = (ev.get("team") or {}).get("id")
            if tid == home_team["id"]:
                home_stats["red_cards"] = int(home_stats.get("red_cards", 0)) + 1
            elif tid == away_team["id"]:
                away_stats["red_cards"] = int(away_stats.get("red_cards", 0)) + 1

        # Hydrate recent xG from the rolling snapshot history if available.
        cutoff = _now() - timedelta(minutes=15)
        old_snap = await db[SNAPSHOTS_COL].find_one(
            {"fixture_id": fx_id, "captured_at": {"$lte": cutoff}},
            sort=[("captured_at", -1)],
        )
        if old_snap:
            old_home_xg = float(old_snap.get("home", {}).get("xg", 0) or 0)
            old_away_xg = float(old_snap.get("away", {}).get("xg", 0) or 0)
            home_stats["xg_recent"] = max(0.0, home_stats["xg"] - old_home_xg)
            away_stats["xg_recent"] = max(0.0, away_stats["xg"] - old_away_xg)

        # Hydrate form from team_statistics if it's cached.
        try:
            form = await db.team_form.find_one({"team_id": home_team["id"]}, {"_id": 0})
            if form:
                home_stats["recent_form"] = float(form.get("form_score", 50))
                home_stats["goals_scored_last10"] = float(form.get("goals_scored_last10", 0))
                home_stats["goals_conceded_last10"] = float(form.get("goals_conceded_last10", 0))
            form2 = await db.team_form.find_one({"team_id": away_team["id"]}, {"_id": 0})
            if form2:
                away_stats["recent_form"] = float(form2.get("form_score", 50))
                away_stats["goals_scored_last10"] = float(form2.get("goals_scored_last10", 0))
                away_stats["goals_conceded_last10"] = float(form2.get("goals_conceded_last10", 0))
        except Exception:
            pass

        # Hydrate league position from a cached standings collection.
        try:
            league_id = (fx.get("league") or {}).get("id")
            if league_id:
                std_h = await db.league_standings.find_one(
                    {"league_id": league_id, "team_id": home_team["id"]}, {"_id": 0})
                if std_h and std_h.get("rank"):
                    home_stats["league_position"] = int(std_h["rank"])
                std_a = await db.league_standings.find_one(
                    {"league_id": league_id, "team_id": away_team["id"]}, {"_id": 0})
                if std_a and std_a.get("rank"):
                    away_stats["league_position"] = int(std_a["rank"])
        except Exception:
            pass

        # Hydrate H2H scoring share from a cached H2H collection.
        try:
            h2h = await db.head_to_head.find_one(
                {
                    "$or": [
                        {"home_team_id": home_team["id"], "away_team_id": away_team["id"]},
                        {"home_team_id": away_team["id"], "away_team_id": home_team["id"]},
                    ]
                },
                {"_id": 0},
            )
            if h2h:
                # Direct scoring share if precomputed, else derive from
                # goals_for / (goals_for + goals_against) over the H2H sample.
                if "home_scoring_share" in h2h:
                    home_stats["h2h_scoring_rate"] = float(h2h["home_scoring_share"])
                    away_stats["h2h_scoring_rate"] = 1 - float(h2h["home_scoring_share"])
                elif h2h.get("home_goals") is not None and h2h.get("away_goals") is not None:
                    total = float(h2h["home_goals"]) + float(h2h["away_goals"])
                    if total > 0:
                        if h2h.get("home_team_id") == home_team["id"]:
                            home_stats["h2h_scoring_rate"] = float(h2h["home_goals"]) / total
                            away_stats["h2h_scoring_rate"] = float(h2h["away_goals"]) / total
                        else:
                            # h2h doc keyed with teams reversed
                            home_stats["h2h_scoring_rate"] = float(h2h["away_goals"]) / total
                            away_stats["h2h_scoring_rate"] = float(h2h["home_goals"]) / total
        except Exception:
            pass

        # Iter 205e — Pre-match priors (venue-aware form + H2H scoring
        # share + recent-form score).  Finland-only to protect the
        # API-Sports quota — these stats endpoints are heavy.
        try:
            if _is_finland:
                from gold_finland_priors import load_priors
                priors = await asyncio.to_thread(
                    load_priors,
                    api_key=api_key,
                    home_team_id=home_team.get("id"),
                    away_team_id=away_team.get("id"),
                    league_id=(fx.get("league") or {}).get("id"),
                    season=(fx.get("league") or {}).get("season") or 2025,
                )
                for k, v in (priors.get("home") or {}).items():
                    home_stats[k] = v
                for k, v in (priors.get("away") or {}).items():
                    away_stats[k] = v
        except Exception as _e:
            logger.debug(f"Gold Finland priors load failed: {_e}")

        snap = MatchSnapshot(
            fixture_id=fx_id,
            minute=int(minute),
            minute_extra=int(minute_extra) if isinstance(minute_extra, (int, float)) else None,
            status=status,
            home_team=home_team["name"],
            away_team=away_team["name"],
            score_home=int(home_g),
            score_away=int(away_g),
            home=home_stats,
            away=away_stats,
        )
        # Tag the data source so the UI can label it
        # (api_sports / betsapi / api_sports+betsapi).
        snap.data_source = bets_source_tag  # type: ignore[attr-defined]
        # Stash the half-time score (may be None until the match reaches 45').
        snap.ht_score = ht_score  # type: ignore[attr-defined]
        # Iter 204g — stash league + country so the Gold Finland filter
        # has the info without re-fetching the fixture.
        league_block = fx.get("league") or {}
        snap.league = {  # type: ignore[attr-defined]
            "id": league_block.get("id"),
            "name": league_block.get("name"),
            "country": league_block.get("country"),
            "logo": league_block.get("logo"),
            "flag": league_block.get("flag"),
        }
        snap.home_logo = home_team.get("logo")  # type: ignore[attr-defined]
        snap.away_logo = away_team.get("logo")  # type: ignore[attr-defined]
        return snap
    except Exception as e:
        logger.warning(f"Live next-goal snapshot build failed: {e}")
        return None


async def _persist_snapshot(db, snap: MatchSnapshot, prediction: Dict[str, Any]) -> None:
    """Persist one snapshot for ML training + the timeline endpoint."""
    doc = {
        "fixture_id": snap.fixture_id,
        "captured_at": snap.captured_at,
        "minute": snap.minute,
        # Iter 244 — referee-added stoppage minutes (e.g. 45+2, 90+5).
        # Stored alongside `minute` so the FE can format "90+5'" without
        # an extra API call.
        "minute_extra": getattr(snap, "minute_extra", None),
        "status": snap.status,
        "home_team": snap.home_team,
        "away_team": snap.away_team,
        "score_home": snap.score_home,
        "score_away": snap.score_away,
        "ht_score": getattr(snap, "ht_score", None),
        "home": snap.home,
        "away": snap.away,
        "data_source": getattr(snap, "data_source", "api_sports"),
        "league": getattr(snap, "league", None),
        "home_logo": getattr(snap, "home_logo", None),
        "away_logo": getattr(snap, "away_logo", None),
        "prediction": prediction,
    }
    await db[SNAPSHOTS_COL].insert_one(doc)
    # `insert_one` mutates `doc` by adding `_id` — strip it before $set or
    # Mongo rejects the upsert ("Performing an update on the path '_id'…").
    doc.pop("_id", None)
    # Keep the "latest" pointer for cheap reads.
    await db[LAST_PRED_COL].update_one(
        {"fixture_id": snap.fixture_id},
        {"$set": {**doc, "updated_at": _now()}},
        upsert=True,
    )


async def _maybe_emit_alert(db, snap: MatchSnapshot, prediction: Dict[str, Any]) -> None:
    """Emit an alert if any probability ≥ ALERT_THRESHOLD and we haven't
    already emitted one for this fixture in the same alert "phase"."""
    p = prediction["probabilities"]
    top = max(p["home_next_goal_pct"], p["away_next_goal_pct"], p["no_goal_15min_pct"])
    if top < ALERT_THRESHOLD:
        return

    rec = prediction["recommendation"]
    primary = rec["primary_pick"]

    # De-dup: skip if we've already emitted within last 8 minutes for the
    # same pick side and fixture.
    cutoff = _now() - timedelta(minutes=8)
    dup = await db[ALERTS_COL].find_one({
        "fixture_id": snap.fixture_id,
        "side": primary["side"],
        "created_at": {"$gte": cutoff},
    })
    if dup:
        return

    await db[ALERTS_COL].insert_one({
        "fixture_id": snap.fixture_id,
        "home_team": snap.home_team,
        "away_team": snap.away_team,
        "minute": snap.minute,
        "score": {"home": snap.score_home, "away": snap.score_away},
        "label": primary["label"],
        "side": primary["side"],
        "probability": primary["probability"],
        "confidence_grade": rec["confidence_grade"],
        "risk": rec["risk"],
        "reason": rec["reason"],
        "created_at": _now(),
    })


# ---------------------------------------------------------------------------
# Background poller
# ---------------------------------------------------------------------------

class LiveNextGoalPoller:
    """Adaptive-cadence poller — 15s when any high-prob alert is active,
    30s otherwise.  Started by ``server.py`` on app startup."""

    def __init__(self, db, api_key: str):
        self.db = db
        self.api_key = api_key
        self._task: Optional[asyncio.Task] = None
        self._stop = False
        self.last_run_at: Optional[datetime] = None
        self.last_processed: int = 0

    async def _poll_once(self) -> int:
        if not self.api_key:
            return 0
        try:
            from now_playing import _fetch_live_fixtures
            fixtures = await asyncio.to_thread(_fetch_live_fixtures, self.api_key)
        except Exception as e:
            logger.warning(f"Live next-goal poller: fixtures fetch failed: {e}")
            return 0

        # Iter 275 — persist the COMPLETE global live board (every league)
        # so /all-live can group all in-play games by league with zero
        # extra API cost.
        try:
            board = [r for r in (_board_row(fx) for fx in fixtures)
                     if r.get("fixture_id") and r.get("status") in LIVE_STATUSES]
            await self.db[LIVE_BOARD_COL].update_one(
                {"_id": "board"},
                {"$set": {"updated_at": _now(), "fixtures": board}},
                upsert=True,
            )
        except Exception as e:
            logger.warning(f"Live board cache write failed: {e}")

        any_high = False
        processed = 0
        # Iter 205 — prioritise Finland fixtures so the Gold Finland feed
        # never loses a lower-tier Finnish match to the global 25-cap.
        # We process EVERY Finland fixture, then up to 25 non-Finland.
        try:
            from gold_finland_engine import is_finland_fixture
        except Exception:
            is_finland_fixture = lambda _x: False  # noqa: E731
        fi_fixtures = [fx for fx in fixtures if is_finland_fixture(fx)]
        other_fixtures = [fx for fx in fixtures if not is_finland_fixture(fx)]
        ordered = fi_fixtures + other_fixtures[:25]
        # Track every (home,away) team pair we've already processed from
        # API-Sports so we can dedupe against BetsAPI's parallel feed
        # below — same fixture must not be persisted twice.
        from team_name_matching import name_norm as _norm
        covered_pairs: set = set()
        # Iter 205f — track every Finnish fixture_id we've seen LIVE this
        # cycle so we can purge rows whose match has ended (the row
        # otherwise lingers until the read-time cutoff fires).
        seen_finland_ids: set = set()
        finished_ids_to_purge: set = set()
        for fx in ordered:                            # cap protects API quota
            snap = await _build_snapshot(self.db, self.api_key, fx)
            if not snap:
                continue
            try:
                from gold_finland_engine import is_finland_fixture as _is_fin
                _row_finland = _is_fin({"league": getattr(snap, "league", None) or {}})
            except Exception:
                _row_finland = False
            # Iter 205f — finished matches must drop off Gold Finland
            # immediately.  Mark for purge from the cache, then skip.
            if snap.status in ("NS", "PST", "CANC", "FT", "AET", "PEN"):
                if snap.status in ("FT", "AET", "PEN") and _row_finland:
                    finished_ids_to_purge.add(snap.fixture_id)
                continue
            if not _row_finland and snap.status != "HT" and snap.minute < 5:
                continue
            covered_pairs.add((
                _norm(snap.home_team), _norm(snap.away_team),
                (snap.score_home, snap.score_away, snap.minute),
            ))
            if _row_finland:
                seen_finland_ids.add(snap.fixture_id)
            pred = predict(snap)
            await _persist_snapshot(self.db, snap, pred)
            await _maybe_emit_alert(self.db, snap, pred)
            processed += 1
            p = pred["probabilities"]
            if max(p["home_next_goal_pct"], p["away_next_goal_pct"]) >= ALERT_THRESHOLD:
                any_high = True

        # Iter 205d — BetsAPI parallel Finland discovery.  Many lower-tier
        # Finnish leagues (Kolmonen, Kakkonen subgroups, Finland U21) are
        # missing from API-Sports' live list — pull them from BetsAPI
        # directly so Gold Finland surfaces every live Finnish match.
        try:
            from betsapi_finland_discovery import (
                discover_finland_events, build_snapshot_from_event,
            )
            extras = await asyncio.to_thread(
                discover_finland_events, exclude_team_pairs=covered_pairs,
            )
            for ev in extras:
                snap = await asyncio.to_thread(build_snapshot_from_event, ev)
                if not snap:
                    continue
                if snap.status in ("NS", "PST", "CANC", "FT", "AET", "PEN"):
                    if snap.status in ("FT", "AET", "PEN"):
                        finished_ids_to_purge.add(snap.fixture_id)
                    continue
                seen_finland_ids.add(snap.fixture_id)
                pred = predict(snap)
                await _persist_snapshot(self.db, snap, pred)
                await _maybe_emit_alert(self.db, snap, pred)
                processed += 1
                p = pred["probabilities"]
                if max(p["home_next_goal_pct"], p["away_next_goal_pct"]) >= ALERT_THRESHOLD:
                    any_high = True
        except Exception as e:
            logger.warning(f"BetsAPI Finland discovery failed: {e}")

        # Iter 205f — purge any Finnish row in the cache that
        # (a) was explicitly observed FT/AET/PEN this cycle, OR
        # (b) is no longer reported live by EITHER provider (i.e. the
        #     match finished between cycles and dropped off both lists).
        try:
            from gold_finland_engine import is_finland_fixture as _is_fin2
            fin_rows = await self.db[LAST_PRED_COL].find(
                {}, {"_id": 0, "fixture_id": 1, "league": 1,
                     "updated_at": 1, "captured_at": 1},
            ).to_list(length=None)
            stale_ids: list = list(finished_ids_to_purge)
            # Iter 270 — Bug fix: previously, ANY Finnish row not seen
            # in THIS poll cycle was purged.  When API-Sports rate-
            # limited (or briefly omitted a live fixture during HT),
            # the row would disappear and the UI showed the game as
            # "stuck" / gone.  Now we only purge rows whose
            # `updated_at` is older than `PURGE_STALE_SEC` seconds,
            # letting a fixture survive a couple of missed cycles.
            PURGE_STALE_SEC = 180  # 3 minutes = at least 6 cycles at 30s cadence
            stale_cutoff = _now() - timedelta(seconds=PURGE_STALE_SEC)
            for r in fin_rows:
                if not _is_fin2(r):
                    continue
                fid = r.get("fixture_id")
                if fid is None:
                    continue
                if fid in seen_finland_ids:
                    continue
                # Fixture wasn't seen this cycle — only purge if it's
                # been stale for a while (protects against transient
                # rate-limit / API omissions).
                last_seen = r.get("updated_at") or r.get("captured_at")
                # Mongo hands back naive datetimes; stale_cutoff is aware.
                if last_seen is not None and not last_seen.tzinfo:
                    last_seen = last_seen.replace(tzinfo=timezone.utc)
                if last_seen and last_seen >= stale_cutoff:
                    continue
                stale_ids.append(fid)
            if stale_ids:
                await self.db[LAST_PRED_COL].delete_many(
                    {"fixture_id": {"$in": stale_ids}}
                )
                logger.info(
                    f"Gold Finland: purged {len(stale_ids)} ended/stale Finnish rows"
                )
        except Exception as e:
            logger.warning(f"Gold Finland purge failed: {e}")

        # GC old snapshots (TTL ourselves — no Mongo TTL index dependency).
        try:
            ttl_cutoff = _now() - timedelta(hours=SNAPSHOT_TTL_HOURS)
            await self.db[SNAPSHOTS_COL].delete_many({"captured_at": {"$lt": ttl_cutoff}})
            # Iter 275 — also GC ended-game rows from the last-prediction
            # collection (they previously accumulated forever and starved
            # the /matches top-50 window of fresh rows).
            stale_pred_cutoff = _now() - timedelta(hours=2)
            await self.db[LAST_PRED_COL].delete_many({
                "$and": [
                    {"$or": [{"updated_at": {"$lt": stale_pred_cutoff}},
                             {"updated_at": None, "captured_at": {"$lt": stale_pred_cutoff}}]},
                ]
            })
        except Exception:
            pass

        self.last_run_at = _now()
        self.last_processed = processed
        return ADAPTIVE_FAST_SEC if any_high else ADAPTIVE_SLOW_SEC

    async def _loop(self):
        # Stagger startup so we don't all hammer API-Sports at once.
        await asyncio.sleep(20)
        while not self._stop:
            try:
                next_sleep = await self._poll_once()
            except Exception as e:
                logger.warning(f"Live next-goal poller iteration failed: {e}")
                next_sleep = ADAPTIVE_SLOW_SEC
            await asyncio.sleep(next_sleep)

    def start(self):
        if self._task and not self._task.done():
            return
        self._stop = False
        self._task = asyncio.create_task(self._loop())
        logger.info("Live next-goal poller started.")

    def stop(self):
        self._stop = True
        if self._task:
            self._task.cancel()


# Singleton kept on app state.
_poller: Optional[LiveNextGoalPoller] = None


def get_poller() -> Optional[LiveNextGoalPoller]:
    return _poller


def init_poller(db, api_key: str) -> LiveNextGoalPoller:
    global _poller
    if _poller is None:
        _poller = LiveNextGoalPoller(db, api_key)
    return _poller


# ---------------------------------------------------------------------------
# Router
# ---------------------------------------------------------------------------

def build_live_next_goal_router(db, api_key: str, admin_dep) -> APIRouter:
    router = APIRouter(prefix="/live/next-goal", tags=["Live Next Goal"])

    @router.get("/matches")
    async def list_matches() -> Dict[str, Any]:
        """All live matches with their latest next-goal prediction."""
        # Iter 275 — filter freshness IN the query.  The collection keeps
        # rows from ended games; sorting all rows by minute and slicing 50
        # used to return only stale ET rows, hiding fresh live games.
        cutoff = _now() - timedelta(minutes=5)
        rows = await db[LAST_PRED_COL].find(
            {"$or": [{"updated_at": {"$gte": cutoff}},
                     {"updated_at": None, "captured_at": {"$gte": cutoff}}]},
            {"_id": 0},
            sort=[("minute", -1)],
        ).to_list(length=100)
        fresh = []
        for r in rows:
            upd = r.get("updated_at") or r.get("captured_at")
            if upd and (upd if upd.tzinfo else upd.replace(tzinfo=timezone.utc)) >= cutoff:
                fresh.append({
                    "fixture_id": r["fixture_id"],
                    "minute": r["minute"],
                    "status": r["status"],
                    "home_team": r["home_team"],
                    "away_team": r["away_team"],
                    "score": {"home": r["score_home"], "away": r["score_away"]},
                    "data_source": r.get("data_source", "api_sports"),
                    "prediction": r["prediction"],
                })
        return {"count": len(fresh), "matches": fresh, "fetched_at": _now().isoformat()}

    @router.get("/all-live")
    async def all_live_by_league() -> Dict[str, Any]:
        """Iter 275 — EVERY live game worldwide grouped by league, each with
        a next-goal prediction: the full AI engine output where live stats
        flow (`coverage: full`), otherwise a light in-play model estimate
        (`coverage: model`)."""
        doc = await db[LIVE_BOARD_COL].find_one({"_id": "board"})
        updated_at = (doc or {}).get("updated_at")
        if updated_at and not updated_at.tzinfo:
            updated_at = updated_at.replace(tzinfo=timezone.utc)
        rows = (doc or {}).get("fixtures") or []
        if not updated_at or updated_at < _now() - timedelta(minutes=3):
            # Board stale (poller down / cold start) — fall back to the
            # 20s-tick matches collection (synced leagues only).
            rows = []
            cur = db["matches"].find(
                {"status": {"$in": list(LIVE_STATUSES)}},
                {"_id": 0, "fixture_id": 1, "status": 1, "elapsed": 1, "minute": 1,
                 "goals_home": 1, "goals_away": 1, "league": 1,
                 "home_team.name": 1, "away_team.name": 1},
            )
            async for m in cur:
                rows.append({
                    "fixture_id": m.get("fixture_id"),
                    "status": m.get("status"),
                    "minute": m.get("elapsed") or m.get("minute") or 0,
                    "minute_extra": None,
                    "league_id": (m.get("league") or {}).get("id"),
                    "league_name": (m.get("league") or {}).get("name"),
                    "country": (m.get("league") or {}).get("country"),
                    "league_flag": (m.get("league") or {}).get("flag"),
                    "home_team": (m.get("home_team") or {}).get("name"),
                    "away_team": (m.get("away_team") or {}).get("name"),
                    "score_home": m.get("goals_home"),
                    "score_away": m.get("goals_away"),
                })
        rows = [r for r in rows if r.get("status") in LIVE_STATUSES and r.get("fixture_id")]
        fids = [int(r["fixture_id"]) for r in rows]

        # Rich engine predictions (fresh within 5 min)
        rich: Dict[int, Dict[str, Any]] = {}
        cutoff = _now() - timedelta(minutes=5)
        async for p in db[LAST_PRED_COL].find({"fixture_id": {"$in": fids}}, {"_id": 0}):
            upd = p.get("updated_at") or p.get("captured_at")
            if upd and (upd if upd.tzinfo else upd.replace(tzinfo=timezone.utc)) >= cutoff:
                rich[int(p["fixture_id"])] = p

        # Pre-match GOLD Next-Goal priors for the light model
        priors: Dict[int, Dict[str, Any]] = {}
        async for g in db["gold_fixture_grades"].find(
            {"fixture_id": {"$in": fids}}, {"_id": 0, "fixture_id": 1, "markets": 1},
        ):
            for mk in g.get("markets") or []:
                if mk.get("market_type") == "Next Goal":
                    priors[int(g["fixture_id"])] = mk
                    break

        leagues: Dict[Any, Dict[str, Any]] = {}
        for r in rows:
            fid = int(r["fixture_id"])
            p = rich.get(fid)
            if p:
                pr = p.get("prediction") or {}
                rec = pr.get("recommendation") or {}
                probs = pr.get("probabilities") or {}
                prediction = {
                    "probabilities": {
                        "home_next_goal_pct": probs.get("home_next_goal_pct", 0),
                        "away_next_goal_pct": probs.get("away_next_goal_pct", 0),
                        "no_goal_15min_pct": probs.get("no_goal_15min_pct", 0),
                    },
                    "primary_pick": rec.get("primary_pick"),
                    "confidence_grade": rec.get("confidence_grade"),
                    "risk": rec.get("risk"),
                }
                coverage = "full"
            else:
                prediction = _light_next_goal(r, priors.get(fid))
                coverage = "model"
            key = r.get("league_id") or f"{r.get('country')}|{r.get('league_name')}"
            if key not in leagues:
                leagues[key] = {
                    "league_id": r.get("league_id"),
                    "league_name": r.get("league_name") or "Unknown league",
                    "country": r.get("country"),
                    "flag": r.get("league_flag"),
                    "matches": [],
                }
            leagues[key]["matches"].append({
                "fixture_id": fid,
                "status": r.get("status"),
                "minute": r.get("minute"),
                "minute_extra": r.get("minute_extra"),
                "home_team": r.get("home_team"),
                "away_team": r.get("away_team"),
                "score": {"home": r.get("score_home"), "away": r.get("score_away")},
                "coverage": coverage,
                "has_detail": coverage == "full",
                "prediction": prediction,
            })
        league_rows = sorted(
            leagues.values(),
            key=lambda L: (-len(L["matches"]), L.get("country") or "", L["league_name"]),
        )
        for L in league_rows:
            L["matches"].sort(key=lambda m: -(m.get("minute") or 0))
        return {
            "count": len(rows),
            "league_count": len(league_rows),
            "full_coverage": sum(1 for L in league_rows for m in L["matches"] if m["coverage"] == "full"),
            "updated_at": updated_at.isoformat() if updated_at else None,
            "leagues": league_rows,
        }


    # ── Iter 204g — Gold Finland live exact-score feed ──────────────────
    @router.get("/gold-finland")
    async def gold_finland(
            min_confidence: float = 0.0,
            include_watch: bool = True,
    ) -> Dict[str, Any]:
        """All live Finland fixtures with a Poisson exact-score prediction.

        Returns picks ranked by confidence with HIT/MISS-style fields
        (tier ∈ {A+ GOLD, A GOLD, B GOLD, WATCH}).  ``min_confidence``
        floors the response; ``include_watch=false`` strips entries
        that don't meet the 70% gold floor.
        """
        from gold_finland_engine import annotate_gold_finland
        try:
            from team_name_matching import name_match as _team_match
        except Exception:
            _team_match = lambda a, b: (a or "").lower() == (b or "").lower()  # noqa: E731
        # Iter 270 — Bug fix: cutoff was 2 minutes.  When API-Sports
        # rate-limited (2-3 minutes gaps are common), the entire
        # response went empty and the UI cleared → looked "stuck /
        # frozen".  Widening to 5 minutes keeps the last-known state
        # visible during transient upstream outages, and the poller's
        # own purge logic (now time-based) removes truly ended matches.
        cutoff = _now() - timedelta(minutes=5)
        # fresh row so we never lose a Finland match to a list limit.
        # Filtering by phase / Finland-tag happens in the loop below.
        rows = await db[LAST_PRED_COL].find(
            {"$or": [
                {"updated_at": {"$gte": cutoff}},
                {"captured_at": {"$gte": cutoff}},
            ]},
            {"_id": 0},
        ).sort("updated_at", -1).to_list(length=None)

        # Iter 205d — fuzzy-dedupe Finnish rows so the BetsAPI copy of an
        # already-API-Sports-covered fixture (e.g. "FC Ilves" vs "Ilves")
        # doesn't render twice.  Prefer the row with the richer phase
        # info (LATE > EARLY > HALFTIME > PRE_GATE) and api_sports source.
        # Falls back to a (score + minute±2 + league country) match for
        # acronym/diacritic pairs the name matcher misses (e.g.
        # "Turku PS" ↔ "TPS", "KäPa" ↔ "KaPa").
        def _row_score(r):
            phase_rank = {"LATE": 4, "EARLY": 3, "HALFTIME": 2, "PRE_GATE": 1}
            src_rank = 1 if (r.get("data_source") or "").startswith("api_sports") else 0
            return (phase_rank.get(r.get("prediction", {}).get("phase"), 0), src_rank)

        def _score_minute_match(r1: Dict[str, Any], r2: Dict[str, Any]) -> bool:
            try:
                sh1, sa1 = int(r1.get("score_home") or 0), int(r1.get("score_away") or 0)
                sh2, sa2 = int(r2.get("score_home") or 0), int(r2.get("score_away") or 0)
                m1, m2 = int(r1.get("minute") or 0), int(r2.get("minute") or 0)
            except (TypeError, ValueError):
                return False
            if sh1 != sh2 or sa1 != sa2:
                return False
            if abs(m1 - m2) > 2:
                return False
            # Same league country (both Finland by construction here).
            return True

        finland_rows: List[Dict[str, Any]] = []
        nonfin_rows: List[Dict[str, Any]] = []
        for r in rows:
            try:
                from gold_finland_engine import is_finland_fixture
                if is_finland_fixture(r):
                    finland_rows.append(r)
                else:
                    nonfin_rows.append(r)
            except Exception:
                nonfin_rows.append(r)

        # Dedupe within Finland set only — non-Finland goes through unchanged.
        deduped: List[Dict[str, Any]] = []
        for r in finland_rows:
            h = r.get("home_team") or ""
            a = r.get("away_team") or ""
            collided = False
            for i, existing in enumerate(deduped):
                eh = existing.get("home_team") or ""
                ea = existing.get("away_team") or ""
                name_hit = (
                    (_team_match(h, eh) and _team_match(a, ea)) or
                    (_team_match(h, ea) and _team_match(a, eh))
                )
                # Score+minute fallback only applies if at least ONE side
                # name fuzz-matches (avoids cross-league false positives
                # when two unrelated Finnish games coincidentally sit at
                # the same scoreline+minute).
                soft_hit = (
                    _team_match(h, eh) or _team_match(h, ea) or
                    _team_match(a, eh) or _team_match(a, ea)
                ) and _score_minute_match(r, existing)
                if name_hit or soft_hit:
                    if _row_score(r) > _row_score(existing):
                        deduped[i] = r
                    collided = True
                    break
            if not collided:
                deduped.append(r)
        usable_rows = deduped + nonfin_rows

        gold: List[Dict[str, Any]] = []
        watch: List[Dict[str, Any]] = []
        halftime: List[Dict[str, Any]] = []   # Iter 205 — HT scouting bucket
        late: List[Dict[str, Any]] = []       # Iter 205 — ≥75' lock-in bucket
        pregate: List[Dict[str, Any]] = []    # Iter 205b — minute < 15 bucket
        for r in usable_rows:
            entry = annotate_gold_finland(r)
            if not entry:
                continue
            phase = entry.get("phase")
            # PRE_GATE & HALFTIME entries ALWAYS show — no confidence floor;
            # they carry insight rather than an FT score.
            if phase == "PRE_GATE":
                pregate.append(entry)
                continue
            if phase == "HALFTIME":
                halftime.append(entry)
                continue
            if entry["confidence_pct"] < min_confidence:
                continue
            if phase == "LATE":
                late.append(entry)
            (gold if entry["is_gold"] else watch).append(entry)
        gold.sort(key=lambda e: -e["confidence_pct"])
        watch.sort(key=lambda e: -e["confidence_pct"])
        halftime.sort(key=lambda e: -e["confidence_pct"])
        late.sort(key=lambda e: -e["confidence_pct"])
        pregate.sort(key=lambda e: -(e.get("minute") or 0))
        out_watch = watch if include_watch else []
        return {
            "gold_count": len(gold),
            "watch_count": len(out_watch),
            "halftime_count": len(halftime),
            "late_count": len(late),
            "pregate_count": len(pregate),
            "gold": gold,
            "watch": out_watch,
            "halftime": halftime,
            "late": late,
            "pregate": pregate,
            "min_confidence_floor": 70.0,
            "fetched_at": _now().isoformat(),
        }

    # Iter 238 — generic country handler for the Sweden + Norway feeds.
    # Finland still uses the dedicated handler above (with its BetsAPI
    # discovery + fuzzy-dedupe machinery) because Finland's lower
    # tiers need extra discovery; Sweden + Norway are well-covered by
    # API-Sports alone, so a clean cursor → annotate → bucket loop is
    # sufficient.
    async def _gold_country_payload(
            country_slug: str,
            min_confidence: float,
            include_watch: bool,
    ) -> Dict[str, Any]:
        from gold_finland_engine import annotate_gold_country, is_country_fixture
        # Iter 270 — Bug fix: see gold_finland handler above.  5-min
        # cutoff lets the UI survive 2-3 min API-Sports rate-limit gaps
        # without appearing frozen.
        cutoff = _now() - timedelta(minutes=5)
        rows = await db[LAST_PRED_COL].find(
            {"$or": [
                {"updated_at": {"$gte": cutoff}},
                {"captured_at": {"$gte": cutoff}},
            ]},
            {"_id": 0},
        ).sort("updated_at", -1).to_list(length=None)

        gold: List[Dict[str, Any]] = []
        watch: List[Dict[str, Any]] = []
        halftime: List[Dict[str, Any]] = []
        late: List[Dict[str, Any]] = []
        pregate: List[Dict[str, Any]] = []

        for r in rows:
            if not is_country_fixture(r, country_slug):
                continue
            # Finished matches drop off the live feed.
            status = r.get("status")
            if status in ("FT", "AET", "PEN"):
                continue
            entry = annotate_gold_country(r, country_slug)
            if not entry:
                continue
            phase = entry.get("phase")
            if phase == "PRE_GATE":
                pregate.append(entry)
                continue
            if phase == "HALFTIME":
                halftime.append(entry)
                continue
            if entry["confidence_pct"] < min_confidence:
                continue
            if phase == "LATE":
                late.append(entry)
            (gold if entry["is_gold"] else watch).append(entry)

        gold.sort(key=lambda e: -e["confidence_pct"])
        watch.sort(key=lambda e: -e["confidence_pct"])
        halftime.sort(key=lambda e: -e["confidence_pct"])
        late.sort(key=lambda e: -e["confidence_pct"])
        pregate.sort(key=lambda e: -(e.get("minute") or 0))

        out_watch = watch if include_watch else []
        return {
            "country": country_slug,
            "gold_count": len(gold),
            "watch_count": len(out_watch),
            "halftime_count": len(halftime),
            "late_count": len(late),
            "pregate_count": len(pregate),
            "gold": gold,
            "watch": out_watch,
            "halftime": halftime,
            "late": late,
            "pregate": pregate,
            "min_confidence_floor": 70.0,
            "fetched_at": _now().isoformat(),
        }

    @router.get("/gold-sweden")
    async def gold_sweden(
            min_confidence: float = 0.0,
            include_watch: bool = True,
    ) -> Dict[str, Any]:
        """All live Sweden fixtures (Allsvenskan, Superettan, Ettan,
        Damallsvenskan, Svenska Cupen, lower divisions) with a Poisson
        exact-score prediction and Nordic late-game intensity boost."""
        return await _gold_country_payload("sweden", min_confidence, include_watch)

    @router.get("/gold-norway")
    async def gold_norway(
            min_confidence: float = 0.0,
            include_watch: bool = True,
    ) -> Dict[str, Any]:
        """All live Norway fixtures (Eliteserien, OBOS-ligaen,
        PostNord-ligaen, Toppserien, NM Cupen, lower divisions) with
        a Poisson exact-score prediction and Nordic late-game
        intensity boost."""
        return await _gold_country_payload("norway", min_confidence, include_watch)

    @router.get("/{fixture_id}")
    async def get_match(fixture_id: int) -> Dict[str, Any]:
        row = await db[LAST_PRED_COL].find_one({"fixture_id": fixture_id}, {"_id": 0})
        if not row:
            # If we don't have one yet, attempt to build it on-demand.
            poller = get_poller()
            if poller and poller.api_key:
                try:
                    from halftime_lmi import _fetch_live_fixture
                    fx = await asyncio.to_thread(_fetch_live_fixture, poller.api_key, fixture_id)
                    if fx:
                        snap = await _build_snapshot(db, poller.api_key, fx)
                        if snap:
                            pred = predict(snap)
                            await _persist_snapshot(db, snap, pred)
                            await _maybe_emit_alert(db, snap, pred)
                            row = await db[LAST_PRED_COL].find_one({"fixture_id": fixture_id}, {"_id": 0})
                except Exception as e:
                    logger.warning(f"On-demand snapshot failed for {fixture_id}: {e}")
        if not row:
            raise HTTPException(status_code=404, detail="No live prediction available for this fixture")
        return {
            "fixture_id": row["fixture_id"],
            "minute": row["minute"],
            "status": row["status"],
            "home_team": row["home_team"],
            "away_team": row["away_team"],
            "score": {"home": row["score_home"], "away": row["score_away"]},
            "data_source": row.get("data_source", "api_sports"),
            "prediction": row["prediction"],
            "updated_at": (row.get("updated_at") or row.get("captured_at")).isoformat(),
        }

    @router.get("/{fixture_id}/timeline")
    async def get_timeline(fixture_id: int) -> Dict[str, Any]:
        """Chronological snapshots for the live graphs (momentum / pressure / probability)."""
        snaps = await db[SNAPSHOTS_COL].find(
            {"fixture_id": fixture_id},
            {
                "_id": 0,
                "minute": 1,
                "captured_at": 1,
                "prediction.probabilities": 1,
                "prediction.lmi": 1,
                "prediction.pds": 1,
                "prediction.dominance": 1,
                "prediction.goal_heat": 1,
                "prediction.confidence.score": 1,
                "score_home": 1,
                "score_away": 1,
            },
            sort=[("captured_at", 1)],
        ).to_list(length=400)
        timeline = []
        for s in snaps:
            pred = s.get("prediction") or {}
            timeline.append({
                "minute": s.get("minute"),
                "captured_at": s.get("captured_at").isoformat() if s.get("captured_at") else None,
                "score": {"home": s.get("score_home"), "away": s.get("score_away")},
                "probabilities": pred.get("probabilities"),
                "lmi": pred.get("lmi"),
                "pds": pred.get("pds"),
                "dominance": pred.get("dominance"),
                "goal_heat": pred.get("goal_heat"),
                "confidence_score": (pred.get("confidence") or {}).get("score"),
            })
        return {"fixture_id": fixture_id, "points": timeline}

    @router.get("/alerts/active")
    async def active_alerts() -> Dict[str, Any]:
        cutoff = _now() - timedelta(minutes=30)
        rows = await db[ALERTS_COL].find(
            {"created_at": {"$gte": cutoff}},
            {"_id": 0},
            sort=[("created_at", -1)],
        ).to_list(length=50)
        for r in rows:
            if r.get("created_at"):
                r["created_at"] = r["created_at"].isoformat()
        return {"count": len(rows), "alerts": rows}

    @router.post("/admin/poll-now", dependencies=[Depends(admin_dep)])
    async def poll_now() -> Dict[str, Any]:
        poller = get_poller()
        if not poller:
            raise HTTPException(status_code=503, detail="Live next-goal poller not initialised")
        next_sleep = await poller._poll_once()
        return {
            "processed": poller.last_processed,
            "last_run_at": poller.last_run_at.isoformat() if poller.last_run_at else None,
            "next_sleep_sec": next_sleep,
        }

    @router.get("/admin/status")
    async def status() -> Dict[str, Any]:
        poller = get_poller()
        return {
            "running": bool(poller and poller._task and not poller._task.done()),
            "last_run_at": poller.last_run_at.isoformat() if poller and poller.last_run_at else None,
            "last_processed": poller.last_processed if poller else 0,
            "api_key_configured": bool(poller and poller.api_key),
        }

    return router
