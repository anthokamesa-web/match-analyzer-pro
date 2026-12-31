from fastapi import FastAPI, APIRouter, HTTPException, Depends, Request
from dotenv import load_dotenv
from starlette.middleware.cors import CORSMiddleware
from motor.motor_asyncio import AsyncIOMotorClient
import os
import logging
from pathlib import Path
from pydantic import BaseModel, Field, ConfigDict
from typing import List, Optional, Dict, Any
import uuid
from datetime import datetime, timezone, timedelta
import requests
import asyncio
from collections import defaultdict
from prediction_aggregator import get_aggregated_prediction
from advanced_prediction_engine import prediction_engine
from team_statistics import get_stats_analyzer
from b365_api import get_b365_client
from deep_analyzer import get_deep_analyzer

from daily_compiler import get_compiler
from big_leagues_collector import get_big_leagues_collector
from real_data_provider import get_real_data_provider
from match_analyzer import get_match_analyzer
from data_cache_manager import get_cache_manager
from fixtures_sync import sync_fixtures, _fetch_fixture_by_id, upsert_match_from_fixture
from exports import export_csv, export_json, export_xlsx, export_pdf
from multi_source_consensus import build_consensus
from enhanced_prediction_engine import get_enhanced_engine
from forebet_scraper import get_forebet_prediction
from extended_markets import (
    asian_handicap as market_asian_handicap,
    corners_market,
    cards_market,
    correct_score_market,
)
from accuracy_tracker import (
    update_results_for_finished_matches,
    rebuild_accuracy_summary,
    get_accuracy_summary,
    get_track_record,
)
from halftime_lmi import build_halftime_triggers
from market_baselines import get_league_baseline, get_referee_profile
from compile_jobs import create_job, update_job, get_job, list_recent_jobs
from context_nudges import compute_market_nudge
from aiscore_data_provider import get_aiscore_provider
from fastapi import BackgroundTasks


# League groupings for filtering and special-casing
# Iter 96 — Expanded Big Leagues to include the major international tournaments
# the user explicitly called out: World Cup (1), UEFA Nations League (5),
# AFCON (6), UEFA Conference League (848), plus the existing UCL (2) +
# Europa League (3).  Other constants:
#   39=PL, 61=Ligue 1, 78=Bundesliga, 135=Serie A, 140=La Liga,
#   253=MLS, 71=Brazil Série A, 128=Argentina LP, 94=Primeira Liga,
#   88=Eredivisie, 144=Belgium Pro League, 203=Süper Lig,
#   341=Liga MX Apertura, 4=Euro, 9=Copa America, 13=Libertadores,
#   11=Sudamericana, 15=FIFA Club World Cup
# Iter 145u — Russia (235) removed per user request.
BIG_LEAGUE_IDS = {
    1, 2, 3, 4, 5, 6, 9, 11, 13, 15, 39, 61, 71, 78, 88, 94, 128, 135, 140,
    144, 203, 253, 341, 848,
}
EUROPEAN_ELITE_IDS = {2, 3, 4, 5, 39, 61, 78, 135, 140, 848}

ROOT_DIR = Path(__file__).parent
load_dotenv(ROOT_DIR / '.env')

# Configure logging
logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s - %(name)s - %(levelname)s - %(message)s'
)
logger = logging.getLogger(__name__)

# MongoDB connection
mongo_url = os.environ['MONGO_URL']
client = AsyncIOMotorClient(mongo_url)
db = client[os.environ['DB_NAME']]

# API-Football configuration
API_FOOTBALL_KEY = os.environ.get('RAPIDAPI_KEY', '')
API_FOOTBALL_HOST = "v3.football.api-sports.io"
API_BASE_URL = f"https://{API_FOOTBALL_HOST}"

# B365 API configuration (no fallback — token is a no-op secondary
# source; missing key is fine).  Iter 113.
B365_TOKEN = os.environ.get('B365_TOKEN', '')

app = FastAPI()
api_router = APIRouter(prefix="/api")

# Pydantic Models
class Team(BaseModel):
    model_config = ConfigDict(extra="ignore")
    id: int
    name: str
    logo: Optional[str] = None

class League(BaseModel):
    model_config = ConfigDict(extra="ignore")
    id: int
    name: str
    country: str
    logo: Optional[str] = None
    flag: Optional[str] = None

class Match(BaseModel):
    model_config = ConfigDict(extra="ignore")
    id: str = Field(default_factory=lambda: str(uuid.uuid4()))
    fixture_id: int
    date: str
    timestamp: int
    match_day: Optional[str] = "tomorrow"  # "today" or "tomorrow"
    home_team: Team
    away_team: Team
    league: League
    venue: Optional[str] = None
    status: str = "scheduled"
    goals_home: Optional[int] = None
    goals_away: Optional[int] = None

class PredictionMarket(BaseModel):
    market_type: str  # "1X2", "Over/Under", "BTTS", etc.
    prediction: str
    confidence: float  # 0-100
    risk_level: str  # "Low", "Medium", "High"
    rationale: str
    odds: Optional[float] = None
    # Iter 145l — Raw model confidence before calibration was applied.
    # `calibration_pp = confidence - raw_confidence` (signed pp delta).
    # Surfaced inline on the schedule card so users see how the
    # auto-tuner corrected the prediction based on 30d miss-rate.
    raw_confidence: Optional[float] = None
    calibration_pp: Optional[float] = None

class Prediction(BaseModel):
    model_config = ConfigDict(extra="ignore")
    id: str = Field(default_factory=lambda: str(uuid.uuid4()))
    match_id: str
    fixture_id: int
    markets: List[PredictionMarket]
    generated_at: str
    form_analysis: Optional[Dict[str, Any]] = None
    h2h_analysis: Optional[Dict[str, Any]] = None

class HalftimePrediction(BaseModel):
    model_config = ConfigDict(extra="ignore")
    id: str = Field(default_factory=lambda: str(uuid.uuid4()))
    match_id: str
    fixture_id: int
    ht_result: PredictionMarket
    ht_over_under: PredictionMarket
    ht_btts: PredictionMarket
    generated_at: str

class AccuracyStats(BaseModel):
    model_config = ConfigDict(extra="ignore")
    total_predictions: int
    correct_predictions: int
    accuracy_rate: float
    by_market: Dict[str, Dict[str, Any]]
    by_risk_level: Dict[str, Dict[str, Any]]

# Helper Functions
def make_api_request(endpoint: str, params: dict = None):
    """Make request to API-Football"""
    if not API_FOOTBALL_KEY:
        return None
    
    headers = {
        "x-apisports-key": API_FOOTBALL_KEY
    }
    
    try:
        response = requests.get(f"{API_BASE_URL}/{endpoint}", headers=headers, params=params, timeout=10)
        if response.status_code == 200:
            data = response.json()
            # Return the response array directly
            return data.get("response", [])
        return None
    except Exception as e:
        logging.error(f"API request failed: {e}")
        return None

async def calculate_team_form(team_id: int, last_n: int = 5) -> Dict[str, Any]:
    """Calculate team form from last N matches"""
    # This would normally fetch from API, but we'll use cached data
    cached = await db.team_stats.find_one({"team_id": team_id})
    if cached:
        return cached.get("form", {})
    
    # Default form data
    return {
        "wins": 3,
        "draws": 1,
        "losses": 1,
        "goals_scored": 8,
        "goals_conceded": 5,
        "form_string": "WWDLW",
        "points": 10
    }

async def calculate_h2h_stats(home_id: int, away_id: int) -> Dict[str, Any]:
    """Calculate head-to-head statistics"""
    cached = await db.h2h_stats.find_one({"home_id": home_id, "away_id": away_id})
    if cached:
        return cached.get("stats", {})
    
    # Default h2h data
    return {
        "matches_played": 5,
        "home_wins": 2,
        "draws": 2,
        "away_wins": 1,
        "avg_goals": 2.4,
        "btts_rate": 0.6
    }

async def _compute_real_form_from_db(team_id: int, is_home: bool) -> Optional[Dict[str, Any]]:
    """Build the deep-form payload from real recent fixtures.

    Iter 110 — Replaces the hardcoded 9-team mock that previously
    powered both the Form Analysis card AND the Poisson xG model.
    Calls `match_enrichment.fetch_real_form` (which hits API-Sports
    `/fixtures?team={id}&last=10` and caches in db.team_stats_cache)
    and adapts the v3 shape to the legacy `analyze_deep_team_form`
    shape (`last_5_matches`, `scoring_trends`, `momentum`, etc.).
    """
    if not team_id or not isinstance(team_id, int):
        return None
    try:
        from match_enrichment import fetch_real_form
        summary = await fetch_real_form(db, team_id, "")
    except Exception as e:
        logger.debug(f"_compute_real_form_from_db fetch failed for {team_id}: {e}")
        return None

    if not summary or not summary.get("available"):
        return None

    played = int(summary.get("played") or 0)
    if played < 3:
        # Not enough sample to override the legacy heuristic — let the
        # caller fall back so we don't surface noisy "1 game" stats.
        return None

    last5 = summary.get("last5") or []
    last5_w = sum(1 for x in last5 if x.get("result") == "W")
    last5_d = sum(1 for x in last5 if x.get("result") == "D")
    last5_l = sum(1 for x in last5 if x.get("result") == "L")
    last5_gs = 0
    last5_gc = 0
    last5_cs = 0
    home_w = away_w = home_played = away_played = 0
    momentum_pts = 0
    form_chars: List[str] = []

    for idx, x in enumerate(last5):
        score = (x.get("score") or "0-0").split("-")
        try:
            my, opp = int(score[0]), int(score[1])
        except (ValueError, IndexError):
            my = opp = 0
        last5_gs += my
        last5_gc += opp
        if opp == 0:
            last5_cs += 1
        res = x.get("result", "L")
        form_chars.append(res)
        if x.get("is_home"):
            home_played += 1
            if res == "W":
                home_w += 1
        else:
            away_played += 1
            if res == "W":
                away_w += 1
        if idx < 3:
            momentum_pts += {"W": 30, "D": 12, "L": 0}.get(res, 0)

    # Real averages from the full 10-match window (not just last 5)
    avg_scored = float(summary.get("avg_goals_scored") or 0.0)
    avg_conceded = float(summary.get("avg_goals_conceded") or 0.0)
    momentum_score = min(momentum_pts, 90)

    location_advantage = (
        (home_w / max(home_played, 1)) - (away_w / max(away_played, 1))
        if (home_played and away_played) else 0
    )
    scoring_consistency = int(min(100, (last5_w * 18) + (last5_d * 8) + (10 if last5_cs >= 2 else 0)))
    defensive_stability = int(min(100, (last5_cs * 20) + (10 if last5_l == 0 else 0)))

    return {
        "last_5_matches": {
            "wins": last5_w,
            "draws": last5_d,
            "losses": last5_l,
            "goals_scored": last5_gs,
            "goals_conceded": last5_gc,
            "clean_sheets": last5_cs,
            "form_string": "".join(form_chars),
        },
        "last_10_matches": {
            "wins": int(summary.get("wins") or 0),
            "draws": int(summary.get("draws") or 0),
            "losses": int(summary.get("losses") or 0),
            "points": int(summary.get("points") or 0),
        },
        "home_away_split": {
            "home_wins": home_w,
            "away_wins": away_w,
            "location_advantage": round(location_advantage, 2),
        },
        "scoring_trends": {
            "avg_goals_scored": avg_scored,
            "avg_goals_conceded": avg_conceded,
            "scoring_consistency": scoring_consistency,
            "defensive_stability": defensive_stability,
        },
        "momentum": {
            "last_3_results": "".join(form_chars[:3]),
            "momentum_score": momentum_score,
            "injury_impact": "Low",
        },
        "_data_source": "api-sports/last10",
        "_sample_size": played,
    }


async def analyze_deep_team_form(team_id: int, team_name: str, is_home: bool) -> Optional[Dict[str, Any]]:
    """Deep analysis of team form, backed by REAL completed-match data
    in `db.matches`.

    Iter 134j — removed the `_legacy_form_heuristic` fallback that
    fabricated "WWDWW · 4-1-0 · 12 scored" for known top teams and
    "WLDLW · 2-1-2 · 6 scored" for everyone else.  When real form
    isn't available (cold cache, lower-tier league with <3 settled
    fixtures in db), the function now returns None and callers MUST
    skip the prediction rather than produce a misrepresented one.
    """
    real = await _compute_real_form_from_db(team_id, is_home)
    if real and real.get("_sample_size", 0) >= 3:
        real["_data_source"] = "db.matches"
        return real
    return None

async def analyze_h2h_deep(
    home_team: str,
    away_team: str,
    *,
    home_id: Optional[int] = None,
    away_id: Optional[int] = None,
    upcoming_ctx: str = "LEAGUE",
    upcoming_kickoff_iso: Optional[str] = None,
) -> Optional[Dict[str, Any]]:
    """REAL head-to-head analysis backed by `db.matches`.
    Returns None when fewer than 2 historical meetings are available so
    callers can skip rendering H2H rather than fabricating one.

    Iter 134j — removed the hardcoded "2W-1D-2W / 2-1, 1-1, 2-2" stub
    that previously surfaced identical H2H text on every prediction.

    Iter 55 — Additionally attaches the full H2H feature + adjustment
    payload from `h2h_engine` when team IDs are supplied.  Downstream
    engines (Classic, Quantum, /gold) read `h2h_features` +
    `h2h_adjustments` to make H2H a first-class prediction input.
    """
    if not home_team or not away_team:
        return None
    try:
        # Iter 55 — Accept both schema shapes (legacy `status.short`
        # nested doc AND newer `status: "FT"` string).
        settled = {"$in": ["FT", "AET", "PEN"]}
        cursor = db.matches.find(
            {"$or": [
                {"home_team.name": home_team, "away_team.name": away_team,
                 "$or": [{"status.short": settled}, {"status": settled}]},
                {"home_team.name": away_team, "away_team.name": home_team,
                 "$or": [{"status.short": settled}, {"status": settled}]},
            ]},
            {"_id": 0, "home_team": 1, "away_team": 1, "goals": 1, "score": 1,
             "date": 1, "ht_home": 1, "ht_away": 1, "league": 1, "status": 1,
             "goals_home": 1, "goals_away": 1},
        ).sort([("date", -1)]).limit(25)
        meetings = await cursor.to_list(length=25)
        if len(meetings) < 2:
            # Try deep_analyzer (API-Sports headtohead) as a fallback —
            # it returns None when no real data is available.
            try:
                from team_aliases import find_team_id_by_name as _find_id
                hid = _find_id(home_team)
                aid = _find_id(away_team)
                if hid and aid:
                    _deep = globals().get("deep_analyzer")
                    h2h_raw = _deep.analyze_h2h(hid, aid) if _deep else None
                    if h2h_raw and h2h_raw.get("total_meetings", 0) >= 2:
                        return {
                            "last_5_meetings": {
                                "home_wins": h2h_raw.get("home_wins", 0),
                                "draws":     h2h_raw.get("draws", 0),
                                "away_wins": h2h_raw.get("away_wins", 0),
                                "total_goals": h2h_raw.get("total_goals", 0),
                                "avg_goals":   h2h_raw.get("avg_goals", 0),
                                "btts_count":  h2h_raw.get("btts_count", 0),
                                "btts_percentage": h2h_raw.get("btts_percentage", 0),
                                "over_2_5_count":  h2h_raw.get("over_2_5_count", 0),
                            },
                            "_sample_size": h2h_raw.get("total_meetings", 0),
                            "_data_source": "api-sports-headtohead",
                        }
            except Exception:
                pass
            return None
        # Compute REAL aggregates from local db.matches.
        h_wins = a_wins = draws = 0
        total_goals = btts = over25 = 0
        for m in meetings:
            g = m.get("goals") or m.get("score", {}).get("fulltime") or {}
            hg = g.get("home") if isinstance(g, dict) else None
            ag = g.get("away") if isinstance(g, dict) else None
            if hg is None or ag is None:
                continue
            stored_home = (m.get("home_team") or {}).get("name")
            # Normalise so "home"/"away" is relative to the *current* fixture,
            # not the historical meeting.
            if stored_home == home_team:
                hg_cur, ag_cur = hg, ag
            else:
                hg_cur, ag_cur = ag, hg
            if hg_cur > ag_cur:   h_wins += 1
            elif hg_cur < ag_cur: a_wins += 1
            else:                 draws  += 1
            total_goals += (hg_cur + ag_cur)
            if hg_cur >= 1 and ag_cur >= 1: btts += 1
            if (hg_cur + ag_cur) >= 3:      over25 += 1
        n = len(meetings)
        # Iter 55 — compute the enriched H2H feature/adjustment payload
        # whenever team IDs are available.  Backward compatible: legacy
        # callers still see `last_5_meetings`; new callers read
        # `h2h_features` + `h2h_adjustments`.
        h2h_features = None
        h2h_adj = None
        try:
            from h2h_engine import compute_h2h_features, compute_h2h_adjustments
            _home_id = home_id
            _away_id = away_id
            if _home_id is None or _away_id is None:
                # Best-effort resolution from the stored rows.
                for m in meetings:
                    ht = (m.get("home_team") or {})
                    at = (m.get("away_team") or {})
                    if ht.get("name") == home_team and _home_id is None:
                        _home_id = ht.get("id")
                    if at.get("name") == home_team and _home_id is None:
                        _home_id = at.get("id")
                    if ht.get("name") == away_team and _away_id is None:
                        _away_id = ht.get("id")
                    if at.get("name") == away_team and _away_id is None:
                        _away_id = at.get("id")
                    if _home_id and _away_id:
                        break
            if _home_id and _away_id:
                h2h_features = compute_h2h_features(
                    meetings, int(_home_id), int(_away_id),
                    upcoming_ctx=upcoming_ctx,
                    upcoming_kickoff_iso=upcoming_kickoff_iso,
                )
                h2h_adj = compute_h2h_adjustments(h2h_features)
        except Exception as _e:
            logger.debug(f"h2h_engine enrichment skipped for {home_team} vs {away_team}: {_e}")

        return {
            "last_5_meetings": {
                "home_wins": h_wins, "draws": draws, "away_wins": a_wins,
                "total_goals": total_goals,
                "avg_goals":  round(total_goals / max(n, 1), 2),
                "btts_count": btts,
                "btts_percentage": round(btts * 100 / max(n, 1), 1),
                "over_2_5_count":  over25,
            },
            "h2h_features": h2h_features,
            "h2h_adjustments": h2h_adj,
            "_sample_size": n,
            "_data_source": "db.matches",
        }
    except Exception as e:
        logger.debug(f"analyze_h2h_deep failed for {home_team} vs {away_team}: {e}")
        return None


def _upcoming_ctx_for_match(match) -> str:
    """Iter 55 — Return the competition_context bucket for a Match's
    league.  Used so `analyze_h2h_deep` can weight historical friendlies
    down when predicting a competitive fixture (and vice-versa).
    """
    try:
        from competition_context import classify_context
        lg = getattr(match, "league", None)
        if lg is None:
            return "LEAGUE"
        return classify_context({
            "name": getattr(lg, "name", "") or "",
            "country": getattr(lg, "country", "") or "",
            "type": "",
        })
    except Exception:
        return "LEAGUE"


async def analyze_tactical_matchup(home_team: str, away_team: str) -> Optional[Dict[str, Any]]:
    """Iter 134j — removed.  We do not have a real tactical data source
    (no provider returns formation / pressing intensity for arbitrary
    fixtures) so this previously stubbed function returned hardcoded
    "Possession-based vs Counter-attacking" text on every prediction.
    Returns None so callers gracefully omit tactical sections instead
    of misrepresenting them."""
    return None


async def analyze_match_stakes(home_team: str, away_team: str, league: str) -> Optional[Dict[str, Any]]:
    """REAL motivation analysis backed by Aiscore / API-Sports league
    pressure (Iter 134b).  Returns None when standings can't be
    resolved so callers skip the stakes section rather than fabricating
    "fighting for top 4" on every prediction.
    """
    if not home_team or not away_team or not league:
        return None
    try:
        from aiscore_data_provider import get_aiscore_provider
        provider = get_aiscore_provider(db)
        hp = await provider.get_league_pressure(home_team, league)
        ap = await provider.get_league_pressure(away_team, league)
        if not (hp or ap):
            return None
        def _motivation_label(p: Optional[Dict[str, Any]]) -> str:
            if not p: return "Unknown"
            if p.get("near_relegation"):    return "High — relegation fight"
            if p.get("in_european_chase"):  return "High — European chase"
            score = p.get("score") or 0
            if score >= 0.5: return "High"
            if score >= 0.25: return "Medium"
            return "Low"
        # importance_rating: 1-10 based on the higher of the two pressure scores.
        peak = max((hp or {}).get("score", 0), (ap or {}).get("score", 0))
        rating = max(1, min(10, int(round(peak * 10))))
        return {
            "home_motivation": _motivation_label(hp),
            "away_motivation": _motivation_label(ap),
            "home_position":   (hp or {}).get("position"),
            "away_position":   (ap or {}).get("position"),
            "home_pressure_score": (hp or {}).get("score"),
            "away_pressure_score": (ap or {}).get("score"),
            "importance_rating": rating,
            "_data_source": "aiscore-league-pressure",
        }
    except Exception as e:
        logger.debug(f"analyze_match_stakes failed for {home_team} vs {away_team}: {e}")
        return None

def estimate_team_stats(home_team: str, away_team: str) -> tuple:
    """
    REMOVED (Iter 134j).

    Previously returned fabricated team stats derived from a hash of the
    team name.  All historical call sites have been migrated to
    `deep_analyzer.analyze_team_form()` which only returns REAL
    API-Sports data (or None — never fake).  This stub raises so any
    future regression that imports the symbol fails loudly instead of
    silently rendering fabricated numbers to users.
    """
    raise RuntimeError(
        "estimate_team_stats() is permanently removed — use deep_analyzer.analyze_team_form() "
        "which returns real API-Sports data or None.  Fabricated stats are misrepresentation."
    )


async def get_odds_consensus(home_team: str, away_team: str, fixture_id: Optional[int] = None) -> Optional[Dict[str, Any]]:
    """
    Fetch REAL bookmaker odds via API-Sports /odds endpoint.
    Returns None when no real odds are available — callers must handle that.
    No fake/simulated odds.
    """
    if not fixture_id or not API_FOOTBALL_KEY:
        return None
    try:
        from odds_fetcher import fetch_real_odds
        odds = fetch_real_odds(API_FOOTBALL_KEY, fixture_id)
        if not odds:
            return None
        return {
            "1X2_odds": {
                "home_win": odds.get("home"),
                "draw": odds.get("draw"),
                "away_win": odds.get("away"),
            },
            "over_under_2_5": {
                "over": odds.get("over_25"),
                "under": odds.get("under_25"),
            },
            "btts": {
                "yes": odds.get("btts_yes"),
                "no": odds.get("btts_no"),
            },
            "consensus_confidence": "real",
            "bookmaker": odds.get("bookmaker"),
            "bookmaker_count": odds.get("bookmaker_count"),
            "source": "api-sports",
        }
    except Exception as e:
        logger.debug(f"Real odds fetch failed: {e}")
        return None


async def calculate_match_predictability(match: Dict) -> float:
    """
    Calculate how easy a match is to predict
    Higher score = easier to predict (clear favorite, form gap, etc.)
    Uses real odds when available; otherwise model-derived implied odds.
    """
    try:
        home_team = match["home_team"]["name"]
        away_team = match["away_team"]["name"]
        
        # Try to get REAL odds first
        odds = await get_odds_consensus(home_team, away_team, fixture_id=match.get("fixture_id"))
        if not odds:
            # No real odds — return neutral predictability instead of fabricating odds
            return 50.0
        home_odds = odds["1X2_odds"]["home_win"] or 2.5
        away_odds = odds["1X2_odds"]["away_win"] or 2.5
        
        # Calculate odds differential (bigger gap = easier to predict)
        odds_gap = abs(home_odds - away_odds)
        
        # Odds score: Lower odds for favorite = higher predictability
        min_odds = min(home_odds, away_odds)
        if min_odds < 1.50:
            odds_score = 100  # Very strong favorite
        elif min_odds < 1.80:
            odds_score = 85   # Strong favorite
        elif min_odds < 2.20:
            odds_score = 70   # Moderate favorite
        else:
            odds_score = 50   # Balanced game
        
        # Form differential (simulated - in production get real data)
        home_form = await analyze_deep_team_form(match["home_team"]["id"], home_team, True)
        away_form = await analyze_deep_team_form(match["away_team"]["id"], away_team, False)
        
        form_gap = abs(home_form["momentum"]["momentum_score"] - away_form["momentum"]["momentum_score"])
        form_score = min(form_gap, 50)  # Cap at 50 points
        
        # League quality (top leagues = more predictable)
        top_leagues = ["Premier League", "La Liga", "Serie A", "Bundesliga", "Ligue 1"]
        league_score = 30 if match["league"]["name"] in top_leagues else 10
        
        # Home advantage factor
        home_advantage_score = 15
        
        # Total predictability score
        predictability = odds_score + form_score + league_score + home_advantage_score
        
        return predictability
        
    except Exception as e:
        logger.error(f"Error calculating predictability: {e}")
        return 50.0  # Default medium predictability

async def calculate_expected_goals_advanced(home_form: Dict, away_form: Dict, h2h: Dict) -> Dict[str, float]:
    """Calculate xG using a Poisson blend.

    Expected goals for each side = weighted mean of the side's attacking output
    and the opponent's defensive leakiness, blended with recent H2H volume.

    Previous bug: opponent's goals-conceded was wrapped in `(3 - conceded)`
    which INVERTED the sign — a leaky defence then *reduced* the opposing
    xG instead of increasing it.
    """
    home_scored = home_form["scoring_trends"]["avg_goals_scored"]
    home_conceded = home_form["scoring_trends"]["avg_goals_conceded"]
    away_scored = away_form["scoring_trends"]["avg_goals_scored"]
    away_conceded = away_form["scoring_trends"]["avg_goals_conceded"]
    # Iter 144b — H2H is a bonus signal but not essential.  If we have
    # no H2H meetings (low-tier cup or first encounter), fall back to a
    # tournament-average ~2.6 g/g and let team form do the heavy
    # lifting.  Previously this raised KeyError and the entire
    # prediction returned None — wiping out predictions for any fixture
    # whose H2H history isn't ingested yet.
    #
    # Iter 55 — prefer the FULL H2H history's avg goals from
    # `h2h_features` when available (up to 25 meetings) rather than the
    # last-5 sample.  Also applies the per-side xG delta from
    # `h2h_engine.compute_h2h_adjustments` (±0.25 g per side).
    feats = (h2h or {}).get("h2h_features") or {}
    if feats and feats.get("h2h_total_matches", 0) >= 3:
        h2h_avg = float(feats.get("h2h_avg_total_goals") or 2.6)
    else:
        last5 = (h2h or {}).get("last_5_meetings") or {}
        h2h_avg = last5.get("avg_goals")
        if not isinstance(h2h_avg, (int, float)) or h2h_avg <= 0:
            h2h_avg = 2.6  # global xG-volume prior

    # Home xG = home attack + away defensive leakiness + H2H volume signal
    home_xg = (
        home_scored * 0.5
        + away_conceded * 0.35
        + (h2h_avg / 2) * 0.15
    )
    away_xg = (
        away_scored * 0.5
        + home_conceded * 0.35
        + (h2h_avg / 2) * 0.15
    )

    # Small home-field bump (~0.15 goals) — recognised empirical edge
    home_xg += 0.15

    # Iter 55 — apply H2H-side xG shift (bounded to ±0.25 per side).
    h2h_adj_calc = (h2h or {}).get("h2h_adjustments") or {}
    if h2h_adj_calc:
        home_xg += float(h2h_adj_calc.get("home_xg_delta") or 0.0)
        away_xg += float(h2h_adj_calc.get("away_xg_delta") or 0.0)

    return {
        "home_xg": round(max(home_xg, 0.25), 2),
        "away_xg": round(max(away_xg, 0.25), 2),
        "total_xg": round(max(home_xg, 0.25) + max(away_xg, 0.25), 2),
    }


# ──────────────────────────────────────────────────────────────────────
# Iter 134 — Context-aware prediction nudges
# ──────────────────────────────────────────────────────────────────────
# Bounded ±6pp post-processing pass that bumps each market's confidence
# up/down using:
#   - Per-team home/away splits, HT/2H goal timing, scoring rates, streaks
#     (compute_market_nudge in context_nudges.py)
#   - Aiscore league pressure overlay for motivated teams
# Defensive: any failure logs at DEBUG and leaves predictions untouched.

async def _apply_context_nudges_to_markets(
    markets: list,
    home_id: Optional[int],
    away_id: Optional[int],
    league_id: Optional[int],
    home_name: str,
    away_name: str,
    league_name: str,
) -> None:
    """In-place: nudge each market's confidence by a bounded ±6pp delta
    using per-team stats + Aiscore league pressure.

    Works for both Pydantic `PredictionMarket` instances AND raw dict
    markets (used by /api/predictions/top15 inline build).  Defensive:
    any failure logs at DEBUG and leaves markets untouched.
    """
    try:
        if not markets:
            return
        season = 2025  # API-Sports current season

        home_stats = away_stats = None
        if API_FOOTBALL_KEY and league_id and home_id and away_id:
            try:
                from team_statistics import TeamStatisticsAnalyzer
                tsa = TeamStatisticsAnalyzer(API_FOOTBALL_KEY)
                home_stats, away_stats = await asyncio.gather(
                    asyncio.to_thread(tsa.get_team_statistics, home_id, league_id, season),
                    asyncio.to_thread(tsa.get_team_statistics, away_id, league_id, season),
                    return_exceptions=False,
                )
            except Exception as e:
                logger.debug(f"nudge: team stats fetch failed: {e}")

        home_pressure = away_pressure = None
        try:
            provider = get_aiscore_provider(db)
            home_pressure, away_pressure = await asyncio.gather(
                provider.get_league_pressure(home_name, league_name),
                provider.get_league_pressure(away_name, league_name),
                return_exceptions=False,
            )
        except Exception as e:
            logger.debug(f"nudge: aiscore pressure fetch failed: {e}")

        if not (home_stats or away_stats or home_pressure or away_pressure):
            return

        from prediction_math import risk_from_confidence as _risk_local

        def _get(mk, key, default=None):
            if hasattr(mk, key):
                return getattr(mk, key)
            if isinstance(mk, dict):
                return mk.get(key, default)
            return default

        def _set(mk, key, val):
            if hasattr(mk, key) and not isinstance(mk, dict):
                setattr(mk, key, val)
            elif isinstance(mk, dict):
                mk[key] = val

        nudged_count = 0
        for mk in markets:
            try:
                mt = _get(mk, "market_type", "") or ""
                pred_text = _get(mk, "prediction", "") or ""
                result = compute_market_nudge(
                    market=mt,
                    home_stats=home_stats,
                    away_stats=away_stats,
                    home_pressure=home_pressure,
                    away_pressure=away_pressure,
                    prediction_text=pred_text,
                )
                nudge = result.get("nudge_pp") or 0.0
                if abs(nudge) < 0.5:
                    continue
                base = float(_get(mk, "confidence", 50.0) or 50.0)
                new_conf = max(1.0, min(99.0, base + nudge))
                if abs(new_conf - base) < 0.1:
                    continue
                _set(mk, "confidence", round(new_conf, 1))
                _set(mk, "risk_level", _risk_local(new_conf))
                _set(mk, "confidence_base", round(base, 1))
                _set(mk, "confidence_nudge_pp", round(nudge, 2))
                direction = "↑" if nudge > 0 else "↓"
                signals = result.get("signals") or []
                top_signal = max(
                    signals,
                    key=lambda s: abs(s.get("applied_pp", 0)),
                    default=None,
                ) if signals else None
                tag = f"{direction}{abs(nudge):.1f}pp ctx-nudge"
                if top_signal and top_signal.get("name"):
                    tag += f" ({top_signal['name']})"
                old_rat = _get(mk, "rationale", "") or ""
                _set(mk, "rationale", old_rat + f" [{tag}]")
                nudged_count += 1
            except Exception as e:
                logger.debug(f"nudge per-market failed: {e}")
        if nudged_count:
            logger.info(
                f"ctx-nudge: {nudged_count}/{len(markets)} markets nudged "
                f"({home_name} vs {away_name})"
            )
    except Exception as e:
        logger.debug(f"nudge pass failed: {e}")


async def _apply_context_nudges_to_prediction(
    prediction: Prediction, match: Match
) -> Prediction:
    """Pydantic-model wrapper around _apply_context_nudges_to_markets."""
    if not prediction or not prediction.markets:
        return prediction
    await _apply_context_nudges_to_markets(
        markets=prediction.markets,
        home_id=getattr(match.home_team, "id", None),
        away_id=getattr(match.away_team, "id", None),
        league_id=getattr(match.league, "id", None),
        home_name=getattr(match.home_team, "name", "") or "",
        away_name=getattr(match.away_team, "name", "") or "",
        league_name=getattr(match.league, "name", "") or "",
    )
    return prediction


async def generate_prediction_with_external_sources(match: Match) -> Optional[Prediction]:
    """
    Generate predictions using REAL external sources + internal analysis.

    Iter 134j — Returns None when real form / xG / H2H can't be
    produced from real data. Callers MUST skip rather than fabricate.
    """
    
    logger.info(f"Generating prediction with external sources for {match.home_team.name} vs {match.away_team.name}")
    
    # Step 1: Get aggregated predictions from external sources
    external_data = await get_aggregated_prediction(
        match.home_team.name,
        match.away_team.name,
        match.league.name
    )
    
    # Step 2: Get internal analysis data — REAL data required.
    home_form = await analyze_deep_team_form(match.home_team.id, match.home_team.name, True)
    away_form = await analyze_deep_team_form(match.away_team.id, match.away_team.name, False)
    if not home_form or not away_form:
        logger.info(
            f"⛔ external-pred skipped (no real form) fid={match.fixture_id} "
            f"{match.home_team.name} vs {match.away_team.name}"
        )
        return None
    h2h = await analyze_h2h_deep(
        match.home_team.name, match.away_team.name,
        home_id=getattr(match.home_team, "id", None),
        away_id=getattr(match.away_team, "id", None),
        upcoming_ctx=_upcoming_ctx_for_match(match),
        upcoming_kickoff_iso=getattr(match, "date", None),
    ) or {}
    tactical = await analyze_tactical_matchup(match.home_team.name, match.away_team.name) or {}
    try:
        xg = await calculate_expected_goals_advanced(home_form, away_form, h2h)
    except Exception as e:
        logger.warning(f"xG calc failed: {e}")
        return None
    
    markets = []
    
    if external_data and external_data.get("markets"):
        # We have external predictions - use them!
        logger.info(f"Using external predictions from {external_data['total_sources']} sources: {external_data['sources_used']}")
        
        from prediction_math import cap_confidence as cap_confidence_local, risk_from_confidence as _risk_local

        for market_type, market_data in external_data["markets"].items():
            # Build rationale that includes sources
            sources_text = ", ".join(market_data["sources"])
            vote_count = market_data["vote_count"]
            
            # Create detailed rationale
            if market_type == "1X2" or market_type == "1X2 Match Result":
                rationale = f"Consensus from {vote_count} sources ({sources_text}): {market_data['prediction']}. "
                rationale += f"Internal xG analysis ({xg['home_xg']}-{xg['away_xg']}) supports this outcome. "
                rationale += "H2H record and current form differential align with external consensus."
                
            elif "Over/Under" in market_type:
                h2h_avg = ((h2h.get("last_5_meetings") or {}).get("avg_goals"))
                rationale = f"Aggregated from {vote_count} expert sources ({sources_text}). "
                rationale += f"Expected goals: {xg['total_xg']}."
                if h2h_avg is not None:
                    rationale += f" H2H average: {h2h_avg} goals."
                rationale += " Both teams' scoring trends support this prediction."
                
            elif market_type == "BTTS":
                btts_pct = ((h2h.get("last_5_meetings") or {}).get("btts_percentage"))
                rationale = f"Consensus from {vote_count} sources ({sources_text}). "
                if btts_pct is not None:
                    rationale += f"BTTS occurred in {btts_pct}% of recent H2H meetings. "
                rationale += f"Home xG: {xg['home_xg']}, Away xG: {xg['away_xg']}."
                
            else:
                rationale = f"Prediction based on {vote_count} external sources: {sources_text}. Confidence validated by internal metrics."
            
            capped_conf = cap_confidence_local(market_data["confidence"])
            markets.append(PredictionMarket(
                market_type=market_type,
                prediction=market_data["prediction"],
                confidence=capped_conf,
                risk_level=_risk_local(capped_conf),
                rationale=rationale
            ))
        
        # Add Double Chance based on 1X2 prediction (enforces DC ≥ 1X2 confidence)
        from prediction_math import (
            cap_confidence as _cap, risk_from_confidence as _risk,
            top_correct_scores as _tcs,
        )
        x2_market = next((m for m in markets if "1X2" in m.market_type), None)
        if x2_market:
            if "Home Win" in x2_market.prediction:
                dc_pred = "Home Win or Draw"
            elif "Away Win" in x2_market.prediction:
                dc_pred = "Away Win or Draw"
            else:
                dc_pred = "Home Win or Draw"
            dc_conf = _cap(x2_market.confidence + 12)  # DC is always safer than 1X2
            markets.append(PredictionMarket(
                market_type="Double Chance",
                prediction=dc_pred,
                confidence=dc_conf,
                risk_level=_risk(dc_conf),
                rationale=f"Safer two-way cover derived from the consensus 1X2 pick ({x2_market.prediction}).",
            ))

        # Add Correct Score (Poisson grid — no more 5-5 nonsense)
        cs_list = _tcs(xg.get("home_xg", 1.4), xg.get("away_xg", 1.2), top_n=3)
        cs_pred = " or ".join([s["score"] for s in cs_list[:3]]) or "1-1"
        # Sum top-3 cell probabilities (the market is "any of these three"),
        # capped at 35.  Was clamped to 45..60 which produced uniform
        # confidences across very different fixtures.
        cs_top3_sum = sum(s.get("confidence", 0) for s in cs_list[:3])
        cs_conf = round(min(cs_top3_sum, 35.0), 1)
        cs_breakdown = ", ".join([f"{s['score']} ({s['confidence']:.1f}%)" for s in cs_list[:3]])
        markets.append(PredictionMarket(
            market_type="Correct Score",
            prediction=cs_pred,
            confidence=cs_conf,
            risk_level="High",
            rationale=f"Poisson grid (H xG {xg.get('home_xg',1.4):.2f} vs A xG {xg.get('away_xg',1.2):.2f}). Top-3: {cs_breakdown}.",
        ))
        
    else:
        # No external data available - fall back to internal algorithm
        logger.warning(f"No external predictions available, using internal algorithm for {match.home_team.name} vs {match.away_team.name}")
        
        # Use the internal professional algorithm (existing code)
        return await generate_professional_prediction(match)
    
    # === Self-learning calibration pass ===
    # Mirrors the calibration done in generate_professional_prediction.
    # Without this, the external-aggregator path (used by elite-week
    # inline generation) would surface raw scraped confidences without
    # the platform-wide accuracy correction applied to every other
    # path.  Iter 54 — wired so confidences are consistent regardless
    # of which path generated them.
    try:
        from calibration import (
            get_calibration_for_market_league,
            get_team_calibration,
            calibrate_confidence,
            calibration_key,
        )
        from prediction_math import (
            cap_confidence as _cap_local,
            risk_from_confidence as _risk_local,
        )
        league_name = match.league.name if getattr(match, "league", None) else None
        league_id = match.league.id if getattr(match, "league", None) else None
        home_name = match.home_team.name if getattr(match, "home_team", None) else None
        away_name = match.away_team.name if getattr(match, "away_team", None) else None
        team_table = await get_team_calibration(db, home_name, away_name)
        cal_cache: Dict[str, Dict] = {}
        for m in markets:
            # Iter 209 — direction-aware BTTS calibration (Yes vs No
            # bucketed separately).  Non-BTTS markets get the raw key.
            mt = calibration_key(m.market_type, getattr(m, "prediction", None))
            if mt not in cal_cache:
                cal_cache[mt] = await get_calibration_for_market_league(
                    db, mt, league_name, league_id=league_id,
                )
            raw_c = m.confidence
            new_c = calibrate_confidence(
                raw_c, cal_cache[mt],
                league_name=league_name, market_type=mt,
                team_table=team_table,
                home_team=home_name, away_team=away_name,
                league_id=league_id,
            )
            new_c = _cap_local(new_c)
            # Iter 145l — preserve the raw + delta so the UI can show
            # "model adjusted ±X.Ypp from historical miss-rate".
            m.raw_confidence = round(raw_c, 1)
            delta = round(new_c - raw_c, 1)
            m.calibration_pp = delta if abs(delta) >= 0.1 else 0.0
            if new_c != raw_c:
                m.confidence = new_c
                m.risk_level = _risk_local(new_c)
    except Exception as e:
        logger.debug(f"External-path calibration skipped: {e}")

    prediction = Prediction(
        match_id=match.id,
        fixture_id=match.fixture_id,
        markets=markets,
        generated_at=datetime.now(timezone.utc).isoformat(),
        form_analysis={
            "home": home_form,
            "away": away_form,
            "xg_analysis": xg,
            "external_sources": external_data.get("sources_used", []) if external_data else []
        },
        h2h_analysis=h2h
    )

    # Iter 134 — context-aware nudges (bounded ±6pp per market)
    prediction = await _apply_context_nudges_to_prediction(prediction, match)

    return prediction


def _safe_form_default() -> Dict[str, Any]:
    """REMOVED (Iter 134j).  Raises so any future regression that
    relies on this fabricated baseline ("2W-1D-2L, 6/6 goals") fails
    loudly instead of silently misrepresenting form to users."""
    raise RuntimeError(
        "_safe_form_default() is removed — when real form is missing the "
        "prediction MUST be skipped, never fabricated."
    )


def _safe_h2h_default() -> Dict[str, Any]:
    """REMOVED (Iter 134j).  Same reasoning as _safe_form_default."""
    raise RuntimeError(
        "_safe_h2h_default() is removed — when real H2H is missing the "
        "prediction MUST omit H2H, never fabricate 1-1/2-1 scorelines."
    )


def _safe_tactical_default() -> Dict[str, Any]:
    """REMOVED (Iter 134j).  We have no real tactical data source — the
    Tactical section is now omitted entirely instead of stubbed."""
    raise RuntimeError("_safe_tactical_default() removed — omit tactical section.")


def _safe_stakes_default() -> Dict[str, Any]:
    """REMOVED (Iter 134j).  Stakes / motivation now sourced from real
    Aiscore league pressure or omitted."""
    raise RuntimeError("_safe_stakes_default() removed — use real pressure data or omit.")


def _safe_odds_default() -> Dict[str, Any]:
    return {
        "1X2_odds": {"home_win": 2.5, "draw": 3.2, "away_win": 2.8},
        "over_under_2_5": {"over": 1.9, "under": 1.9},
        "btts": {"yes": 1.85, "no": 1.95},
        "consensus_confidence": "synthetic",
        "source": "fallback",
    }


def _coalesce(value, default):
    """Return value if it's a non-empty dict, else the default."""
    return value if isinstance(value, dict) and value else default


def _ensure_form_keys(form: Dict[str, Any]) -> Dict[str, Any]:
    """Pass-through normaliser — no longer fabricates missing keys."""
    return form if isinstance(form, dict) else {}


def _ensure_h2h_keys(h2h: Dict[str, Any]) -> Dict[str, Any]:
    """Pass-through normaliser — no longer fabricates missing keys."""
    return h2h if isinstance(h2h, dict) else {}


async def generate_professional_prediction(match: Match) -> Optional[Prediction]:
    """
    Professional betting analysis backed STRICTLY by real data.

    Iter 134j — Hardened against silent fabrication:
      - When real home form or away form is unavailable, the function
        returns None.  Callers MUST handle None by skipping the match
        rather than emitting a misrepresented prediction.
      - Tactical / Stakes / H2H sections are OMITTED when the
        underlying data source returns nothing (no hardcoded stub).
      - Odds calibration only fires when real odds are present.
    Markets carry `_data_source: ["db.matches", "aiscore", "api-sports"]`
    so the frontend can surface a "Live data" badge.

    Auto-learning: every confidence is calibrated against
    `db.market_calibration` (per market_type, per 5pp bucket) so the
    model self-corrects over time.
    """

    # Step 1: Deep Data Collection — each call wrapped, missing real
    # data short-circuits the entire prediction.
    async def _safe_call(coro):
        try:
            return await coro
        except Exception as e:
            logger.warning(f"professional pred sub-call failed: {e}")
            return None

    home_form = await _safe_call(
        analyze_deep_team_form(match.home_team.id, match.home_team.name, True)
    )
    away_form = await _safe_call(
        analyze_deep_team_form(match.away_team.id, match.away_team.name, False)
    )
    # HARD GATE — no real form on either side → skip the entire prediction.
    if not home_form or not away_form:
        logger.info(
            f"⛔ professional pred skipped (no real form) fid={match.fixture_id} "
            f"{match.home_team.name} vs {match.away_team.name}"
        )
        return None
    home_form = _ensure_form_keys(home_form)
    away_form = _ensure_form_keys(away_form)
    h2h      = _ensure_h2h_keys(await _safe_call(
        analyze_h2h_deep(
            match.home_team.name, match.away_team.name,
            home_id=getattr(match.home_team, "id", None),
            away_id=getattr(match.away_team, "id", None),
            upcoming_ctx=_upcoming_ctx_for_match(match),
            upcoming_kickoff_iso=getattr(match, "date", None),
        )
    ) or {})
    tactical = await _safe_call(
        analyze_tactical_matchup(match.home_team.name, match.away_team.name)
    ) or {}
    stakes   = await _safe_call(
        analyze_match_stakes(match.home_team.name, match.away_team.name, match.league.name)
    ) or {}
    odds     = await _safe_call(
        get_odds_consensus(match.home_team.name, match.away_team.name, fixture_id=match.fixture_id)
    ) or {}
    try:
        xg = await calculate_expected_goals_advanced(home_form, away_form, h2h)
    except Exception as e:
        logger.warning(f"xG calc failed: {e}")
        return None

    # Iter 56 — Scope-aware team form.  When upcoming = continental (UCL/UEL/UECL),
    # boost xG using the DOMESTIC league form of both teams (which reflects
    # true current shape) and apply a small bounded 1X2 nudge.  No-op for
    # domestic fixtures.
    scope_snapshot: Dict[str, Any] = {}
    try:
        _upcoming_ctx = _upcoming_ctx_for_match(match)
        if _upcoming_ctx == "CONTINENTAL_CLUB":
            from team_scope_form import build_team_scope_form, compute_scope_form_delta
            hid = getattr(match.home_team, "id", None)
            aid = getattr(match.away_team, "id", None)
            if hid and aid:
                sf_h = await build_team_scope_form(
                    db, int(hid), upcoming_ctx=_upcoming_ctx,
                    upcoming_kickoff_iso=getattr(match, "date", None),
                )
                sf_a = await build_team_scope_form(
                    db, int(aid), upcoming_ctx=_upcoming_ctx,
                    upcoming_kickoff_iso=getattr(match, "date", None),
                )
                sf_delta = compute_scope_form_delta(sf_h, sf_a, upcoming_ctx=_upcoming_ctx)
                if sf_delta.get("applied"):
                    xg["home_xg"] = round(max(0.25, float(xg.get("home_xg") or 0.0)
                                              + float(sf_delta.get("home_xg_delta") or 0.0)), 2)
                    xg["away_xg"] = round(max(0.25, float(xg.get("away_xg") or 0.0)
                                              + float(sf_delta.get("away_xg_delta") or 0.0)), 2)
                    xg["total_xg"] = round(xg["home_xg"] + xg["away_xg"], 2)
                    # Inject scope-form 1X2 deltas into the h2h adjustment
                    # payload so `prediction_math.compute_win_probs` picks
                    # them up alongside the H2H shifts (both go through the
                    # same p_home_delta / p_draw_delta / p_away_delta path).
                    _ha = (h2h.get("h2h_adjustments") if isinstance(h2h, dict) else None) or {}
                    _ha["p_home_delta"] = float(_ha.get("p_home_delta") or 0.0) + float(sf_delta.get("p_home_delta") or 0.0)
                    _ha["p_draw_delta"] = float(_ha.get("p_draw_delta") or 0.0) + float(sf_delta.get("p_draw_delta") or 0.0)
                    _ha["p_away_delta"] = float(_ha.get("p_away_delta") or 0.0) + float(sf_delta.get("p_away_delta") or 0.0)
                    if isinstance(h2h, dict):
                        h2h["h2h_adjustments"] = _ha
                    scope_snapshot = {
                        "applied": True, "upcoming_ctx": _upcoming_ctx,
                        "home_domestic": sf_h["domestic"], "away_domestic": sf_a["domestic"],
                        "home_continental": sf_h["continental"], "away_continental": sf_a["continental"],
                        "adjustments": {
                            "home_xg_delta": sf_delta.get("home_xg_delta"),
                            "away_xg_delta": sf_delta.get("away_xg_delta"),
                            "p_home_delta": sf_delta.get("p_home_delta"),
                            "p_draw_delta": sf_delta.get("p_draw_delta"),
                            "p_away_delta": sf_delta.get("p_away_delta"),
                        },
                        "audit": sf_delta.get("audit", []) + sf_h.get("audit", []),
                    }
                else:
                    scope_snapshot = {"applied": False, "upcoming_ctx": _upcoming_ctx,
                                       "reason": sf_delta.get("reason")}
    except Exception as _sf_e:  # noqa: BLE001
        logger.debug(f"scope-form skipped for classic: {_sf_e}")

    # Step 2: Calculate Form Differential (like a pro)
    home_momentum = home_form["momentum"]["momentum_score"]
    away_momentum = away_form["momentum"]["momentum_score"]
    momentum_diff = home_momentum - away_momentum
    
    # Home advantage factor (worth 0.3-0.5 goals in betting analysis)
    home_advantage = 15  # percentage points
    
    # Step 3: Build Consensus Predictions — all 1X2-family markets share the
    # same canonical probability triple so they can never contradict each other.
    from prediction_math import (
        compute_win_probs, match_result_pick, dnb_pick, double_chance_pick,
        enforce_hierarchy, cap_confidence, risk_from_confidence, top_correct_scores,
        over_under_probs, btts_probs,
    )
    markets = []

    p_home, p_draw, p_away = compute_win_probs(home_form, away_form, h2h, odds) or (None, None, None)
    if p_home is None:
        # Iter 207b — no real momentum/odds data → skip 1X2, DNB, DC.
        logger.warning(
            "compute_win_probs returned None — no real momentum or odds; "
            "skipping 1X2/DNB/Double-Chance markets for this fixture."
        )
        return markets

    # === 1X2 MATCH RESULT ===
    result_pred, c_1x2_raw = match_result_pick(p_home, p_draw, p_away)
    _, c_dnb_raw = dnb_pick(p_home, p_draw, p_away)
    dc_pred_text, c_dc_raw = double_chance_pick(p_home, p_draw, p_away)

    c_1x2_raw, c_dnb_raw, c_dc_raw = enforce_hierarchy(c_1x2_raw, c_dnb_raw, c_dc_raw)
    c_1x2 = cap_confidence(c_1x2_raw)
    c_dnb = cap_confidence(c_dnb_raw)
    c_dc = cap_confidence(c_dc_raw)
    result_confidence = c_1x2

    markets.append(PredictionMarket(
        market_type="1X2 Match Result",
        prediction=result_pred,
        confidence=c_1x2,
        risk_level=risk_from_confidence(c_1x2),
        rationale=(
            f"Model probability H {p_home*100:.1f}% / D {p_draw*100:.1f}% / A {p_away*100:.1f}%. "
            f"H2H last 5: {(h2h.get('last_5_meetings') or {}).get('home_wins',0)}W–"
            f"{(h2h.get('last_5_meetings') or {}).get('draws',0)}D–"
            f"{(h2h.get('last_5_meetings') or {}).get('away_wins',0)}L."
        ),
    ))

    dnb_pred_text, _ = dnb_pick(p_home, p_draw, p_away)
    markets.append(PredictionMarket(
        market_type="Draw No Bet (DNB)",
        prediction=dnb_pred_text,
        confidence=c_dnb,
        risk_level=risk_from_confidence(c_dnb),
        rationale=f"Stake refunded on draw. Win-side share: {c_dnb:.1f}% ({result_pred.split(' ')[0]}).",
    ))

    # === OVER/UNDER 2.5 ===
    # Iter 248 audit — replaced the 6-boolean heuristic that only
    # produced a 0-100 factor-count with a proper Poisson probability
    # integral using the pre-computed xG.  Confidence is now the actual
    # model probability * 100 (clamped by CONF_FLOOR/CEIL), which lets
    # calibration.py align it against historical hit rate cleanly.
    home_xg = xg.get("home_xg")
    away_xg = xg.get("away_xg")
    if isinstance(home_xg, (int, float)) and isinstance(away_xg, (int, float)) and home_xg > 0 and away_xg > 0:
        p_over_25, p_under_25 = over_under_probs(home_xg, away_xg, 2.5)
        if p_over_25 >= p_under_25:
            ou_pred = "Over 2.5 Goals"
            ou_conf = cap_confidence(p_over_25 * 100)
            ou_rationale = (
                f"Poisson P(Over 2.5) = {p_over_25*100:.1f}% "
                f"(H xG {home_xg:.2f}, A xG {away_xg:.2f}, total λ = {home_xg + away_xg:.2f})."
            )
        else:
            ou_pred = "Under 2.5 Goals"
            ou_conf = cap_confidence(p_under_25 * 100)
            ou_rationale = (
                f"Poisson P(Under 2.5) = {p_under_25*100:.1f}% "
                f"(H xG {home_xg:.2f}, A xG {away_xg:.2f}, total λ = {home_xg + away_xg:.2f})."
            )
        markets.append(PredictionMarket(
            market_type="Over/Under 2.5",
            prediction=ou_pred,
            confidence=ou_conf,
            risk_level=risk_from_confidence(ou_conf),
            rationale=ou_rationale,
        ))

    # === BTTS ===
    # Iter 248 audit — replaced the 6-boolean heuristic that collapsed
    # to a near-uniform 50% BTTS confidence whenever xG or H2H stats
    # were missing (defaults like `xg.get('home_xg', 1.4)` and
    # `btts_percentage, 50` caused the "uniform BTTS" bug documented in
    # the handoff).  Now compute BTTS analytically from the same
    # Poisson lambdas we already trust for O/U and Correct Score.
    if isinstance(home_xg, (int, float)) and isinstance(away_xg, (int, float)) and home_xg > 0 and away_xg > 0:
        import math as _math
        p_btts_yes, p_btts_no = btts_probs(home_xg, away_xg)
        if p_btts_yes >= p_btts_no:
            btts_pred = "Yes - Both Teams to Score"
            btts_conf = cap_confidence(p_btts_yes * 100)
            btts_rationale = (
                f"Poisson P(BTTS = Yes) = {p_btts_yes*100:.1f}%  "
                f"[P(H≥1) = {(1 - _math.exp(-home_xg))*100:.1f}%, "
                f"P(A≥1) = {(1 - _math.exp(-away_xg))*100:.1f}%]."
            )
        else:
            btts_pred = "No - At Least One Team Fails to Score"
            btts_conf = cap_confidence(p_btts_no * 100)
            btts_rationale = (
                f"Poisson P(BTTS = No) = {p_btts_no*100:.1f}%  "
                f"(low xG on at least one side — H {home_xg:.2f}, A {away_xg:.2f})."
            )
        # Iter 77 — Veto Yes-side picks in leagues whose historical
        # live hit rate for BTTS Yes < 40% (post-mortem: Malawi Super
        # League, Argentine lower divisions, small women's leagues etc.).
        # Only the Yes side is dropped — No-side picks stay because
        # the "low-scoring league" pattern makes them safer, not worse.
        veto_yes = False
        if btts_pred.lower().startswith("yes"):
            try:
                from market_league_veto import is_yes_side_vetoed as _yes_vetoed
                _lg_name = (
                    getattr(getattr(match, "league", None), "name", None)
                    if match else None
                )
                veto_yes = await _yes_vetoed(
                    db, "Both Teams to Score (BTTS)", _lg_name
                )
            except Exception as _ve:
                logger.debug(f"BTTS veto lookup skipped: {_ve}")
        if not veto_yes:
            markets.append(PredictionMarket(
                market_type="Both Teams to Score (BTTS)",
                prediction=btts_pred,
                confidence=btts_conf,
                risk_level=risk_from_confidence(btts_conf),
                rationale=btts_rationale,
            ))

    # === DOUBLE CHANCE ===
    markets.append(PredictionMarket(
        market_type="Double Chance",
        prediction=dc_pred_text,
        confidence=c_dc,
        risk_level=risk_from_confidence(c_dc),
        rationale=f"Safest 1X2-family pick. Covers {dc_pred_text.lower()} — {c_dc:.1f}% of outcomes.",
    ))

    # === CORRECT SCORE (Poisson grid) ===
    cs_list = top_correct_scores(xg.get("home_xg", 1.4), xg.get("away_xg", 1.2), top_n=3)
    # Sum top-3 cell probabilities (market is "any of these three"),
    # capped at 35.  See `extended_markets.correct_score_market` for
    # the same fix in the alternate code path.
    cs_top3_sum = sum(s.get("confidence", 0) for s in cs_list[:3])
    cs_confidence = round(min(cs_top3_sum, 35.0), 1)
    cs_pred = " or ".join([s["score"] for s in cs_list[:3]]) or "1-1"
    cs_breakdown = ", ".join([f"{s['score']} ({s['confidence']:.1f}%)" for s in cs_list[:3]])
    markets.append(PredictionMarket(
        market_type="Correct Score",
        prediction=cs_pred,
        confidence=cs_confidence,
        risk_level="High",
        rationale=(
            f"Poisson grid (H xG {xg.get('home_xg',1.4):.2f} vs A xG {xg.get('away_xg',1.2):.2f}). "
            f"Top-3: {cs_breakdown}."
        ),
    ))

    # === ASIAN HANDICAP ===
    gap = p_home - p_away
    if gap > 0.25:
        ah_pred = "Home -1.5" if gap > 0.4 else "Home -0.5"
        ah_conf_raw = (p_home / (p_home + p_away)) * 100 - (15 if gap <= 0.4 else 25)
        ah_rationale = f"Home favourite by {gap*100:.0f}pp gap. Cover line: {ah_pred}."
    elif gap < -0.25:
        ah_pred = "Away -1.5" if gap < -0.4 else "Away -0.5"
        ah_conf_raw = (p_away / (p_home + p_away)) * 100 - (15 if gap >= -0.4 else 25)
        ah_rationale = f"Away favourite by {abs(gap)*100:.0f}pp gap. Cover line: {ah_pred}."
    else:
        ah_pred = "Home 0.0 (Draw No Bet)"
        ah_conf_raw = c_dnb
        ah_rationale = "Balanced matchup — 0-line Asian Handicap reduces risk."
    ah_conf = cap_confidence(ah_conf_raw)
    markets.append(PredictionMarket(
        market_type="Asian Handicap",
        prediction=ah_pred,
        confidence=ah_conf,
        risk_level=risk_from_confidence(ah_conf),
        rationale=ah_rationale,
    ))

    # === HALFTIME MARKETS (data-driven: derived from xG, ~45% of FT goals land by HT) ===
    # Mirrors the inline HT logic in get_top_predictions so every prediction
    # surface (Today, Big Leagues, Elite Week) emits the same HT trio.
    try:
        import math as _math
        lam_h_ht = float(xg.get("home_xg", 1.4)) * 0.45
        lam_a_ht = float(xg.get("away_xg", 1.2)) * 0.45

        def _poi(k, lam):
            return _math.exp(-lam) * (lam ** k) / _math.factorial(k)

        p_h_ht, p_d_ht, p_a_ht = 0.0, 0.0, 0.0
        for _h in range(5):
            for _a in range(5):
                _p = _poi(_h, lam_h_ht) * _poi(_a, lam_a_ht)
                if _h > _a:
                    p_h_ht += _p
                elif _h < _a:
                    p_a_ht += _p
                else:
                    p_d_ht += _p
        _tot = p_h_ht + p_d_ht + p_a_ht
        if _tot > 0:
            p_h_ht, p_d_ht, p_a_ht = p_h_ht / _tot, p_d_ht / _tot, p_a_ht / _tot
        if p_h_ht >= max(p_d_ht, p_a_ht):
            ht_pick, ht_conf = "Home", round(p_h_ht * 100, 1)
        elif p_d_ht >= p_a_ht:
            ht_pick, ht_conf = "Draw", round(p_d_ht * 100, 1)
        else:
            ht_pick, ht_conf = "Away", round(p_a_ht * 100, 1)

        p_over05_ht = 1 - (_math.exp(-lam_h_ht) * _math.exp(-lam_a_ht))
        ou_pick = "Over 0.5" if p_over05_ht >= 0.5 else "Under 0.5"
        ou05_conf = round(100 * max(p_over05_ht, 1 - p_over05_ht), 1)

        p_btts_ht = (1 - _math.exp(-lam_h_ht)) * (1 - _math.exp(-lam_a_ht))
        btts_ht_pick = "Yes" if p_btts_ht >= 0.5 else "No"
        btts_ht_conf = round(100 * max(p_btts_ht, 1 - p_btts_ht), 1)

        def _ht_risk(c):
            return "Low" if c >= 72 else "Medium" if c >= 58 else "High"

        markets.append(PredictionMarket(
            market_type="HT Result",
            prediction=ht_pick,
            confidence=ht_conf,
            risk_level=_ht_risk(ht_conf),
            rationale=(
                f"HT 1X2 (λH={lam_h_ht:.2f}, λA={lam_a_ht:.2f}, share 0.45): "
                f"H {p_h_ht:.1%} · D {p_d_ht:.1%} · A {p_a_ht:.1%}"
            ),
        ))
        markets.append(PredictionMarket(
            market_type="HT O/U 0.5",
            prediction=ou_pick,
            confidence=ou05_conf,
            risk_level=_ht_risk(ou05_conf),
            rationale=f"P(≥1 HT goal) = {p_over05_ht:.1%}",
        ))
        # Iter 77 — Veto HT BTTS Yes picks in leagues where the live
        # hit rate is under 30% (Argentine lower divisions, Japan J2/J3,
        # small nations, etc.).  HT BTTS Yes globally hits just 22%
        # so the underperforming leagues are the biggest drag.
        veto_ht_btts_yes = False
        if str(btts_ht_pick).lower().startswith("yes"):
            try:
                from market_league_veto import is_yes_side_vetoed as _yes_vetoed
                _lg_name = (
                    getattr(getattr(match, "league", None), "name", None)
                    if match else None
                )
                veto_ht_btts_yes = await _yes_vetoed(db, "HT BTTS", _lg_name)
            except Exception as _ve:
                logger.debug(f"HT BTTS veto lookup skipped: {_ve}")
        if not veto_ht_btts_yes:
            markets.append(PredictionMarket(
                market_type="HT BTTS",
                prediction=btts_ht_pick,
                confidence=btts_ht_conf,
                risk_level=_ht_risk(btts_ht_conf),
                rationale=(
                    f"P(both score by HT) = {(1-_math.exp(-lam_h_ht)):.1%}×"
                    f"{(1-_math.exp(-lam_a_ht)):.1%} = {p_btts_ht:.1%}"
                ),
            ))
    except Exception as e:
        logger.debug(f"HT markets in professional pred skipped: {e}")

    # === CORNERS (real league baseline + team variance + Open-Meteo weather) ===
    try:
        from extended_markets import corners_market as _corners_mkt
        # Resolve venue city → weather forecast (Open-Meteo, free, no key)
        match_weather = None
        try:
            from weather_provider import get_match_weather
            venue = getattr(match, "venue", None) or {}
            city = (venue.get("city") if isinstance(venue, dict) else None) or (
                match.league.name.split(" ")[0] if match.league and match.league.name else None
            )
            kickoff_iso = getattr(match, "kickoff_time", None) or getattr(match, "match_time", None)
            if city:
                match_weather = get_match_weather(city, kickoff_iso)
        except Exception as _we:
            logger.debug(f"weather lookup skipped: {_we}")

        _c = _corners_mkt(
            home_form, away_form, match.league.name,
            league_baseline=None,
            lambda_home=xg.get("home_xg"),
            lambda_away=xg.get("away_xg"),
            fixture_id=match.fixture_id,
            weather=match_weather,
        )
        if _c:
            markets.append(PredictionMarket(**_c))
    except Exception as e:
        logger.debug(f"Corners market in professional pred skipped: {e}")

    # === CARDS ===
    try:
        from extended_markets import cards_market as _cards_mkt
        _cc = _cards_mkt(
            home_form, away_form, match.league.name,
            league_baseline=None,
            referee_profile=None,
            lambda_home=xg.get("home_xg"),
            lambda_away=xg.get("away_xg"),
            elo_gap=0,
            fixture_id=match.fixture_id,
        )
        if _cc:
            markets.append(PredictionMarket(**_cc))
    except Exception as e:
        logger.debug(f"Cards market in professional pred skipped: {e}")

    # === FOREBET signal — DISABLED (Iter 145bk) ===
    # Forebet • Match Result + Forebet • Goals Total were producing low
    # signal (0% / 44.8% hit-rate across hundreds of settled samples)
    # and polluting overall stats.  Block removed; the scraper is no
    # longer invoked from professional predictions.

    # === Auto-learning calibration pass ===
    # For each market, soft-blend its raw confidence with the historical hit
    # rate observed in (market, league, bucket) — falling back to global if
    # this league hasn't accumulated enough samples yet.
    # Iter 42: also pull per-team historical rates so home/away bias nudges
    # the calibrated confidence toward team-specific reality.
    try:
        from calibration import (
            get_calibration_for_market_league,
            get_team_calibration,
            calibrate_confidence,
            calibration_key,
        )
        league_name = match.league.name if getattr(match, "league", None) else None
        league_id = match.league.id if getattr(match, "league", None) else None
        home_name = match.home_team.name if getattr(match, "home_team", None) else None
        away_name = match.away_team.name if getattr(match, "away_team", None) else None
        team_table = await get_team_calibration(db, home_name, away_name)
        cal_cache: Dict[str, Dict] = {}
        for m in markets:
            # Iter 209 — direction-aware BTTS calibration.
            mt = calibration_key(m.market_type, getattr(m, "prediction", None))
            if mt not in cal_cache:
                cal_cache[mt] = await get_calibration_for_market_league(
                    db, mt, league_name, league_id=league_id,
                )
            raw_c = m.confidence
            new_c = calibrate_confidence(
                raw_c, cal_cache[mt],
                league_name=league_name, market_type=mt,
                team_table=team_table,
                home_team=home_name, away_team=away_name,
                league_id=league_id,
            )
            new_c = cap_confidence(new_c)
            # Iter 145l — stash raw + signed pp delta for inline UI.
            m.raw_confidence = round(raw_c, 1)
            delta = round(new_c - raw_c, 1)
            m.calibration_pp = delta if abs(delta) >= 0.1 else 0.0
            if new_c != raw_c:
                m.confidence = new_c
                m.risk_level = risk_from_confidence(new_c)
    except Exception as e:
        logger.debug(f"Calibration pass skipped: {e}")

    # === Experimental-market filter ===
    # Hide markets whose recent global hit rate is below 45% (currently
    # Asian Handicap, OU 2.5, HT Result based on settled outcomes).
    # The user can opt-in by appending ?include_experimental=true to
    # the prediction endpoint; this default-hide path simply prevents
    # us from advertising bets that lose money.
    try:
        from calibration import load_calibration_meta
        # Cache the underperforming-markets set on the function object
        # to avoid hitting the DB on every prediction.  Was previously
        # bound to a non-existent `predict_match` symbol — the ensuing
        # NameError was silently swallowed by the try/except, so this
        # filter never actually fired in production.
        if not getattr(generate_professional_prediction, "_underperforming_cache", None):
            _meta = await load_calibration_meta(db)
            generate_professional_prediction._underperforming_cache = set(
                _meta.get("underperforming_markets") or []
            )
        underperforming = generate_professional_prediction._underperforming_cache
        if underperforming:
            filtered = [m for m in markets if m.market_type not in underperforming]
            # Keep at least one market per fixture so the card still
            # renders something — fall back to ALL markets if filter
            # empties the list (shouldn't happen in practice).
            if filtered:
                markets = filtered
    except Exception as e:
        logger.debug(f"Experimental filter skipped: {e}")

    # === Smart-flip for binary symmetric markets ===
    # When calibration legitimately drops a binary market's confidence
    # below 50% (e.g. Over 2.5 calibrating to 36.8% because PL Over
    # picks have been losing), the *opposite* side is the better tip.
    # Flip the prediction direction and use the complementary confidence
    # so the user sees an honest, actionable pick instead of a sub-50%
    # bet-against-the-model.  Only applied to clean binary markets;
    # 1X2 / Asian Handicap / Correct Score are left untouched.
    #
    # Iter 75 — BTTS REMOVED from the flip set.  Post-mortem of 8k picks:
    # "No - Both Teams Won't Score" (flipped) hit only 43.1% while
    # "Yes - Both Teams to Score" (raw) hit 56.4%.  Higher flipped
    # confidence made things WORSE (70-79% flip bucket hit just 39.8%).
    # The Poisson `btts_probs` mathematically returns the larger side —
    # when calibration deflates it below 50% the raw signal was already
    # near 50/50, so inverting amplifies noise rather than correcting it.
    # BTTS markets that end below 50% are now DROPPED (see filter loop
    # after this block) instead of flipped.
    BINARY_FLIPS = {
        "Over/Under 2.5": (("Over 2.5", "Under 2.5"),),
        "HT O/U 0.5": (("Over 0.5", "Under 0.5"),),
    }
    for m in markets:
        if m.confidence >= 50.0 or m.market_type not in BINARY_FLIPS:
            continue
        pred_lower = (m.prediction or "").lower()
        for a, b in BINARY_FLIPS[m.market_type]:
            if a.lower() in pred_lower:
                m.prediction = b
                break
            if b.lower() in pred_lower:
                m.prediction = a
                break
        else:
            continue
        flipped_conf = round(min(100.0 - m.confidence, 75.0), 1)
        m.confidence = max(flipped_conf, 50.0)
        m.risk_level = risk_from_confidence(m.confidence)
        m.rationale = (
            f"[Flipped] Calibration showed the {m.market_type} model leaning the "
            f"other way — historical hit rate disagrees with the raw signal. "
            f"Showing the complementary pick at the calibrated confidence."
        )

    # Iter 75 — Drop BTTS (Full-time + Halftime) picks whose calibrated
    # confidence is below 50%.  Historical grade rate for these was 43%
    # via the removed flip path; dropping is honest and avoids polluting
    # snapshots with coin-flip picks.
    _BTTS_DROP_MARKETS = {"Both Teams to Score (BTTS)", "HT BTTS"}
    markets = [
        m for m in markets
        if not (m.market_type in _BTTS_DROP_MARKETS and m.confidence < 50.0)
    ]

    prediction = Prediction(
        match_id=match.id,
        fixture_id=match.fixture_id,
        markets=markets,
        generated_at=datetime.now(timezone.utc).isoformat(),
        form_analysis={
            "home": home_form,
            "away": away_form,
            "win_probs": {"home": p_home, "draw": p_draw, "away": p_away},
            "xg_analysis": xg,
        },
        h2h_analysis=h2h
    )

    # Iter 134 — context-aware nudges (bounded ±6pp per market)
    prediction = await _apply_context_nudges_to_prediction(prediction, match)

    return prediction

async def generate_halftime_predictions(match: Match) -> HalftimePrediction:
    """Generate data-driven halftime predictions using team form + xG.

    We model the first-half scoring rate as ≈ 0.45 of the match rate
    (empirically, ~45% of FT goals fall before HT across top leagues).
    From the existing 1X2 probabilities we then derive HT-specific
    1X2 / O0.5 / BTTS probabilities and pick the highest-confidence
    outcome for each market. No more uniform "Draw / Over 0.5 / No BTTS".
    """
    import math

    # Pull team stats (same helpers FT flow uses so everything is consistent)
    home_form = await calculate_team_form(match.home_team.id)
    away_form = await calculate_team_form(match.away_team.id)

    # Derive per-team expected goals using same logic as `generate_prediction`.
    # Fall back to neutral values if stats are missing.
    def _xg(f: Any, is_home: bool) -> float:
        try:
            gf = float(f.goals_scored or 0) / max(float(f.matches_played or 1), 1.0)
            ga = float(f.goals_conceded or 0) / max(float(f.matches_played or 1), 1.0)
        except Exception:
            gf, ga = 1.3, 1.3
        base = 0.6 * gf + 0.4 * ga
        # Small home boost
        return max(0.25, base * (1.08 if is_home else 0.96))

    lam_home_ft = _xg(home_form, True)
    lam_away_ft = _xg(away_form, False)
    # HT share of goals — empirical ~0.45 across European leagues
    lam_home_ht = lam_home_ft * 0.45
    lam_away_ht = lam_away_ft * 0.45

    # Pr(home scored 0 / any) using Poisson
    def _p0(lam: float) -> float:
        return math.exp(-lam)

    p_home_0  = _p0(lam_home_ht)
    p_away_0  = _p0(lam_away_ht)
    p_home_1p = 1.0 - p_home_0
    p_away_1p = 1.0 - p_away_0

    # HT Over/Under 0.5  (Over = at least one goal)
    p_over_0_5 = 1.0 - (p_home_0 * p_away_0)
    ht_ou_pick = "Over 0.5" if p_over_0_5 >= 0.5 else "Under 0.5"
    ht_ou_conf = round(100 * max(p_over_0_5, 1 - p_over_0_5), 1)

    # HT BTTS — both teams have ≥1 goal by 45'
    p_ht_btts = p_home_1p * p_away_1p
    ht_btts_pick = "Yes" if p_ht_btts >= 0.5 else "No"
    ht_btts_conf = round(100 * max(p_ht_btts, 1 - p_ht_btts), 1)

    # HT 1X2 via simple independent Poisson assumption
    # P(home leads at HT) ≈ Σ k>m  Pois(k|lam_h) * Pois(m|lam_a), truncate at 4
    def _poisson(k: int, lam: float) -> float:
        return math.exp(-lam) * (lam ** k) / math.factorial(k)

    p_h_lead, p_draw, p_a_lead = 0.0, 0.0, 0.0
    for h in range(5):
        for a in range(5):
            p = _poisson(h, lam_home_ht) * _poisson(a, lam_away_ht)
            if h > a:
                p_h_lead += p
            elif h < a:
                p_a_lead += p
            else:
                p_draw += p
    total = p_h_lead + p_draw + p_a_lead
    if total > 0:
        p_h_lead, p_draw, p_a_lead = p_h_lead / total, p_draw / total, p_a_lead / total

    if p_h_lead >= max(p_draw, p_a_lead):
        ht_pick, ht_conf = "Home", round(100 * p_h_lead, 1)
    elif p_draw >= p_a_lead:
        ht_pick, ht_conf = "Draw", round(100 * p_draw, 1)
    else:
        ht_pick, ht_conf = "Away", round(100 * p_a_lead, 1)

    def _risk(conf: float) -> str:
        if conf >= 72:
            return "Low"
        if conf >= 58:
            return "Medium"
        return "High"

    ht_result = PredictionMarket(
        market_type="HT Result",
        prediction=ht_pick,
        confidence=ht_conf,
        risk_level=_risk(ht_conf),
        rationale=(
            f"HT 1X2 via Poisson (λH={lam_home_ht:.2f}, λA={lam_away_ht:.2f}, "
            f"HT share 0.45): H={p_h_lead:.1%}, D={p_draw:.1%}, A={p_a_lead:.1%}"
        ),
    )
    ht_ou = PredictionMarket(
        market_type="HT O/U 0.5",
        prediction=ht_ou_pick,
        confidence=ht_ou_conf,
        risk_level=_risk(ht_ou_conf),
        rationale=(
            f"P(1+ HT goal) = 1 − e^(−{lam_home_ht:.2f}) · e^(−{lam_away_ht:.2f}) "
            f"= {p_over_0_5:.1%}"
        ),
    )
    ht_btts = PredictionMarket(
        market_type="HT BTTS",
        prediction=ht_btts_pick,
        confidence=ht_btts_conf,
        risk_level=_risk(ht_btts_conf),
        rationale=(
            f"P(both teams score by HT) = {p_home_1p:.1%} × {p_away_1p:.1%} = {p_ht_btts:.1%}"
        ),
    )

    return HalftimePrediction(
        match_id=match.id,
        fixture_id=match.fixture_id,
        ht_result=ht_result,
        ht_over_under=ht_ou,
        ht_btts=ht_btts,
        generated_at=datetime.now(timezone.utc).isoformat(),
    )

# API Routes
@api_router.get("/")
async def root():
    return {"message": "Football Predictions API", "version": "1.0.0"}


@api_router.get("/healthz")
async def healthz():
    """Iter 117 — Ultra-fast liveness probe.  Does NOT touch MongoDB,
    Redis, or any external service — guaranteed to return in <10ms
    even on a freshly-spawned pod whose Atlas connection is still
    warming.  Used by:
      1. K8s liveness/readiness probes (avoids false 502s during DB warm-up)
      2. The frontend's pre-login warmup ping (so users don't see
         "502" on the very first request after a deploy / scale-up)
      3. External uptime monitors (UptimeRobot etc.) to keep Atlas
         free-tier from hibernating.
    """
    from datetime import datetime as _dt, timezone as _tz
    return {"status": "ok", "ts": _dt.now(_tz.utc).isoformat()}


@api_router.post("/_internal/run-rebuilds")
async def _internal_run_rebuilds(token: Optional[str] = None):
    """2026-11 reliability — Internal, localhost-only endpoint that runs
    one cycle of accuracy + calibration rebuilds synchronously on the
    backend's own event loop.  Used by
    ``tests/one_cycle_test.py`` to prove the rebuilds no longer block
    ``/api/healthz`` while they execute.  Not registered in the OpenAPI
    schema; refuses any request without the hard-coded test token.
    """
    if token != "ndakubet-cycle-test-2026":
        return {"error": "forbidden"}
    from calibration import rebuild_calibration_table
    import time as _time
    out: Dict = {}
    t0 = _time.time()
    acc_t0 = _time.time()
    acc = await rebuild_accuracy_summary(db)
    out["accuracy_elapsed_ms"] = int((_time.time() - acc_t0) * 1000)
    out["accuracy_total"] = acc.get("total_predictions")
    out["accuracy_rate"] = acc.get("accuracy_rate")
    cal_t0 = _time.time()
    cal = await rebuild_calibration_table(db)
    out["calibration_elapsed_ms"] = int((_time.time() - cal_t0) * 1000)
    out["calibration_rows"] = cal.get("rows_written")
    out["calibration_team_rows"] = cal.get("team_rows_written")
    out["calibration_markets"] = cal.get("markets_tracked")
    out["calibration_fetch_ms"] = cal.get("fetch_ms")
    out["calibration_agg_off_loop_ms"] = cal.get("aggregate_off_loop_ms")
    out["total_elapsed_ms"] = int((_time.time() - t0) * 1000)
    return out


@api_router.post("/_internal/seed-ratings-from-history")
async def _internal_seed_ratings_from_history(
    token: Optional[str] = None,
    lookback_days: int = 365,
):
    """2026-02 Quantum Elo — Internal, admin-token-protected endpoint
    that triggers ``seed_ratings_from_history`` on demand so operators
    don't have to wait for the nightly ``quantum-elo-reseed@02:00 UTC``
    cron the first time ratings need to be populated.  Mirrors the
    exact pattern of ``/_internal/run-rebuilds``: hard-coded token
    gate, synchronous run on the backend's own event loop (Elo walker
    itself off-loads to a worker thread), not registered in OpenAPI.
    """
    if token != "ndakubet-cycle-test-2026":
        return {"error": "forbidden"}
    from quantum_elo_persistence import seed_ratings_from_history
    import time as _time
    t0 = _time.time()
    res = await seed_ratings_from_history(db, lookback_days=lookback_days)
    out: Dict = {
        "teams": res.get("teams"),
        "matches": res.get("matches"),
        "fetch_ms": res.get("fetch_ms"),
        "aggregate_off_loop_ms": res.get("aggregate_off_loop_ms"),
        "total_ms": res.get("total_ms"),
        "lookback_days": lookback_days,
    }
    out["total_elapsed_ms"] = int((_time.time() - t0) * 1000)
    return out


@api_router.post("/_internal/regen-today-predictions")
async def _internal_regen_today_predictions(token: Optional[str] = None):
    """2026-11 Quantum Elo fix follow-up — Internal, admin-token-protected
    endpoint that regenerates Quantum predictions for every NS fixture
    whose UTC date is today, on whichever environment it is deployed to.

    Mirrors ``tools/regen_today_predictions.py`` (previously only runnable
    from a shell with repo access, so it never ran against production
    after a republish -- same deploy-boundary gap ``seed-ratings-from-
    history`` was added to close for Elo ratings). Writes into
    ``quantum_predictions`` so ``quantum_overlay`` picks up the refreshed
    numbers on the next schedule / autopilot read. Place no bets.
    """
    if token != "ndakubet-cycle-test-2026":
        return {"error": "forbidden"}
    import time as _time
    from datetime import datetime as _dt, timezone as _tz
    from quantum_engine import predict_match

    today = _dt.now(_tz.utc).strftime("%Y-%m-%d")
    fixtures = await db.matches.find(
        {"date": {"$regex": f"^{today}"}, "status": "NS"},
        {"_id": 0},
    ).sort("date", 1).to_list(1000)
    if not fixtures:
        return {"date": today, "fixtures": 0, "generated": 0, "results": []}

    fids = [int(f["fixture_id"]) for f in fixtures if f.get("fixture_id")]
    cleared_quantum = (await db.quantum_predictions.delete_many({"fixture_id": {"$in": fids}})).deleted_count
    cleared_cache = (await db.prediction_cache.delete_many({})).deleted_count

    t0 = _time.time()
    results = []
    failures = []
    for m in fixtures:
        fid = int(m.get("fixture_id"))
        ht = (m.get("home_team") or {})
        at = (m.get("away_team") or {})
        lg = (m.get("league") or {})
        try:
            res = await predict_match(
                db,
                home_team_id=ht.get("id"),
                away_team_id=at.get("id"),
                home_team_name=ht.get("name") or "Home",
                away_team_name=at.get("name") or "Away",
                league_id=lg.get("id"),
                league_name=lg.get("name") or "",
                upcoming_kickoff_iso=m.get("date"),
            )
            await db.quantum_predictions.update_one(
                {"fixture_id": fid},
                {"$set": {
                    "fixture_id": fid,
                    "home_team": ht.get("name"),
                    "away_team": at.get("name"),
                    "league_id": lg.get("id"),
                    "league_name": lg.get("name"),
                    "markets": res["markets"],
                    "meta": res["meta"],
                    "generated_at": _dt.now(_tz.utc).isoformat(),
                }},
                upsert=True,
            )
            probs = (res.get("meta") or {}).get("probs_1x2") or {}
            p_home = float(probs.get("home") or 0)
            p_draw = float(probs.get("draw") or 0)
            p_away = float(probs.get("away") or 0)
            if p_home >= p_draw and p_home >= p_away:
                pick, conf = "HOME", p_home
            elif p_away >= p_draw and p_away >= p_home:
                pick, conf = "AWAY", p_away
            else:
                pick, conf = "DRAW", p_draw
            results.append({
                "fixture_id": fid, "home": ht.get("name"), "away": at.get("name"),
                "league": lg.get("name"), "p_home": p_home, "p_draw": p_draw,
                "p_away": p_away, "pick": pick, "confidence": conf,
            })
        except Exception as exc:
            failures.append({"fixture_id": fid, "error": str(exc)})

    from collections import Counter
    total = len(results) or 1
    picks = Counter(r["pick"] for r in results)
    avg_conf = sum(r["confidence"] for r in results) / total

    return {
        "date": today,
        "fixtures": len(fixtures),
        "generated": len(results),
        "failed": len(failures),
        "failures": failures[:10],
        "cleared_quantum_predictions": cleared_quantum,
        "cleared_prediction_cache": cleared_cache,
        "pick_distribution": {
            "home": picks.get("HOME", 0),
            "draw": picks.get("DRAW", 0),
            "away": picks.get("AWAY", 0),
        },
        "average_confidence": round(avg_conf, 4),
        "elapsed_ms": int((_time.time() - t0) * 1000),
        "results": results,
    }


@api_router.get("/matches/today", response_model=List[Match])
async def get_today_matches():
    """Iter 114 — Today's matches only.  Previously this query used an
    empty filter `{}` which returned an arbitrary slice of the entire
    collection (including day_2…day_6 fixtures), polluting the
    homepage feed with matches up to a week away.  Now filtered by
    `match_day == 'today'`.
    """
    matches = await db.matches.find({"match_day": "today"}, {"_id": 0}).to_list(500)
    return matches


@api_router.get("/matches/tomorrow", response_model=List[Match])
async def get_tomorrow_matches():
    """Iter 114 — Tomorrow's matches.  MUST be declared BEFORE the
    `/matches/{match_id}` route or the literal 'tomorrow' segment is
    captured as a match_id and 404s.
    """
    matches = await db.matches.find({"match_day": "tomorrow"}, {"_id": 0}).to_list(500)
    return matches


@api_router.get("/matches/{match_id}", response_model=Match)
async def get_match(match_id: str):
    """Get specific match details"""
    match = await db.matches.find_one({"id": match_id}, {"_id": 0})
    if not match:
        raise HTTPException(status_code=404, detail="Match not found")
    return match

async def _compile_top_predictions_background(day: str, cache_key: str):
    """Background runner — drops the 'compiling' sentinel and re-invokes
    the endpoint inline so the slow generation path completes off-request."""
    try:
        await db.prediction_cache.delete_one({"cache_key": cache_key})
        await get_top_predictions(day=day, background_tasks=None)
    except Exception as e:
        logger.exception(f"Background top15 compile for {day} failed: {e}")
        await db.prediction_cache.delete_one({"cache_key": cache_key})


@api_router.post("/bootstrap")
async def bootstrap_open():
    """Emergency cold-start endpoint — NO AUTH REQUIRED.

    Idempotent: if today's fixtures count >= 20 we no-op.  Otherwise
    triggers fixtures-sync + prediction cache clear.  Designed for
    fresh production deploys where:
      - scheduled fixtures-sync@00:30 UTC hasn't run yet
      - admin account isn't seeded yet (502 on auth route)
      - /api/predictions/* returns empty/timeouts because db.matches is empty

    Self-rate-limited via the count check so it can't be DDoSed into
    burning API quota.
    """
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    n = await db.matches.count_documents({"date": {"$regex": f"^{today}"}})
    if n >= 20:
        return {
            "ok": True,
            "skipped": "already_bootstrapped",
            "fixtures_today": n,
        }
    api_key = os.environ.get("RAPIDAPI_KEY", "")
    if not api_key:
        raise HTTPException(status_code=503, detail="RAPIDAPI_KEY not set")
    try:
        from fixtures_sync import sync_fixtures
        result = await sync_fixtures(db, api_key, days=7)
        try:
            await db.prediction_cache.delete_many({})
        except Exception:
            pass
        n2 = await db.matches.count_documents({"date": {"$regex": f"^{today}"}})
        return {
            "ok": True,
            "fixtures_today_before": n,
            "fixtures_today_after": n2,
            "total_inserted": result.get("total_inserted"),
            "days_synced": result.get("days_synced"),
            "next_step": "Predictions will populate within ~30-60s as users hit /api/predictions/top15.",
        }
    except Exception as e:
        logger.exception("public bootstrap failed")
        raise HTTPException(status_code=500, detail=f"Bootstrap failed: {e}")


@api_router.get("/shock-games/today")
async def shock_games_today(date: Optional[str] = None):
    """Iter 133 — Public 'Shock Games of the Day' carousel payload.
    Returns the top-3 prestige-weighted, highest-confidence fixtures with
    team crests + star-player photos so the homepage can render banner
    cards.  No auth required (visible to anonymous users for acquisition).

    Iter 134e — Sponsor playlist (multi-partner rotation):
      - `sponsor`  : first active sponsor (back-compat with legacy clients)
      - `sponsors` : ordered list of ALL active sponsors so the frontend
                     can cycle pills in sync with banner rotation
    """
    from shock_games_compiler import get_shock_games_for_date
    try:
        payload = await get_shock_games_for_date(db, date)
        # Attach active sponsors (Iter 134e — multi-sponsor playlist)
        try:
            cur = db.shock_sponsors.find(
                {"active": True},
                {"_id": 0, "name": 1, "tagline": 1, "logo_url": 1,
                 "click_url": 1, "id": 1, "weight": 1, "utm_source": 1,
                 "utm_campaign": 1},
            ).sort([("weight", -1), ("created_at", 1)])
            sponsors = [s async for s in cur]
            if sponsors:
                payload["sponsors"] = sponsors
                # Legacy `sponsor` field — first active for back-compat
                first = sponsors[0]
                payload["sponsor"] = {
                    "name": first.get("name"),
                    "tagline": first.get("tagline"),
                    "logo_url": first.get("logo_url"),
                    "click_url": first.get("click_url"),
                    "id": first.get("id"),
                }
        except Exception as e:
            logger.debug(f"shock-games sponsor attach skipped: {e}")
        return payload
    except Exception as e:
        logger.warning(f"shock-games/today failed: {e}")
        return {"date": date or datetime.now(timezone.utc).strftime("%Y-%m-%d"),
                "games": [], "count": 0}


# Iter 145p — Serve AI-generated player cutouts as transparent PNGs.
from fastapi.responses import FileResponse  # noqa: E402


@api_router.get("/shock-games/player-cutout/{player_id}.png")
async def shock_player_cutout(player_id: int):
    """Return the generated transparent PNG cutout for a player.

    Long-lived `Cache-Control` so the CDN / browser caches the same
    PNG for a year — the file at `/app/backend/data/player_cutouts/
    {id}.png` is immutable until we regenerate it.
    """
    from player_cutout_generator import cutout_file_path
    path = cutout_file_path(player_id)
    if not path:
        raise HTTPException(status_code=404, detail="cutout not generated yet")
    return FileResponse(
        str(path),
        media_type="image/png",
        headers={"Cache-Control": "public, max-age=31536000, immutable"},
    )


# ── Sponsor admin endpoints (Iter 134c → 134e multi-sponsor) ─────────
from auth import build_admin_dep
_get_current_admin = build_admin_dep(db)


# Iter 145p — Admin trigger for the player-cutout generator (placed
# after _get_current_admin definition so the dep wires correctly).
@api_router.post("/admin/shock-games/regenerate-cutout/{player_id}")
async def admin_regenerate_cutout(
    player_id: int,
    player_name: Optional[str] = None,
    team_name: Optional[str] = None,
    photo_url: Optional[str] = None,
    current_user=Depends(_get_current_admin),
):
    """Admin: force-regenerate a single player's transparent cutout."""
    from player_cutout_generator import get_or_generate_cutout
    url = await get_or_generate_cutout(
        db,
        player_id=player_id,
        player_name=player_name,
        team_name=team_name,
        reference_photo_url=photo_url,
        force=True,
    )
    return {"ok": bool(url), "url": url}


@api_router.post("/admin/shock-games/flip-cutout/{player_id}")
async def admin_flip_cutout(
    player_id: int,
    current_user=Depends(_get_current_admin),
):
    """Admin: horizontally mirror an existing player cutout in-place.

    Salvage fix for cases where Gemini Nano Banana returned a mirrored
    image (jersey text reads backwards).  Cheap (~50ms, no LLM credits)
    vs full regeneration.  Idempotent — calling twice flips it back.
    """
    from player_cutout_generator import cutout_file_path
    from PIL import Image, ImageOps
    path = cutout_file_path(player_id)
    if not path:
        raise HTTPException(status_code=404, detail="cutout not generated yet")
    try:
        img = Image.open(path).convert("RGBA")
        flipped = ImageOps.mirror(img)
        flipped.save(path, format="PNG", optimize=True)
        await db.player_cutouts.update_one(
            {"player_id": int(player_id)},
            {"$set": {
                "flipped_at": datetime.now(timezone.utc).isoformat(),
                "file_size": path.stat().st_size,
            }},
        )
        return {
            "ok": True,
            "player_id": int(player_id),
            "size": path.stat().st_size,
        }
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"flip failed: {e}")


@api_router.post("/admin/shock-games/tight-crop-cutout/{player_id}")
async def admin_tight_crop_cutout(
    player_id: int,
    current_user=Depends(_get_current_admin),
):
    """Admin: tight-crop an existing cutout to its alpha bounding box.

    Iter 145af — when an older cutout has lots of transparent padding,
    its subject renders smaller than a tightly-cropped sibling in the
    Shock banner carousel.  This endpoint normalises in place so both
    players in a banner end up at the same visual scale.  ~10ms, no
    LLM credits.
    """
    from player_cutout_generator import cutout_file_path
    from PIL import Image
    path = cutout_file_path(player_id)
    if not path:
        raise HTTPException(status_code=404, detail="cutout not generated yet")
    try:
        img = Image.open(path).convert("RGBA")
        bbox = img.getbbox()
        if not bbox:
            return {"ok": False, "reason": "empty alpha"}
        margin_w = int(0.04 * (bbox[2] - bbox[0]))
        margin_h = int(0.04 * (bbox[3] - bbox[1]))
        tight = (
            max(0, bbox[0] - margin_w),
            max(0, bbox[1] - margin_h),
            min(img.width, bbox[2] + margin_w),
            min(img.height, bbox[3] + margin_h),
        )
        cropped = img.crop(tight)
        cropped.save(path, format="PNG", optimize=True)
        await db.player_cutouts.update_one(
            {"player_id": int(player_id)},
            {"$set": {
                "cropped_at": datetime.now(timezone.utc).isoformat(),
                "file_size": path.stat().st_size,
                "dimensions": list(cropped.size),
            }},
        )
        return {
            "ok": True,
            "player_id": int(player_id),
            "size": path.stat().st_size,
            "dimensions": list(cropped.size),
        }
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"tight-crop failed: {e}")


class ShockSponsorPayload(BaseModel):
    model_config = ConfigDict(extra="ignore")
    name: str
    tagline: Optional[str] = None
    logo_url: Optional[str] = None
    click_url: Optional[str] = None
    active: bool = True
    weight: int = 1
    utm_source: Optional[str] = "ndakubet"
    utm_campaign: Optional[str] = "shock_games"


def _build_tracked_click_url(sponsor: Dict[str, Any]) -> Optional[str]:
    """Append UTM tracking params to the sponsor's click_url so partners
    can attribute traffic in GA / their own analytics."""
    url = sponsor.get("click_url")
    if not url:
        return None
    try:
        from urllib.parse import urlparse, urlencode, parse_qsl, urlunparse
        parsed = urlparse(url)
        qs = dict(parse_qsl(parsed.query))
        # Don't clobber existing utm_* params the partner already set.
        qs.setdefault("utm_source", sponsor.get("utm_source") or "ndakubet")
        qs.setdefault("utm_medium", "shockgames_banner")
        qs.setdefault("utm_campaign", sponsor.get("utm_campaign") or "shock_games")
        sid = sponsor.get("id")
        if sid:
            qs.setdefault("utm_content", f"sponsor_{sid[:8]}")
        return urlunparse(parsed._replace(query=urlencode(qs)))
    except Exception:
        return url


# Public impression / click trackers — no auth required (low-stakes
# beacon endpoints).  Anti-abuse: very lightweight in-memory rate cap
# per fixture-id × sponsor-id per 1s to defeat trivial spam.
_TRACK_LAST: Dict[str, float] = {}
_TRACK_TTL = 1.0


def _track_allowed(key: str) -> bool:
    import time as _t
    now = _t.time()
    last = _TRACK_LAST.get(key, 0)
    if now - last < _TRACK_TTL:
        return False
    _TRACK_LAST[key] = now
    # Trim the dict if it grows too large
    if len(_TRACK_LAST) > 10000:
        cutoff = now - 60
        for k in list(_TRACK_LAST.keys()):
            if _TRACK_LAST[k] < cutoff:
                _TRACK_LAST.pop(k, None)
    return True


@api_router.post("/shock-games/sponsor/{sponsor_id}/impression")
async def shock_sponsor_impression(sponsor_id: str):
    """Public beacon: increment impression counter for a sponsor.
    Called by the frontend each time a banner with this sponsor is rendered."""
    if not _track_allowed(f"imp:{sponsor_id}"):
        return {"ok": True, "throttled": True}
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    await db.shock_sponsors.update_one(
        {"id": sponsor_id},
        {"$inc": {"impressions": 1, f"daily.{today}.impressions": 1}},
    )
    return {"ok": True}


@api_router.post("/shock-games/sponsor/{sponsor_id}/click")
async def shock_sponsor_click(sponsor_id: str):
    """Public beacon: increment click counter for a sponsor + return the
    UTM-tracked landing URL so the frontend can redirect."""
    sponsor = await db.shock_sponsors.find_one(
        {"id": sponsor_id, "active": True}, {"_id": 0}
    )
    if not sponsor:
        raise HTTPException(status_code=404, detail="Sponsor not found")
    if _track_allowed(f"clk:{sponsor_id}"):
        today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        await db.shock_sponsors.update_one(
            {"id": sponsor_id},
            {"$inc": {"clicks": 1, f"daily.{today}.clicks": 1}},
        )
    return {"ok": True, "redirect_url": _build_tracked_click_url(sponsor)}


# ── Admin: multi-sponsor CRUD (Iter 134e) ───────────────────────────
@api_router.get("/admin/shock-games/sponsors")
async def admin_list_shock_sponsors(current_user=Depends(_get_current_admin)):
    """Admin: list all sponsors with CTR + impression/click counters."""
    cur = db.shock_sponsors.find({}, {"_id": 0}).sort([("created_at", -1)])
    sponsors = []
    async for doc in cur:
        imps = int(doc.get("impressions") or 0)
        clks = int(doc.get("clicks") or 0)
        doc["ctr"] = round(clks / imps * 100, 3) if imps else 0.0
        sponsors.append(doc)
    return {"sponsors": sponsors, "count": len(sponsors)}


@api_router.post("/admin/shock-games/sponsors")
async def admin_create_shock_sponsor(
    payload: ShockSponsorPayload,
    current_user=Depends(_get_current_admin),
):
    """Admin: create a new sponsor in the rotating playlist."""
    now = datetime.now(timezone.utc).isoformat()
    sponsor = {
        "id": str(uuid.uuid4()),
        "name": payload.name,
        "tagline": payload.tagline,
        "logo_url": payload.logo_url,
        "click_url": payload.click_url,
        "active": bool(payload.active),
        "weight": max(1, int(payload.weight or 1)),
        "utm_source": payload.utm_source or "ndakubet",
        "utm_campaign": payload.utm_campaign or "shock_games",
        "impressions": 0,
        "clicks": 0,
        "created_at": now,
        "updated_at": now,
        "created_by": current_user.get("email") if isinstance(current_user, dict) else None,
    }
    await db.shock_sponsors.insert_one(sponsor)
    sponsor.pop("_id", None)
    return {"ok": True, "sponsor": sponsor}


@api_router.put("/admin/shock-games/sponsors/{sponsor_id}")
async def admin_update_shock_sponsor(
    sponsor_id: str,
    payload: ShockSponsorPayload,
    current_user=Depends(_get_current_admin),
):
    """Admin: update an existing sponsor."""
    update = {
        "name": payload.name,
        "tagline": payload.tagline,
        "logo_url": payload.logo_url,
        "click_url": payload.click_url,
        "active": bool(payload.active),
        "weight": max(1, int(payload.weight or 1)),
        "utm_source": payload.utm_source or "ndakubet",
        "utm_campaign": payload.utm_campaign or "shock_games",
        "updated_at": datetime.now(timezone.utc).isoformat(),
    }
    result = await db.shock_sponsors.update_one(
        {"id": sponsor_id}, {"$set": update}
    )
    if result.matched_count == 0:
        raise HTTPException(status_code=404, detail="Sponsor not found")
    return {"ok": True}


@api_router.delete("/admin/shock-games/sponsors/{sponsor_id}")
async def admin_delete_shock_sponsor(
    sponsor_id: str, current_user=Depends(_get_current_admin)
):
    """Admin: delete a sponsor."""
    result = await db.shock_sponsors.delete_one({"id": sponsor_id})
    if result.deleted_count == 0:
        raise HTTPException(status_code=404, detail="Sponsor not found")
    return {"ok": True}


# ── Legacy singleton endpoints (Iter 134c — kept for back-compat) ────
@api_router.get("/admin/shock-games/sponsor")
async def admin_get_shock_sponsor(current_user=Depends(_get_current_admin)):
    """Admin (LEGACY): read first active sponsor. Use /sponsors instead."""
    doc = await db.shock_sponsors.find_one({"active": True}, {"_id": 0})
    if not doc:
        # Fall back to legacy singleton if no multi-sponsor docs exist yet
        doc = await db.shock_games_sponsor.find_one(
            {"_id": "singleton"}, {"_id": 0}
        )
    return {"sponsor": doc or None}


@api_router.put("/admin/shock-games/sponsor")
async def admin_set_shock_sponsor(
    payload: ShockSponsorPayload,
    current_user=Depends(_get_current_admin),
):
    """Admin (LEGACY): upsert into the multi-sponsor table by name.
    Prefer POST /sponsors / PUT /sponsors/{id} for new integrations."""
    now = datetime.now(timezone.utc).isoformat()
    existing = await db.shock_sponsors.find_one({"name": payload.name}, {"_id": 0})
    if existing:
        await db.shock_sponsors.update_one(
            {"id": existing["id"]},
            {"$set": {
                "tagline": payload.tagline,
                "logo_url": payload.logo_url,
                "click_url": payload.click_url,
                "active": bool(payload.active),
                "updated_at": now,
            }},
        )
        return {"ok": True, "sponsor_id": existing["id"]}
    new_id = str(uuid.uuid4())
    await db.shock_sponsors.insert_one({
        "id": new_id,
        "name": payload.name,
        "tagline": payload.tagline,
        "logo_url": payload.logo_url,
        "click_url": payload.click_url,
        "active": bool(payload.active),
        "weight": 1,
        "utm_source": "ndakubet",
        "utm_campaign": "shock_games",
        "impressions": 0, "clicks": 0,
        "created_at": now, "updated_at": now,
    })
    return {"ok": True, "sponsor_id": new_id}


@api_router.delete("/admin/shock-games/sponsor")
async def admin_clear_shock_sponsor(current_user=Depends(_get_current_admin)):
    """Admin (LEGACY): deactivates ALL sponsors. Prefer per-sponsor DELETE."""
    await db.shock_sponsors.update_many({}, {"$set": {"active": False}})
    return {"ok": True}


# ── Nudge A/B accuracy dashboard (Iter 134d) ─────────────────────────
@api_router.get("/admin/nudge-ab/stats")
async def admin_nudge_ab_stats(
    days: int = 30,
    current_user=Depends(_get_current_admin),
):
    """Admin: returns settled-prediction hit-rates segmented by nudge
    direction so we can quantify whether the Iter 134 context nudges
    actually lift accuracy.

    Buckets:
      - up        : confidence_nudge_pp > 0  (nudge raised confidence)
      - down      : confidence_nudge_pp < 0  (nudge lowered confidence)
      - unchanged : confidence_nudge_pp == 0 (no nudge applied)
      - missing   : nudge metadata absent  (pre-Iter134d settled docs)

    Plus a per-market-type breakdown so we can see WHICH markets
    benefit most from the nudge.
    """
    days = max(1, min(int(days), 180))
    cutoff = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat()

    pipeline = [
        {"$match": {"settled_at": {"$gte": cutoff}}},
        {"$unwind": "$results"},
        {"$match": {"results.outcome": {"$ne": None}}},
        {"$addFields": {
            "_nudge_val": {"$ifNull": ["$results.confidence_nudge_pp", "__missing__"]}
        }},
        {"$addFields": {
            "nudge_bucket": {
                "$switch": {
                    "branches": [
                        {"case": {"$eq": ["$_nudge_val", "__missing__"]},
                         "then": "missing"},
                        {"case": {"$gt": ["$_nudge_val", 0]}, "then": "up"},
                        {"case": {"$lt": ["$_nudge_val", 0]}, "then": "down"},
                    ],
                    "default": "unchanged",
                }
            }
        }},
        {"$group": {
            "_id": {
                "bucket": "$nudge_bucket",
                "market_type": "$results.market_type",
            },
            "total": {"$sum": 1},
            "hits":  {"$sum": {"$cond": ["$results.outcome", 1, 0]}},
            "avg_conf":      {"$avg": "$results.confidence"},
            "avg_conf_base": {"$avg": "$results.confidence_base"},
            "avg_nudge_pp":  {"$avg": "$results.confidence_nudge_pp"},
            "high_conf_total": {"$sum": {"$cond": [{"$gte": ["$results.confidence", 65]}, 1, 0]}},
            "high_conf_hits":  {"$sum": {"$cond": [{"$and": [{"$gte": ["$results.confidence", 65]}, "$results.outcome"]}, 1, 0]}},
        }},
    ]

    by_bucket: Dict[str, Dict[str, Any]] = {
        "up":        {"total": 0, "hits": 0, "high_conf_total": 0, "high_conf_hits": 0, "by_market": {}, "_nudge_sum": 0.0, "_nudge_n": 0},
        "down":      {"total": 0, "hits": 0, "high_conf_total": 0, "high_conf_hits": 0, "by_market": {}, "_nudge_sum": 0.0, "_nudge_n": 0},
        "unchanged": {"total": 0, "hits": 0, "high_conf_total": 0, "high_conf_hits": 0, "by_market": {}, "_nudge_sum": 0.0, "_nudge_n": 0},
        "missing":   {"total": 0, "hits": 0, "high_conf_total": 0, "high_conf_hits": 0, "by_market": {}, "_nudge_sum": 0.0, "_nudge_n": 0},
    }

    async for row in db.prediction_results.aggregate(pipeline):
        b = row["_id"]["bucket"]
        mt = row["_id"]["market_type"] or "Unknown"
        bucket = by_bucket.setdefault(b, {"total": 0, "hits": 0, "high_conf_total": 0, "high_conf_hits": 0, "by_market": {}, "_nudge_sum": 0.0, "_nudge_n": 0})
        bucket["total"] += row["total"]
        bucket["hits"] += row["hits"]
        bucket["high_conf_total"] += row["high_conf_total"]
        bucket["high_conf_hits"] += row["high_conf_hits"]
        if row.get("avg_nudge_pp") is not None:
            bucket["_nudge_sum"] += row["avg_nudge_pp"] * row["total"]
            bucket["_nudge_n"] += row["total"]
        bucket["by_market"][mt] = {
            "total": row["total"],
            "hits": row["hits"],
            "hit_rate": round(row["hits"] / row["total"] * 100, 2) if row["total"] else 0.0,
            "avg_conf": round(row.get("avg_conf") or 0, 1),
            "avg_conf_base": round(row.get("avg_conf_base") or 0, 1) if row.get("avg_conf_base") is not None else None,
            "avg_nudge_pp": round(row.get("avg_nudge_pp") or 0, 2) if row.get("avg_nudge_pp") is not None else None,
        }

    # Finalise per-bucket roll-ups
    for b, d in by_bucket.items():
        d["hit_rate"] = round(d["hits"] / d["total"] * 100, 2) if d["total"] else 0.0
        d["high_conf_hit_rate"] = round(d["high_conf_hits"] / d["high_conf_total"] * 100, 2) if d["high_conf_total"] else 0.0
        d["avg_nudge_pp"] = round(d["_nudge_sum"] / d["_nudge_n"], 2) if d["_nudge_n"] else 0.0
        d.pop("_nudge_sum", None)
        d.pop("_nudge_n", None)

    # Overall + lift vs unchanged baseline
    nudged_total = by_bucket["up"]["total"] + by_bucket["down"]["total"]
    nudged_hits  = by_bucket["up"]["hits"]  + by_bucket["down"]["hits"]
    nudged_hr    = round(nudged_hits / nudged_total * 100, 2) if nudged_total else None
    unchanged_hr = by_bucket["unchanged"]["hit_rate"] if by_bucket["unchanged"]["total"] >= 30 else None
    missing_hr   = by_bucket["missing"]["hit_rate"]   if by_bucket["missing"]["total"]   >= 30 else None
    baseline_hr  = unchanged_hr if unchanged_hr is not None else missing_hr
    MIN_SAMPLES  = 30
    if nudged_total >= MIN_SAMPLES and baseline_hr is not None and nudged_hr is not None:
        lift_pp = round(nudged_hr - baseline_hr, 2)
        status = "ready"
    else:
        lift_pp = None
        status = "warming_up"  # need more settled nudged picks

    return {
        "window_days": days,
        "since": cutoff,
        "by_bucket": by_bucket,
        "overall": {
            "nudged": {"total": nudged_total, "hits": nudged_hits, "hit_rate": nudged_hr},
            "baseline_hit_rate": baseline_hr,
            "lift_pp": lift_pp,
            "min_samples_for_lift": MIN_SAMPLES,
            "status": status,
            "note": (
                "Need at least 30 settled nudged predictions before lift "
                "becomes statistically meaningful." if status == "warming_up"
                else "Lift = nudged hit-rate − unchanged baseline hit-rate."
            ),
        },
    }


# Iter 145n — Manual trigger for the daily league-drift streak alerts.
@api_router.post("/admin/streak-alerts/run")
async def admin_run_streak_alerts(current_user=Depends(_get_current_admin)):
    """Admin: trigger one pass of the league-drift push alert job.

    Returns the same payload the daily cron writes — useful for spot
    testing the threshold + dedup logic without waiting for 07:30 UTC.
    """
    from streak_alerts import run_streak_alerts_pass
    return await run_streak_alerts_pass(db)


@api_router.post("/admin/streak-alerts/reset")
async def admin_reset_streak_alerts(current_user=Depends(_get_current_admin)):
    """Admin: clear the streak_alerts_sent dedup ledger.

    Useful before a smoke test so the next `/run` actually fires.
    """
    res = await db.streak_alerts_sent.delete_many({})
    return {"deleted": res.deleted_count}


# Iter 145o — Slack / Discord digest webhook trigger.
@api_router.post("/admin/digest/run")
async def admin_run_digest(current_user=Depends(_get_current_admin)):
    """Admin: fire the Slack / Discord daily digest immediately.

    Both destinations are env-gated:
      - SLACK_WEBHOOK_URL   — incoming webhook URL
      - DISCORD_WEBHOOK_URL — channel webhook URL

    If neither is set, the call returns `{sent: false, reason: ...}`
    so the admin UI can show a clear configuration warning.
    """
    from digest_webhook import send_digest
    return await send_digest(db)


# Iter 145w — Admin-editable country/federation blocklist for daily slips.
@api_router.get("/admin/country-blocklist")
async def admin_get_country_blocklist(current_user=Depends(_get_current_admin)):
    """Return the current daily-slip country blocklist + default seed."""
    from daily_slip_compiler import get_country_blocklist, DEFAULT_COUNTRY_BLOCKLIST
    current = sorted(await get_country_blocklist(db))
    return {
        "current": current,
        "default": sorted(DEFAULT_COUNTRY_BLOCKLIST),
        "count": len(current),
    }


@api_router.put("/admin/country-blocklist")
async def admin_set_country_blocklist(
    payload: Dict[str, Any],
    current_user=Depends(_get_current_admin),
):
    """Overwrite the country blocklist.

    Body: `{"countries": ["russia", "north-korea", ...]}`.  Empty list
    disables the filter entirely (every federation goes through).
    Values are case-insensitive — stored lowercased.
    """
    raw = payload.get("countries")
    if not isinstance(raw, list):
        raise HTTPException(status_code=400, detail="`countries` must be a list of strings")
    normalised = sorted({str(c).strip().lower() for c in raw if isinstance(c, str) and str(c).strip()})
    await db.admin_settings.update_one(
        {"key": "country_blocklist"},
        {"$set": {
            "key": "country_blocklist",
            "value": normalised,
            "updated_at": datetime.now(timezone.utc).isoformat(),
            "updated_by": (current_user.get("email") if isinstance(current_user, dict) else None),
        }},
        upsert=True,
    )
    return {"current": normalised, "count": len(normalised)}


# Iter 145x — Halftime Daily Betslip (top-25 HT picks, league + team
# HT-reputation-weighted).  Read-only public endpoint + admin manual
# compile + admin manual settle.
@api_router.get("/halftime-betslip/today")
async def halftime_betslip_today(date: Optional[str] = None):
    """Return today's Halftime betslip (auto-compiles on cache miss).

    Query: `?date=YYYY-MM-DD` to fetch any historical day.
    """
    from halftime_betslip_compiler import get_halftime_betslip_for_date
    return await get_halftime_betslip_for_date(db, date)


@api_router.get("/halftime-betslip/history")
async def halftime_betslip_history(limit: int = 30):
    """Return recent settled HT betslips for the public Track Record.

    Iter 145bm — Cap raised from 90 → 3650 (10 years) so the calendar
    can scroll back through the full history.  The archive itself is
    now permanent (TTL dropped), so this is the only client-facing
    limit.
    """
    limit = max(1, min(int(limit or 30), 3650))
    out: List[Dict[str, Any]] = []
    cursor = db.halftime_betslip_daily.find(
        {"settled": True},
        {"_id": 0, "date": 1, "summary": 1, "n_picks": 1},
    ).sort("date", -1).limit(limit)
    async for d in cursor:
        out.append(d)
    return {"days": out, "count": len(out)}


@api_router.post("/admin/halftime-betslip/regenerate")
async def admin_regenerate_halftime_betslip(
    date: Optional[str] = None,
    current_user=Depends(_get_current_admin),
):
    """Admin: rebuild the HT slate for `date` (default = today UTC)."""
    from halftime_betslip_compiler import compile_halftime_betslip
    return await compile_halftime_betslip(db, date)


@api_router.post("/admin/halftime-betslip/settle")
async def admin_settle_halftime_betslip(
    date: Optional[str] = None,
    current_user=Depends(_get_current_admin),
):
    """Admin: grade the slate for `date` against actual HT scores."""
    from halftime_betslip_compiler import settle_halftime_betslip_for_date
    d = date or datetime.now(timezone.utc).strftime("%Y-%m-%d")
    return await settle_halftime_betslip_for_date(db, d)


# Iter 145br — Admin: pre-compile the full upcoming week's HT slates in
# one call.  Mirrors `/admin/schedule/recompile-week` for the Halftime
# Daily-25 surface so admins can force a fresh week any time without
# waiting for the 23:30 UTC cron.
@api_router.post("/admin/halftime-betslip/precompile-week")
async def admin_precompile_halftime_week(
    days: int = 7,
    current_user=Depends(_get_current_admin),
):
    """Admin: pre-compile today + next `days-1` Halftime slates.
    Iter 270 — fire-and-forget background job.  Poll
    `/api/admin/jobs/halftime-precompile-week/status`."""
    from halftime_betslip_compiler import compile_halftime_betslip_week
    from background_jobs import launch_background_job
    d = max(1, min(int(days or 7), 14))

    async def _run():
        return await compile_halftime_betslip_week(db, days=d)

    return launch_background_job(
        "halftime-precompile-week", _run,
        params={"days": d},
    )


# Iter 145x — Weekly day-strip + day-specific fetch for the Halftime
# Daily-25 slate so the UI can let users browse upcoming days.
@api_router.get("/halftime-betslip/week")
async def halftime_betslip_week(days: int = 7):
    """N-day overview of the Halftime Daily-25 slate.

    Iter 275f — cap raised 14 → 60 so callers requesting a longer
    history window get real archived hits instead of a silent clamp.
    """
    from halftime_betslip_compiler import get_halftime_betslip_week
    return await get_halftime_betslip_week(db, max(1, min(int(days or 7), 60)))


# Iter 145bs — Week's Best: top-N picks per day, Mon→Sun.
@api_router.get("/halftime-betslip/week-best")
async def halftime_betslip_week_best(
    week_start: Optional[str] = None,
    top_per_day: int = 5,
):
    """Top `top_per_day` HT picks for each day in the Mon→Sun week.

    Default surface: 5 picks/day × 7 days = 35 highest-conviction
    halftime predictions across the entire week, grouped by weekday.
    `week_start` accepts any date inside the target week (the Monday
    of that ISO week is used as the anchor); omit it to get the
    current UTC week.
    """
    from halftime_betslip_compiler import compile_week_best_picks
    return await compile_week_best_picks(
        db,
        week_start=week_start,
        top_per_day=max(1, min(int(top_per_day or 5), 25)),
    )


# Iter 145bt — Double Chance slate (parallel of /halftime-betslip).
# DC is the platform's strongest market (~70% hit-rate over thousands
# of settled picks) so it gets its own first-class menu entry.
@api_router.get("/double-chance/today")
async def double_chance_today():
    from double_chance_compiler import compile_double_chance_betslip
    return await compile_double_chance_betslip(db)


@api_router.get("/double-chance/day/{date_str}")
async def double_chance_day(date_str: str):
    from double_chance_compiler import compile_double_chance_betslip
    return await compile_double_chance_betslip(db, date_str)


@api_router.get("/double-chance/week")
async def double_chance_week(days: int = 7):
    from double_chance_compiler import get_double_chance_week
    return await get_double_chance_week(db, max(1, min(int(days or 7), 60)))


@api_router.get("/double-chance/week-best")
async def double_chance_week_best(
    week_start: Optional[str] = None,
    top_per_day: int = 5,
):
    """Top `top_per_day` Double Chance picks per day in the Mon→Sun week."""
    from double_chance_compiler import compile_dc_week_best
    return await compile_dc_week_best(
        db,
        week_start=week_start,
        top_per_day=max(1, min(int(top_per_day or 5), 25)),
    )


@api_router.post("/admin/double-chance/regenerate")
async def admin_regenerate_double_chance(
    date: Optional[str] = None,
    current_user=Depends(_get_current_admin),
):
    from double_chance_compiler import compile_double_chance_betslip
    return await compile_double_chance_betslip(db, date)


@api_router.post("/admin/double-chance/settle")
async def admin_settle_double_chance(
    date: Optional[str] = None,
    current_user=Depends(_get_current_admin),
):
    from double_chance_compiler import settle_double_chance_for_date
    d = date or datetime.now(timezone.utc).strftime("%Y-%m-%d")
    return await settle_double_chance_for_date(db, d)


@api_router.post("/admin/double-chance/precompile-week")
async def admin_precompile_double_chance_week(
    days: int = 7,
    current_user=Depends(_get_current_admin),
):
    """Iter 270 — fire-and-forget background job.  Poll
    `/api/admin/jobs/double-chance-precompile-week/status`."""
    from double_chance_compiler import compile_double_chance_week
    from background_jobs import launch_background_job
    d = max(1, min(int(days or 7), 14))

    async def _run():
        return await compile_double_chance_week(db, days=d)

    return launch_background_job(
        "double-chance-precompile-week", _run,
        params={"days": d},
    )


# Iter 145ai — Daily 2.00× Double Slip endpoints.
@api_router.get("/daily-double/today")
async def daily_double_today(date: Optional[str] = None):
    """Today's curated 3-5 leg accumulator targeting ~2.00 combined odds.

    Uses real bookmaker odds via API-Sports and the same prediction
    confidence the rest of the platform ranks on.  No separate model.
    """
    from daily_double_compiler import get_daily_double
    return await get_daily_double(db, date)


@api_router.post("/admin/daily-double/regenerate")
async def admin_daily_double_regenerate(
    date: Optional[str] = None,
    current_user=Depends(_get_current_admin),
):
    """Admin: force rebuild of the daily 2.00× double slip."""
    from daily_double_compiler import compile_daily_double
    return await compile_daily_double(db, date)


# Iter 145ar — Public user-driven "Regenerate" — HT-intelligence only.
class DailyDoubleRegenerateRequest(BaseModel):
    exclude_fixture_ids: Optional[List[int]] = Field(
        default=None,
        description=(
            "Fixtures to skip — typically every fixture the user has "
            "seen on previous slips this session.  Lets successive "
            "clicks yield genuinely different slips."
        ),
    )


@api_router.post("/daily-double/regenerate")
async def daily_double_regenerate(req: DailyDoubleRegenerateRequest):
    """Compile a fresh confident easy double on-demand.

    Half-time intelligence only.  Future kickoffs only.  Skips every
    fixture id the caller provides.  Result is NOT persisted — it's a
    per-request payload so hammering this endpoint can't corrupt the
    global daily slot.
    """
    from daily_double_compiler import regenerate_daily_double
    return await regenerate_daily_double(
        db,
        exclude_fixture_ids=req.exclude_fixture_ids or [],
    )


# Iter 145au — Stateless grader for user-generated slips kept on-device.
class DailyDoubleGradeLegsRequest(BaseModel):
    legs: List[Dict[str, Any]] = Field(
        default_factory=list,
        description=(
            "Frozen list of slip legs from the user's localStorage. "
            "Each leg requires fixture_id, market, prediction; odds + "
            "confidence are passed through to the response.  The "
            "endpoint backfills any missing match rows from API-Sports "
            "then grades each leg.  Does NOT touch the persisted "
            "global daily slot — one user's history can never alter "
            "another user's view."
        ),
    )


@api_router.post("/daily-double/grade-legs")
async def daily_double_grade_legs(req: DailyDoubleGradeLegsRequest):
    """Iter 145au — Grade an arbitrary list of legs against current
    match state and return per-leg + slip-level outcomes.  Stateless.
    Used by the "Your manual slips" section of /double/history.
    """
    from daily_double_compiler import grade_legs_stateless
    return await grade_legs_stateless(db, req.legs or [])


@api_router.post("/admin/daily-double/settle")
async def admin_daily_double_settle(
    date: Optional[str] = None,
    current_user=Depends(_get_current_admin),
):
    """Admin: grade today's double slip against actual FT scores."""
    from daily_double_compiler import settle_daily_double
    return await settle_daily_double(db, date)


# Iter 145bc — Auto-Settle Supervisor admin surface.
@api_router.get("/admin/auto-settle/status")
async def admin_auto_settle_status(
    lookback_days: int = 5,
    current_user=Depends(_get_current_admin),
):
    """Returns current settlement gap + last 10 supervisor runs.  Use
    this to verify the supervisor is keeping the backlog at zero."""
    from auto_settle_supervisor import get_current_gap_size, get_recent_history
    gap = await get_current_gap_size(db, lookback_days=int(lookback_days))
    history = await get_recent_history(db, limit=10)
    return {
        "lookback_days": int(lookback_days),
        "current_gap": gap,
        "recent_runs": history,
    }


@api_router.post("/admin/auto-settle/run")
async def admin_auto_settle_run(
    lookback_days: int = 5,
    max_per_run: int = 300,
    current_user=Depends(_get_current_admin),
):
    """Force one supervisor pass with custom params.  Returns the same
    summary the cron loop records (gap, processed, graded markets,
    duration).  Safe to spam — idempotent."""
    if not API_FOOTBALL_KEY:
        raise HTTPException(status_code=503, detail="API-Sports key not configured")
    from auto_settle_supervisor import run_supervisor_pass
    return await run_supervisor_pass(
        db, API_FOOTBALL_KEY,
        lookback_days=int(lookback_days),
        max_per_run=int(max_per_run),
    )


# Iter 145av — Mirror HT-Betslip + Daily-Double picks into
# db.prediction_results so they feed accuracy-by-league and the
# self-learning calibration table.
@api_router.post("/admin/accuracy/mirror-ht-and-double")
async def admin_mirror_ht_and_double(
    date: Optional[str] = None,
    days: int = 0,
    current_user=Depends(_get_current_admin),
):
    """Mirror Halftime-Betslip + Daily-Double settled picks into
    `db.prediction_results`.

    - `date=YYYY-MM-DD` mirrors a single date (default: today UTC).
    - `days=N` (>0) ignores `date` and walks the last N days of slip
      history, mirroring every settled pick along the way.  Useful as
      a one-shot to populate historical signal after this endpoint
      first ships.

    Idempotent: a pick that's already been mirrored is skipped.  Then
    rebuilds the calibration table + accuracy summary so the new
    signal flows through immediately.
    """
    from accuracy_mirror import mirror_all_for_date, backfill_all_history
    if days and days > 0:
        out = await backfill_all_history(db, days=int(days), include_today=True)
    else:
        d = date or datetime.now(timezone.utc).strftime("%Y-%m-%d")
        out = {"date": d, **(await mirror_all_for_date(db, d))}
    # Refresh derived stats so the new outcomes are visible immediately.
    try:
        from calibration import rebuild_calibration_table
        from accuracy_tracker import rebuild_accuracy_summary
        await rebuild_accuracy_summary(db)
        cal = await rebuild_calibration_table(db)
        out["calibration"] = {
            "rows_written": cal.get("rows_written"),
            "team_rows_written": cal.get("team_rows_written"),
            "markets_tracked": cal.get("markets_tracked"),
            "leagues_tracked": cal.get("leagues_tracked"),
        }
    except Exception as e:
        out["refresh_warning"] = str(e)[:200]
    return out


# Iter 145al — Public Daily-Double track record (anonymous).
@api_router.get("/daily-double/history")
async def daily_double_history(days: int = 30, stake: float = 100.0):
    """Public track record of the Safe Daily Double over the last
    `days` UTC days, with aggregate hit rate, ROI, and win-streak.
    No auth required — used as social proof on /double/history.
    """
    from daily_double_compiler import get_daily_double_history
    return await get_daily_double_history(db, days=days, stake=stake)


# Iter 145y — Twilio WhatsApp daily-25 broadcast endpoints.
class _WhatsAppPhoneIn(BaseModel):
    phone: str


@api_router.post("/whatsapp/subscribe")
async def whatsapp_subscribe(payload: _WhatsAppPhoneIn):
    """Self-serve opt-in. Phone must be E.164 (e.g. +254712345678).

    Note: Twilio's sandbox requires the user to send the join codeword
    from their device once before they can receive broadcasts.
    """
    from whatsapp_broadcast import add_subscriber
    try:
        result = await add_subscriber(db, payload.phone)
        return {"ok": True, **result}
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@api_router.post("/whatsapp/unsubscribe")
async def whatsapp_unsubscribe(payload: _WhatsAppPhoneIn):
    """Self-serve opt-out — flips `active=False` on the subscription."""
    from whatsapp_broadcast import remove_subscriber
    try:
        result = await remove_subscriber(db, payload.phone)
        return {"ok": True, **result}
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@api_router.post("/whatsapp/status")
async def whatsapp_status(payload: _WhatsAppPhoneIn):
    """Self-serve subscription lookup.

    Returns `{phone, active, subscribed_at, last_broadcast_at}` so a
    user can see whether their number is currently opted in to the
    daily-25 broadcast and when it was added.  Anonymous — only
    requires knowing the phone number.
    """
    from whatsapp_broadcast import is_e164
    phone = (payload.phone or "").strip()
    if not is_e164(phone):
        raise HTTPException(
            status_code=400,
            detail="Phone must be in E.164 format, e.g. +254712345678",
        )
    doc = await db.whatsapp_subscribers.find_one(
        {"phone": phone},
        {"_id": 0, "phone": 1, "active": 1, "subscribed_at": 1, "last_broadcast_at": 1, "last_double_broadcast_at": 1},
    )
    if not doc:
        return {
            "phone": phone,
            "subscribed": False,
            "active": False,
            "subscribed_at": None,
            "last_broadcast_at": None,
            "last_double_broadcast_at": None,
        }
    return {
        "phone": doc.get("phone"),
        "subscribed": True,
        "active": bool(doc.get("active")),
        "subscribed_at": doc.get("subscribed_at"),
        "last_broadcast_at": doc.get("last_broadcast_at"),
        "last_double_broadcast_at": doc.get("last_double_broadcast_at"),
    }


@api_router.get("/admin/whatsapp/subscribers")
async def admin_whatsapp_subscribers(current_user=Depends(_get_current_admin)):
    """Admin: list of every active WhatsApp subscriber."""
    from whatsapp_broadcast import list_subscribers
    subs = await list_subscribers(db)
    return {"subscribers": subs, "count": len(subs)}


@api_router.post("/admin/whatsapp/broadcast")
async def admin_whatsapp_broadcast(current_user=Depends(_get_current_admin)):
    """Admin: fire the daily-25 WhatsApp broadcast on demand.

    Normally runs automatically at 06:50 UTC (after the 06:45 compile).
    """
    from whatsapp_broadcast import broadcast_halftime_slate
    return await broadcast_halftime_slate(db)


# Iter 145aj — On-demand WhatsApp drop for the Safe Daily Double.
@api_router.post("/admin/whatsapp/broadcast-double")
async def admin_whatsapp_broadcast_double(current_user=Depends(_get_current_admin)):
    """Admin: fire the Safe Daily Double WhatsApp drop on demand.

    Normally runs automatically at 07:05 UTC (after the 06:55 compile).
    Sends to the same subscriber list as the daily-25 broadcast.
    """
    from whatsapp_broadcast import broadcast_daily_double
    return await broadcast_daily_double(db)


@api_router.post("/admin/fixtures/refresh-today")
async def admin_fixtures_refresh_today(
    date: Optional[str] = None,
    current_user=Depends(_get_current_admin),
):
    """Admin: in-place refresh of fixture statuses/scores for a UTC
    date (defaults to today) + immediate halftime-betslip re-settle.

    `date` defaults to today UTC.  When the date is in the past and
    the corresponding rows have already been purged from `db.matches`,
    they are re-inserted with their final HT/FT scores so the
    halftime settle cron can grade picks against actual outcomes.

    Normally runs automatically every 60 minutes for today (Iter 145ab).
    """
    api_key = os.environ.get("RAPIDAPI_KEY") or os.environ.get("API_FOOTBALL_KEY")
    if not api_key:
        raise HTTPException(status_code=503, detail="RAPIDAPI_KEY not set")
    from fixtures_sync import refresh_statuses_for_date
    from halftime_betslip_compiler import settle_halftime_betslip_for_date
    today_utc = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    target_date = date or today_utc
    insert_missing = target_date < today_utc  # backfill past wipes
    refresh = await refresh_statuses_for_date(
        db, api_key, target_date, insert_missing=insert_missing
    )
    settle = await settle_halftime_betslip_for_date(db, target_date)
    return {"refresh": refresh, "settle": settle}


@api_router.get("/predictions/top15")
async def get_top_predictions(
    day: Optional[str] = "tomorrow",
    include_experimental: bool = False,
    show_settled: bool = False,
    background_tasks: BackgroundTasks = None,
):
    """
    Get TOP 25 BEST predictions using advanced ELO + Bivariate Poisson algorithm
    WITH REAL TEAM STATISTICS - Each match analyzed individually.

    Cold-cache behaviour: rather than block the request for 60-120s on first
    call, we kick off generation in the background and return an empty list
    immediately. The frontend transparently falls back to the compiled-tier
    cache (silver/gold/platinum/diamond) so users see picks while the fresh
    batch bakes. Subsequent calls hit the new cache.

    Parameters:
    - day: "today" or "tomorrow" (default: "tomorrow")
    - show_settled: when True, also return matches whose kickoff is more
      than 4h in the past so users can review how the day's picks settled.
      Settlement data (actual_score + per-market HIT/MISS verdicts) is
      attached to every fixture from `db.prediction_results`.
    """
    # Validate day parameter
    if day not in ["today", "tomorrow"]:
        day = "tomorrow"

    # Build a timestamp window so we never serve already-kicked-off matches.
    now_ts = int(datetime.now(timezone.utc).timestamp())
    end_of_today_utc = int(
        datetime.now(timezone.utc)
        .replace(hour=23, minute=59, second=59, microsecond=0)
        .timestamp()
    )
    if day == "today":
        ts_low, ts_high = now_ts, end_of_today_utc
    else:
        ts_low, ts_high = end_of_today_utc, end_of_today_utc + 86400

    # Daily lock: cache_key is keyed by DATE only (not hour) so the same
    # prediction list is served all day. Manual /predictions/refresh clears it.
    cache_date = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    cache_key = f"predictions_{day}_{cache_date}"
    cached = await db.prediction_cache.find_one({"cache_key": cache_key}, {"_id": 0})

    if cached and cached.get("predictions"):
        # Iter 60 — keep live + recently-finished matches in "Today's Picks"
        # so the page doesn't collapse to 1 fixture late in the day.  We
        # only drop matches whose kickoff is more than 4 hours in the past
        # AND that aren't currently live.  4h covers a normal 90' match
        # plus stoppage + halftime + late finish — anything older has
        # truly settled and belongs in /history.
        # Iter 61 — when show_settled=True the page wants ALL of today's
        # picks (including ones that already settled before the 4h window)
        # so users can review how the day went.  We skip the staleness
        # filter for that view.
        STALE_AFTER_S = 4 * 3600  # 4 hours
        if show_settled:
            live_only = list(cached["predictions"])
        else:
            live_only = [
                p for p in cached["predictions"]
                if (p.get("match", {}).get("timestamp", 0) + STALE_AFTER_S) >= now_ts
            ]
        if live_only:
            # Apply experimental-market filter ALSO on cache-served results
            # so old cache entries inherit the new accuracy guardrails
            # without forcing a full recompile.
            if not include_experimental:
                try:
                    from calibration import load_calibration_meta
                    if not hasattr(get_top_predictions, "_underperforming_cache"):
                        _meta = await load_calibration_meta(db)
                        get_top_predictions._underperforming_cache = set(
                            _meta.get("underperforming_markets") or []
                        )
                    bad = get_top_predictions._underperforming_cache
                    if bad:
                        for p in live_only:
                            tps = p.get("top_predictions") or []
                            filtered = [m for m in tps if m.get("market_type") not in bad]
                            if filtered:
                                p["top_predictions"] = filtered
                except Exception as e:
                    logger.debug(f"Cache experimental filter skipped: {e}")
            # Iter 76 — attach Trust Score badges on cache-served results too
            try:
                from trust_score import attach_trust_scores
                for p in live_only:
                    league_name = ((p.get("match") or {}).get("league") or {}).get("name") or ""
                    tps = p.get("top_predictions") or []
                    if tps:
                        attach_trust_scores({"markets": tps}, league_name=league_name)
            except Exception as e:
                logger.debug(f"Cache trust score attach skipped: {e}")
            # Iter 61 — attach settlement data (actual score + per-market
            # HIT/MISS verdicts) so the UI can render a SETTLED badge on
            # matches that have already finished.  Cheap: in-memory join
            # against db.prediction_results keyed by fixture_id.  Skipped
            # for fixtures still upcoming.
            try:
                fids = [
                    int(p.get("match", {}).get("fixture_id") or p.get("match", {}).get("id") or 0)
                    for p in live_only
                ]
                fids = [f for f in fids if f]
                if fids:
                    res_cur = db.prediction_results.find(
                        {"fixture_id": {"$in": fids}},
                        {"_id": 0, "fixture_id": 1, "actual_score": 1,
                         "results": 1, "market_outcomes": 1, "markets": 1, "settled_at": 1},
                    )
                    by_fid = {}
                    async for r in res_cur:
                        by_fid[int(r["fixture_id"])] = r
                    for p in live_only:
                        fid = int(p.get("match", {}).get("fixture_id")
                                  or p.get("match", {}).get("id") or 0)
                        if not fid:
                            continue
                        r = by_fid.get(fid)
                        if not r:
                            continue
                        # Actual schema (from settle pipeline) uses `results`
                        # array with `outcome: bool` per market.  Older docs
                        # may use `market_outcomes`/`markets` with a string
                        # verdict — handle both.
                        outcomes = (
                            r.get("results")
                            or r.get("market_outcomes")
                            or r.get("markets")
                            or []
                        )
                        verdict_map = {}
                        for o in outcomes:
                            mt = o.get("market_type")
                            if not mt:
                                continue
                            raw = o.get("outcome")
                            if isinstance(raw, bool):
                                v = "HIT" if raw else "MISS"
                            elif isinstance(raw, str):
                                v = raw.upper()
                                if v in ("WIN", "WON", "TRUE"):
                                    v = "HIT"
                                elif v in ("LOSS", "LOST", "FALSE"):
                                    v = "MISS"
                            else:
                                v = (o.get("verdict") or "").upper() or "VOID"
                            verdict_map[mt] = v
                        won = sum(1 for v in verdict_map.values() if v == "HIT")
                        lost = sum(1 for v in verdict_map.values() if v == "MISS")
                        p["settlement"] = {
                            "actual_score": r.get("actual_score"),
                            "settled_at": r.get("settled_at"),
                            "verdicts": verdict_map,
                            "markets_won": won,
                            "markets_lost": lost,
                        }
            except Exception as e:
                logger.debug(f"settlement attach skipped: {e}")
            logger.info(f"Returning {len(live_only)} cached predictions for {day.upper()} (filtered {len(cached['predictions']) - len(live_only)} stale, show_settled={show_settled})")
            # Iter 48 housekeeping: if the row still has `compiling=True`
            # despite holding fresh predictions, clear it — otherwise
            # any future bug that bypasses path #1 would re-strand users.
            if cached.get("compiling"):
                try:
                    await db.prediction_cache.update_one(
                        {"cache_key": cache_key},
                        {"$set": {
                            "compiling": False,
                            "compiled_at": cached.get("compiled_at") or datetime.now(timezone.utc).isoformat(),
                        }},
                    )
                except Exception:
                    pass
            # Iter 275m — Betway-only league gate for Today's Picks.
            from betway_prediction_filter import filter_betway_predictions
            return filter_betway_predictions(live_only)
        logger.info(f"All {len(cached['predictions'])} cached items for {day} are stale — regenerating")

    # COLD-CACHE PATH: another request may already be compiling — check sentinel.
    # Iter 48: stale-while-revalidate guardrail.  If a previous compile
    # populated `predictions` but failed to clear the `compiling`
    # sentinel (a writer-bug regression we already hit once), we still
    # have to serve those picks rather than return [] forever.  This
    # turns the bug into a self-healing condition: the user sees real
    # predictions immediately, the next request still completes the
    # compile, and the writer-fix above clears the sentinel cleanly.
    if cached and cached.get("compiling"):
        existing = cached.get("predictions") or []
        live_existing = [
            p for p in existing
            if p.get("match", {}).get("timestamp", 0) >= now_ts
        ]
        if live_existing:
            logger.warning(
                f"compiling=True but {len(live_existing)} fresh preds present — serving them (stale-while-revalidate)"
            )
            # Auto-heal — clear the stuck sentinel so the next call doesn't
            # repeat this branch.  Idempotent.
            try:
                await db.prediction_cache.update_one(
                    {"cache_key": cache_key},
                    {"$set": {"compiling": False, "compiled_at": datetime.now(timezone.utc).isoformat()}},
                )
            except Exception as e:
                logger.debug(f"sentinel clear failed: {e}")
            # Iter 275m — Betway-only league gate for Today's Picks.
            from betway_prediction_filter import filter_betway_predictions
            return filter_betway_predictions(live_existing)

        # Iter 145q — Dead-sentinel detection.  If `compiling=True` but the
        # `started_at` is older than 5 minutes, the worker that set the
        # flag has been killed (most likely a backend restart).  Clear the
        # sentinel and fall through to kick off a fresh compile so users
        # don't see "0 predictions loaded" forever.
        try:
            started_iso = cached.get("started_at") or ""
            started_dt = datetime.fromisoformat(started_iso) if started_iso else None
        except Exception:
            started_dt = None
        STUCK_AFTER_S = 5 * 60
        if started_dt is None or (
            (datetime.now(timezone.utc) - started_dt).total_seconds() > STUCK_AFTER_S
        ):
            logger.warning(
                f"Stuck compile sentinel for {cache_key} (started_at={started_iso}) — clearing and re-kicking compile"
            )
            await db.prediction_cache.update_one(
                {"cache_key": cache_key},
                {"$set": {"compiling": False}},
            )
            # Fall through to the "mark compiling + kick background" block below.
        else:
            # No usable predictions yet — return [] so frontend falls back
            # to the compiled-tier cache instantly.
            logger.info(f"Cold-cache compile in progress for {day} — returning [] for fast fallback")
            return []

    # Mark as compiling and kick off the heavy generation in the background.
    await db.prediction_cache.update_one(
        {"cache_key": cache_key},
        {"$set": {
            "cache_key": cache_key,
            "compiling": True,
            "started_at": datetime.now(timezone.utc).isoformat(),
            "predictions": [],
        }},
        upsert=True,
    )
    if background_tasks is not None:
        background_tasks.add_task(_compile_top_predictions_background, day, cache_key)
        logger.info(f"Cold cache for {day}: scheduled background compile, returning [] now")
        return []
    # Fallback path (no BackgroundTasks injected) — fall through to inline compile.

    # Get upcoming-only matches in window. Sort big-league fixtures first so they
    # always appear in the analysed batch even when many lower-league matches exist.
    match_filter = {
        "timestamp": {"$gte": ts_low, "$lt": ts_high},
        "status": {"$in": ["NS", "TBD", "POSTP"]},
    }
    big_pipeline = [
        {"$match": match_filter},
        {"$addFields": {
            "_big_priority": {
                "$cond": [{"$in": ["$league.id", list(BIG_LEAGUE_IDS)]}, 0, 1]
            }
        }},
        {"$sort": {"_big_priority": 1, "timestamp": 1}},
        {"$limit": 60},
        {"$project": {"_id": 0, "_big_priority": 0}},
    ]
    all_matches = await db.matches.aggregate(big_pipeline).to_list(60)

    # Auto-resync if window is empty (e.g., right after midnight or 24h gap)
    if not all_matches and API_FOOTBALL_KEY:
        logger.info(f"No upcoming matches in {day} window — re-syncing fixtures…")
        try:
            await sync_fixtures(db, API_FOOTBALL_KEY, days=7)
            all_matches = await db.matches.find(match_filter, {"_id": 0}).to_list(80)
        except Exception as e:
            logger.error(f"Auto-resync failed: {e}")

    if not all_matches:
        logger.warning(f"No upcoming matches found for {day}")
        # Iter 145q — Clear the sentinel even on the empty path so the
        # next request doesn't spin on the "Cold-cache compile in
        # progress" branch for an entire day (late-UTC days where every
        # fixture has already kicked off legitimately return zero).
        try:
            await db.prediction_cache.update_one(
                {"cache_key": cache_key},
                {"$set": {
                    "compiling": False,
                    "compiled_at": datetime.now(timezone.utc).isoformat(),
                    "predictions": [],
                }},
            )
        except Exception:
            pass
        return []

    logger.info(f"Analyzing {len(all_matches)} UPCOMING matches for {day.upper()}…")
    
    # Initialize DEEP analyzer for comprehensive statistics with DB access
    deep_analyzer = get_deep_analyzer(API_FOOTBALL_KEY, db, B365_TOKEN) if API_FOOTBALL_KEY else None
    
    # Generate predictions with DEEP ANALYSIS for all matches
    predictions_with_scores = []
    
    for match in all_matches:
        try:
            home_team_id = match["home_team"]["id"]
            away_team_id = match["away_team"]["id"]
            home_team_name = match["home_team"]["name"]
            away_team_name = match["away_team"]["name"]
            league_id = match["league"]["id"]
            
            # DEEP ANALYSIS - Like a 50-year betting genius
            if deep_analyzer:
                try:
                    logger.info(f"🔬 DEEP ANALYSIS: {home_team_name} vs {away_team_name}")
                    
                    # 1. HEAD-TO-HEAD Analysis
                    h2h = deep_analyzer.analyze_h2h(home_team_id, away_team_id)
                    
                    # Check if H2H data is available
                    if h2h is None:
                        logger.error(f"❌ NO REAL H2H DATA for {home_team_name} vs {away_team_name}")
                        continue  # Skip match
                    
                    # QUALITY GATE: Skip matches with zero prior meetings.
                    # Without H2H data we cannot properly model BTTS, over/under trends,
                    # rivalry motivation, or derby patterns — so these matches are excluded
                    # from the public prediction list.
                    if (h2h.get("total_meetings", 0) or 0) == 0:
                        logger.info(
                            f"⏭️  Skipping {home_team_name} vs {away_team_name} — no prior H2H meetings"
                        )
                        continue
                    
                    logger.info(f"  H2H: {h2h['team1_wins']}-{h2h['draws']}-{h2h['team2_wins']} | BTTS: {h2h['btts_percentage']}% | Avg Goals: {h2h['avg_goals_per_game']}")
                    
                    # 2. TEAM FORM Analysis (ASYNC - must await)
                    # Iter 134i — derive season from match date
                    from deep_analyzer import season_from_match as _season_from_match
                    _season = _season_from_match(match)
                    home_form = await deep_analyzer.analyze_team_form(home_team_id, league_id, season=_season)
                    away_form = await deep_analyzer.analyze_team_form(away_team_id, league_id, season=_season)
                    
                    # Check if form data is available
                    if home_form is None or away_form is None:
                        logger.error(f"❌ NO REAL FORM DATA for {home_team_name} or {away_team_name}")
                        continue  # Skip match
                    
                    logger.info(f"  {home_team_name}: W{home_form['wins']}-D{home_form['draws']}-L{home_form['losses']} | GF:{home_form['goals_scored']} GA:{home_form['goals_conceded']} | Clean Sheets:{home_form['clean_sheet_percentage']}% | Scoring:{home_form['scoring_consistency']}%")
                    logger.info(f"  {away_team_name}: W{away_form['wins']}-D{away_form['draws']}-L{away_form['losses']} | GF:{away_form['goals_scored']} GA:{away_form['goals_conceded']} | Clean Sheets:{away_form['clean_sheet_percentage']}% | Scoring:{away_form['scoring_consistency']}%")
                    
                    # 3. LEAGUE POSITION & MOTIVATION
                    home_standings = deep_analyzer.analyze_league_standings(home_team_id, league_id, season=_season)
                    away_standings = deep_analyzer.analyze_league_standings(away_team_id, league_id, season=_season)
                    
                    # Check if standings data is available
                    if home_standings is None or away_standings is None:
                        logger.error(f"❌ NO REAL STANDINGS DATA for {home_team_name} or {away_team_name}")
                        continue  # Skip match
                    
                    logger.info(f"  Position: {home_team_name} #{home_standings['position']} | {away_team_name} #{away_standings['position']}")
                    logger.info(f"  Motivation: {home_team_name}: {home_standings['motivation_level']}")
                    
                    # 4. Calculate REAL ELO based on deep analysis
                    base_elo = 1500
                    
                    # ELO influenced by: win%, goal difference, league position, form
                    home_elo = (base_elo + 
                               (home_form['win_percentage'] / 100 - 0.5) * 400 +
                               home_form['goal_difference'] * 3 +
                               (20 - home_standings['position']) * 5 +
                               (home_form['clean_sheet_percentage'] / 100) * 50)
                    
                    away_elo = (base_elo +
                               (away_form['win_percentage'] / 100 - 0.5) * 400 +
                               away_form['goal_difference'] * 3 +
                               (20 - away_standings['position']) * 5 +
                               (away_form['clean_sheet_percentage'] / 100) * 50)
                    
                    # Update prediction engine
                    prediction_engine.elo_ratings[f"{home_team_id}_{match['league']['name']}"] = home_elo
                    prediction_engine.elo_ratings[f"{away_team_id}_{match['league']['name']}"] = away_elo
                    
                    logger.info(f"  📊 CALCULATED ELO: {home_team_name}={home_elo:.0f} | {away_team_name}={away_elo:.0f}")
                    
                    # Build form data for prediction engine using REAL DATA ONLY
                    form_home = {
                        "gd": home_form["goal_difference"],
                        "matches": home_form["matches_played"],
                        "goals_for": home_form["goals_scored"],
                        "goals_against": home_form["goals_conceded"],
                        "goals_scored": home_form["goals_scored"],
                        "goals_conceded": home_form["goals_conceded"],
                        "avg_goals_scored": home_form["avg_goals_scored"],
                        "avg_goals_conceded": home_form["avg_goals_conceded"],
                        "win_rate": home_form["win_percentage"] / 100,
                        "win_percentage": home_form["win_percentage"],
                        "form_score": home_form["win_percentage"] / 100,
                        "btts_tendency": 1 - (home_form["clean_sheet_percentage"] / 100),
                        "h2h": h2h,
                        "standings": home_standings,
                        "scoring_consistency": home_form["scoring_consistency"],
                        "clean_sheet_percentage": home_form["clean_sheet_percentage"],
                        "defensive_solidity": home_form["defensive_solidity"],
                        "failed_to_score": home_form["failed_to_score"],
                        "home_avg_scored": home_form["home_avg_scored"],
                        "away_avg_scored": home_form["away_avg_scored"],
                        "matches_played": home_form["matches_played"]
                    }
                    
                    form_away = {
                        "gd": away_form["goal_difference"],
                        "matches": away_form["matches_played"],
                        "goals_for": away_form["goals_scored"],
                        "goals_against": away_form["goals_conceded"],
                        "goals_scored": away_form["goals_scored"],
                        "goals_conceded": away_form["goals_conceded"],
                        "avg_goals_scored": away_form["avg_goals_scored"],
                        "avg_goals_conceded": away_form["avg_goals_conceded"],
                        "win_rate": away_form["win_percentage"] / 100,
                        "win_percentage": away_form["win_percentage"],
                        "form_score": away_form["win_percentage"] / 100,
                        "btts_tendency": 1 - (away_form["clean_sheet_percentage"] / 100),
                        "h2h": h2h,
                        "standings": away_standings,
                        "scoring_consistency": away_form["scoring_consistency"],
                        "clean_sheet_percentage": away_form["clean_sheet_percentage"],
                        "defensive_solidity": away_form["defensive_solidity"],
                        "failed_to_score": away_form["failed_to_score"],
                        "home_avg_scored": away_form["home_avg_scored"],
                        "away_avg_scored": away_form["away_avg_scored"],
                        "matches_played": away_form["matches_played"]
                    }
                    
                    logger.info(f"  ✅ REAL DATA - {home_team_name}: scoring={form_home['scoring_consistency']}%, clean_sheet={form_home['clean_sheet_percentage']}%")
                    logger.info(f"  ✅ REAL DATA - {away_team_name}: scoring={form_away['scoring_consistency']}%, clean_sheet={form_away['clean_sheet_percentage']}%")
                    
                except Exception as e:
                    logger.error(f"❌ CRITICAL: Could not fetch real data for {home_team_name} vs {away_team_name}: {e}")
                    logger.error(f"⚠️ SKIPPING THIS MATCH - NO FAKE DATA WILL BE SHOWN")
                    # SKIP THIS MATCH - DO NOT SHOW PREDICTIONS WITHOUT REAL DATA
                    continue
            else:
                # NO DEEP ANALYZER AVAILABLE - SKIP THIS MATCH
                logger.error(f"❌ CRITICAL: No deep analyzer available for {home_team_name} vs {away_team_name}")
                logger.error(f"⚠️ SKIPPING THIS MATCH - CANNOT SHOW PREDICTIONS WITHOUT REAL DATA")
                continue
            
            # Generate advanced prediction with REAL stats
            advanced_pred = prediction_engine.generate_prediction(
                match, form_home, form_away, rest_days_home=4, rest_days_away=3
            )
            
            # Check minimum edge thresholds
            # ALWAYS include big-league matches (UCL/UEL/EPL/La Liga/etc)
            # so users see real European action even on tight coin-flip games.
            edges = advanced_pred["edges"]
            league_id = match.get("league", {}).get("id")
            is_big_league = league_id in BIG_LEAGUE_IDS if isinstance(league_id, int) else False
            meets_threshold = is_big_league or (
                any(edges.get(k, 0) >= 0.03 for k in ["home", "away", "over_25", "btts_yes"])
            )
            
            if meets_threshold:
                predictions_with_scores.append({
                    "match": match,
                    "prediction": advanced_pred,
                    "edge_score": advanced_pred["edge_score"],
                    "league": match["league"]["name"],
                    "kickoff": match["timestamp"],
                    "is_big_league": is_big_league,
                    "form_home": form_home,
                    "form_away": form_away,
                })
        
        except Exception as e:
            logger.error(f"Error analyzing match {match.get('id')}: {e}")
            continue
    
    # Data-maturity boost: leagues with plenty of settled samples get a small
    # edge-score bump so more-trusted leagues surface first.
    maturity_by_league: Dict[str, int] = {}
    try:
        pipeline = [
            {"$match": {"league_name": {"$ne": "_GLOBAL_"}}},
            {"$group": {"_id": "$league_name", "samples": {"$sum": "$samples"}}},
        ]
        async for r in db.market_calibration.aggregate(pipeline):
            maturity_by_league[r["_id"]] = r["samples"]
    except Exception as e:
        logger.debug(f"Maturity lookup skipped: {e}")

    def _maturity_mult(league_name: str) -> float:
        s = maturity_by_league.get(league_name, 0)
        if s >= 150:
            return 1.12
        if s >= 75:
            return 1.08
        if s >= 25:
            return 1.04
        return 1.0

    # Sort by edge score (descending), weighted by league data maturity
    for p in predictions_with_scores:
        p["edge_score"] = p["edge_score"] * _maturity_mult(p["league"])
    predictions_with_scores.sort(key=lambda x: x["edge_score"], reverse=True)

    logger.info(f"Found {len(predictions_with_scores)} matches meeting edge thresholds")

    # Apply caps: UNIVERSAL max 5 per league (was: big-leagues bypassed this),
    # max 6 per 2-hour window. Ensures diversity across competitions.
    selected = []
    league_counts = defaultdict(int)
    time_windows = defaultdict(int)

    # First pass: strict league diversity — max 5 per league even for big leagues
    MAX_PER_LEAGUE = 5
    MAX_PER_WINDOW = 6
    MAX_TOTAL = 35

    for item in predictions_with_scores:
        league = item["league"]
        kickoff = item["kickoff"]

        window = (kickoff // 7200) * 7200

        if league_counts[league] >= MAX_PER_LEAGUE:
            continue
        if time_windows[window] >= MAX_PER_WINDOW:
            continue
        if len(selected) >= MAX_TOTAL:
            break

        selected.append(item)
        league_counts[league] += 1
        time_windows[window] += 1
    
    logger.info(f"Selected TOP {len(selected)} predictions with real statistics")
    
    # Format response with top 4 markets per match
    results = []
    for item in selected:
        match = item["match"]
        pred = item["prediction"]
        probs = pred["probabilities"]
        edges = pred["edges"]
        odds = pred["odds"]
        # Re-bind per-match locals — the candidate-collection loop above
        # only set these on its OWN iterations.  Without re-binding here
        # the second loop would carry the LAST candidate's team_name,
        # form_home/away and h2h into every market generation, which
        # caused Forebet lookups, deep-analyzer BTTS calls, and rationale
        # text to all use the wrong team's data.
        home_team_name = match["home_team"]["name"]
        away_team_name = match["away_team"]["name"]
        home_team_id = match["home_team"].get("id")
        away_team_id = match["away_team"].get("id")
        form_home = item.get("form_home") or {}
        form_away = item.get("form_away") or {}
        
        # Build market predictions - ensure we have key market types
        markets = []
        
        # 1. 1X2 Market (Win/Draw/Lose)
        max_1x2 = max([("Home Win", probs["home"]), ("Draw", probs["draw"]), ("Away Win", probs["away"])], key=lambda x: x[1])
        
        if max_1x2[0] == "Home Win":
            markets.append({
                "market_type": "1X2 Match Result",
                "prediction": "Home Win",
                "confidence": round(probs["home"] * 100, 1),
                "risk_level": "Low" if probs["home"] > 0.60 else "Medium" if probs["home"] > 0.45 else "High",
                "rationale": f"ELO-based model (λ: {pred['lambda_home']}-{pred['lambda_away']}) with {round(edges.get('home',0)*100, 1)}% edge. Home ELO: {pred['elo_home']}, Away: {pred['elo_away']}",
                "odds": odds.get("home"),
                "edge": round(edges.get("home", 0) * 100, 1)
            })
        elif max_1x2[0] == "Away Win":
            markets.append({
                "market_type": "1X2 Match Result",
                "prediction": "Away Win",
                "confidence": round(probs["away"] * 100, 1),
                "risk_level": "Medium" if probs["away"] > 0.40 else "High",
                "rationale": f"Advanced Poisson model shows {round(edges.get('away',0)*100, 1)}% edge. Expected goals: {pred['lambda_home']}-{pred['lambda_away']}",
                "odds": odds.get("away"),
                "edge": round(edges.get("away", 0) * 100, 1)
            })
        else:
            markets.append({
                "market_type": "1X2 Match Result",
                "prediction": "Draw",
                "confidence": round(probs["draw"] * 100, 1),
                "risk_level": "Medium",
                "rationale": f"Balanced matchup. Model probability: {round(probs['draw']*100,1)}%. λ home: {pred['lambda_home']}, away: {pred['lambda_away']}",
                "odds": odds.get("draw"),
                "edge": round(edges.get("draw", 0) * 100, 1)
            })
        
        # 2. Draw No Bet (DNB)
        dnb_home_prob = probs["home"] / (probs["home"] + probs["away"])
        dnb_away_prob = probs["away"] / (probs["home"] + probs["away"])
        
        if dnb_home_prob > 0.50:
            markets.append({
                "market_type": "Draw No Bet (DNB)",
                "prediction": "Home Win (Draw Refunded)",
                "confidence": round(dnb_home_prob * 100, 1),
                "risk_level": "Low" if dnb_home_prob > 0.60 else "Medium",
                "rationale": f"Draw No Bet: {round(dnb_home_prob*100,1)}% probability excluding draw. Safe bet with draw refund protection",
                "odds": None,
                "edge": None
            })
        else:
            markets.append({
                "market_type": "Draw No Bet (DNB)",
                "prediction": "Away Win (Draw Refunded)",
                "confidence": round(dnb_away_prob * 100, 1),
                "risk_level": "Low" if dnb_away_prob > 0.60 else "Medium",
                "rationale": f"Draw No Bet: {round(dnb_away_prob*100,1)}% probability excluding draw. Draw returns stake",
                "odds": None,
                "edge": None
            })
        
        # 3. Double Chance
        home_or_draw_prob = probs["home"] + probs["draw"]
        away_or_draw_prob = probs["away"] + probs["draw"]
        
        if home_or_draw_prob > away_or_draw_prob:
            markets.append({
                "market_type": "Double Chance",
                "prediction": "Home Win or Draw",
                "confidence": round(home_or_draw_prob * 100, 1),
                "risk_level": "Low",
                "rationale": f"Safe bet with {round(home_or_draw_prob*100,1)}% probability. Covers two outcomes (Home Win OR Draw)",
                "odds": None,
                "edge": None
            })
        else:
            markets.append({
                "market_type": "Double Chance",
                "prediction": "Away Win or Draw",
                "confidence": round(away_or_draw_prob * 100, 1),
                "risk_level": "Low",
                "rationale": f"Safe bet with {round(away_or_draw_prob*100,1)}% probability. Covers two outcomes (Away Win OR Draw)",
                "odds": None,
                "edge": None
            })
        
        # 4. Both Teams to Score (BTTS) - MULTI-SOURCE CONSENSUS
        # Combines Poisson (advanced engine), deep analyzer, h2h, Forebet and enhanced engine.
        deep_btts = None
        if "h2h" in form_home and deep_analyzer:
            try:
                logger.info(f"🔍 Calculating BTTS with REAL data for {match['home_team']['name']} vs {match['away_team']['name']}")
                deep_btts = deep_analyzer.calculate_btts_probability(
                    form_home, form_away, form_home["h2h"], home_is_home=True
                )
                if deep_btts is None:
                    logger.info(
                        "  ⏭️  Deep analyzer BTTS skipped — insufficient input "
                        "factors (iter 207: no fabricated baseline)."
                    )
                else:
                    logger.info(f"  ✅ Deep analyzer BTTS: {deep_btts:.3f}")
            except Exception as e:
                logger.warning(f"Deep analyzer BTTS calculation failed: {e}")
                deep_btts = None

        # Build sofascore signal from h2h if present (real meetings only).
        sofa_signal = None
        h2h_meetings = form_home.get("h2h", {}).get("total_meetings", 0) if "h2h" in form_home else 0
        if h2h_meetings > 0:
            sofa_signal = {
                "h2h_btts_pct": form_home["h2h"].get("btts_percentage", 50),
                "avg_goals": form_home["h2h"].get("avg_goals_per_game", 2.5),
            }

        # Forebet signal — DISABLED inline (slow synchronous scrape).
        # Use the dedicated /api/forebet/warm endpoint to populate the cache,
        # then lookup is instant. Otherwise we skip Forebet for this request.
        try:
            from forebet_scraper import _CACHE as _forebet_cache
            date_str = (match.get("date") or "")[:10]
            cache_key_fb = f"forebet_index_{date_str}"
            if date_str and cache_key_fb in _forebet_cache:
                forebet_pred = get_forebet_prediction(
                    home_team_name, away_team_name, match.get("date", ""),
                    home_form=form_home, away_form=form_away,
                )
            else:
                forebet_pred = None
        except Exception as e:
            logger.debug(f"Forebet lookup failed: {e}")
            forebet_pred = None

        # Enhanced engine — runs the full feature-scored MRE/GTE/PPE algorithm.
        # INJURY & SUSPENSION DATA — pass to enhanced engine so it can
        # downgrade confidence when key squad members are unavailable.
        home_injuries = []
        away_injuries = []
        try:
            if deep_analyzer:
                inj = deep_analyzer.fetch_injuries_for_fixture(match.get("fixture_id") or match.get("id"))
                grouped = (inj or {}).get("grouped") or {}
                home_injuries = grouped.get(home_team_id, []) or []
                away_injuries = grouped.get(away_team_id, []) or []
                if inj and inj.get("fetched"):
                    logger.info(
                        f"  🩹 Injuries — {home_team_name}: {len(home_injuries)} · "
                        f"{away_team_name}: {len(away_injuries)}"
                    )
        except Exception as e:
            logger.debug(f"Injuries fetch failed: {e}")

        enhanced_pred = None
        try:
            enhanced_engine = get_enhanced_engine()
            enhanced_pred = enhanced_engine.generate_enhanced_prediction(
                match=match,
                home_stats=form_home,
                away_stats=form_away,
                h2h=form_home.get("h2h", {}) or {},
                context={
                    "home_position": form_home.get("standings", {}).get("position", 10),
                    "away_position": form_away.get("standings", {}).get("position", 10),
                    "home_injuries": home_injuries,
                    "away_injuries": away_injuries,
                    "odds": odds,
                },
                skip_priority_filter=True,
            )
        except Exception as e:
            logger.warning(f"Enhanced engine failed: {e}")
            enhanced_pred = None

        consensus = build_consensus(
            advanced_pred=pred,
            deep_btts=deep_btts,
            enhanced_pred=enhanced_pred,
            sofascore_signal=sofa_signal,
        )

        # Mix in Forebet signal as additional consensus weight (low weight by default).
        if forebet_pred and forebet_pred.get("source") == "forebet":
            fb_btts = forebet_pred.get("btts_yes")
            if fb_btts is not None:
                consensus["btts_yes"] = round((consensus["btts_yes"] * 0.85) + (fb_btts * 0.15), 4)
                consensus["btts_no"] = round(1 - consensus["btts_yes"], 4)
                consensus["sources_used"].append("forebet")
                consensus["source_count"] += 1

        btts_yes_prob = consensus["btts_yes"]
        btts_no_prob = consensus["btts_no"]
        logger.info(f"  📊 CONSENSUS BTTS: yes={btts_yes_prob:.3f} no={btts_no_prob:.3f} sources={consensus['source_count']}")
        
        if btts_yes_prob > btts_no_prob:
            # Detailed rationale for BTTS Yes using enhanced variation data
            home_scoring = form_home.get("home_avg_scored", form_home.get("goals_for", 10) / max(form_home.get("matches", 8), 1))
            away_scoring = form_away.get("away_avg_scored", form_away.get("goals_for", 10) / max(form_away.get("matches", 8), 1))
            h2h_btts = form_home.get("h2h", {}).get("btts_percentage", 50)
            home_scoring_consistency = form_home.get("scoring_consistency", 70)
            away_scoring_consistency = form_away.get("scoring_consistency", 70)
            
            markets.append({
                "market_type": "Both Teams to Score (BTTS)",
                "prediction": "Yes",
                "confidence": round(btts_yes_prob * 100, 1),
                "risk_level": "Low" if btts_yes_prob > 0.70 else "Medium" if btts_yes_prob > 0.55 else "High",
                "rationale": f"BTTS YES: Home avg {home_scoring:.1f} goals ({home_scoring_consistency:.0f}% scoring consistency), Away avg {away_scoring:.1f} goals ({away_scoring_consistency:.0f}% consistency). H2H BTTS in {h2h_btts:.1f}% of meetings. Both teams scoring regularly.",
                "odds": odds.get("btts_yes"),
                "edge": round(edges.get("btts_yes", 0) * 100, 1)
            })
        else:
            # Detailed rationale for BTTS No using enhanced variation data
            home_clean = form_home.get("clean_sheet_percentage", 30)
            away_clean = form_away.get("clean_sheet_percentage", 30)
            home_scoring_consistency = form_home.get("scoring_consistency", 70)
            away_scoring_consistency = form_away.get("scoring_consistency", 70)
            home_failed = form_home.get("failed_to_score", 2)
            away_failed = form_away.get("failed_to_score", 2)
            
            markets.append({
                "market_type": "Both Teams to Score (BTTS)",
                "prediction": "No",
                "confidence": round(btts_no_prob * 100, 1),
                "risk_level": "Low" if btts_no_prob > 0.70 else "Medium" if btts_no_prob > 0.55 else "High",
                "rationale": f"BTTS NO: Home {home_clean:.0f}% clean sheets ({home_scoring_consistency:.0f}% scoring consistency), Away {away_clean:.0f}% clean sheets ({away_scoring_consistency:.0f}% consistency). Home failed to score {home_failed} times, Away {away_failed} times. Strong defensive setup expected.",
                "odds": odds.get("btts_no"),
                "edge": round(edges.get("btts_no", 0) * 100, 1)
            })

        # 4b. Forebet • Match Result + Forebet • Goals Total — DISABLED (Iter 145bk).
        # The two Forebet markets were producing low signal across hundreds
        # of settled samples and polluting overall stats.  Block removed.

        # 5. Asian Handicap (derived from 1X2)
        try:
            elo_gap = (pred.get("elo_home", 1500) - pred.get("elo_away", 1500)) / 200.0
            markets.append(market_asian_handicap(probs, elo_gap))
        except Exception as e:
            logger.debug(f"AH market failed: {e}")

        # Pull league + referee baselines (cached 7 days) for richer corners/cards
        league_baseline = None
        referee_profile = None
        try:
            league_baseline = await get_league_baseline(
                db, API_FOOTBALL_KEY, match["league"]["id"], 2024
            )
        except Exception as e:
            logger.debug(f"League baseline lookup failed: {e}")
        try:
            referee_name = match.get("referee") or ""
            if referee_name:
                referee_profile = await get_referee_profile(db, API_FOOTBALL_KEY, referee_name)
        except Exception as e:
            logger.debug(f"Referee profile lookup failed: {e}")

        # --- Halftime markets (data-driven: derived from FT lambdas) ----------
        # ~45 % of FT goals land before HT on average across top leagues.
        try:
            import math
            lam_h_ht = float(pred.get("lambda_home", 1.3)) * 0.45
            lam_a_ht = float(pred.get("lambda_away", 1.3)) * 0.45

            def _poi(k, lam):
                return math.exp(-lam) * (lam ** k) / math.factorial(k)

            p_h_ht, p_d_ht, p_a_ht = 0.0, 0.0, 0.0
            for _h in range(5):
                for _a in range(5):
                    _p = _poi(_h, lam_h_ht) * _poi(_a, lam_a_ht)
                    if _h > _a: p_h_ht += _p
                    elif _h < _a: p_a_ht += _p
                    else: p_d_ht += _p
            _tot = p_h_ht + p_d_ht + p_a_ht
            if _tot > 0:
                p_h_ht, p_d_ht, p_a_ht = p_h_ht/_tot, p_d_ht/_tot, p_a_ht/_tot
            if p_h_ht >= max(p_d_ht, p_a_ht):
                ht_pick, ht_conf = "Home", round(p_h_ht * 100, 1)
            elif p_d_ht >= p_a_ht:
                ht_pick, ht_conf = "Draw", round(p_d_ht * 100, 1)
            else:
                ht_pick, ht_conf = "Away", round(p_a_ht * 100, 1)

            p_over05_ht = 1 - (math.exp(-lam_h_ht) * math.exp(-lam_a_ht))
            ou_pick = "Over 0.5" if p_over05_ht >= 0.5 else "Under 0.5"
            ou_conf = round(100 * max(p_over05_ht, 1 - p_over05_ht), 1)

            p_btts_ht = (1 - math.exp(-lam_h_ht)) * (1 - math.exp(-lam_a_ht))
            btts_pick = "Yes" if p_btts_ht >= 0.5 else "No"
            btts_conf = round(100 * max(p_btts_ht, 1 - p_btts_ht), 1)

            def _ht_risk(c): return "Low" if c >= 72 else "Medium" if c >= 58 else "High"

            markets.append({
                "market_type": "HT Result",
                "prediction": ht_pick,
                "confidence": ht_conf,
                "risk_level": _ht_risk(ht_conf),
                "rationale": (
                    f"HT 1X2 (λH={lam_h_ht:.2f}, λA={lam_a_ht:.2f}, share 0.45): "
                    f"H {p_h_ht:.1%} · D {p_d_ht:.1%} · A {p_a_ht:.1%}"
                ),
                "edge": None, "odds": None,
            })
            markets.append({
                "market_type": "HT O/U 0.5",
                "prediction": ou_pick,
                "confidence": ou_conf,
                "risk_level": _ht_risk(ou_conf),
                "rationale": f"P(≥1 HT goal) = {p_over05_ht:.1%}",
                "edge": None, "odds": None,
            })
            markets.append({
                "market_type": "HT BTTS",
                "prediction": btts_pick,
                "confidence": btts_conf,
                "risk_level": _ht_risk(btts_conf),
                "rationale": (
                    f"P(both score by HT) = {(1-math.exp(-lam_h_ht)):.1%}×{(1-math.exp(-lam_a_ht)):.1%} "
                    f"= {p_btts_ht:.1%}"
                ),
                "edge": None, "odds": None,
            })

            # Also persist to db.halftime_predictions so accuracy_tracker can grade them
            try:
                await db.halftime_predictions.update_one(
                    {"fixture_id": match.get("fixture_id")},
                    {"$set": {
                        "fixture_id": match.get("fixture_id"),
                        "match_id": match.get("id"),
                        "ht_result": markets[-3],
                        "ht_over_under": markets[-2],
                        "ht_btts": markets[-1],
                        "generated_at": datetime.now(timezone.utc).isoformat(),
                    }},
                    upsert=True,
                )
            except Exception as _e:
                logger.debug(f"HT persist skipped: {_e}")
        except Exception as e:
            logger.debug(f"HT markets inline compute failed: {e}")

        # 6. Corners (real league baseline + team variance + lambda fallback + fixture jitter)
        try:
            markets.append(corners_market(
                form_home, form_away, match["league"]["name"],
                league_baseline=league_baseline,
                lambda_home=pred.get("lambda_home"),
                lambda_away=pred.get("lambda_away"),
                fixture_id=match.get("fixture_id"),
            ))
        except Exception as e:
            logger.debug(f"Corners market failed: {e}")

        # 7. Cards
        try:
            cards = cards_market(
                form_home, form_away, match["league"]["name"],
                league_baseline=league_baseline, referee_profile=referee_profile,
                lambda_home=pred.get("lambda_home"),
                lambda_away=pred.get("lambda_away"),
                elo_gap=elo_gap,
                fixture_id=match.get("fixture_id"),
            )
            if cards is not None:
                markets.append(cards)
            else:
                logger.debug(
                    f"Cards market skipped fid={match.get('fixture_id')} — "
                    f"no real defensive_solidity for either team."
                )
        except Exception as e:
            logger.debug(f"Cards market failed: {e}")

        # 8. Correct Score (top-1 + alternatives) — uses bivariate Poisson matrix.
        try:
            rho = prediction_engine.get_rho(match["league"]["name"])
            score_matrix = prediction_engine.bivariate_poisson_matrix(
                pred["lambda_home"], pred["lambda_away"], rho,
                prediction_engine.config.GOAL_CAP,
            )
            markets.append(correct_score_market(score_matrix.tolist() if hasattr(score_matrix, "tolist") else score_matrix))
        except Exception as e:
            logger.debug(f"Correct Score market failed: {e}")

        # 9-11. Surface enhanced engine MRE/GTE/PPE picks — DISABLED (Iter 145bk).
        # The three Enhanced • Match Result / Goals Total / Prop-Special
        # markets were producing 0% hit-rate on 184 settled samples
        # each and dragging down overall accuracy.  Block removed; the
        # `enhanced_pred` object is still fetched but its picks are not
        # surfaced as standalone markets.

        # === Experimental-market filter ===
        # Hide markets whose recent global hit rate is below 45%
        # (currently 1X2 Match Result, Asian Handicap, HT Result based
        # on settled outcomes).  The user can opt-in via
        # ?include_experimental=true to surface them again.
        # Iter 68 — also hide (market, league) pairs that are
        # under-performing in THIS league specifically.
        try:
            from calibration import load_calibration_meta, is_pair_underperforming
            if not hasattr(get_top_predictions, "_underperforming_cache"):
                _meta = await load_calibration_meta(db)
                get_top_predictions._underperforming_cache = set(
                    _meta.get("underperforming_markets") or []
                )
            underperforming = get_top_predictions._underperforming_cache
            try:
                _league_for_filter = match["league"]["name"]
            except Exception:
                _league_for_filter = None
            if (underperforming or _league_for_filter) and not include_experimental:
                from loss_analyzer import is_filtered as _loss_filtered, shrink_for as _shrink_for
                _country_for_filter = (match.get("league") or {}).get("country") or ""
                # First — apply the auto-shrink BEFORE the filter so a
                # raw 87% pick on an inverted bucket gets shown as e.g.
                # 78% AND falls into the new bucket for filtering.
                for m in markets:
                    raw_conf = float(m.get("confidence") or 50)
                    target = _shrink_for(
                        m.get("market_type") or "",
                        raw_conf,
                        league_name=_league_for_filter or "",
                    )
                    # Phase B1 — canonical probability pipeline metadata.
                    # Every market records its raw model probability (0-100
                    # percentage) BEFORE any adjustment, so downstream
                    # consumers can tell the pre- and post-calibration
                    # values apart.  ``raw_model_probability_pct`` is the
                    # pre-shrink value; ``calibrated_probability_pct`` /
                    # ``final_probability_pct`` is whatever we route to
                    # EV, Kelly, and ranking — i.e. ``confidence`` after
                    # any auto-shrink below.
                    m.setdefault("raw_model_probability_pct", raw_conf)
                    if target is not None:
                        m["raw_confidence"] = raw_conf
                        m["confidence"] = round(target, 1)
                        m["calibrated_probability_pct"] = round(target, 1)
                        m["final_probability_pct"] = round(target, 1)
                        m["probability_source"] = "calibration_shrink"
                        r = m.get("rationale") or ""
                        if "Auto-shrunk" not in r:
                            scope = f" [{_league_for_filter}]" if _league_for_filter else ""
                            m["rationale"] = (r + f" · 📐 Auto-shrunk{scope} {raw_conf:.1f}%→{target:.1f}% (calibration inversion)").strip(" ·")
                    else:
                        m.setdefault("calibrated_probability_pct", raw_conf)
                        m.setdefault("final_probability_pct", raw_conf)
                        m.setdefault("probability_source", "raw_model")
                filtered = [
                    m for m in markets
                    if m.get("market_type") not in underperforming
                    and not (
                        _league_for_filter
                        and is_pair_underperforming(m.get("market_type") or "", _league_for_filter)
                    )
                    and not _loss_filtered(
                        m.get("market_type") or "",
                        country=_country_for_filter,
                        confidence=float(m.get("confidence") or 50),
                    )
                ]
                # Phase A1 — fail-closed. Historically the engine did
                # ``if filtered: markets = filtered`` which re-admitted
                # rejected candidates whenever every market was filtered
                # out. The correct semantic is "all rejected" and the
                # caller must see an empty list so it can distinguish
                # "no candidates" from "all candidates failed the risk
                # filters".  See Phase A audit, item A1.
                markets = filtered

            # Iter 76 — Trust Score badge per market.
            try:
                from trust_score import attach_trust_scores
                attach_trust_scores(
                    {"markets": markets},
                    league_name=_league_for_filter or "",
                )
            except Exception as e:
                logger.debug(f"trust scores skipped: {e}")
        except Exception as e:
            logger.debug(f"Top15 experimental filter skipped: {e}")

        # Iter 134 — context-aware nudges (bounded ±6pp per market).
        # Uses per-team home/away splits, HT/2H timing, scoring rates,
        # streaks + Aiscore league-pressure overlay.
        try:
            await _apply_context_nudges_to_markets(
                markets=markets,
                home_id=home_team_id,
                away_id=away_team_id,
                league_id=(match.get("league") or {}).get("id"),
                home_name=home_team_name,
                away_name=away_team_name,
                league_name=(match.get("league") or {}).get("name") or "",
            )
        except Exception as e:
            logger.debug(f"top15 ctx-nudge pass failed: {e}")

        # Keep top 14 markets for richer output (4 base + 3 HT + 4 extended + 3 enhanced)
        top_markets = markets[:14]
        
        results.append({
            "match": match,
            "top_predictions": top_markets,
            "h2h": (form_home.get("h2h") or {}),
            "team_form": {
                "home": {
                    "win_percentage": form_home.get("win_percentage"),
                    "goals_scored": form_home.get("goals_scored"),
                    "goals_conceded": form_home.get("goals_conceded"),
                    "clean_sheet_percentage": form_home.get("clean_sheet_percentage"),
                    "scoring_consistency": form_home.get("scoring_consistency"),
                    "matches_played": form_home.get("matches_played"),
                },
                "away": {
                    "win_percentage": form_away.get("win_percentage"),
                    "goals_scored": form_away.get("goals_scored"),
                    "goals_conceded": form_away.get("goals_conceded"),
                    "clean_sheet_percentage": form_away.get("clean_sheet_percentage"),
                    "scoring_consistency": form_away.get("scoring_consistency"),
                    "matches_played": form_away.get("matches_played"),
                },
            },
            "generated_at": datetime.now(timezone.utc).isoformat(),
            "edge_score": round(item["edge_score"], 4),
            "model_info": {
                "lambda_home": pred["lambda_home"],
                "lambda_away": pred["lambda_away"],
                "elo_home": pred["elo_home"],
                "elo_away": pred["elo_away"]
            }
        })

        # Persist per-match prediction so the accuracy tracker can settle it later.
        try:
            await db.predictions.update_one(
                {"fixture_id": match["fixture_id"]},
                {"$set": {
                    "id": str(uuid.uuid4()),
                    "match_id": match["id"],
                    "fixture_id": match["fixture_id"],
                    "markets": top_markets,
                    "generated_at": datetime.now(timezone.utc).isoformat(),
                }},
                upsert=True,
            )
        except Exception as e:
            logger.debug(f"Persist prediction failed for fixture {match.get('fixture_id')}: {e}")
    
    # Cache results for faster subsequent requests (per-hour key already set above).
    # Iter 48: explicitly clear the `compiling` sentinel and stamp
    # `compiled_at` so the reader path knows the compile is finished.
    # Without these the reader saw `compiling=True` and returned []
    # even though `predictions` was populated.
    #
    # Iter 85 — Quantum overlay.  Before caching, merge the parallel
    # Quantum engine's picks into the results according to the
    # site-wide `headline_routing` config.  Downstream compilers
    # (Top20 Elite/Master, Easy Wins, Schedule, HomePage) read this
    # cache, so this single overlay flips the whole platform to
    # Quantum-as-primary without duplicating pipeline work.
    try:
        from quantum_overlay import apply_quantum_overlay
        results, _ovr_stats = await apply_quantum_overlay(db, results)
    except Exception as e:
        logger.warning(f"quantum overlay failed for {day}: {e}")

    cache_doc = {
        "cache_key": cache_key,
        "predictions": results,
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "compiled_at": datetime.now(timezone.utc).isoformat(),
        "compiling": False,
        "day": day
    }
    
    try:
        await db.prediction_cache.update_one(
            {"cache_key": cache_key},
            {"$set": cache_doc},
            upsert=True
        )
        logger.info(f"Cached {len(results)} predictions for {day}")
    except Exception as e:
        logger.warning(f"Failed to cache predictions: {e}")

    # Snapshot into daily_archive so this day's picks survive the next refresh
    try:
        from daily_archive import snapshot_day
        target_date = datetime.now(timezone.utc).date()
        if day == "tomorrow":
            target_date = target_date + timedelta(days=1)
        await snapshot_day(db, day_key=day, date_iso=target_date.strftime("%Y-%m-%d"), predictions=results)
    except Exception as e:
        logger.warning(f"Daily archive snapshot failed: {e}")

    # Iter 275m — Betway-only league gate for Today's Picks (fresh compile path).
    from betway_prediction_filter import filter_betway_predictions
    return filter_betway_predictions(results)

# Daily Compiler Endpoints

async def _run_compile_job(job_id: str):
    """Internal worker — runs daily compile in the background."""
    await update_job(db, job_id, status="running", started_at=datetime.now(timezone.utc).isoformat())
    try:
        async def _get_for_day(day: str):
            # Iter 145c — Ensure the prediction_cache is warm before the
            # tiered compiler asks for "today"/"tomorrow" picks.  The
            # cold-cache branch of `get_top_predictions` kicks off
            # background generation and returns `[]` on the first call,
            # which made the compiler persist an empty tier doc and
            # leave the homepage showing yesterday's data until a
            # subsequent compile.  Poll up to 5 minutes for the cache to
            # populate before falling back to whatever's available.
            preds = await get_top_predictions(day=day)
            if preds:
                return preds
            for _ in range(30):  # 30 × 10s = 5min
                await asyncio.sleep(10)
                preds = await get_top_predictions(day=day)
                if preds:
                    return preds
            return preds  # may still be empty — better than infinite loop

        compiler = get_compiler(db, _get_for_day)
        results = await compiler.compile_daily_predictions()
        await update_job(
            db, job_id,
            status="complete",
            finished_at=datetime.now(timezone.utc).isoformat(),
            result={
                "today_tiers": list(results.get("today", {}).keys()),
                "tomorrow_tiers": list(results.get("tomorrow", {}).keys()),
                "compiled_at": results["compiled_at"],
            },
        )
    except Exception as e:
        logger.exception(f"Compile job {job_id} failed")
        await update_job(
            db, job_id,
            status="failed",
            error=str(e),
            finished_at=datetime.now(timezone.utc).isoformat(),
        )


@api_router.post("/predictions/compile")
async def compile_daily_predictions(background_tasks: BackgroundTasks, wait: bool = False):
    """
    Trigger daily prediction compilation.

    By default schedules a background job and returns immediately with a job_id.
    Job state persists in MongoDB so it survives restarts.

    Pass `wait=true` to block until done.
    """
    job = await create_job(db)
    job_id = job["job_id"]

    if wait:
        await _run_compile_job(job_id)
        final = await get_job(db, job_id)
        return {"success": final.get("status") == "complete", **final}

    background_tasks.add_task(_run_compile_job, job_id)
    return {
        "success": True,
        "message": "Compilation started in background",
        "job_id": job_id,
        "status_url": f"/api/predictions/compile/status?job_id={job_id}",
    }


@api_router.get("/predictions/compile/status")
async def compile_status(job_id: str):
    """Poll status of a background compile job."""
    job = await get_job(db, job_id)
    if not job:
        raise HTTPException(status_code=404, detail="Job not found")
    return job


@api_router.get("/predictions/compile/jobs")
async def list_compile_jobs(limit: int = 20):
    """Recent compile jobs (most recent first)."""
    return await list_recent_jobs(db, limit=limit)

@api_router.get("/predictions/tiered")
async def get_tiered_predictions(day: str = "today", tier: str = "gold"):
    """
    Get pre-compiled predictions by tier and day
    
    Parameters:
    - day: "today" or "tomorrow" (default: "today")
    - tier: "diamond", "platinum", "gold", "silver", "bronze" (default: "gold")
    """
    # Validate parameters
    if day not in ["today", "tomorrow"]:
        raise HTTPException(status_code=400, detail="Invalid day. Must be 'today' or 'tomorrow'")
    
    valid_tiers = ["diamond", "platinum", "gold", "silver", "bronze"]
    if tier.lower() not in valid_tiers:
        raise HTTPException(status_code=400, detail=f"Invalid tier. Must be one of: {', '.join(valid_tiers)}")
    
    # Get compiled predictions from database
    compiled = await db.compiled_predictions.find_one({
        "day": day,
        "tier": tier.lower()
    }, {"_id": 0})
    
    if not compiled:
        raise HTTPException(
            status_code=404, 
            detail=f"No compiled predictions found for {tier} tier on {day}. Run /api/predictions/compile first."
        )

    # Iter 145c — Freshness guard.  `day="today"` / `day="tomorrow"` are
    # relative labels, but the upsert key in `compiled_predictions` is
    # also keyed on those labels.  That means a doc compiled on day N
    # for "today" sticks around as the "today" doc forever unless the
    # next compile job overwrites it.  In production we'd seen May-9
    # data being served as "today" on May-18.  Validate the doc's
    # `date` field (or `compiled_at` fallback) actually matches the
    # current calendar date for the requested label and treat stale
    # docs as 404 so the frontend can fall through to lazy generation
    # or a "Predictions pending" state instead of showing 9-day-old
    # picks for today.
    now_utc = datetime.now(timezone.utc)
    expected_date = now_utc.date() if day == "today" else (now_utc + timedelta(days=1)).date()
    doc_date_iso = compiled.get("date") or compiled.get("compiled_at")
    doc_date_obj = None
    if doc_date_iso:
        try:
            doc_date_obj = datetime.fromisoformat(str(doc_date_iso).replace("Z", "+00:00")).date()
        except Exception:
            doc_date_obj = None
    if doc_date_obj is not None and doc_date_obj != expected_date:
        logger.warning(
            "[tiered] stale cache rejected: day=%s tier=%s doc.date=%s expected=%s",
            day, tier, doc_date_obj, expected_date,
        )
        raise HTTPException(
            status_code=404,
            detail=(
                f"Stale {tier} cache for {day} (compiled for {doc_date_obj}, "
                f"today is {expected_date}). Awaiting recompile."
            ),
        )

    return {
        "tier": tier.capitalize(),
        "day": day.capitalize(),
        "predictions": compiled.get("predictions", []),
        "stats": compiled.get("stats", {}),
        "compiled_at": compiled.get("compiled_at"),
        "expires_at": compiled.get("expires_at")
    }

# 24-Hour Cache Management Endpoints
@api_router.post("/cache/sync_24h")
async def sync_24h_cache():
    """
    Download and cache 24 hours of data
    Prevents excessive API calls by pre-fetching all required data
    """
    try:
        cache_manager = get_cache_manager(db, API_FOOTBALL_KEY)
        result = await cache_manager.download_24h_data(max_games=100)
        return result
    except Exception as e:
        logger.error(f"Cache sync failed: {e}")
        raise HTTPException(status_code=500, detail=f"Cache sync failed: {str(e)}")

@api_router.get("/cache/status")
async def get_cache_status():
    """
    Get current cache status
    """
    try:
        # Count cached records
        total_cached = await db.data_cache_24h.count_documents({})
        valid_cached = await db.data_cache_24h.count_documents({
            "expires_at": {"$gt": datetime.now(timezone.utc)}
        })
        
        return {
            "total_records": total_cached,
            "valid_records": valid_cached,
            "expired_records": total_cached - valid_cached,
            "status": "healthy" if valid_cached > 50 else "needs_refresh"
        }
    except Exception as e:
        logger.error(f"Cache status check failed: {e}")
        raise HTTPException(status_code=500, detail=str(e))

@api_router.get("/predictions/{match_id}/analysis")
async def get_match_analysis(match_id: str, lang: Optional[str] = None, request: Request = None):
    """Get comprehensive analysis for a specific match.

    Iter 61 — Accepts `?lang=fr|es|ln|en` (or Accept-Language header)
    and translates the journalist Expert Analysis narrative on-demand
    via Claude Sonnet 4.5.  English is the canonical output and served
    unchanged.  Translations are Mongo-cached per (lang, text-hash).
    """
    try:
        # Resolve preferred language (query param > header > default 'en').
        if not lang and request is not None:
            try:
                lang = (request.headers.get("accept-language") or "").split(",")[0].strip()
            except Exception:
                lang = None
        # Get match — lookup by stable `id` first, then fall back to
        # `fixture_id` because `id` can be regenerated on fixtures re-sync
        # while `fixture_id` is stable. Also accept numeric fixture_id strings.
        match = await db.matches.find_one({"id": match_id}, {"_id": 0})
        if not match:
            try:
                fx_int = int(match_id)
                match = await db.matches.find_one({"fixture_id": fx_int}, {"_id": 0})
            except (TypeError, ValueError):
                match = None
        if not match:
            # Last resort: try fixture_id as string
            match = await db.matches.find_one({"fixture_id": match_id}, {"_id": 0})
        if not match:
            # Iter 145ag — fall back to reconstructing the minimal match
            # doc from the Halftime Daily-25 betslip or predictions store
            # when fixtures_sync has already wiped the row.  Keeps the
            # click-to-analyze flow working from any persisted slate even
            # after the 00:30 UTC sync purge.
            fx_int_for_lookup = None
            try:
                fx_int_for_lookup = int(match_id)
            except (TypeError, ValueError):
                pass

            # Source 1 — current HT betslip slates (richest match metadata).
            if fx_int_for_lookup is not None:
                slip = await db.halftime_betslip_daily.find_one(
                    {"picks.fixture_id": fx_int_for_lookup},
                    {"_id": 0, "picks": {"$elemMatch": {"fixture_id": fx_int_for_lookup}}},
                )
                pk = (slip or {}).get("picks") or []
                if pk:
                    p = pk[0]
                    match = {
                        "id": str(p.get("fixture_id")),
                        "fixture_id": p.get("fixture_id"),
                        "home_team": p.get("home_team") or {},
                        "away_team": p.get("away_team") or {},
                        "league": p.get("league") or {},
                        "date": p.get("kickoff"),
                    }

            # Source 2 — generic predictions store (last-ditch).
            if not match:
                pred_row = None
                if fx_int_for_lookup is not None:
                    pred_row = await db.predictions.find_one(
                        {"fixture_id": fx_int_for_lookup}, {"_id": 0}
                    )
                if not pred_row:
                    pred_row = await db.predictions.find_one(
                        {"match_id": match_id}, {"_id": 0}
                    ) or await db.predictions.find_one(
                        {"fixture_id": match_id}, {"_id": 0}
                    )
                if pred_row and pred_row.get("home_team") and pred_row.get("away_team"):
                    match = {
                        "id": pred_row.get("match_id"),
                        "fixture_id": pred_row.get("fixture_id"),
                        "home_team": pred_row.get("home_team"),
                        "away_team": pred_row.get("away_team"),
                        "league": pred_row.get("league") or {},
                        "date": pred_row.get("kickoff") or pred_row.get("date"),
                    }
        if not match:
            raise HTTPException(status_code=404, detail="Match not found")
        
        home_team_id = match["home_team"]["id"]
        away_team_id = match["away_team"]["id"]
        home_team_name = match["home_team"]["name"]
        away_team_name = match["away_team"]["name"]
        league_id = match["league"]["id"]
        
        # Initialize analyzer
        deep_analyzer = get_deep_analyzer(API_FOOTBALL_KEY, db, B365_TOKEN) if API_FOOTBALL_KEY else None
        match_analyzer = get_match_analyzer(db)
        
        if not deep_analyzer:
            raise HTTPException(status_code=500, detail="Analysis engine not available")
        
        logger.info(f"🔍 Generating comprehensive analysis for {home_team_name} vs {away_team_name}")
        
        # Get comprehensive data
        try:
            # Iter 134i — derive season from match (was hardcoded 2024)
            from deep_analyzer import season_from_match
            season = season_from_match(match)

            # Iter 60 — Parallel API calls + backfill.  When db.matches
            # has a thin sample for either team, fetch their last-15
            # fixtures from API-Sports and upsert BEFORE we compute
            # form so the classic algorithm sees a full window
            # (previously produced "1W-0D-0L Excellent form" nonsense
            # on prod /match/1550103 & /match/1575477).
            from form_backfill import backfill_both_teams
            _backfill_result = await backfill_both_teams(
                db, home_team_id, away_team_id, min_needed=5,
            )
            logger.info(
                f"[iter60] form-backfill for {home_team_name}/{away_team_name}: "
                f"home={_backfill_result.get('home')} away={_backfill_result.get('away')}"
            )

            # Parallel: h2h + both team forms + both standings.
            import asyncio as _asyncio_inline
            (h2h, home_form, away_form, home_standings, away_standings) = await _asyncio_inline.gather(
                _asyncio_inline.get_event_loop().run_in_executor(
                    None, deep_analyzer.analyze_h2h, home_team_id, away_team_id),
                deep_analyzer.analyze_team_form(home_team_id, league_id, season=season),
                deep_analyzer.analyze_team_form(away_team_id, league_id, season=season),
                _asyncio_inline.get_event_loop().run_in_executor(
                    None, deep_analyzer.analyze_league_standings, home_team_id, league_id, season),
                _asyncio_inline.get_event_loop().run_in_executor(
                    None, deep_analyzer.analyze_league_standings, away_team_id, league_id, season),
            )

            # Iter 207 — `analyze_team_form` now returns None when no
            # real provider data is available (rather than a fabricated
            # "league averages" baseline).  Refuse to render the
            # analysis instead of publishing invented numbers.
            if home_form is None or away_form is None:
                logger.warning(
                    f"⚠️ Refusing analysis for fixture {match.get('fixture_id')} "
                    f"({home_team_name} vs {away_team_name}) — no real form data "
                    f"from any provider."
                )
                raise HTTPException(
                    status_code=404,
                    detail=(
                        "Insufficient real form data to generate this match's "
                        "analysis.  We won't fabricate a prediction — please try "
                        "again later when more data is available."
                    ),
                )
            
            # Build form dicts from REAL deep_analyzer output (no fake estimate_team_stats).
            form_home = {
                "gd": home_form.get("goal_difference", 0),
                "matches": home_form.get("matches_played", 0),
                "goals_for": home_form.get("goals_scored", 0),
                "goals_against": home_form.get("goals_conceded", 0),
                "goals_scored": home_form.get("goals_scored", 0),
                "goals_conceded": home_form.get("goals_conceded", 0),
                "avg_goals_scored": home_form.get("avg_goals_scored", 1.2),
                "avg_goals_conceded": home_form.get("avg_goals_conceded", 1.2),
                "win_rate": home_form.get("win_percentage", 50) / 100,
                "win_percentage": home_form.get("win_percentage", 50),
                "form_score": home_form.get("win_percentage", 50) / 100,
                "btts_tendency": 1 - (home_form.get("clean_sheet_percentage", 30) / 100),
                "h2h": h2h,
                "standings": home_standings,
                "scoring_consistency": home_form.get("scoring_consistency", 50),
                "clean_sheet_percentage": home_form.get("clean_sheet_percentage", 30),
                "defensive_solidity": home_form.get("defensive_solidity", 50),
            }
            form_away = {
                "gd": away_form.get("goal_difference", 0),
                "matches": away_form.get("matches_played", 0),
                "goals_for": away_form.get("goals_scored", 0),
                "goals_against": away_form.get("goals_conceded", 0),
                "goals_scored": away_form.get("goals_scored", 0),
                "goals_conceded": away_form.get("goals_conceded", 0),
                "avg_goals_scored": away_form.get("avg_goals_scored", 1.0),
                "avg_goals_conceded": away_form.get("avg_goals_conceded", 1.2),
                "win_rate": away_form.get("win_percentage", 45) / 100,
                "win_percentage": away_form.get("win_percentage", 45),
                "form_score": away_form.get("win_percentage", 45) / 100,
                "btts_tendency": 1 - (away_form.get("clean_sheet_percentage", 30) / 100),
                "h2h": h2h,
                "standings": away_standings,
                "scoring_consistency": away_form.get("scoring_consistency", 50),
                "clean_sheet_percentage": away_form.get("clean_sheet_percentage", 30),
                "defensive_solidity": away_form.get("defensive_solidity", 50),
            }
            
            # Generate prediction
            prediction_data = prediction_engine.generate_prediction(
                match, form_home, form_away
            )
            
            # Fetch injuries for this fixture (real API-Sports /injuries data)
            injuries_payload = {"home": [], "away": []}
            try:
                fixture_ref = match.get("fixture_id") or match.get("id")
                if deep_analyzer and fixture_ref:
                    inj = deep_analyzer.fetch_injuries_for_fixture(fixture_ref)
                    grouped = (inj or {}).get("grouped") or {}
                    injuries_payload = {
                        "home": grouped.get(match["home_team"]["id"], []) or [],
                        "away": grouped.get(match["away_team"]["id"], []) or [],
                    }
            except Exception as e:
                logger.debug(f"Injuries fetch (analysis) failed: {e}")

            # Generate comprehensive analysis
            analysis = await match_analyzer.generate_comprehensive_analysis(
                match, home_form, away_form, h2h, home_standings, away_standings, prediction_data,
                injuries=injuries_payload,
            )

            # Iter 134j — data-provenance badge for the frontend.
            # Tracks which real sources contributed to this analysis so
            # users (and ops) can see at a glance that NO part of the
            # response was fabricated.  When a source is unavailable we
            # OMIT it rather than substitute a fake one.
            sources = []
            if home_form and home_form.get("matches_played", 0) > 0:
                sources.append("api-sports/teams-statistics")
            if h2h and (h2h.get("total_meetings", 0) > 0):
                sources.append("api-sports/headtohead")
            if home_standings and home_standings.get("position"):
                sources.append("api-sports/standings")
            if injuries_payload.get("home") or injuries_payload.get("away"):
                sources.append("api-sports/injuries")
            analysis["data_provenance"] = {
                "sources": sources,
                "is_live_data": bool(sources),
                "last_sync": datetime.now(timezone.utc).isoformat(),
                "policy": "ndakubet.com never renders fabricated stats — when a real "
                          "source is unavailable the section is omitted.",
            }

            # Iter 61 — Translate the Expert Analysis narrative into the
            # caller's language when it's a supported non-English locale.
            try:
                from expert_translation import translate_commentary, _normalise_lang
                effective_lang = _normalise_lang(lang)
                if effective_lang != "en" and analysis.get("expert_commentary"):
                    analysis["expert_commentary"] = await translate_commentary(
                        db, analysis["expert_commentary"], effective_lang
                    )
                analysis["expert_commentary_lang"] = effective_lang
            except Exception as _te:
                logger.warning("expert commentary translation skipped: %s", _te)
                analysis["expert_commentary_lang"] = "en"

            return analysis
            
        except Exception as e:
            logger.error(f"Analysis generation failed: {e}")
            raise HTTPException(status_code=500, detail=f"Failed to generate analysis: {str(e)}")
    
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Unexpected error in match analysis: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@api_router.get("/predictions/{match_id}")
async def get_predictions(match_id: str):
    """Get all predictions for a specific match - FIX for ObjectId serialization"""
    # Get match — accept either the UUID `id` or the stable `fixture_id`
    # (integer) because `id` may be regenerated on a fixtures re-sync while
    # `fixture_id` is stable.
    match = await db.matches.find_one({"id": match_id}, {"_id": 0})
    if not match:
        try:
            fx_int = int(match_id)
            match = await db.matches.find_one({"fixture_id": fx_int}, {"_id": 0})
        except (TypeError, ValueError):
            match = None
    if not match:
        # Fallback: match may live only inside a compiled tier (when fixtures sync is paused).
        or_clause = [{"predictions.match.id": match_id}]
        try:
            or_clause.append({"predictions.match.fixture_id": int(match_id)})
        except (TypeError, ValueError):
            pass
        cp = await db.compiled_predictions.find_one(
            {"$or": or_clause}, {"_id": 0, "predictions": 1}
        )
        if cp:
            for p in cp.get("predictions", []):
                m = p.get("match", {}) or {}
                if str(m.get("id")) == match_id or str(m.get("fixture_id")) == match_id:
                    markets = p.get("top_predictions", []) or p.get("markets", [])
                    # Iter 85d — overlay the quantum-primary routing on
                    # the compiled-cache return path too so this fallback
                    # matches /live/match and the primary path below.
                    try:
                        fid_cp = m.get("fixture_id")
                        if markets and fid_cp is not None:
                            from quantum_overlay import overlay_quantum_on_markets_map
                            overlaid = await overlay_quantum_on_markets_map(
                                db, {int(fid_cp): markets}
                            )
                            markets = overlaid.get(int(fid_cp)) or markets
                    except Exception as _ov_e:
                        logger.debug(f"[predictions/{{id}}] cp overlay skipped: {_ov_e}")
                    return {
                        "match": m,
                        "predictions": {
                            "match_id": m.get("id", match_id),
                            "fixture_id": m.get("fixture_id"),
                            "markets": markets,
                            "top_predictions": markets,
                            "h2h": p.get("h2h"),
                            "form_analysis": p.get("form_analysis"),
                            "h2h_analysis": p.get("h2h_analysis"),
                            "source": "compiled_cache",
                        },
                    }
        raise HTTPException(status_code=404, detail="Match not found")
    
    # Get or generate prediction — look up by either id or fixture_id.
    pred = await db.predictions.find_one({"match_id": match["id"]}, {"_id": 0})
    if not pred:
        pred = await db.predictions.find_one({"fixture_id": match.get("fixture_id")}, {"_id": 0})
    if not pred:
        try:
            match_obj = Match(**match)
            prediction = await generate_prediction_with_external_sources(match_obj)
            # Iter 80 — `generate_prediction_with_external_sources` returns
            # None (Iter 134j) when real form/H2H data is unavailable —
            # never fabricates.  Surface a clean 503 instead of crashing
            # on `.model_dump()`.
            if prediction is None:
                raise HTTPException(
                    status_code=503,
                    detail="Prediction unavailable — form and H2H data are still loading for this fixture. Try again shortly."
                )
            pred_dict = prediction.model_dump()

            # Remove any ObjectId fields before insertion
            if "_id" in pred_dict:
                del pred_dict["_id"]

            await db.predictions.insert_one(pred_dict)
            pred = pred_dict
        except HTTPException:
            raise
        except Exception as e:
            logger.error(f"Prediction generation failed: {e}")
            raise HTTPException(status_code=500, detail=f"Failed to generate prediction: {str(e)}")
    
    # Ensure no ObjectId in response
    if "_id" in pred:
        del pred["_id"]

    # Iter 72: attach xG trajectory + lineup alerts in-place when this
    # match has them.  Both are graceful-no-op when data is missing
    # (lower leagues, lineups not yet published, etc.).
    try:
        from xg_trajectory import get_match_trajectory_signals, apply_xg_signal_to_markets
        home_id = (match.get("home_team") or {}).get("id")
        away_id = (match.get("away_team") or {}).get("id")
        if home_id and away_id and API_FOOTBALL_KEY:
            signals = await get_match_trajectory_signals(db, API_FOOTBALL_KEY, home_id, away_id)
            apply_xg_signal_to_markets(
                pred, signals,
                home_name=(match.get("home_team") or {}).get("name") or "",
                away_name=(match.get("away_team") or {}).get("name") or "",
            )
    except Exception as e:
        logger.debug(f"xg trajectory skipped: {e}")
    try:
        from lineup_monitor import get_lineup_alerts, apply_lineup_alerts_to_markets
        home_id = (match.get("home_team") or {}).get("id")
        away_id = (match.get("away_team") or {}).get("id")
        fid = match.get("fixture_id")
        if home_id and away_id and fid and API_FOOTBALL_KEY:
            alerts = await get_lineup_alerts(db, API_FOOTBALL_KEY, fid, home_id, away_id)
            if alerts:
                apply_lineup_alerts_to_markets(
                    pred, alerts,
                    home_name=(match.get("home_team") or {}).get("name") or "",
                    away_name=(match.get("away_team") or {}).get("name") or "",
                )
    except Exception as e:
        logger.debug(f"lineup alerts skipped: {e}")

    # Iter 108 — REAL h2h + form (replacing the stubbed defaults), the
    # hit/miss tracker, and a derby-boost layer.
    try:
        from match_enrichment import enrich_match_predictions
        await enrich_match_predictions(db, match, pred)
    except Exception as e:
        logger.debug(f"enrichment skipped: {e}")
    try:
        from prediction_outcomes import annotate_outcomes
        annotate_outcomes(pred, match)
    except Exception as e:
        logger.debug(f"outcomes skipped: {e}")
    try:
        from derby_boost import apply_derby_boost
        h_name = (match.get("home_team") or {}).get("name", "")
        a_name = (match.get("away_team") or {}).get("name", "")
        apply_derby_boost(pred, h_name, a_name)
    except Exception as e:
        logger.debug(f"derby boost skipped: {e}")

    # Iter 85d — Quantum-primary overlay on the Match Details endpoint.
    # Same overlay as /schedule/day (Iter 85c) and /live/match (Iter 85d
    # above) so the Match Details dossier matches every other surface
    # on the platform.
    try:
        fid_for_overlay = match.get("fixture_id") or pred.get("fixture_id")
        pred_markets = pred.get("markets") or pred.get("top_predictions") or []
        if pred_markets and fid_for_overlay is not None:
            from quantum_overlay import overlay_quantum_on_markets_map
            overlaid = await overlay_quantum_on_markets_map(
                db, {int(fid_for_overlay): pred_markets}
            )
            merged = overlaid.get(int(fid_for_overlay))
            if merged:
                pred["markets"] = merged
                pred["top_predictions"] = merged
    except Exception as _ov_e:
        logger.debug(f"[predictions/{{id}}] quantum overlay skipped: {_ov_e}")

    return {
        "match": match,
        "predictions": pred
    }

@api_router.get("/halftime/{match_id}")
async def get_halftime_predictions(match_id: str):
    """
    Halftime predictions.

    For pre-match: returns model-derived halftime triggers.
    For live (HT or 2H): returns LMI-driven dynamic triggers using
    real-time match statistics (dangerous attacks, shots, possession, ...).
    """
    match = await db.matches.find_one({"id": match_id}, {"_id": 0})
    if not match:
        try:
            match = await db.matches.find_one({"fixture_id": int(match_id)}, {"_id": 0})
        except (TypeError, ValueError):
            match = None
    if not match:
        raise HTTPException(status_code=404, detail="Match not found")

    # Always try live first — covers HT/2H/1H scenarios
    live = build_halftime_triggers(API_FOOTBALL_KEY, match["fixture_id"])

    # If match isn't live yet, also fall back to model-based halftime predictions.
    if live.get("status") in ("HT", "2H", "1H", "ET"):
        return {
            "match": match,
            "mode": "live",
            "halftime_predictions": live,
        }

    # Pre-match: lazy-generate halftime model predictions
    try:
        ht_pred = await db.halftime_predictions.find_one({"match_id": match_id}, {"_id": 0})
        if not ht_pred:
            match_obj = Match(**match)
            ht_prediction = await generate_halftime_predictions(match_obj)
            ht_dict = ht_prediction.model_dump() if ht_prediction else {}
            if ht_dict:
                await db.halftime_predictions.insert_one(ht_dict)
                # insert_one mutates ht_dict by adding the generated ObjectId.
                # Strip it before returning so FastAPI can serialize the payload.
                ht_dict.pop("_id", None)
            ht_pred = ht_dict
    except Exception as e:
        logger.warning(f"Halftime model generation failed for {match_id}: {e}")
        ht_pred = {
            "match_id": match_id,
            "predictions": [],
            "note": "Pre-match halftime model not available for this fixture; live LMI will activate at HT.",
        }

    return {
        "match": match,
        "mode": "pre-match",
        "live_state": live,
        "halftime_predictions": ht_pred,
    }


@api_router.get("/halftime-live/{match_id}")
async def get_halftime_live(match_id: str):
    """Always-live LMI computation for a match (no pre-match fallback)."""
    match = await db.matches.find_one({"id": match_id}, {"_id": 0})
    if not match:
        raise HTTPException(status_code=404, detail="Match not found")
    if not API_FOOTBALL_KEY:
        raise HTTPException(status_code=400, detail="RAPIDAPI_KEY not configured")
    return build_halftime_triggers(API_FOOTBALL_KEY, match["fixture_id"])

# --- Accuracy routes (modularized in routes/accuracy_routes.py) ---
from routes.accuracy_routes import build_accuracy_router
api_router.include_router(build_accuracy_router(db, API_FOOTBALL_KEY))

# --- Auth + Betway routes ---
from routes.auth_routes import build_auth_router
from routes.betway_routes import build_betway_router
from routes.target_payout_routes import build_target_payout_router
from routes.auto_bet_routes import build_auto_bet_router
from routes.auto_parlay_routes import build_auto_parlay_router
from routes.autopilot_routes import build_autopilot_router
from autopilot_scheduler import start_scheduler as start_autopilot_scheduler
from routes.x5_rollover_routes import build_x5_rollover_router
from routes.t20_rollover_routes import build_t20_rollover_router
from routes.betway_leagues_routes import build_betway_leagues_router
from routes.team_aliases_routes import build_team_aliases_router
from x5_rollover_scheduler import start_scheduler as start_x5_rollover_scheduler
from t20_rollover_scheduler import start_scheduler as start_t20_rollover_scheduler
from routes.strategy_routes import build_strategy_router
from routes.streams_routes import build_streams_router
from routes.admin_routes import build_admin_router
from routes.search_routes import build_search_router
from routes.team_routes import build_team_router
from routes.daily_slip_routes import build_daily_slip_router, build_daily_slip_admin_router
from auth import build_auth_deps
api_router.include_router(build_auth_router(db))
api_router.include_router(build_betway_router(db))
api_router.include_router(build_target_payout_router(db))
api_router.include_router(build_auto_bet_router(db))
api_router.include_router(build_auto_parlay_router(db))
api_router.include_router(build_autopilot_router(db))
api_router.include_router(build_x5_rollover_router(db))
api_router.include_router(build_t20_rollover_router(db))
api_router.include_router(build_betway_leagues_router(db))
api_router.include_router(build_team_aliases_router(db))
api_router.include_router(build_strategy_router(db))
api_router.include_router(build_streams_router(db))
api_router.include_router(build_admin_router(db))
api_router.include_router(build_search_router(db))
api_router.include_router(build_team_router(db))
# daily-slip account endpoints reuse the existing JWT auth
_daily_slip_get_user = build_auth_deps(db)
api_router.include_router(build_daily_slip_router(db, _daily_slip_get_user))
api_router.include_router(build_daily_slip_admin_router(db))

# Iter 119 — SendGrid email digest subscriptions + unsubscribe routes
from routes.email_routes import build_router as build_email_router
api_router.include_router(build_email_router(db, _daily_slip_get_user))

# Iter 125 — Personal Earnings Tracker.
from routes.earnings_routes import build_router as build_earnings_router
api_router.include_router(build_earnings_router(db, _daily_slip_get_user))

# Iter 98 — Tournament Hub + Acca ROI + Followed teams + SHAP "why"
from engagement import build_engagement_router
api_router.include_router(build_engagement_router(db, _daily_slip_get_user))

# Iter 100 — Real Web Push (VAPID-keyed) so notifications fire when tab is closed
from web_push import build_push_router
api_router.include_router(build_push_router(db, _daily_slip_get_user))

# Iter 136 — "Where to Watch" TV broadcast lookup (TheSportsDB)
from tv_broadcasts import build_tv_router, ensure_indexes as _tv_ensure_indexes
from auth import decode_access_token as _decode_access_token

async def _optional_user_dep(request: Request) -> Optional[Dict[str, Any]]:
    """Resolve the current user if a valid bearer token is provided,
    otherwise return None so the endpoint can degrade gracefully for
    anonymous visitors."""
    auth_h = request.headers.get("Authorization") or request.headers.get("authorization") or ""
    if not auth_h.lower().startswith("bearer "):
        return None
    token = auth_h.split(" ", 1)[1].strip()
    if not token:
        return None
    payload = _decode_access_token(token)
    if not payload or "sub" not in payload:
        return None
    try:
        return await db.users.find_one({"id": payload["sub"]}, {"_id": 0, "password_hash": 0})
    except Exception:
        return None

api_router.include_router(build_tv_router(db, _optional_user_dep, _daily_slip_get_user))

# Iter 137 — "Remind me 30 min before kickoff" reminders + dispatch loop
from match_reminders import (
    build_reminders_router,
    ensure_indexes as _reminders_ensure_indexes,
    _reminder_dispatch_loop,
)
from web_push import dispatch_push as _web_push_dispatch
api_router.include_router(build_reminders_router(db, _daily_slip_get_user))

# Iter 142 — Schedule page: full daily prediction catalogue grouped by league
# Iter 145 — Now also serves confidence-trend + cold-start admin endpoints.
# Iter 145b — Cold-start endpoint can fire-and-forget sync_league_fixtures
# for high-gap-score leagues + an admin can trigger one-shots.
from schedule_routes import (
    build_schedule_router,
    ensure_indexes as _schedule_ensure_indexes,
)
from fixtures_sync import sync_league_fixtures as _sync_league_fixtures
api_router.include_router(
    build_schedule_router(
        db,
        _optional_user_dep,
        get_admin_user=_get_current_admin,
        sync_league_fixtures_fn=_sync_league_fixtures,
        api_key=API_FOOTBALL_KEY,
    )
)

# Iter 145m — Public sharable Track Record URLs + OG image preview.
from share_routes import build_share_router
api_router.include_router(build_share_router(db))


@api_router.post("/sanity/scan")
async def sanity_scan_now():
    """Run the model-sanity check on demand (normally runs daily at 01:00 UTC)."""
    from model_sanity import run_model_sanity_check
    return await run_model_sanity_check(db)


@api_router.get("/sanity/flags")
async def sanity_flags(limit: int = 50):
    limit = max(1, min(limit, 200))
    cursor = db.model_sanity_flags.find({}, {"_id": 0}).sort("created_at", -1).limit(limit)
    flags = await cursor.to_list(None)
    return {"count": len(flags), "flags": flags}

@api_router.post("/predictions/refresh")
async def refresh_predictions(day: Optional[str] = "today"):
    """Clear prediction cache and kick off a *real* background rebuild
    (asyncio task — survives the response, unlike FastAPI's
    BackgroundTasks). Returns immediately. Frontend polls /top15 until
    a non-empty list is returned.
    """
    try:
        deleted = await db.prediction_cache.delete_many({})
        target_day = day if day in ("today", "tomorrow") else "today"

        async def _bg_rebuild():
            try:
                results = await get_top_predictions(day=target_day, background_tasks=None)
                logger.info(f"refresh_predictions: rebuilt {len(results)} predictions for {target_day}")
            except Exception as e:
                logger.error(f"refresh_predictions background rebuild failed: {e}")

        asyncio.create_task(_bg_rebuild())
        return {
            "success": True,
            "message": f"Cleared {deleted.deleted_count} cached predictions, rebuilding in background",
            "deleted_count": deleted.deleted_count,
            "rebuilding": True,
            "day": target_day,
        }
    except Exception as e:
        logger.error(f"Cache refresh failed: {e}")
        raise HTTPException(status_code=500, detail=str(e))

# Big Leagues Endpoints (BIG_LEAGUE_IDS / EUROPEAN_ELITE_IDS defined near top of file)

@api_router.get("/big-leagues/predictions")
async def get_big_leagues_predictions(day: Optional[str] = "today"):
    """
    Big-league fixtures scheduled for today/tomorrow.
    Always returns real fixtures from the DB. Big-league matches bypass the edge filter
    in get_top_predictions, so even tight matches show up here.
    """
    try:
        # Reuse top15 — it's been modified to always include big-league matches.
        all_preds = await get_top_predictions(day=day)
        predictions = [
            p for p in all_preds
            if p.get("match", {}).get("league", {}).get("id") in BIG_LEAGUE_IDS
        ]

        # Iter 110 — Adaptive fallback: when get_top_predictions returns 0
        # big-league matches (cold prediction cache on prod), pull any fresh
        # prediction directly from db.predictions for big-league fixtures
        # in the day window so the section never goes empty.
        relaxed_via_db = False
        if not predictions:
            now_ts = int(datetime.now(timezone.utc).timestamp())
            end_today = int(
                datetime.now(timezone.utc)
                .replace(hour=23, minute=59, second=59, microsecond=0)
                .timestamp()
            )
            if day == "today":
                ts_low, ts_high = now_ts - 6 * 3600, end_today
            else:
                ts_low, ts_high = end_today, end_today + 86400

            # Find big-league fixture IDs in the window
            fids: List[int] = []
            async for m in db.matches.find(
                {
                    "league.id": {"$in": list(BIG_LEAGUE_IDS)},
                    "timestamp": {"$gte": ts_low, "$lt": ts_high},
                    "status": {"$in": ["NS", "TBD", "POSTP", "1H", "HT", "2H", "ET", "P", "LIVE"]},
                },
                {"fixture_id": 1, "_id": 0},
            ).limit(60):
                fid = m.get("fixture_id")
                if fid:
                    fids.append(fid)

            if fids:
                fresh_cutoff = (datetime.now(timezone.utc) - timedelta(hours=24)).isoformat()

                # Build a fixture-id → match envelope so we can wrap raw
                # prediction docs with the shape `{match, top_predictions}`
                # that the frontend expects.  Without this wrap,
                # `pred.match.league` blows up with "Cannot read properties
                # of undefined (reading 'league')".
                fid_to_match: Dict[int, Dict] = {}
                async for mm in db.matches.find(
                    {"fixture_id": {"$in": fids}}, {"_id": 0}
                ):
                    fid_to_match[mm.get("fixture_id")] = mm

                async for p in db.predictions.find(
                    {"fixture_id": {"$in": fids}, "generated_at": {"$gte": fresh_cutoff}},
                    {"_id": 0},
                ).sort("generated_at", -1).limit(60):
                    p.pop("_id", None)
                    fid = p.get("fixture_id")
                    match_doc = fid_to_match.get(fid) or {}
                    # Compose the standard envelope shape so the frontend
                    # `pred.match.league` / `pred.top_predictions` paths
                    # keep working uniformly with the inline-generated set.
                    envelope = {
                        "match": match_doc,
                        "top_predictions": p.get("top_predictions") or p.get("markets") or [],
                        "fixture_id": fid,
                        "generated_at": p.get("generated_at"),
                    }
                    predictions.append(envelope)
                relaxed_via_db = bool(predictions)

        # Sort by avg confidence desc
        def _avg(p):
            tps = p.get("top_predictions") or p.get("markets") or []
            return sum(t.get("confidence", 0) for t in tps) / len(tps) if tps else 0
        predictions.sort(key=_avg, reverse=True)

        european_elite = [
            p for p in predictions
            if p.get("match", {}).get("league", {}).get("id") in EUROPEAN_ELITE_IDS
        ]
        elite_count = len(european_elite)

        # Count actual scheduled fixtures (irrespective of prediction success)
        now_ts = int(datetime.now(timezone.utc).timestamp())
        end_of_today_utc = int(
            datetime.now(timezone.utc)
            .replace(hour=23, minute=59, second=59, microsecond=0)
            .timestamp()
        )
        if day == "today":
            ts_low, ts_high = now_ts, end_of_today_utc
        else:
            ts_low, ts_high = end_of_today_utc, end_of_today_utc + 86400

        scheduled_count = await db.matches.count_documents({
            "league.id": {"$in": list(BIG_LEAGUE_IDS)},
            "timestamp": {"$gte": ts_low, "$lt": ts_high},
            "status": {"$in": ["NS", "TBD", "POSTP"]},
        })
        elite_scheduled = await db.matches.count_documents({
            "league.id": {"$in": list(EUROPEAN_ELITE_IDS)},
            "timestamp": {"$gte": ts_low, "$lt": ts_high},
            "status": {"$in": ["NS", "TBD", "POSTP"]},
        })

        return {
            "day": day,
            "predictions": predictions,
            "european_elite_count": elite_count,
            "global_leagues_count": len(predictions) - elite_count,
            "european_status": {
                "has_european_elite": elite_count > 0,
                "scheduled_european_elite": elite_scheduled,
                "message": (
                    f"{elite_count} European elite match{'es' if elite_count != 1 else ''} {day}"
                    if elite_count > 0 else
                    f"No European elite matches scheduled {day} "
                    f"(UCL/UEL/EPL/La Liga/Serie A/Bundesliga/Ligue 1) — "
                    f"showing {len(predictions)} other big-league match{'es' if len(predictions) != 1 else ''}."
                    if len(predictions) > 0 else
                    f"No big-league matches scheduled {day}."
                ),
            },
            "scheduled_fixtures_in_db": scheduled_count,
            "predictions_built": len(predictions),
            "relaxed_via_db": relaxed_via_db,
            "status": "ok",
        }
    except Exception as e:
        logger.error(f"Big leagues fetch failed: {e}")
        raise HTTPException(status_code=500, detail=str(e))


# ---------------------------------------------------------------------------
# Elite league weekly predictions (Premier League, La Liga, Serie A, ...)
# ---------------------------------------------------------------------------

# League-id map — these are API-Sports league IDs for the user-requested
# "top 6" European elite leagues. See BIG_LEAGUE_IDS / EUROPEAN_ELITE_IDS.
ELITE_LEAGUE_BY_SLUG: Dict[str, Dict[str, Any]] = {
    "champions-league": {"id": 2,   "name": "UEFA Champions League", "country": "Europe",   "flag": "🏆"},
    "europa-league":    {"id": 3,   "name": "UEFA Europa League",    "country": "Europe",   "flag": "🥈"},
    "conference-league":{"id": 848, "name": "UEFA Conference League","country": "Europe",   "flag": "🥉"},
    "nations-league":   {"id": 5,   "name": "UEFA Nations League",   "country": "Europe",   "flag": "🇪🇺"},
    "premier-league": {"id": 39,  "name": "Premier League",  "country": "England",  "flag": "🇬🇧"},
    "la-liga":        {"id": 140, "name": "La Liga",         "country": "Spain",    "flag": "🇪🇸"},
    "serie-a":        {"id": 135, "name": "Serie A",         "country": "Italy",    "flag": "🇮🇹"},
    "bundesliga":     {"id": 78,  "name": "Bundesliga",      "country": "Germany",  "flag": "🇩🇪"},
    "ligue-1":        {"id": 61,  "name": "Ligue 1",         "country": "France",   "flag": "🇫🇷"},
    "liga-portugal":  {"id": 94,  "name": "Liga Portugal",   "country": "Portugal", "flag": "🇵🇹"},
}


@api_router.get("/elite-leagues")
async def list_elite_leagues():
    """Return the static dropdown options for the elite-league selector."""
    return {
        "leagues": [
            {"slug": slug, **meta}
            for slug, meta in ELITE_LEAGUE_BY_SLUG.items()
        ]
    }


@api_router.get("/elite-leagues/week")
async def get_league_week_predictions(
    league: str,
    days: int = 7,
):
    """
    Week-ahead predictions for one elite league.

    Returns every fixture in the next `days` days for the given league, with
    existing predictions joined in (from `db.predictions`) when available.
    Fixtures without a cached prediction are still returned so the UI can
    render a "prediction pending" placeholder and the user can compile.
    """
    meta = ELITE_LEAGUE_BY_SLUG.get(league)
    if not meta:
        raise HTTPException(status_code=404, detail=f"Unknown elite league '{league}'")
    league_id = meta["id"]
    days = max(1, min(int(days), 14))  # clamp 1..14

    now = datetime.now(timezone.utc)
    horizon = now + timedelta(days=days)
    # Iter 97 — include matches that kicked off in the last 3h so live
    # UEFA fixtures (Europa/Conference status=1H, 2H, HT) still surface
    # on the Elite Week page instead of vanishing the moment they start.
    lookback_start = now - timedelta(hours=3)
    now_ts = int(lookback_start.timestamp())
    end_ts = int(horizon.timestamp())

    # Matches for this league in the window — scheduled/postponed/live only
    query_ts = {
        "league.id": league_id,
        "timestamp": {"$gte": now_ts, "$lte": end_ts},
        "status": {"$in": ["NS", "TBD", "POSTP", "1H", "2H", "HT", "ET", "P", "LIVE"]},
    }
    matches_cursor = db.matches.find(query_ts, {"_id": 0}).sort("timestamp", 1).limit(200)
    fixtures = []
    async for m in matches_cursor:
        fixtures.append(m)

    # If nothing found via timestamp field (older matches rows may lack it),
    # fall back to date-string range.
    if not fixtures:
        start_iso = now.isoformat()
        end_iso = horizon.isoformat()
        matches_cursor = db.matches.find(
            {"league.id": league_id},
            {"_id": 0},
        ).limit(500)
        async for m in matches_cursor:
            d = m.get("date")
            if not d:
                continue
            try:
                ko = datetime.fromisoformat(str(d).replace("Z", "+00:00"))
            except Exception:
                continue
            if ko >= now and ko <= horizon:
                fixtures.append(m)
        fixtures.sort(key=lambda x: x.get("date") or "")

    if not fixtures:
        # Auto-resync 7-day fixtures: production may only have today+tomorrow
        # synced (cron default was days=2), so Sat/Sun PL fixtures aren't in
        # db.matches.  This self-heals on first elite-week request.
        # Iter 85: fire-and-forget so the request never blocks 10-30s on
        # the upstream sync.  Frontend retries every minute.
        if API_FOOTBALL_KEY:
            try:
                logger.info(
                    f"elite-leagues/week: 0 fixtures for {meta['name']} — "
                    f"firing background 7-day fixtures-sync"
                )
                async def _bg_sync():
                    try:
                        await sync_fixtures(db, API_FOOTBALL_KEY, days=7)
                    except Exception as e:
                        logger.error(f"elite-leagues/week background resync failed: {e}")
                asyncio.create_task(_bg_sync())
            except Exception as e:
                logger.error(f"elite-leagues/week auto-resync schedule failed: {e}")

    if not fixtures:
        return {
            "league": meta,
            "days": days,
            "count": 0,
            "predictions_ready": 0,
            "pending": 0,
            "predictions": [],
            "message": (
                f"No upcoming {meta['name']} fixtures found in the next {days} days. "
                "Either the league is out-of-season, the fixtures feed hasn't synced yet, "
                "or click the Compile Tiers button on the home page to force a refresh."
            ),
        }

    # Join existing predictions (latest per fixture_id), but only those
    # generated within the last 24h.  Older rows are likely from a prior
    # algorithm version (e.g. seed/legacy data with uniform 45% confidences)
    # and would surface as misleading "AVG CONFIDENCE 45.0%" on the UI.
    fid_list = [m["fixture_id"] for m in fixtures if m.get("fixture_id")]
    fresh_cutoff = (now - timedelta(hours=24)).isoformat()
    preds_by_fid: Dict[int, Dict] = {}
    async for p in db.predictions.find(
        {
            "fixture_id": {"$in": fid_list},
            "generated_at": {"$gte": fresh_cutoff},
        },
        {"_id": 0},
    ).sort("generated_at", -1):
        fid = p.get("fixture_id")
        if fid and fid not in preds_by_fid:
            preds_by_fid[fid] = p

    # Inline-generate predictions for any fixture without a fresh row.
    # Iter 110 — Cap inline generation at MAX_INLINE so the endpoint
    # always returns within nginx's 60s gateway window.  Fixtures past
    # the cap are filled by a background task — frontend retries every
    # ~60s and surfaces "pending" placeholders in the meantime.  This
    # was the root cause of intermittent 502s on /elite-leagues/week
    # on production cold-cache: with 10+ missing predictions the inline
    # path could exceed 60s and nginx would 502 even though the
    # backend was healthy.  Each inline gen averages 5-15s due to the
    # external API-Sports calls inside generate_prediction_with_external_sources;
    # 2 inline + the rest backgrounded keeps total response < 30s.
    MAX_INLINE = 2
    missing = [m for m in fixtures if m.get("fixture_id") not in preds_by_fid]
    inline_targets = missing[:MAX_INLINE]
    background_targets = missing[MAX_INLINE:]

    if inline_targets:
        sem = asyncio.Semaphore(4)
        # Per-call timeout: a single upstream stall should not block
        # the whole response.  Generated predictions still get persisted
        # if they finish within the budget; otherwise the fixture falls
        # back to the background queue.
        PER_CALL_BUDGET = 12.0

        async def _gen(match_doc: Dict) -> Optional[Dict]:
            async with sem:
                try:
                    match_obj = Match(**match_doc)
                    prediction = await asyncio.wait_for(
                        generate_prediction_with_external_sources(match_obj),
                        timeout=PER_CALL_BUDGET,
                    )
                    pred_dict = prediction.model_dump()
                    pred_dict.pop("_id", None)
                    await db.predictions.update_one(
                        {"fixture_id": match_doc.get("fixture_id")},
                        {"$set": pred_dict},
                        upsert=True,
                    )
                    return pred_dict
                except asyncio.TimeoutError:
                    logger.info(
                        f"elite-week inline gen budget exceeded for fid={match_doc.get('fixture_id')} "
                        f"— deferring to background"
                    )
                    return None
                except Exception as e:
                    logger.warning(
                        f"elite-week prediction gen failed for fid={match_doc.get('fixture_id')}: {e}"
                    )
                    return None

        gen_results = await asyncio.gather(*[_gen(m) for m in inline_targets], return_exceptions=False)
        for m, gen in zip(inline_targets, gen_results):
            fid = m.get("fixture_id")
            if fid and gen:
                preds_by_fid[fid] = gen
        # Any inline target that timed out / failed needs to be handed
        # to the background queue too.
        for m, gen in zip(inline_targets, gen_results):
            if gen is None and m.get("fixture_id"):
                background_targets.append(m)

    if background_targets:
        async def _bg_gen():
            try:
                bg_sem = asyncio.Semaphore(2)

                async def _one(md):
                    async with bg_sem:
                        try:
                            match_obj = Match(**md)
                            prediction = await generate_prediction_with_external_sources(match_obj)
                            pred_dict = prediction.model_dump()
                            pred_dict.pop("_id", None)
                            await db.predictions.update_one(
                                {"fixture_id": md.get("fixture_id")},
                                {"$set": pred_dict},
                                upsert=True,
                            )
                        except Exception as e:
                            logger.debug(f"elite-week bg gen failed for fid={md.get('fixture_id')}: {e}")

                await asyncio.gather(*[_one(m) for m in background_targets], return_exceptions=True)
            except Exception as e:
                logger.warning(f"elite-week background gen wrapper failed: {e}")

        asyncio.create_task(_bg_gen())

    out = []
    for m in fixtures:
        fid = m.get("fixture_id")
        pred = preds_by_fid.get(fid)
        out.append({
            "match": m,
            "top_predictions": (pred or {}).get("markets", []),
            "has_prediction": pred is not None,
            "h2h": None,  # kept None in the light view
        })

    ready = sum(1 for x in out if x["has_prediction"])
    return {
        "league": meta,
        "days": days,
        "count": len(out),
        "predictions_ready": ready,
        "pending": len(out) - ready,
        "predictions": out,
    }


def _next_weekend_window() -> tuple:
    """Return (saturday_start_utc, sunday_end_utc) covering the upcoming
    weekend.  If today is Saturday or Sunday, return THIS weekend
    (already in progress).  If today is Monday-Friday, return the next
    Saturday-Sunday block.

    Returns (datetime, datetime) tuple in UTC, both timezone-aware.
    """
    now = datetime.now(timezone.utc)
    # Mon=0, Tue=1, Wed=2, Thu=3, Fri=4, Sat=5, Sun=6
    wd = now.weekday()
    if wd == 5:  # Saturday — already in this weekend
        sat_date = now.date()
    elif wd == 6:  # Sunday — backfill to Saturday for full slate
        sat_date = (now - timedelta(days=1)).date()
    else:
        days_until_sat = 5 - wd
        sat_date = (now + timedelta(days=days_until_sat)).date()
    sat_start = datetime(
        sat_date.year, sat_date.month, sat_date.day, 0, 0, 0, tzinfo=timezone.utc
    )
    sun_end = sat_start + timedelta(days=2) - timedelta(seconds=1)
    return sat_start, sun_end


@api_router.get("/weekend/big-slate")
async def get_weekend_big_slate(
    min_trust: int = 4,
    limit: int = 12,
):
    """
    Curated "weekend big slate" — top picks from elite leagues for the
    upcoming Saturday/Sunday, filtered by Trust Score.

    Surfaces only markets at `min_trust` stars or higher (default 4),
    sorted by trust desc → confidence desc.  Designed for Friday-night
    homepage browsing when traffic peaks.

    Self-heals: if no fixtures are found in the weekend window, fires
    a 7-day fixtures-sync and retries.

    Returns:
      {
        weekend: { sat: "YYYY-MM-DD", sun: "YYYY-MM-DD" },
        leagues: [...],          # leagues represented in the slate
        picks: [                 # max `limit`, sorted top-trust first
          {
            match: {...},
            league: {...},
            kickoff: "...",
            market: {market_type, prediction, confidence, trust_score,
                     trust_components, risk_level, rationale, odds},
          },
          ...
        ],
        count: <int>,
      }
    """
    min_trust = max(1, min(int(min_trust), 5))
    limit = max(1, min(int(limit), 30))

    sat_start, sun_end = _next_weekend_window()
    sat_ts = int(sat_start.timestamp())
    sun_ts = int(sun_end.timestamp())
    elite_ids = [meta["id"] for meta in ELITE_LEAGUE_BY_SLUG.values()]

    base_query = {
        "league.id": {"$in": elite_ids},
        "timestamp": {"$gte": sat_ts, "$lte": sun_ts},
        "status": {"$in": ["NS", "TBD", "POSTP", "1H", "2H", "HT", "ET", "P", "LIVE"]},
    }
    fixtures = []
    async for m in db.matches.find(base_query, {"_id": 0}).sort("timestamp", 1).limit(200):
        fixtures.append(m)

    # Iter 275m — Betway-only league gate.  Applied at ingest so downstream
    # trust-score ranking, elite-league grouping and slate formatting all
    # operate on a pre-filtered set.
    try:
        from betway_league_filter import is_league_betway_eligible
        fixtures = [
            f for f in fixtures
            if is_league_betway_eligible(
                ((f.get("league") or {}).get("name")),
                ((f.get("league") or {}).get("country")),
            )
        ]
    except Exception:
        pass

    # Auto-resync if the weekend window is empty (production cold-deploy
    # safety net — see Iter 78).  Iter 85: fire-and-forget background
    # task so the request never blocks 10-30s waiting for upstream.
    if not fixtures and API_FOOTBALL_KEY:
        try:
            logger.info("weekend/big-slate: 0 fixtures — firing background 7-day resync")
            async def _bg_sync_ws():
                try:
                    await sync_fixtures(db, API_FOOTBALL_KEY, days=7)
                except Exception as e:
                    logger.error(f"weekend/big-slate background resync failed: {e}")
            asyncio.create_task(_bg_sync_ws())
        except Exception as e:
            logger.error(f"weekend/big-slate auto-resync schedule failed: {e}")

    if not fixtures:
        return {
            "weekend": {
                "sat": sat_start.strftime("%Y-%m-%d"),
                "sun": (sat_start + timedelta(days=1)).strftime("%Y-%m-%d"),
            },
            "leagues": [],
            "picks": [],
            "count": 0,
            "message": "No elite-league fixtures scheduled this weekend yet.",
        }

    # Join fresh predictions
    fid_list = [m["fixture_id"] for m in fixtures if m.get("fixture_id")]
    fresh_cutoff = (datetime.now(timezone.utc) - timedelta(hours=24)).isoformat()
    preds_by_fid: Dict[int, Dict] = {}
    async for p in db.predictions.find(
        {"fixture_id": {"$in": fid_list}, "generated_at": {"$gte": fresh_cutoff}},
        {"_id": 0},
    ).sort("generated_at", -1):
        fid = p.get("fixture_id")
        if fid and fid not in preds_by_fid:
            preds_by_fid[fid] = p

    # Generate predictions for any missing fixture (bounded concurrency).
    # Iter 85: cap inline generation to MAX_INLINE so the request never
    # ties up workers for 30-60s on cold cache.  Anything beyond the
    # cap is generated in a background task and surfaces on the next
    # poll — prevents 502/504 cascades on prod.
    missing = [m for m in fixtures if m.get("fixture_id") not in preds_by_fid]
    MAX_INLINE = 8
    if missing:
        inline_batch = missing[:MAX_INLINE]
        background_batch = missing[MAX_INLINE:]
        sem = asyncio.Semaphore(4)

        async def _gen(match_doc: Dict) -> Optional[Dict]:
            async with sem:
                try:
                    match_obj = Match(**match_doc)
                    prediction = await generate_prediction_with_external_sources(match_obj)
                    pred_dict = prediction.model_dump()
                    pred_dict.pop("_id", None)
                    await db.predictions.update_one(
                        {"fixture_id": match_doc.get("fixture_id")},
                        {"$set": pred_dict},
                        upsert=True,
                    )
                    return pred_dict
                except Exception as e:
                    logger.warning(f"weekend slate prediction gen failed for fid={match_doc.get('fixture_id')}: {e}")
                    return None

        gen_results = await asyncio.gather(*[_gen(m) for m in inline_batch], return_exceptions=False)
        for m, gen in zip(inline_batch, gen_results):
            fid = m.get("fixture_id")
            if fid and gen:
                preds_by_fid[fid] = gen

        # Fire-and-forget background generation for the overflow so the
        # full slate populates on the user's next refresh.
        if background_batch:
            async def _bg_gen():
                bg_sem = asyncio.Semaphore(2)
                async def _one(md):
                    async with bg_sem:
                        try:
                            await _gen(md)
                        except Exception:
                            pass
                await asyncio.gather(*[_one(m) for m in background_batch])
            asyncio.create_task(_bg_gen())

    # Attach trust scores in case stored predictions predate Iter 76
    try:
        from trust_score import attach_trust_scores
        for fid, p in preds_by_fid.items():
            league_name = (p.get("league") or {}).get("name") or ""
            if not league_name:
                # find league name from fixture
                m = next((x for x in fixtures if x.get("fixture_id") == fid), None)
                if m:
                    league_name = (m.get("league") or {}).get("name") or ""
            attach_trust_scores(p, league_name=league_name)
    except Exception as e:
        logger.debug(f"weekend slate trust attach skipped: {e}")

    # Build full candidate pool across ALL trust levels so we can
    # adaptively relax the floor when the requested tier yields nothing
    # (cold-cache / low-confidence weekend on production).
    leagues_seen: Dict[int, Dict] = {}
    all_candidates: List[Dict] = []
    for m in fixtures:
        fid = m.get("fixture_id")
        pred = preds_by_fid.get(fid)
        if not pred:
            continue
        markets = pred.get("markets") or []
        league_meta = m.get("league") or {}
        if league_meta.get("id"):
            leagues_seen[league_meta["id"]] = {
                "id": league_meta["id"],
                "name": league_meta.get("name"),
                "country": league_meta.get("country"),
                "logo": league_meta.get("logo"),
            }
        for mk in markets:
            ts = mk.get("trust_score")
            if not isinstance(ts, int) or ts < 1:
                continue
            all_candidates.append({
                "fixture_id": fid,
                "match": {
                    "fixture_id": fid,
                    "home_team": m.get("home_team"),
                    "away_team": m.get("away_team"),
                    "league": league_meta,
                    "date": m.get("date"),
                    "timestamp": m.get("timestamp"),
                    "status": m.get("status"),
                },
                "kickoff": m.get("date"),
                "market": {
                    "market_type": mk.get("market_type"),
                    "prediction": mk.get("prediction"),
                    "confidence": mk.get("confidence"),
                    "trust_score": ts,
                    "trust_components": mk.get("trust_components"),
                    "risk_level": mk.get("risk_level"),
                    "rationale": mk.get("rationale"),
                    "odds": mk.get("odds"),
                },
            })

    # Adaptive floor: try requested tier first, then relax one tier at a
    # time down to 2★ until we find at least one pick.  Mirrors the
    # daily-slip compiler's graceful-degrade pattern (Iter 109) so the
    # section never disappears on production cold-cache when fresh
    # predictions haven't reached 4★ yet.
    effective_floor = min_trust
    picks: List[Dict] = []
    for floor in range(min_trust, 1, -1):
        picks = [p for p in all_candidates if int(p["market"].get("trust_score") or 0) >= floor]
        if picks:
            effective_floor = floor
            break

    # Sort: trust_score desc, then confidence desc, then kickoff asc
    picks.sort(
        key=lambda x: (
            -int(x["market"].get("trust_score") or 0),
            -float(x["market"].get("confidence") or 0),
            x.get("kickoff") or "",
        )
    )

    # Light de-dupe: max 2 picks per fixture (different markets)
    seen_per_fid: Dict[int, int] = {}
    deduped: List[Dict] = []
    for p in picks:
        fid = p["fixture_id"]
        if seen_per_fid.get(fid, 0) >= 2:
            continue
        seen_per_fid[fid] = seen_per_fid.get(fid, 0) + 1
        deduped.append(p)
        if len(deduped) >= limit:
            break

    return {
        "weekend": {
            "sat": sat_start.strftime("%Y-%m-%d"),
            "sun": (sat_start + timedelta(days=1)).strftime("%Y-%m-%d"),
        },
        "leagues": list(leagues_seen.values()),
        "picks": deduped,
        "count": len(deduped),
        "fixtures_in_window": len(fixtures),
        "min_trust": min_trust,
        "effective_min_trust": effective_floor,
        "trust_relaxed": effective_floor < min_trust,
    }


@api_router.get("/big-leagues/status")
async def get_big_leagues_status():
    """Lightweight status check used by the homepage badge."""
    try:
        now_ts = int(datetime.now(timezone.utc).timestamp())
        end_window = now_ts + 48 * 3600
        count = await db.matches.count_documents({
            "league.id": {"$in": list(BIG_LEAGUE_IDS)},
            "timestamp": {"$gte": now_ts, "$lt": end_window},
            "status": {"$in": ["NS", "TBD", "POSTP"]},
        })
        return {
            "status": "active" if count > 0 else "idle",
            "matches_available": count,
        }
    except Exception as e:
        logger.error(f"Big leagues status failed: {e}")
        return {"status": "error", "error": str(e)}


@api_router.post("/forebet/warm")
async def warm_forebet_cache(date: Optional[str] = None, days: Optional[int] = 1):
    """
    Warm the Forebet cache for one or more dates.

    Parameters:
    - date: starting date (YYYY-MM-DD).  Defaults to today UTC.
    - days: number of consecutive days to warm starting from `date`
      (default 1, capped at 14).

    NOTE: Forebet's `/en/football-predictions/{date}` URL currently
    returns today's index regardless of date (verified upstream
    May 2026), so days>1 is a no-op until forebet.com restores
    date-specific routing.  We still iterate so the schema is forward-
    compatible — when forebet ships per-date pages we'll automatically
    populate them.

    After warming, /api/predictions/top15 + /api/elite-leagues/week mix
    Forebet probabilities into the consensus for the warmed dates.
    """
    from forebet_scraper import _scrape_forebet_index
    from datetime import timedelta as _td
    if not date:
        date = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    try:
        base = datetime.strptime(date, "%Y-%m-%d")
    except ValueError as e:
        raise HTTPException(status_code=400, detail=f"Invalid date {date!r}: {e}")
    days = max(1, min(days or 1, 14))

    per_day = []
    total = 0
    last_idx_keys: List[str] = []
    for offset in range(days):
        d = (base + _td(days=offset)).strftime("%Y-%m-%d")
        try:
            idx = _scrape_forebet_index(d)
            per_day.append({"date": d, "matches": len(idx)})
            total += len(idx)
            if offset == 0:
                last_idx_keys = list(idx.keys())[:5]
        except Exception as e:
            logger.warning(f"Forebet warm {d} failed: {e}")
            per_day.append({"date": d, "matches": 0, "error": str(e)})
    return {
        "success": True,
        "date": date,                      # back-compat: first date warmed
        "days_warmed": days,
        "matches_indexed": per_day[0]["matches"] if per_day else 0,  # back-compat
        "total_matches": total,
        "sample_keys": last_idx_keys,      # back-compat
        "per_day": per_day,
    }


@api_router.post("/baselines/warm")
async def warm_baselines(background_tasks: BackgroundTasks):
    """
    Populate league corners/cards baselines for every league with a fixture today/tomorrow.
    Runs in the background; first call may take 1-2 minutes for the slowest leagues.
    Subsequent calls return instantly from MongoDB cache (7-day TTL).
    """
    if not API_FOOTBALL_KEY:
        raise HTTPException(status_code=400, detail="RAPIDAPI_KEY not configured")

    async def _job():
        league_ids = await db.matches.distinct(
            "league.id",
            {"match_day": {"$in": ["today", "tomorrow"]}},
        )
        logger.info(f"Warming baselines for {len(league_ids)} leagues…")
        warmed = 0
        for lid in league_ids:
            try:
                await get_league_baseline(db, API_FOOTBALL_KEY, lid, 2024, fetch_if_missing=True)
                warmed += 1
            except Exception as e:
                logger.debug(f"Baseline warm failed for league {lid}: {e}")
        logger.info(f"Baseline warm complete: {warmed}/{len(league_ids)} leagues")

    background_tasks.add_task(_job)
    return {"success": True, "message": "Baseline warming scheduled in background"}


@api_router.get("/baselines/status")
async def baselines_status():
    """How many league baselines are cached."""
    total = await db.market_baselines.count_documents({})
    valid = await db.market_baselines.count_documents({
        "expires_at": {"$gt": datetime.now(timezone.utc)}
    })
    return {"total_cached": total, "valid": valid, "expired": total - valid}


# === FIXTURE SYNC ===
@api_router.post("/fixtures/sync")
async def sync_fixtures_endpoint(days: int = 2):
    """Fetch upcoming fixtures from API-Sports and upsert into db.matches.
    Use days=7 to sync the full week."""
    if not API_FOOTBALL_KEY:
        raise HTTPException(status_code=400, detail="RAPIDAPI_KEY not configured")
    if days < 1 or days > 14:
        raise HTTPException(status_code=400, detail="days must be 1..14")
    try:
        await db.prediction_cache.delete_many({})
        result = await sync_fixtures(db, API_FOOTBALL_KEY, days=days)
        return result
    except Exception as e:
        logger.error(f"Fixture sync failed: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@api_router.get("/fixtures/status")
async def fixtures_status():
    """Counts of fixtures loaded for the upcoming week."""
    now_ts = int(datetime.now(timezone.utc).timestamp())
    week_end = now_ts + 7 * 24 * 3600
    pipeline = [
        {"$match": {"timestamp": {"$gte": now_ts, "$lt": week_end}}},
        {"$group": {"_id": "$match_day", "count": {"$sum": 1}}},
    ]
    rows = [doc async for doc in db.matches.aggregate(pipeline)]
    by_day = {r["_id"]: r["count"] for r in rows}
    total_week = sum(by_day.values())
    return {
        "today": by_day.get("today", 0),
        "tomorrow": by_day.get("tomorrow", 0),
        "by_day": by_day,
        "total_week": total_week,
    }


@api_router.get("/diagnose/upstream")
async def diagnose_upstream_public():
    """Public diagnostic — probes API-Sports with the backend's current
    `RAPIDAPI_KEY` and returns the raw response status + first error
    message + remaining-quota headers.  Reveals key **length + prefix only**
    (never the actual secret).  Used to triage why a fresh production
    deployment isn't pulling fixtures."""
    import requests
    api_key = os.environ.get("RAPIDAPI_KEY", "")
    info = {
        "rapidapi_key_set": bool(api_key),
        "rapidapi_key_length": len(api_key) if api_key else 0,
        "rapidapi_key_prefix": (api_key[:4] + "…") if api_key else None,
        "now_utc": datetime.now(timezone.utc).isoformat(),
    }
    if not api_key:
        info["api_sports"] = {"status": "no_key"}
        return info
    date_str = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    try:
        r = requests.get(
            "https://v3.football.api-sports.io/fixtures",
            headers={"x-apisports-key": api_key},
            params={"date": date_str, "timezone": "UTC"},
            timeout=15,
        )
        data = None
        try:
            data = r.json()
        except Exception:
            data = {"_raw": r.text[:500]}
        info["api_sports"] = {
            "http_status": r.status_code,
            "response_count": len((data or {}).get("response", []))
                if isinstance(data, dict) else 0,
            "errors": (data or {}).get("errors")
                if isinstance(data, dict) else None,
            "results": (data or {}).get("results")
                if isinstance(data, dict) else None,
            "remaining_quota_header": r.headers.get("x-ratelimit-requests-remaining"),
            "limit_header": r.headers.get("x-ratelimit-requests-limit"),
            "message_header": r.headers.get("x-ratelimit-message") or r.headers.get("message"),
        }
    except Exception as e:
        info["api_sports"] = {"error": str(e)}
    return info


# === LIVE NOW PLAYING ===
@api_router.get("/live/now-playing")
async def live_now_playing(force: bool = False):
    """In-play matches with real-time LMI scores. Cached 60s."""
    if not API_FOOTBALL_KEY:
        raise HTTPException(status_code=400, detail="RAPIDAPI_KEY not configured")
    from now_playing import get_now_playing
    return await get_now_playing(db, API_FOOTBALL_KEY, force_refresh=force)


@api_router.get("/live/snapshot")
async def live_snapshot(force: bool = False):
    """
    Lightweight per-fixture live overlay map:
    { fixtures: { "<fid>": {status, minute, home_score, away_score, score_str} } }

    Frontend polls this every 30s and merges into every prediction card —
    cheaper + faster than /api/live/now-playing for the 'is this match live?'
    overlay use-case.
    """
    if not API_FOOTBALL_KEY:
        raise HTTPException(status_code=400, detail="RAPIDAPI_KEY not configured")
    from live_snapshot import get_live_snapshot
    return get_live_snapshot(API_FOOTBALL_KEY, force=force)


# In-memory cache for live triggers so we don't hit API-Sports on every poll.
# Keyed by fixture_id → (timestamp, payload). TTL = 8s for live fixtures.
_LIVE_TRIGGER_CACHE: Dict[int, tuple] = {}
_LIVE_TRIGGER_TTL_SECONDS = 8


def _cached_live_triggers(fixture_id: int) -> Dict:
    """Return cached live triggers if fresh, else recompute + cache."""
    import time as _time
    now = _time.monotonic()
    hit = _LIVE_TRIGGER_CACHE.get(int(fixture_id))
    if hit and (now - hit[0]) < _LIVE_TRIGGER_TTL_SECONDS:
        return hit[1]
    try:
        payload = build_halftime_triggers(API_FOOTBALL_KEY, fixture_id) or {}
    except Exception as e:
        logger.warning(f"Live triggers failed for fid={fixture_id}: {e}")
        payload = {}
    _LIVE_TRIGGER_CACHE[int(fixture_id)] = (now, payload)
    return payload


@api_router.get("/live/match/{fixture_id}")
async def live_match(fixture_id: int):
    """
    Get prediction details for a fixture by API-Sports `fixture_id`.

    Works for live (in-play) and pre-match games. If we don't yet have the
    fixture in `db.matches`, fetch + ingest it on the fly so predictions can
    be generated. Returns: { match, predictions, live } where `live`
    contains LMI / minute / score / signals (when available).

    The heavy API-Sports calls inside `build_halftime_triggers` are cached
    in-memory for 8 seconds per fixture so the frontend can poll at 1 Hz
    without blowing the external rate limit.
    """
    if not API_FOOTBALL_KEY:
        raise HTTPException(status_code=400, detail="RAPIDAPI_KEY not configured")

    # 1. Resolve match doc — DB first, fall back to API-Sports
    match = await db.matches.find_one({"fixture_id": fixture_id}, {"_id": 0})
    if not match:
        fx = await _fetch_fixture_by_id(API_FOOTBALL_KEY, fixture_id)
        if not fx:
            raise HTTPException(status_code=404, detail="Fixture not found")
        match = await upsert_match_from_fixture(db, fx)
        if not match:
            raise HTTPException(status_code=500, detail="Failed to ingest fixture")

    match.pop("_id", None)
    match_id = match["id"]
    is_live = (match.get("status") or "NS") in ("1H", "2H", "HT", "ET", "P", "LIVE")
    # Local `db.matches.status` lags real upstream state by up to 24h
    # (fixtures-sync runs once at 00:30 UTC).  Fall back to the in-play
    # snapshot which is refreshed every 25s — it's the source of truth
    # for "is this match in-play right now?".
    if not is_live:
        try:
            from live_snapshot import get_live_snapshot as _gls
            _snap = _gls(API_FOOTBALL_KEY)
            if str(fixture_id) in (_snap.get("fixtures") or {}):
                is_live = True
        except Exception:
            pass

    # 2. Resolve predictions: DB → compiled cache → generate (pre-match only)
    pred = await db.predictions.find_one({"match_id": match_id}, {"_id": 0})

    if not pred:
        cp = await db.compiled_predictions.find_one(
            {"predictions.match.id": match_id}, {"_id": 0, "predictions": 1}
        )
        if cp:
            for p in cp.get("predictions", []):
                if p.get("match", {}).get("id") == match_id:
                    pred = {
                        "match_id": match_id,
                        "fixture_id": match.get("fixture_id"),
                        "markets": p.get("top_predictions", []),
                        "h2h": p.get("h2h"),
                        "form_analysis": p.get("form_analysis"),
                        "h2h_analysis": p.get("h2h_analysis"),
                        "source": "compiled_cache",
                    }
                    break

    if not pred:
        # Lazy-generate the pre-match consensus on demand.  We only retry
        # generation every 5 minutes for the same fixture — without this
        # the 1-Hz frontend poll would re-run the full external-aggregator
        # pipeline on every tick, burning CPU and API quota and spamming
        # the error log when real form data isn't available.
        cache_key = {"_kind": "live_pred_attempt", "fixture_id": fixture_id}
        last_attempt = await db.predictions.find_one(cache_key, {"_id": 0, "tried_at": 1})
        now_dt = datetime.now(timezone.utc)
        retry_due = True
        if last_attempt and last_attempt.get("tried_at"):
            try:
                last_dt = last_attempt["tried_at"]
                if isinstance(last_dt, str):
                    last_dt = datetime.fromisoformat(last_dt.replace("Z", "+00:00"))
                retry_due = (now_dt - last_dt).total_seconds() > 300
            except Exception:
                retry_due = True
        if retry_due:
            try:
                match_obj = Match(**match)
                prediction = await generate_prediction_with_external_sources(match_obj)
                # generate_prediction_with_external_sources returns None when
                # real form / xG data isn't available (no-fabrication rule).
                # Treat that as a successful "no consensus" decision and
                # cache it so subsequent 1-Hz polls hit the cache.
                if prediction is not None:
                    pred_dict = prediction.model_dump()
                    pred_dict.pop("_id", None)
                    await db.predictions.insert_one(pred_dict)
                    pred = pred_dict
                else:
                    await db.predictions.update_one(
                        cache_key,
                        {"$set": {"tried_at": now_dt.isoformat()}},
                        upsert=True,
                    )
            except Exception as e:
                logger.warning(f"Live prediction generation failed for fid={fixture_id}: {e}")
                # Still update the attempt timestamp so we don't retry every
                # tick on a fixture whose data the upstream is consistently
                # failing to return.
                try:
                    await db.predictions.update_one(
                        cache_key,
                        {"$set": {"tried_at": now_dt.isoformat()}},
                        upsert=True,
                    )
                except Exception:
                    pass

    if not pred:
        pred = {
            "match_id": match_id,
            "fixture_id": match.get("fixture_id"),
            "markets": [],
            "note": (
                "In-play model is active — pre-match consensus wasn't available for this fixture. "
                "Lean on the live momentum bars, score, and minute above for in-play decisions."
                if is_live
                else "We're still gathering enough recent form data to publish a confident consensus for this fixture. Check back shortly."
            ),
        }
    pred.pop("_id", None)

    # 3. Live LMI / score / minute — cached for 8s to support 1-Hz frontend polls
    live = _cached_live_triggers(fixture_id)

    # 4. Inject red-card data + fade prediction confidence on the affected
    # team's Win/DC/DNB markets when a team is reduced.
    if is_live and pred and isinstance(pred, dict):
        try:
            from live_snapshot import get_live_snapshot
            snap = get_live_snapshot(API_FOOTBALL_KEY)
            lv = (snap.get("fixtures") or {}).get(str(fixture_id)) or {}
            home_reds = int(lv.get("home_red_cards") or 0)
            away_reds = int(lv.get("away_red_cards") or 0)
            if home_reds or away_reds:
                live = dict(live or {})
                live["red_cards"] = {
                    "home": home_reds,
                    "away": away_reds,
                    "events": lv.get("red_card_events") or [],
                }
                # Confidence fade — minute-aware (Iter 71 time-decay).
                _adjust_for_red_cards(pred, match, home_reds, away_reds, live_payload=lv)
        except Exception as e:
            logger.debug(f"red-card overlay skipped for fid={fixture_id}: {e}")

    # 5. xG Trajectory ("Due / Lucky") signal — Iter 72.
    # Fetched for every match (live or pre-match) since regression-to-xG
    # is a pre-match edge that doesn't depend on in-play state.
    if pred and isinstance(pred, dict):
        try:
            from xg_trajectory import get_match_trajectory_signals, apply_xg_signal_to_markets
            home_id = (match.get("home_team") or {}).get("id")
            away_id = (match.get("away_team") or {}).get("id")
            if home_id and away_id:
                signals = await get_match_trajectory_signals(db, API_FOOTBALL_KEY, home_id, away_id)
                if signals.get("home") or signals.get("away"):
                    apply_xg_signal_to_markets(
                        pred, signals,
                        home_name=(match.get("home_team") or {}).get("name") or "",
                        away_name=(match.get("away_team") or {}).get("name") or "",
                    )
        except Exception as e:
            logger.debug(f"xg trajectory skipped for fid={fixture_id}: {e}")

    # 6. Lineup Change Monitor ("Star Player Out") — Iter 72.
    # Only meaningful when the lineup is published (~60min pre-kickoff
    # and during the match).  Skipped silently when API returns nothing.
    if pred and isinstance(pred, dict):
        try:
            from lineup_monitor import get_lineup_alerts, apply_lineup_alerts_to_markets
            home_id = (match.get("home_team") or {}).get("id")
            away_id = (match.get("away_team") or {}).get("id")
            if home_id and away_id:
                alerts = await get_lineup_alerts(db, API_FOOTBALL_KEY, fixture_id, home_id, away_id)
                if alerts:
                    apply_lineup_alerts_to_markets(
                        pred, alerts,
                        home_name=(match.get("home_team") or {}).get("name") or "",
                        away_name=(match.get("away_team") or {}).get("name") or "",
                    )
        except Exception as e:
            logger.debug(f"lineup alerts skipped for fid={fixture_id}: {e}")

    # 7. Live In-Play Predictions (Iter 81) — momentum, pressure,
    # next-team-to-score, another-goal signals.  Only meaningful when
    # the match is live; skipped for pre-match and finished games.
    # Iter 85: wrap sync `requests.get` calls in asyncio.to_thread
    # so they don't block the event loop (caused 502/504 flapping
    # on prod when many users polled match details concurrently).
    in_play = None
    if is_live:
        try:
            from live_in_play import compute_live_prediction
            from halftime_lmi import _fetch_live_fixture, _fetch_fixture_statistics
            live_fx, stats = await asyncio.gather(
                asyncio.to_thread(_fetch_live_fixture, API_FOOTBALL_KEY, fixture_id),
                asyncio.to_thread(_fetch_fixture_statistics, API_FOOTBALL_KEY, fixture_id),
                return_exceptions=False,
            )
            stats = stats or {}
            if live_fx:
                home_tid = (match.get("home_team") or {}).get("id")
                away_tid = (match.get("away_team") or {}).get("id")

                # Iter 108 — fetch each team's season statistics so the
                # another-goal model can blend live pace with the
                # season prior (avg goals for / against).  Cached for
                # the lifetime of the request via TeamStatisticsAnalyzer
                # so the lookup is essentially free.
                season_stats = {}
                try:
                    league = (match.get("league") or {})
                    league_id = league.get("id")
                    season = league.get("season") or 2025
                    if league_id and home_tid and away_tid:
                        from team_statistics import TeamStatisticsAnalyzer
                        tsa = TeamStatisticsAnalyzer(API_FOOTBALL_KEY)
                        h_st, a_st = await asyncio.gather(
                            asyncio.to_thread(tsa.get_team_statistics, home_tid, league_id, season),
                            asyncio.to_thread(tsa.get_team_statistics, away_tid, league_id, season),
                            return_exceptions=False,
                        )
                        if h_st: season_stats[home_tid] = h_st
                        if a_st: season_stats[away_tid] = a_st
                except Exception as _e:
                    logger.debug(f"season-stats blend skipped fid={fixture_id}: {_e}")

                # Iter 205g — BetsAPI parallel/fallback merge so the
                # in_play block doesn't render fake zeros + 50%
                # possession when API-Sports has no stats for a
                # lower-tier match.  Same logic as `halftime_lmi`.
                try:
                    from betsapi_live_stats import fetch_live_stats_for
                    h_name = (match.get("home_team") or {}).get("name") or ""
                    a_name = (match.get("away_team") or {}).get("name") or ""
                    bets = await asyncio.to_thread(
                        fetch_live_stats_for, h_name, a_name,
                    )
                    if bets:
                        as_h = stats.get(home_tid, {}) if home_tid else {}
                        as_a = stats.get(away_tid, {}) if away_tid else {}
                        bets_h = bets.get(0) or {}
                        bets_a = bets.get(1) or {}

                        def _sig(d):
                            return (
                                float(d.get("dangerous_attacks") or 0)
                                + float(d.get("shots_on_target") or 0) * 10
                                + float(d.get("total_shots") or 0) * 3
                            )

                        as_signal = _sig(as_h) + _sig(as_a)
                        bets_signal = _sig(bets_h) + _sig(bets_a)
                        if as_signal < 1.0 and bets_signal > 0:
                            # API-Sports is empty — replace entirely with BetsAPI.
                            stats = {home_tid: bets_h, away_tid: bets_a}
                        elif bets_signal > 0:
                            # Both have data → merge per-metric (max wins).
                            def _merge(a, b):
                                keys = set(a.keys()) | set(b.keys())
                                out = {}
                                for k in keys:
                                    av = a.get(k)
                                    bv = b.get(k)
                                    if isinstance(av, (int, float)) or isinstance(bv, (int, float)):
                                        out[k] = max(float(av or 0), float(bv or 0))
                                    else:
                                        out[k] = av if av not in (None, "", 0) else bv
                                return out
                            stats = {
                                home_tid: _merge(as_h, bets_h),
                                away_tid: _merge(as_a, bets_a),
                            }
                except Exception as _be:
                    logger.debug(f"BetsAPI in-play merge skipped fid={fixture_id}: {_be}")

                in_play = compute_live_prediction(
                    live=live_fx,
                    stats_by_team=stats,
                    home_team_id=home_tid,
                    away_team_id=away_tid,
                    season_stats=season_stats or None,
                )
                in_play["stats_available"] = bool(stats)
                in_play["season_blend_active"] = bool(season_stats)
        except Exception as e:
            logger.debug(f"live in-play prediction skipped for fid={fixture_id}: {e}")

    # Iter 85d — Quantum-primary overlay on the live/dossier endpoint.
    # The same overlay already runs on `/schedule/day` (Iter 85c) and
    # on the cache-write path (Iter 85), but the live-match endpoint
    # pulls straight from `db.predictions` or `db.compiled_predictions`
    # and would otherwise still emit Classic as the headline.  We
    # overlay the markets dict in-place so every dossier card now
    # routes through `headline_routing` just like every other surface.
    try:
        pred_markets = (pred or {}).get("markets") or (pred or {}).get("top_predictions") or []
        if pred_markets and fixture_id is not None:
            from quantum_overlay import overlay_quantum_on_markets_map
            overlaid = await overlay_quantum_on_markets_map(
                db, {int(fixture_id): pred_markets}
            )
            merged = overlaid.get(int(fixture_id))
            if merged:
                pred["markets"] = merged
                pred["top_predictions"] = merged     # keep legacy key in sync
    except Exception as _ov_e:
        logger.debug(f"[live/match] quantum overlay skipped fid={fixture_id}: {_ov_e}")

    return {
        "match": match,
        "predictions": pred,
        "live": live,
        "is_live": is_live,
        "in_play": in_play,
    }


def _adjust_for_red_cards(pred: Dict, match: Dict, home_reds: int, away_reds: int, live_payload: Optional[Dict] = None) -> None:
    """In-place fade confidence on Win/DC/DNB picks for the team(s) reduced
    by a red card.

    Time-decay (Iter 71) — early reds hurt MUCH more than late ones because
    the team has the full match to play short-handed:
      * ≤30'  → −15pp per red (heavy fade)
      * 30–70' → −10pp per red (default)
      * 70'+   → −5pp per red (small fade — game mostly decided)
    Per-red fades are summed and capped at −25pp.
    Opponent gets +50% of the affected-side fade as a Win-side boost.
    """
    if not (home_reds or away_reds):
        return
    home_name = (match.get("home_team") or {}).get("name") or ""
    away_name = (match.get("away_team") or {}).get("name") or ""

    def _decay_for_minute(minute: Optional[int]) -> float:
        if minute is None:
            return 10.0
        try:
            m = int(minute)
        except Exception:
            return 10.0
        if m <= 30:
            return 15.0
        if m <= 70:
            return 10.0
        return 5.0

    # Sum fades across each red-card event, weighted by the minute it
    # happened.  Falls back to a flat 10pp/red if event minutes aren't
    # available (defensive).
    events = []
    if isinstance(live_payload, dict):
        events = live_payload.get("red_card_events") or []
    home_fade_raw = 0.0
    away_fade_raw = 0.0
    for ev in events:
        side = ev.get("team_side")
        minute_str = str(ev.get("minute") or "").rstrip("'")
        # Strip "+stoppage" — the elapsed minute is what matters.
        base_min = minute_str.split("+", 1)[0].strip()
        try:
            minute = int(base_min) if base_min else None
        except Exception:
            minute = None
        d = _decay_for_minute(minute)
        if side == "home":
            home_fade_raw += d
        elif side == "away":
            away_fade_raw += d
    # Fallback: if events array is empty but counts say reds exist,
    # use the default 10pp/red.
    if not events:
        home_fade_raw = 10.0 * home_reds
        away_fade_raw = 10.0 * away_reds

    home_fade = min(25.0, home_fade_raw)
    away_fade = min(25.0, away_fade_raw)
    home_boost = away_fade * 0.5
    away_boost = home_fade * 0.5

    markets = pred.get("markets") or []
    for m in markets:
        mt = (m.get("market_type") or "")
        ptxt = (m.get("prediction") or "")
        if not ptxt:
            continue
        ptxt_l = ptxt.lower()
        favours_home = (home_name and home_name in ptxt) or (
            "home win" in ptxt_l or ptxt_l.startswith("home ") or "home (-" in ptxt_l or "home (+" in ptxt_l
        )
        favours_away = (away_name and away_name in ptxt) or (
            "away win" in ptxt_l or ptxt_l.startswith("away ") or "away (-" in ptxt_l or "away (+" in ptxt_l
        )
        is_dc_with_home = "home" in ptxt_l and ("draw" in ptxt_l or "or" in ptxt_l)
        is_dc_with_away = "away" in ptxt_l and ("draw" in ptxt_l or "or" in ptxt_l)
        if not (favours_home or favours_away or is_dc_with_home or is_dc_with_away):
            continue
        if not any(k in mt for k in ("1X2", "Result", "Double Chance", "Draw No Bet", "DNB", "Asian Handicap")):
            continue
        delta = 0.0
        if favours_home or is_dc_with_home:
            delta = home_boost - home_fade
        elif favours_away or is_dc_with_away:
            delta = away_boost - away_fade
        if delta == 0:
            continue
        old = float(m.get("confidence") or 50)
        new = max(20.0, min(98.0, old + delta))
        if abs(new - old) >= 0.5:
            m["confidence"] = round(new, 1)
            warn = (
                f" · ⚠ Adjusted -{abs(round(delta, 1))}pp for red card"
                if delta < 0
                else f" · ↑ +{round(delta, 1)}pp on opponent red"
            )
            r = m.get("rationale") or ""
            if "red card" not in r.lower():
                m["rationale"] = (r + warn).strip(" ·")
    pred["red_card_adjustment"] = {
        "home_red_cards": home_reds,
        "away_red_cards": away_reds,
        "home_fade_pp": round(home_fade, 1),
        "away_fade_pp": round(away_fade, 1),
        "home_boost_pp": round(home_boost, 1),
        "away_boost_pp": round(away_boost, 1),
    }


# === WEEKLY PREDICTIONS ===
@api_router.get("/weekly/predictions")
async def weekly_predictions(start_offset: int = 0, end_offset: int = 6):
    """
    Return all predictions for the next N days starting at offset.
    Default: full week (offset 0..6).
    Each prediction is shaped exactly like /api/predictions/top15 entries
    but spans the whole window, sorted by kickoff.
    """
    if start_offset < 0 or end_offset < start_offset or end_offset > 13:
        raise HTTPException(status_code=400, detail="invalid offset range (0..13)")

    now_ts = int(datetime.now(timezone.utc).timestamp())
    base = datetime.now(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0)
    ts_low = max(now_ts, int((base + timedelta(days=start_offset)).timestamp()))
    ts_high = int((base + timedelta(days=end_offset + 1)).timestamp())

    match_filter = {
        "timestamp": {"$gte": ts_low, "$lt": ts_high},
        "status": {"$in": ["NS", "TBD", "POSTP"]},
    }

    pipeline = [
        {"$match": match_filter},
        {"$addFields": {
            "_big_priority": {
                "$cond": [{"$in": ["$league.id", list(BIG_LEAGUE_IDS)]}, 0, 1]
            }
        }},
        {"$sort": {"_big_priority": 1, "timestamp": 1}},
        {"$limit": 200},
        {"$project": {"_id": 0, "_big_priority": 0}},
    ]
    matches = await db.matches.aggregate(pipeline).to_list(200)

    # Group by ISO date for nicer FE rendering
    by_day: Dict[str, List[Dict]] = {}
    for m in matches:
        d = (m.get("date") or "")[:10]
        by_day.setdefault(d, []).append(m)

    days_summary = []
    for d in sorted(by_day.keys()):
        ms = by_day[d]
        big = [m for m in ms if m.get("league", {}).get("id") in BIG_LEAGUE_IDS]
        days_summary.append({
            "date": d,
            "label": _label_for_date(d),
            "match_count": len(ms),
            "big_league_count": len(big),
            "leagues": sorted({m["league"]["name"] for m in ms})[:8],
            "fixtures": ms[:30],  # cap per day to keep payload manageable
        })

    return {
        "start_offset": start_offset,
        "end_offset": end_offset,
        "total_matches": len(matches),
        "big_league_total": sum(d["big_league_count"] for d in days_summary),
        "days": days_summary,
    }


def _label_for_date(date_str: str) -> str:
    try:
        d = datetime.fromisoformat(date_str).date()
        today = datetime.now(timezone.utc).date()
        delta = (d - today).days
        if delta == 0:
            return "Today"
        if delta == 1:
            return "Tomorrow"
        if delta == -1:
            return "Yesterday"
        return d.strftime("%a %b %d")
    except Exception:
        return date_str


# === H2H ===
@api_router.get("/h2h/{match_id}")
async def get_h2h(match_id: str):
    """
    Return real h2h between the two teams of a match. Uses deep_analyzer.analyze_h2h.
    """
    match = await db.matches.find_one({"id": match_id}, {"_id": 0})
    if not match:
        raise HTTPException(status_code=404, detail="Match not found")
    if not API_FOOTBALL_KEY:
        raise HTTPException(status_code=503, detail="API key not configured")
    try:
        deep = get_deep_analyzer(API_FOOTBALL_KEY, db, B365_TOKEN)
        h2h = deep.analyze_h2h(
            match["home_team"]["id"], match["away_team"]["id"]
        )
    except Exception as e:
        logger.error(f"h2h analyzer failed: {e}")
        raise HTTPException(status_code=500, detail="h2h analysis failed")
    return {
        "match_id": match_id,
        "home_team": match["home_team"]["name"],
        "away_team": match["away_team"]["name"],
        "h2h": h2h,
    }


# === EXPORTS (no auth) ===
@api_router.get("/acca/ht-btts")
async def acca_ht_btts(legs: int = 4, day: str = "today"):
    """Iter 95 — One-tap "HT BTTS Acca" shortcut.

    Returns the top `legs` HT BTTS picks from today's compiled predictions,
    ranked by trust_score (desc) then confidence (desc), with one pick per
    league for diversification. HT BTTS is empirically our best-calibrated
    market — Iter 93 backtest showed 82.0% hit rate / Brier 0.148 across
    267 settled fixtures over the 30-day window.

    Combined "implied probability" is the product of per-leg confidences;
    "implied odds" is 1/combined_p (display-only, not real bookie odds).

    Each leg includes a `betway_href` when the fixture is in the Betway
    cache so the frontend can route the user straight to the event page.
    """
    legs = max(2, min(int(legs), 7))
    if day not in ("today", "tomorrow"):
        day = "today"

    predictions = await get_top_predictions(day=day)

    # Build full candidate pool across ALL HT BTTS picks (any confidence),
    # then adaptively relax the floor (70 → 65 → 60 → 55) so the card never
    # disappears on production cold-cache when fresh predictions haven't
    # ripened above 70% yet.  Mirrors the daily-slip compiler's Iter 109
    # relaxation pattern.
    raw_candidates = []
    for p in predictions:
        match = p.get("match") or {}
        league = match.get("league") or {}
        for m in (p.get("top_predictions") or []):
            if (m.get("market_type") or "").strip() != "HT BTTS":
                continue
            conf = float(m.get("confidence") or 0)
            if conf < 50:  # absolute floor — anything below this is genuinely noise
                continue
            raw_candidates.append({
                "fixture_id": match.get("fixture_id"),
                "kickoff": match.get("date"),
                "home_team": (match.get("home_team") or {}).get("name"),
                "away_team": (match.get("away_team") or {}).get("name"),
                "home_logo": (match.get("home_team") or {}).get("logo"),
                "away_logo": (match.get("away_team") or {}).get("logo"),
                "league_id": league.get("id"),
                "league_name": league.get("name"),
                "league_country": league.get("country"),
                "league_flag": league.get("flag"),
                "market_type": "HT BTTS",
                "prediction": m.get("prediction"),
                "confidence": conf,
                "trust_score": m.get("trust_score") or 0,
                "rationale": m.get("rationale"),
            })

    # Adaptive floor: try 70% first, drop in 5pp steps to 55%.
    REQUESTED_FLOOR = 70.0
    ABSOLUTE_FLOOR = 55.0
    candidates = []
    effective_floor = REQUESTED_FLOOR
    floor = REQUESTED_FLOOR
    while floor >= ABSOLUTE_FLOOR:
        candidates = [c for c in raw_candidates if c["confidence"] >= floor]
        if candidates:
            effective_floor = floor
            break
        floor -= 5.0

    # Sort: trust desc, confidence desc, kickoff asc
    candidates.sort(key=lambda c: (-(c["trust_score"] or 0), -c["confidence"], c["kickoff"] or ""))

    # Diversify — max 1 per league
    seen_leagues = set()
    selected = []
    for c in candidates:
        key = (c["league_name"], c["league_country"])
        if key in seen_leagues:
            continue
        seen_leagues.add(key)
        selected.append(c)
        if len(selected) >= legs:
            break

    # If fewer than `legs` after de-dup, top-up from remaining (allow same league)
    if len(selected) < legs:
        used_fids = {s["fixture_id"] for s in selected}
        for c in candidates:
            if c["fixture_id"] in used_fids:
                continue
            selected.append(c)
            used_fids.add(c["fixture_id"])
            if len(selected) >= legs:
                break

    # Attach Betway href when available
    try:
        from betway_availability import get_match_href
        for s in selected:
            href = get_match_href(
                s["home_team"], s["away_team"], s["league_name"],
                country=s["league_country"],
            )
            s["betway_href"] = href
    except Exception as e:
        logger.debug(f"Betway href attach skipped: {e}")
        for s in selected:
            s["betway_href"] = None

    # Combined probability + implied odds
    combined_p = 1.0
    for s in selected:
        combined_p *= max(0.01, min(s["confidence"] / 100.0, 0.99))
    combined_pct = round(combined_p * 100, 1)
    implied_odds = round(1 / combined_p, 2) if combined_p > 0 else None

    if not selected:
        return {
            "day": day,
            "requested_legs": legs,
            "legs": [],
            "combined_probability_pct": None,
            "implied_odds": None,
            "requested_confidence_floor": REQUESTED_FLOOR,
            "effective_confidence_floor": effective_floor,
            "confidence_relaxed": False,
            "message": f"No HT BTTS picks ≥{int(ABSOLUTE_FLOOR)}% confidence available right now.",
        }

    # Trust-weighted hit rate signal — based on Iter 93 backtest
    hit_rate_baseline = 82.0  # HT BTTS calibration from settled outcomes

    return {
        "day": day,
        "requested_legs": legs,
        "actual_legs": len(selected),
        "legs": selected,
        "combined_probability_pct": combined_pct,
        "implied_odds": implied_odds,
        "requested_confidence_floor": REQUESTED_FLOOR,
        "effective_confidence_floor": effective_floor,
        "confidence_relaxed": effective_floor < REQUESTED_FLOOR,
        "market_baseline_hit_rate_pct": hit_rate_baseline,
        "expected_combined_hit_rate_pct": round(((hit_rate_baseline / 100) ** len(selected)) * 100, 1),
        "rationale": (
            f"HT BTTS hit rate over the last 30 days settled outcomes: "
            f"{hit_rate_baseline}% (n=267, Brier 0.148). Best-calibrated "
            f"market on the platform."
        ),
    }


# === EXPORTS (no auth) ===
@api_router.get("/exports/predictions")
async def export_predictions(
    fmt: str = "csv",
    day: str = "today",
    tier: Optional[str] = None,
    big_leagues_only: bool = False,
):
    """
    Export predictions in CSV / XLSX / JSON / PDF.
    Parameters:
      - fmt: 'csv' | 'xlsx' | 'json' | 'pdf'  (default csv)
      - day: 'today' | 'tomorrow'             (default today)
      - tier: optional 'diamond'|'platinum'|'gold'|'silver'|'bronze' (uses pre-compiled tier)
      - big_leagues_only: filter to big leagues
    """
    fmt = (fmt or "csv").lower()
    if fmt not in ("csv", "xlsx", "json", "pdf"):
        raise HTTPException(status_code=400, detail="fmt must be csv|xlsx|json|pdf")
    if day not in ("today", "tomorrow"):
        raise HTTPException(status_code=400, detail="day must be today|tomorrow")

    # Source predictions
    if tier:
        compiled = await db.compiled_predictions.find_one(
            {"day": day, "tier": tier.lower()}, {"_id": 0}
        )
        predictions = compiled.get("predictions", []) if compiled else []
    else:
        predictions = await get_top_predictions(day=day)

    if big_leagues_only:
        predictions = [
            p for p in predictions
            if p.get("match", {}).get("league", {}).get("id") in BIG_LEAGUE_IDS
        ]

    from fastapi.responses import Response
    base_name = f"ndakubet_{day}{'_' + tier if tier else ''}_{datetime.now(timezone.utc).strftime('%Y%m%d')}"

    if fmt == "csv":
        body = export_csv(predictions)
        return Response(
            content=body,
            media_type="text/csv",
            headers={"Content-Disposition": f'attachment; filename="{base_name}.csv"'},
        )
    if fmt == "json":
        body = export_json(predictions)
        return Response(
            content=body,
            media_type="application/json",
            headers={"Content-Disposition": f'attachment; filename="{base_name}.json"'},
        )
    if fmt == "xlsx":
        body = export_xlsx(predictions)
        return Response(
            content=body,
            media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            headers={"Content-Disposition": f'attachment; filename="{base_name}.xlsx"'},
        )
    body = export_pdf(predictions, title=f"NDAKUBET {day.title()} Predictions")
    return Response(
        content=body,
        media_type="application/pdf",
        headers={"Content-Disposition": f'attachment; filename="{base_name}.pdf"'},
    )


# === STARTUP ===
# Iter 116 — Every `@app.on_event("startup")` handler below MUST return
# in milliseconds so the FastAPI startup phase finishes before the K8s
# liveness probe / Cloudflare gateway gives up.  Any work that touches
# MongoDB / network is scheduled as a background `asyncio.create_task`
# so it can ripen WHILE the app is already serving traffic.  This was
# the root cause of production 502s on cold pod restarts — Atlas first
# queries can take 10-30s and we had 8 startup handlers all awaiting
# them inline (total ~1-2 min of blocked boot).
def _bg(coro_fn, name: str):
    """Schedule `coro_fn()` as a background task with a name for log
    triage.  Swallows top-level exceptions so a flaky background job
    can't kill the event loop.
    """
    async def _runner():
        try:
            await coro_fn()
        except Exception as ex:
            logger.warning(f"[startup-bg:{name}] task failed: {ex}")
    asyncio.create_task(_runner())


@app.on_event("startup")
async def startup_tv_indexes():
    """Iter 136 — make sure the TV broadcast cache has its TTL index."""
    # 2026-11 — Capture the main event loop so sync helpers in the
    # Betway refresher thread can schedule coroutines on it (e.g. the
    # cached lock-peek used by `placement_lock.is_placement_in_progress`).
    try:
        import asyncio as _asyncio
        globals()["_MAIN_LOOP"] = _asyncio.get_running_loop()
    except Exception:  # pragma: no cover
        pass
    _bg(lambda: _tv_ensure_indexes(db), "tv_broadcast_indexes")


@app.on_event("startup")
async def startup_dc_void_resettle():
    from autopilot_leg_settler import resettle_void_double_chance_once
    _bg(lambda: resettle_void_double_chance_once(db), "dc_void_resettle")


@app.on_event("startup")
async def startup_hidden_picks():
    import hidden_picks
    _bg(lambda: hidden_picks.refresh(db, force=True), "hidden_picks")



@app.on_event("startup")
async def startup_stuck_bets_janitor():
    """Iter 315 — flip stuck ``running`` bets to ``uncertain`` once
    on boot (so the "Resuming previous submission…" spinner clears
    after a pod restart) and keep a 5-min loop going for any run
    that crashes while the pod is alive."""
    try:
        from betway_stuck_janitor import (
            mark_stuck_running_bets_uncertain,
            start_stuck_bets_janitor,
        )
        async def _boot():
            summary = await mark_stuck_running_bets_uncertain(db)
            logger.info(f"[startup] stuck-bets janitor boot sweep: {summary}")
            start_stuck_bets_janitor(db)
        _bg(_boot, "stuck_bets_janitor")
    except Exception as e:  # pragma: no cover
        logger.warning(f"[startup] stuck-bets janitor failed to start: {e}")


@app.on_event("startup")
async def startup_load_quantum_calibration_meta():
    """Iter 206 — re-prime the Quantum high-delta sets so the heavy
    blend weight kicks in for Quantum predictions on the first request
    (without waiting for a settle cycle to rebuild them)."""
    async def _run():
        try:
            from calibration import (
                set_high_delta_markets, set_very_high_delta_markets,
                _HIGH_DELTA_MARKETS, _VERY_HIGH_DELTA_MARKETS,
            )
            doc = await db.quantum_calibration_meta.find_one({"_id": "latest"}) or {}
            q_hd = set(doc.get("high_delta_markets") or [])
            q_vhd = set(doc.get("very_high_delta_markets") or [])
            if q_hd or q_vhd:
                set_high_delta_markets(sorted(set(_HIGH_DELTA_MARKETS) | q_hd))
                set_very_high_delta_markets(
                    sorted(set(_VERY_HIGH_DELTA_MARKETS) | q_vhd)
                )
                logger.info(
                    f"[startup] Quantum high-delta loaded: "
                    f"high={sorted(q_hd)} very_high={sorted(q_vhd)}"
                )
        except Exception as e:
            logger.warning(f"[startup] Quantum calibration meta load failed: {e}")
    _bg(_run, "load_quantum_calibration_meta")


@app.on_event("startup")
async def startup_match_reminders():
    """Iter 137 — match reminders indexes + 30s dispatch loop."""
    _bg(lambda: _reminders_ensure_indexes(db), "match_reminders_indexes")

    async def _run_loop():
        await _reminder_dispatch_loop(db, _web_push_dispatch)

    asyncio.create_task(_run_loop())


@app.on_event("startup")
async def startup_schedule_indexes():
    """Iter 142 — schedule_clicks TTL + secondary indexes."""
    _bg(lambda: _schedule_ensure_indexes(db), "schedule_indexes")


@app.on_event("startup")
async def startup_init_betway_session():
    """2026-12-IV — point ``betway_session`` at the live Mongo
    client so Betway auth cookies + fresh-login cool-downs
    persist across redeploys (the old on-disk cache lived under
    ``/app/backend/.cache`` which is wiped every republish)."""
    try:
        import betway_session as _bs
        _bs.init(db)
        logger.info("[betway-session] Mongo-backed session store initialised")
    except Exception as e:
        logger.warning(f"[betway-session] init failed, falling back to in-mem: {e}")


@app.on_event("startup")
async def startup_rebuild_autopilot_allowed_markets():
    """2026-12-III — Fix "Autopilot never shows HT picks".

    Historical ``autopilot_config`` + ``auto_bet_config`` rows were
    persisted with ``allowed_markets`` locked to the old FT-only
    default, so even after a user toggles HT BTTS / HT O/U 0.5 on
    via the checklist, ``rank_candidates`` would still drop every
    HT candidate at the canonical-key gate.

    On each boot we now:
      1) Rebuild every autopilot row's ``allowed_markets`` from its
         saved ``disabled_market_labels`` (the checklist is now the
         source of truth).  Also normalise legacy label spellings:
         "HT BTTS" → "HT BTTS Yes" + "HT BTTS No"; collapsed
         "Over/Under 2.5" → "Over 2.5 Goals" + "Under 2.5 Goals".
      2) Union those canonical keys into the matching
         ``auto_bet_config.allowed_markets`` so ``evaluate_risk_gates``
         doesn't reject the same market the autopilot is trying to
         bet.  Keys are never REMOVED from auto_bet_config — only
         added.

    Idempotent; no-ops when a row already matches the derived set.
    """
    async def _run():
        from autopilot_engine import (
            recompute_allowed_markets,
            AUTOPILOT_MARKET_LABELS,
            _SIDE_SPLIT_MARKETS,
        )
        from datetime import datetime as _dt, timezone as _tz
        _now_iso = lambda: _dt.now(_tz.utc).isoformat()
        # Build the legacy-label → canonical-label expansion map
        # once so the DB sweep is cheap.
        legacy_to_new = {
            "HT BTTS": ["HT BTTS Yes", "HT BTTS No"],
            "Over/Under 2.5": ["Over 2.5 Goals", "Under 2.5 Goals"],
            "Both Teams to Score (BTTS)": ["BTTS Yes", "BTTS No"],
            "BTTS": ["BTTS Yes", "BTTS No"],
            "HT O/U 0.5": ["HT Over 0.5", "HT Under 0.5"],
            "HT Over/Under 0.5": ["HT Over 0.5", "HT Under 0.5"],
        }
        patched = 0
        autobet_patched = 0
        async for doc in db.autopilot_config.find({}, {"_id": 0}):
            user_id = doc.get("user_id")
            if not user_id:
                continue
            raw_labels = list(doc.get("disabled_market_labels") or [])
            # Expand legacy labels so they stay honoured; drop
            # anything no longer in the catalogue so the save
            # validator won't choke on the next POST.
            expanded: List[str] = []
            for lbl in raw_labels:
                mapped = legacy_to_new.get(lbl)
                if mapped:
                    expanded.extend(mapped)
                elif lbl in AUTOPILOT_MARKET_LABELS:
                    expanded.append(lbl)
            expanded = sorted(set(expanded))
            derived = recompute_allowed_markets(expanded)
            old_allowed = list(doc.get("allowed_markets") or [])
            old_disabled = list(doc.get("disabled_market_labels") or [])
            if (sorted(derived) == sorted(old_allowed)
                    and expanded == sorted(old_disabled)):
                continue   # already consistent
            await db.autopilot_config.update_one(
                {"user_id": user_id},
                {"$set": {
                    "allowed_markets": derived,
                    "disabled_market_labels": expanded,
                    "allowed_markets_rebuilt_at": _now_iso(),
                }},
            )
            patched += 1
            # Union into auto_bet_config so the auto-bet engine
            # doesn't reject the same markets.
            try:
                ab = await db.auto_bet_config.find_one(
                    {"user_id": user_id},
                    {"_id": 0, "allowed_markets": 1},
                )
                existing = set((ab or {}).get("allowed_markets") or [])
                needed = set(derived)
                to_add = needed - existing
                if to_add:
                    merged = sorted(existing | to_add)
                    await db.auto_bet_config.update_one(
                        {"user_id": user_id},
                        {"$set": {
                            "allowed_markets": merged,
                            "updated_at": _now_iso(),
                        }},
                        upsert=True,
                    )
                    autobet_patched += 1
            except Exception as ab_err:
                logger.warning(
                    f"[startup-autopilot-markets] autobet union failed "
                    f"user={user_id}: {ab_err}"
                )
        if patched or autobet_patched:
            logger.info(
                f"[startup-autopilot-markets] rebuilt allowed_markets on "
                f"{patched} autopilot_config row(s); unioned into "
                f"{autobet_patched} auto_bet_config row(s)"
            )
    _bg(_run, "rebuild_autopilot_allowed_markets")


@app.on_event("startup")
async def startup_seed_betway_leagues():
    """Ticket 288530 â€” seed the Betway supported-leagues whitelist when the
    collection is empty (fresh production DB), so Single / X5 / Top-20
    don't filter out every game."""
    from betway_supported_leagues import (
        seed_on_startup, cleanup_whitelist, add_missing_intl_rows,
    )
    async def _seed_and_cleanup():
        await seed_on_startup(db)
        # Iter 300 — regardless of whether the collection was empty,
        # idempotently grow it with new INTL rows (AFCON Qualifying,
        # CONCACAF Nations League, ...) without overwriting existing
        # or user-disabled rows.
        try:
            backfill = await add_missing_intl_rows(db)
            if backfill.get("inserted"):
                logger.info(f"[startup] betway intl backfill: {backfill}")
        except Exception as e:
            logger.warning(f"[startup] betway intl backfill failed: {e}")
        # 2026-11 (whitelist-cleanup) — idempotent sweep on every boot.
        try:
            stats = await cleanup_whitelist(db)
            if any(stats.values()):
                logger.info(f"[startup] betway whitelist cleanup: {stats}")
        except Exception as e:
            logger.warning(f"[startup] betway whitelist cleanup failed: {e}")
    _bg(_seed_and_cleanup, "seed_betway_leagues")


@app.on_event("startup")
async def startup_load_betway_league_paths():
    """Ticket 288530 — load Betway league paths discovered earlier, so a
    restart doesn't leave e.g. UEFA Youth League unresolvable
    (league_not_found) until the availability refresh next succeeds."""
    async def _run():
        from betway_automation import load_dynamic_league_map_from_db
        n = await load_dynamic_league_map_from_db(db)
        logger.info(f"[startup] loaded {n} discovered Betway league paths")
    _bg(_run, "load_betway_league_paths")


@app.on_event("startup")
async def startup_repair_matches_int_id():
    """Iter 145az — One-time data repair: stringify any `db.matches.id`
    rows that are stored as int (legacy from the HT-betslip / Daily-
    Double settle paths' backfill code, fixed in Iter 145ay).
    Idempotent — a clean collection is a fast no-op.  Runs as a
    background task so it never blocks app startup.
    """
    from migrations.fix_matches_int_id import repair_matches_int_id
    _bg(lambda: repair_matches_int_id(db), "fix_matches_int_id")

    # Iter 145bk — Purge legacy Forebet/Enhanced markets that were
    # producing systematically low signal and polluting accuracy stats.
    from migrations.purge_forebet_enhanced import purge_forebet_enhanced
    _bg(lambda: purge_forebet_enhanced(db), "purge_forebet_enhanced")


@app.on_event("startup")
async def startup_promote_admin_emails():
    """Iter 145be — Promote every email in ADMIN_EMAILS env var to
    is_admin=true in db.users on boot.  No-op if no matching user
    rows exist (admin must register first).  Idempotent."""
    async def _run():
        from auth import promote_admin_emails
        result = await promote_admin_emails(db)
        logger.info("[admin-promote] %s", result)
    _bg(_run, "promote_admin_emails")


@app.on_event("startup")
async def startup_prime_quantum():
    """Iter 145bg — Fire one Quantum batch-run on boot so the prod
    redeploy immediately has Quantum coverage instead of waiting up
    to the cron interval (10m).  Background task — does not block
    startup."""
    async def _run():
        try:
            from quantum_parallel_run import parallel_run_for_today, parallel_run_for_tomorrow
            t = await parallel_run_for_today(db)
            tm = await parallel_run_for_tomorrow(db)
            logger.info(
                "[quantum-prime] today=%s tomorrow=%s",
                {"processed": t.get("processed"), "n_matches": t.get("n_matches")},
                {"processed": tm.get("processed"), "n_matches": tm.get("n_matches")},
            )
        except Exception as e:
            logger.warning("[quantum-prime] failed: %s", e)
    _bg(_run, "quantum_startup_prime")


# 2026-11 — Multi-replica safety: wire the shared Mongo lock + leader
# lease BEFORE any scheduler loop so the loops can short-circuit on
# `is_leader_sync()` from the very first tick.  Both call `attach_db`
# synchronously (no I/O) and start their background tasks via FastAPI
# startup hooks, so this is cheap and safe to run inline here.
try:
    from distributed_lock import attach_db as _attach_lock_db
    from leader_lease import attach_db as _attach_lease_db, start_lease
    _attach_lock_db(db)
    _attach_lease_db(db)
    start_lease(app)
except Exception as _lock_wire_err:  # pragma: no cover
    logger.warning(f"[startup] distributed lock wiring failed: {_lock_wire_err}")

# Iter 89 — Autopilot scheduler: spawns a background task on startup that
# ticks every eligible user's autopilot config every `scan_interval_minutes`.
start_autopilot_scheduler(app, db)
start_x5_rollover_scheduler(app, db)
# Iter 286 — T20 rollover scheduler.  Mirrors X5's safety contract:
# leader-gated, only ticks users with ``enabled=True`` in
# ``t20_rollover_config``, honours ``DISABLE_T20_ROLLOVER_SCHEDULER=1``.
start_t20_rollover_scheduler(app, db)


@app.on_event("startup")
async def startup_clear_stuck_compile_sentinels():
    """Iter 145q — Clear any `compiling=True` sentinels left over from a
    previous backend instance that died mid-compile.  Without this,
    every subsequent /predictions/top15 request hits the "Cold-cache
    compile in progress — returning []" path and the homepage shows
    `PREDICTIONS LOADED: 0` indefinitely.
    """
    async def _clear():
        from datetime import timedelta as _td
        cutoff = (datetime.now(timezone.utc) - _td(minutes=5)).isoformat()
        try:
            res = await db.prediction_cache.update_many(
                {"compiling": True, "$or": [
                    {"started_at": {"$lt": cutoff}},
                    {"started_at": {"$exists": False}},
                ]},
                {"$set": {"compiling": False}},
            )
            if res.modified_count:
                logger.warning(
                    f"[startup] cleared {res.modified_count} stuck compile sentinels"
                )
        except Exception as e:
            logger.debug(f"[startup] sentinel sweep skipped: {e}")
    _bg(_clear, "clear_stuck_compile_sentinels")


@app.on_event("startup")
async def startup_weekly_predictor():
    """Iter 143 — background job that pre-computes predictions for every
    fixture in the next 7 days so the Schedule page is comprehensive.
    Runs ~60s after startup and then daily at 02:00 UTC."""
    from weekly_predictor import weekly_predict_scheduler

    def _match_factory(m: dict):
        return Match(**m)

    async def _runner():
        await weekly_predict_scheduler(
            db,
            match_factory=_match_factory,
            generator=generate_prediction_with_external_sources,
        )

    asyncio.create_task(_runner())


@app.post("/api/admin/schedule/recompile-week")
async def admin_recompile_week(
    days: int = 7,
    force: bool = False,
    admin=Depends(build_admin_dep(db)),
):
    """Iter 143 → 270 — admin trigger to recompile a week of predictions.
    Now a fire-and-forget background job (was previously a synchronous
    request that timed out over ingress).  Poll
    `/api/admin/jobs/recompile-week/status` for progress and final
    summary counts (scanned / generated / skipped).
    """
    from weekly_predictor import compile_week_predictions
    from background_jobs import launch_background_job, report_progress
    if days < 1 or days > 14:
        raise HTTPException(status_code=400, detail="days must be 1..14")

    async def _run():
        report_progress("recompile-week", {"phase": "compiling", "days": days, "force": force})
        summary = await compile_week_predictions(
            db,
            days=days,
            force=force,
            match_factory=lambda m: Match(**m),
            generator=generate_prediction_with_external_sources,
        )
        return summary

    return launch_background_job(
        "recompile-week", _run,
        params={"days": days, "force": force},
    )


@app.get("/api/admin/jobs/{job_key}/status")
async def admin_job_status(job_key: str, admin=Depends(build_admin_dep(db))):
    from background_jobs import get_status
    return get_status(job_key)


@app.get("/api/admin/jobs/history")
async def admin_job_history(limit: int = 20, admin=Depends(build_admin_dep(db))):
    from background_jobs import get_history
    return {"rows": get_history(limit), "count": limit}


# Iter 270 — Data-ingestion backfills so Phases A-D actually consume
# real per-fixture signals (referee, fixture_stats, first_goal_minute,
# injuries).  Both endpoints are async fire-and-forget background jobs
# so long API-Sports sweeps don't block the caller.
@app.post("/api/admin/data-ingest/stats-backfill")
async def admin_stats_backfill(
    days: int = 90, limit: int = 400,
    admin=Depends(build_admin_dep(db)),
):
    from historical_data_ingest import run_stats_backfill
    from background_jobs import launch_background_job

    async def _run():
        return await run_stats_backfill(db, days=days, limit=limit)

    return launch_background_job(
        "stats-backfill", _run,
        params={"days": days, "limit": limit},
    )


@app.post("/api/admin/data-ingest/injuries-backfill")
async def admin_injuries_backfill(
    days_ahead: int = 7, limit: int = 200,
    admin=Depends(build_admin_dep(db)),
):
    from historical_data_ingest import run_injuries_backfill
    from background_jobs import launch_background_job

    async def _run():
        return await run_injuries_backfill(db, days_ahead=days_ahead, limit=limit)

    return launch_background_job(
        "injuries-backfill", _run,
        params={"days_ahead": days_ahead, "limit": limit},
    )


# ─── Iter 68 — Historical seasons backfill ────────────────────────────────
class HistoricalBackfillReq(BaseModel):
    league_ids: List[int] = []
    seasons: List[int] = []
    top_leagues_only: bool = False  # convenience: use a curated 25-league seed
    all_leagues: bool = False       # Iter 68c — every league in matches + prediction_results


# Curated seed used when top_leagues_only=True — a mix of the world's best-known
# domestic leagues.  These are the leagues where users care about historical
# accuracy the most.  Anyone can pass their own league_ids to override.
_CURATED_TOP_LEAGUES = [
    39, 40, 41, 42, 43,      # England: PL, Championship, League 1, League 2, National
    140, 141,                 # Spain: La Liga, Segunda
    135, 136, 138,            # Italy: Serie A, Serie B, Serie C
    78, 79, 80,               # Germany: Bundesliga, 2.Bundesliga, 3.Liga
    61, 62,                   # France: Ligue 1, Ligue 2
    88, 89,                   # Netherlands: Eredivisie, Eerste Divisie
    94,                       # Portugal: Primeira Liga
    203, 204,                 # Turkey: Süper Lig, 1. Lig
    71, 72,                   # Brazil: Serie A, Serie B
    128,                      # Argentina Primera División
    253, 254,                 # USA: MLS, USL Championship
    2, 3,                     # UEFA: Champions League, Europa League
]


@app.post("/api/admin/historical/backfill")
async def admin_historical_backfill(
    req: HistoricalBackfillReq,
    admin=Depends(build_admin_dep(db)),
):
    """Kick off the (league, season) historical fixture backfill.

    Body examples:
        { "league_ids": [135, 136], "seasons": [2024, 2023] }
        { "top_leagues_only": true, "seasons": [2024, 2023] }
    """
    from historical_seasons_backfill import run_backfill, get_status
    from background_jobs import launch_background_job

    if req.all_leagues:
        # Union of every league we track in matches + prediction_results.
        ids_matches = await db.matches.distinct("league.id")
        ids_results = await db.prediction_results.distinct("league_id")
        league_ids = sorted({int(x) for x in (ids_matches + ids_results) if isinstance(x, int)})
    else:
        league_ids = req.league_ids or (_CURATED_TOP_LEAGUES if req.top_leagues_only else [])
    seasons = req.seasons or [datetime.now(timezone.utc).year - 1]
    if not league_ids:
        raise HTTPException(status_code=400, detail="Provide league_ids OR top_leagues_only OR all_leagues=true")
    pairs = [(lg, s) for lg in league_ids for s in seasons]

    async def _run():
        return await run_backfill(db, pairs)

    return launch_background_job(
        "historical-seasons-backfill", _run,
        params={"pairs": len(pairs), "league_ids": league_ids, "seasons": seasons},
    )


@app.get("/api/admin/historical/backfill/status")
async def admin_historical_backfill_status(admin=Depends(build_admin_dep(db))):
    from historical_seasons_backfill import get_status
    return get_status()


@app.post("/api/admin/historical/backfill/flush-cache")
async def admin_historical_backfill_flush_cache(admin=Depends(build_admin_dep(db))):
    """Iter 71 — Force a full rebuild of the (league × market × prediction)
    profile bundle on the next Elite request.

    Drops both:
      • The Mongo-persisted `elite_market_profiles_cache` doc (shared by
        every pod).
      • The current pod's in-process cache.

    Because prod is load-balanced, other pods still hold their in-proc
    copy until it naturally refreshes (default `_MEM_REFRESH_SECONDS = 5min`).
    That refresh reads from Mongo — which is now empty — so the first pod
    to hit the endpoint rebuilds and repopulates the shared doc.
    """
    from top20_elite import invalidate_persisted_profiles
    await invalidate_persisted_profiles(db)
    return {"flushed": True, "hint": "shared Mongo cache dropped; pods refresh their 5-min in-proc mirror on next call"}




@app.on_event("startup")
async def startup_sync_fixtures():
    """Auto-sync fixtures on backend boot + every 6 hours.

    Iter 116 — body deferred to a background task so Atlas calls don't
    block boot.
    Iter 144c — ALWAYS sync the full 7-day window on boot, not just
    when "today" is empty.  Previously days 3-7 stayed stale because
    we early-returned after seeing today+tomorrow already populated,
    so the Schedule page lost coverage of mid-week European fixtures.
    Iter 145 — Wrap the sync in a 6-hourly loop so newly drawn cup
    fixtures, late kickoff confirmations, and rescheduled matches
    surface on the Schedule page without needing a pod restart.  At
    150k req/day on the Mega plan, four 7-day syncs/day costs ~4 *
    (7 days * ~7 leagues) ≈ 200 calls — negligible.
    """
    async def _do():
        run_idx = 0
        while True:
            try:
                if not API_FOOTBALL_KEY:
                    logger.warning("RAPIDAPI_KEY not set — skipping fixture sync.")
                else:
                    today_count = await db.matches.count_documents({"match_day": "today"})
                    tomorrow_count = await db.matches.count_documents({"match_day": "tomorrow"})
                    label = "Startup-bg" if run_idx == 0 else f"6h-tick#{run_idx}"
                    logger.info(
                        "[fixtures-sync] %s: syncing 7-day window "
                        "(pre-sync today=%d tomorrow=%d)...",
                        label, today_count, tomorrow_count,
                    )
                    result = await sync_fixtures(db, API_FOOTBALL_KEY, days=7)
                    logger.info("[fixtures-sync] %s complete: %s", label, result)
            except Exception as ex:
                logger.error("[fixtures-sync] tick failed: %s", ex)
            run_idx += 1
            # 6 hours = 21600s.  Don't sleep on the first iter; loop
            # back immediately to the wait.
            await asyncio.sleep(6 * 60 * 60)
    _bg(_do, "sync_fixtures_loop")


@app.on_event("startup")
async def startup_playwright_check():
    """Ensure Playwright's chromium binaries are installed.
    Iter 116 — Entire install (10-min timeout) deferred to a
    background task so a missing binary can't block boot.
    """
    async def _do():
        import glob
        import subprocess
        browsers_root = os.environ.get("PLAYWRIGHT_BROWSERS_PATH", "/pw-browsers")
        full_chrome = glob.glob(f"{browsers_root}/chromium-*/chrome-linux/chrome")
        headless = glob.glob(
            f"{browsers_root}/chromium_headless_shell-*/chrome-linux/headless_shell"
        )
        if full_chrome and headless:
            logger.info(
                f"Playwright chromium + headless_shell present under {browsers_root}"
            )
            return
        missing = []
        if not full_chrome:
            missing.append("full chromium")
        if not headless:
            missing.append("headless_shell")
        logger.warning(
            f"Playwright binaries missing ({', '.join(missing)}) — installing in background..."
        )
        try:
            loop = asyncio.get_event_loop()
            await loop.run_in_executor(
                None,
                lambda: subprocess.run(
                    ["playwright", "install", "chromium"],
                    check=False, capture_output=True, timeout=600,
                    env={**os.environ, "PLAYWRIGHT_BROWSERS_PATH": browsers_root},
                ),
            )
            logger.info("Playwright chromium install attempt finished")
        except Exception as e:
            logger.error(f"Playwright auto-install failed: {e}")
    _bg(_do, "playwright_check")


@app.on_event("startup")
async def startup_betway_availability():
    """Kick off the Betway availability cache refresh loop (5-min cadence).
    Iter 116 — deferred: `load_persisted_cache` does a DB read that can
    block boot on Atlas cold-start.
    """
    async def _do():
        try:
            from betway_availability import (
                attach_db, load_persisted_cache, start_background_refresh,
            )
            attach_db(db)
            await load_persisted_cache()
            start_background_refresh()
        except Exception as e:
            logger.warning(f"betway availability start skipped: {e}")
    _bg(_do, "betway_availability")


@app.on_event("startup")
async def startup_team_aliases():
    """Load every user-confirmed team-alias decision from MongoDB.
    Iter 116 — deferred (DB read).
    """
    async def _do():
        try:
            from team_aliases import attach_db, load_persisted_aliases
            attach_db(db)
            await load_persisted_aliases()
        except Exception as e:
            logger.warning(f"team_aliases load skipped: {e}")
    _bg(_do, "team_aliases")


@app.on_event("startup")
async def startup_calibration_meta():
    """Restore high-delta + underperforming market lists on boot.
    Iter 116 — deferred (3× DB reads inline).
    """
    async def _do():
        try:
            from calibration import load_calibration_meta
            meta = await load_calibration_meta(db)
            logger.info(
                f"calibration meta loaded: high_delta={meta.get('high_delta_markets')}, "
                f"underperforming={meta.get('underperforming_markets')}"
            )
        except Exception as e:
            logger.warning(f"calibration meta load skipped: {e}")
        try:
            from loss_analyzer import load_active_filters
            f = await load_active_filters(db)
            logger.info(
                f"loss_analyzer filters loaded: low_value={len(f['low_value_buckets'])} "
                f"country_blind={len(f['country_market_blind'])} "
                f"drift_warned={len(f['drift_warned_markets'])}"
            )
        except Exception as e:
            logger.warning(f"loss_analyzer filters load skipped: {e}")
        try:
            from trust_score import prime_trust_cache
            await prime_trust_cache(db)
        except Exception as e:
            logger.warning(f"trust_score cache prime skipped: {e}")
    _bg(_do, "calibration_meta")


@app.on_event("startup")
async def startup_backfill_yesterday():
    """Backfill yesterday's archive. Idempotent.
    Iter 116 — deferred (DB write/read).
    """
    async def _do():
        try:
            from daily_archive import backfill_yesterday, ensure_ttl_index
            await ensure_ttl_index(db)
            res = await backfill_yesterday(db)
            if res.get("stored", 0) > 0:
                logger.info(f"backfilled yesterday archive: {res['stored']} predictions")
        except Exception as e:
            logger.warning(f"yesterday backfill skipped: {e}")
    _bg(_do, "backfill_yesterday")


@app.on_event("startup")
async def startup_gold_daily_picks_history_forever():
    """Iter 260 — keep GOLD daily picks history forever (no TTL)."""
    async def _do():
        try:
            from gold_daily_picks import ensure_history_forever
            await ensure_history_forever(db)
        except Exception as e:
            logger.warning(f"gold-daily-picks TTL guard skipped: {e}")
    _bg(_do, "gold_daily_picks_history_forever")


@app.on_event("startup")
async def startup_cron_jobs():
    """Spawn daily cron tasks. Iter 116 — deferred (DB write for index)."""
    async def _do():
        try:
            from cron_jobs import start_cron
            from accuracy_tracker import update_results_for_finished_matches
            from daily_archive import ensure_ttl_index
            await ensure_ttl_index(db)
            app.state.cron_tasks = start_cron(
                db=db,
                api_key=API_FOOTBALL_KEY,
                sync_fixtures_fn=sync_fixtures,
                settle_fn=update_results_for_finished_matches,
            )
            logger.info(f"Cron started: {len(app.state.cron_tasks)} job(s)")
            from auto_repair import watchdog_loop
            app.state.watchdog_task = asyncio.create_task(watchdog_loop(db))
            logger.info("Auto-repair watchdog started (every 60s)")
        except Exception as e:
            logger.error(f"Cron startup failed: {e}")
    _bg(_do, "cron_jobs")


@app.on_event("shutdown")
async def shutdown_cron_jobs():
    tasks = getattr(app.state, "cron_tasks", []) or []
    for t in tasks:
        t.cancel()
    wd = getattr(app.state, "watchdog_task", None)
    if wd:
        wd.cancel()


# Iter 91 — Deploy-time prewarm + health burst-test admin endpoints.
@app.on_event("startup")
async def startup_prewarm():
    """Pre-load expensive in-memory state (Betway cache, loss analyzer,
    trust scores, slip rules, prediction cache) so the first user
    request after redeploy doesn't pay the full cold-start tax.
    Runs in background so it never blocks app boot."""
    try:
        from prewarm import prewarm_on_startup
        # Defer 8s so the existing startup_sync_fixtures has a chance
        # to land (we use fast=True to avoid duplicating it).
        async def _delayed():
            await asyncio.sleep(8)
            await prewarm_on_startup(db, API_FOOTBALL_KEY)
        asyncio.create_task(_delayed())
    except Exception as e:
        logger.warning(f"Prewarm startup hook skipped: {e}")


@api_router.post("/admin/prewarm")
async def admin_prewarm(fast: bool = False):
    """Manually re-run the prewarm steps.  Use after a config change
    or when you suspect the in-memory caches are stale."""
    from prewarm import run_prewarm
    return await run_prewarm(db, API_FOOTBALL_KEY, fast=fast)


@api_router.get("/admin/health/burst-test")
async def admin_health_burst_test(concurrency: int = 10):
    """Fire `concurrency` parallel calls against each hot-loop endpoint
    and return per-path p50/p95/p99/max latency + pass/fail verdict.
    Run weekly to catch p95 latency creep before users see 520s."""
    concurrency = max(1, min(int(concurrency), 30))
    from health_burst import run_burst_test
    base = "http://127.0.0.1:8001"
    return await run_burst_test(base, concurrency=concurrency)


# Iter 92 — Precision-engine breakdown.  Lets you see exactly which
# factors (form / SoS / rest / dominance / H-A split) the model would
# apply to a fixture, with the resulting probability adjustment.
@api_router.get("/predictions/{fixture_id}/precision-breakdown")
async def get_precision_breakdown(fixture_id: int, base_probability: float = 0.5):
    """Return the precision-engine factor breakdown for `fixture_id`.

    Joins recent results from `db.matches` for both teams, blends in
    rest-days + dominance + SoS + recency form, and returns the
    adjusted probability + per-factor multipliers.  `base_probability`
    is the model's pre-precision P(home wins).
    """
    from precision_engine import apply_precision
    from datetime import datetime as _dt, timezone as _tz

    fixture = await db.matches.find_one({"fixture_id": fixture_id}, {"_id": 0})
    if not fixture:
        raise HTTPException(status_code=404, detail="Fixture not found")

    home_id = (fixture.get("home_team") or {}).get("id")
    away_id = (fixture.get("away_team") or {}).get("id")
    fixture_ts = fixture.get("timestamp")

    async def _last_n_results(team_id: int, limit: int = 12) -> List[Dict]:
        if not team_id:
            return []
        cursor = db.matches.find(
            {
                "$or": [{"home_team.id": team_id}, {"away_team.id": team_id}],
                "fixture_id": {"$ne": fixture_id},
                "status": {"$in": ["FT", "AET", "PEN"]},
                "timestamp": {"$lt": fixture_ts or 9999999999},
            },
            {"_id": 0, "home_team": 1, "away_team": 1, "score": 1,
             "timestamp": 1, "league": 1},
        ).sort("timestamp", -1).limit(limit)
        history = []
        async for m in cursor:
            ht = (m.get("home_team") or {})
            at = (m.get("away_team") or {})
            score = m.get("score") or {}
            ft = (score.get("fulltime") or {})
            hg = ft.get("home")
            ag = ft.get("away")
            if hg is None or ag is None:
                continue
            is_home = ht.get("id") == team_id
            gf = hg if is_home else ag
            ga = ag if is_home else hg
            result = "W" if gf > ga else ("L" if gf < ga else "D")
            history.append({
                "result": result,
                "goals_for": gf,
                "goals_against": ga,
                "venue": "home" if is_home else "away",
                "timestamp": m.get("timestamp"),
                "league": m.get("league") or {},
                # opponent_elo stub: leave None for now (ELO joins are heavy)
                "opponent_elo": None,
            })
        return history

    # Iter 275n — Competition-context filter: down-weight / drop historical
    # matches whose competition context is irrelevant to the upcoming fixture
    # (e.g., don't let international friendlies contaminate league-form).
    from competition_context import (
        classify_context, relevance_weight, filter_relevant_matches,
    )
    upcoming_ctx = classify_context(fixture)

    home_hist_raw = await _last_n_results(home_id, limit=20)
    away_hist_raw = await _last_n_results(away_id, limit=20)
    home_hist = filter_relevant_matches(home_hist_raw, upcoming_ctx, min_weight=0.25)[:12]
    away_hist = filter_relevant_matches(away_hist_raw, upcoming_ctx, min_weight=0.25)[:12]
    # Fallback: if the filter blanked out a team (very sparse history), fall
    # back to unfiltered so we still ship a prediction — friendlies are still
    # tagged so downstream models can down-weight them.
    if not home_hist:
        home_hist = home_hist_raw[:12]
    if not away_hist:
        away_hist = away_hist_raw[:12]

    home_last_ts = home_hist[0].get("timestamp") if home_hist else None
    away_last_ts = away_hist[0].get("timestamp") if away_hist else None

    bp = max(min(float(base_probability), 0.99), 0.01)
    breakdown = apply_precision(
        base_probability=bp,
        home_history=home_hist,
        away_history=away_hist,
        home_last_match_ts=home_last_ts,
        away_last_match_ts=away_last_ts,
        fixture_ts=fixture_ts,
    )
    return {
        "fixture_id": fixture_id,
        "home_team": (fixture.get("home_team") or {}).get("name"),
        "away_team": (fixture.get("away_team") or {}).get("name"),
        "league": (fixture.get("league") or {}).get("name"),
        "kickoff": fixture.get("date"),
        "home_history_n": len(home_hist),
        "away_history_n": len(away_hist),
        **breakdown,
    }


# Iter 93 — Precision-engine backtest endpoint.  Walks the last N days
# of settled fixtures + stored predictions, applies `apply_precision`
# to each, and returns Brier / log-loss / bucket-calibration deltas
# vs the un-adjusted baseline.  Use this to decide whether to wire the
# precision adjustment into live `/predictions/top15` confidence.
@api_router.get("/admin/precision/backtest")
async def admin_precision_backtest(days: int = 30, limit: int = 500, sample: int = 60):
    """Run the precision backtest over the last `days` settled predictions.

    `sample` caps the number of fixtures we fetch team history for via
    API-Football (so the call stays within reasonable quota). Base
    metrics still cover the full `limit` window.
    """
    from precision_backtest import run_precision_backtest
    days = max(1, min(int(days), 180))
    limit = max(10, min(int(limit), 2000))
    sample = max(0, min(int(sample), 200))
    return await run_precision_backtest(db, days=days, limit=limit, adjusted_sample_cap=sample)


@api_router.get("/cron/status")
async def cron_status():
    """Snapshot of background cron jobs (next run, last result)."""
    from cron_jobs import get_status
    return get_status()


@api_router.get("/watchdog/status")
async def watchdog_status():
    """Auto-repair watchdog state: last run + total heal actions."""
    from auto_repair import WATCHDOG_STATE
    return WATCHDOG_STATE


@api_router.get("/history/days")
async def history_days():
    """List dates we have archived predictions for (≤ 3 days)."""
    from daily_archive import list_archive_days
    return {"days": await list_archive_days(db)}


@api_router.get("/history/day")
async def history_day(date: str, day_key: Optional[str] = None):
    """
    Full archive doc for a YYYY-MM-DD date, with each market enriched by its
    graded outcome (True / False / None = pending) when the result is in.

    If no archive exists for the date but we have matches+predictions from
    that day in the DB, we backfill on-demand so the user sees something.

    Iter 108 — when `date` is today / yesterday and finished games haven't
    been graded yet (settle cron hasn't fired since they ended), trigger
    a one-shot inline settlement so the user doesn't have to wait 15 min
    for the next cron tick.
    """
    from daily_archive import get_archive_day, backfill_day_from_predictions
    from datetime import datetime, timezone, timedelta

    # Inline auto-settle: only for today + yesterday (anything older was
    # caught by the nightly full-sweep at 23:00 UTC).  Fired as a
    # background task so the page-load isn't blocked — the user sees
    # whatever's already settled, and on the next refresh the freshly-
    # settled rows appear.
    try:
        today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        yesterday = (datetime.now(timezone.utc) - timedelta(days=1)).strftime("%Y-%m-%d")
        if date in (today, yesterday) and API_FOOTBALL_KEY:
            from accuracy_tracker import update_results_for_finished_matches
            asyncio.create_task(
                update_results_for_finished_matches(
                    db, API_FOOTBALL_KEY,
                    full_backlog=True,
                )
            )
    except Exception as e:
        logger.debug(f"history_day inline-settle skipped: {e}")

    result = await get_archive_day(db, date_iso=date, day_key=day_key)
    if result.get("count", 0) == 0:
        # Try to backfill; 'yesterday' is the common ask
        default_key = day_key or "yesterday"
        backfilled = await backfill_day_from_predictions(db, date_iso=date, day_key=default_key)
        if backfilled.get("stored", 0) > 0:
            result = await get_archive_day(db, date_iso=date, day_key=default_key)
    return result


@api_router.post("/history/backfill")
async def history_backfill(date: Optional[str] = None):
    """Force a backfill of yesterday (or any YYYY-MM-DD) from predictions+matches."""
    from daily_archive import backfill_day_from_predictions, backfill_yesterday
    if date:
        return await backfill_day_from_predictions(db, date_iso=date, day_key="yesterday")
    return await backfill_yesterday(db)

# Mount API router
app.include_router(api_router)

# Iter 145bd — Quantum Ensemble Engine routes (admin toggle,
# comparison, performance dashboard, single-shot run).  Mounted under
# /api so the same auth + admin gates apply.
try:
    from quantum_routes import build_quantum_router
    app.include_router(build_quantum_router(db, _get_current_admin), prefix="/api")
    logger.info("[quantum] routes mounted at /api/admin/engines/* + /api/match/*/compare-engines")
except Exception as _qerr:
    logger.exception("[quantum] failed to mount routes: %s", _qerr)

# Iter 145bi — Quantum accuracy + history routes (public, no admin gate).
try:
    from quantum_accuracy_routes import build_quantum_accuracy_router
    app.include_router(build_quantum_accuracy_router(db), prefix="/api")
    logger.info("[quantum] accuracy/history routes mounted at /api/quantum/*")
except Exception as _qaerr:
    logger.exception("[quantum] failed to mount accuracy routes: %s", _qaerr)

# Iter 145bn — FIFA World Cup 2026 dedicated routes.
try:
    from world_cup_routes import build_world_cup_router
    app.include_router(build_world_cup_router(db, _get_current_admin), prefix="/api")
    logger.info("[wc] World Cup routes mounted at /api/world-cup/*")
except Exception as _wcerr:
    logger.exception("[wc] failed to mount World Cup routes: %s", _wcerr)


# Iter 200 — AI Live Next-Goal Prediction Engine.
try:
    from routes.live_next_goal_routes import build_live_next_goal_router, init_poller
    app.include_router(
        build_live_next_goal_router(db, API_FOOTBALL_KEY, _get_current_admin),
        prefix="/api",
    )
    _live_next_goal_poller = init_poller(db, API_FOOTBALL_KEY)

    @app.on_event("startup")
    async def _start_live_next_goal_poller():
        """Iter 200 — kick the adaptive poller off in the background so
        startup stays under the K8s liveness probe budget."""
        try:
            _live_next_goal_poller.start()
            logger.info("[live-next-goal] adaptive poller scheduled.")
        except Exception as _e:
            logger.warning(f"[live-next-goal] poller start failed: {_e}")

    logger.info("[live-next-goal] routes mounted at /api/live/next-goal/*")
except Exception as _lngerr:
    logger.exception("[live-next-goal] failed to mount routes: %s", _lngerr)


# Iter 202 — Betway Bet Coach (per-leg traffic lights, cashout EV,
# safer-parlay swap suggestion).
try:
    from routes.betway_coach_routes import build_coach_router
    app.include_router(build_coach_router(db, _daily_slip_get_user), prefix="/api")
    logger.info("[coach] Betway coach routes mounted at /api/coach/*")
except Exception as _coacherr:
    logger.exception("[coach] failed to mount routes: %s", _coacherr)


# Iter 204a — Asian Handicap Value Engine.
try:
    from routes.asian_handicap_routes import build_asian_handicap_router
    app.include_router(
        build_asian_handicap_router(db, _daily_slip_get_user),
        prefix="/api",
    )
    logger.info("[asian-handicap] AH value engine mounted at /api/asian-handicap/*")
except Exception as _aherr:
    logger.exception("[asian-handicap] failed to mount routes: %s", _aherr)


# Iter 204b — Goal Timing & Quarter Analysis Engine.
try:
    from routes.goal_timing_routes import build_goal_timing_router
    app.include_router(
        build_goal_timing_router(db, _daily_slip_get_user),
        prefix="/api",
    )
    logger.info("[goal-timing] Goal timing engine mounted at /api/goal-timing/*")
except Exception as _gterr:
    logger.exception("[goal-timing] failed to mount routes: %s", _gterr)


# Iter 233 — Daily picks snapshots + hit/miss performance tracker.
try:
    from routes.picks_snapshot_routes import build_picks_router, PICKS_COL as _PICKS_COL
    app.include_router(build_picks_router(db), prefix="/api")
    logger.info("[picks] daily-picks snapshots mounted at /api/picks/*")

    @app.on_event("startup")
    async def _picks_snapshot_indexes():
        try:
            await db[_PICKS_COL].create_index(
                [("date", -1), ("type", 1), ("list_key", 1)],
                unique=True,
                name="picks_snap_lookup_unique",
            )
        except Exception as ie:
            logger.warning("[picks] index create skipped: %s", ie)

    # Iter 275 — On startup: (1) purge x5 snapshots for date > today
    # so tomorrow's list rebuilds under the new Betway-only filter,
    # and (2) settle the pending outcomes on existing snapshots so
    # the Last 7d panel reflects both hits AND misses.  Fire-and-
    # forget so the app can keep booting even if one of the passes
    # errors out.
    @app.on_event("startup")
    async def _picks_snapshot_backfill():
        import asyncio as _asyncio

        async def _run():
            try:
                from picks_snapshot_settler import (
                    purge_future_x5_snapshots,
                    settle_snapshots_for_date_range,
                )
                purged = await purge_future_x5_snapshots(db)
                logger.info("[picks] x5-purge %s", purged)
                settled = await settle_snapshots_for_date_range(db, lookback_days=90)
                logger.info("[picks] snapshot-backfill %s", settled)
            except Exception as e:
                logger.exception("[picks] startup backfill failed: %s", e)

        _asyncio.create_task(_run())

    # Iter 275e — Wire the Betway league filter to Mongo so it can
    # honour the auto-discovered `betway_league_extensions` collection
    # (populated daily by the `betway-catalog-sync@every-24h` cron).
    # Warm the in-memory cache once on boot so filter checks that
    # happen before the first cron tick already see the extensions.
    @app.on_event("startup")
    async def _betway_filter_attach_and_warm():
        import asyncio as _asyncio
        try:
            import betway_league_filter
            betway_league_filter.attach_db(db)
        except Exception as e:
            logger.warning("[betway-filter] attach failed: %s", e)
            return

        async def _warm():
            try:
                n = await betway_league_filter.refresh_extensions(force=True)
                logger.info("[betway-filter] extensions cache warmed: %d entries", n)
            except Exception as e:
                logger.warning("[betway-filter] cache warm failed: %s", e)

        _asyncio.create_task(_warm())
except Exception as _picks_err:
    logger.exception("[picks] failed to mount routes: %s", _picks_err)


# Iter 234 — Admin user management (list / search / disable / reset / delete).
try:
    from routes.admin_users_routes import build_admin_users_router
    app.include_router(build_admin_users_router(db), prefix="/api")
    logger.info("[admin-users] user management mounted at /api/admin/users/*")
except Exception as _admin_users_err:
    logger.exception("[admin-users] failed to mount routes: %s", _admin_users_err)


# 2026-12-II — Admin-only cross-user Autopilot slip explorer.
try:
    from routes.admin_autopilot_slips_routes import (
        build_admin_autopilot_slips_router,
    )
    app.include_router(build_admin_autopilot_slips_router(db), prefix="/api")
    logger.info(
        "[admin-autopilot-slips] mounted at /api/admin/autopilot/slips"
    )
except Exception as _admin_ap_slips_err:
    logger.exception(
        "[admin-autopilot-slips] failed to mount routes: %s",
        _admin_ap_slips_err,
    )


# 2026-12-V — "Connect Betway" live-view login flow.
try:
    from routes.betway_connect_routes import build_betway_connect_router
    app.include_router(build_betway_connect_router(db), prefix="/api")
    logger.info("[betway-connect] live-view routes mounted at /api/betway/connect/*")
except Exception as _bc_err:
    logger.exception("[betway-connect] failed to mount routes: %s", _bc_err)


# 2026-12-VIII — Local Companion (pairing + CDP tunnel).
try:
    from routes.companion_routes import build_companion_router
    app.include_router(build_companion_router(db), prefix="/api")
    logger.info("[companion] routes mounted at /api/companion/*")
except Exception as _comp_err:
    logger.exception("[companion] failed to mount routes: %s", _comp_err)


# ─────────────────────────────────────────────────────────────────────
# Iter 249 — Adaptive Ensemble Engine (Phase A + B foundations)
#   * Dynamic team Elo (persisted in `team_ratings`)
#   * Per-league adaptive weights (`league_weights`)
#   * 4-model ensemble (rule / poisson / elo / market)
#   * Backtest harness + drift detector + feature store hydrator
#   * Feature-flag gated (system_config.ensemble.engine.enabled)
# ─────────────────────────────────────────────────────────────────────
try:
    from dynamic_ratings import TeamRatingStore
    from league_weights import LeagueWeights
    from ensemble_engine import EnsembleEngine
    from betsapi_feature_collector import FeatureStore
    from ensemble_admin_routes import build_ensemble_admin_router

    _rating_store = TeamRatingStore(db)
    _weight_store = LeagueWeights(db)
    _feature_store = FeatureStore(db)
    _ensemble_engine = EnsembleEngine(db, _rating_store, _weight_store)
    app.include_router(build_ensemble_admin_router(
        db, _ensemble_engine, _rating_store, _weight_store, _feature_store,
        _get_current_admin,
    ))
    logger.info("[ensemble] adaptive engine mounted at /api/admin/ensemble/*")
except Exception as _ens_err:
    logger.exception("[ensemble] failed to mount routes: %s", _ens_err)
    _rating_store = None
    _weight_store = None
    _feature_store = None
    _ensemble_engine = None

# ─────────────────────────────────────────────────────────────────────
# Iter 251 — GOLD Membership routes (20-layer intelligence dossier).
# Admin toggles `is_gold=true` on a user via /api/admin/users/{id}.
# ─────────────────────────────────────────────────────────────────────
try:
    from gold_routes import build_gold_router
    from auth import build_auth_deps as _build_user_dep_for_gold
    _gold_user_dep = _build_user_dep_for_gold(db)
    app.include_router(build_gold_router(db, _gold_user_dep), prefix="/api")
    logger.info("[gold] premium membership routes mounted at /api/gold/*")
except Exception as _gold_err:
    logger.exception("[gold] failed to mount routes: %s", _gold_err)

# Paid memberships (Stripe hosted checkout).  Gating is enforced by the
# middleware only when BILLING_ENABLED=true.
import billing as _billing
app.include_router(_billing.build_billing(db))
_billing.install_access_middleware(app, db)


@app.on_event("startup")
async def _billing_catalog_sync():
    await _billing.sync_catalog_on_startup()


# Iter 110 — WebSocket endpoint for real-time live-match events
# (goal / kickoff / HT / FT / red-card).  No auth required — the feed
# is public match data, equivalent to the polled /api/live/now-playing
# endpoint, just delivered with sub-second latency.
from fastapi import WebSocket, WebSocketDisconnect
from ws_broker import ws_broker as _live_events_broker


@app.websocket("/api/ws/live-events")
async def live_events_socket(websocket: WebSocket):
    """Broadcast feed of live-match events.

    Clients connect, receive a hello envelope, then JSON-encoded events
    until they disconnect.  No client-to-server messages are required;
    sending one is a no-op (we just keep the read loop alive so we
    notice disconnects promptly).
    """
    await _live_events_broker.connect(websocket)
    try:
        await websocket.send_json({
            "type": "hello",
            "subscribers": _live_events_broker.client_count,
            "ts": datetime.now(timezone.utc).isoformat(),
        })
        # Read loop only used to detect disconnects + ignore pings.
        while True:
            await websocket.receive_text()
    except WebSocketDisconnect:
        pass
    except Exception as e:
        logger.debug(f"ws live-events client error: {e}")
    finally:
        await _live_events_broker.disconnect(websocket)


@app.post("/api/admin/ws/test-broadcast")
async def admin_ws_test_broadcast(type: str = "goal"):
    """Smoke-test endpoint for the live-events WebSocket.

    POSTs a synthetic event onto the broker so connected clients can
    verify their reconnection / event-handling logic without waiting
    for a real goal.  Returns delivery count.
    """
    payload = {
        "type": type,
        "fixture_id": -1,
        "home_team": {"id": 0, "name": "Test Home", "logo": ""},
        "away_team": {"id": 0, "name": "Test Away", "logo": ""},
        "league": {"name": "WS Smoke Test", "country": "", "logo": ""},
        "score": {"home": 1, "away": 0},
        "status": "1H",
        "minute": 25,
        "ts": datetime.now(timezone.utc).isoformat(),
        "scorer_team_name": "Test Home",
        "scorer_side": "home",
        "_synthetic": True,
    }
    sent = await _live_events_broker.broadcast(payload)
    return {"delivered": sent, "subscribers": _live_events_broker.client_count}


@app.get("/health", include_in_schema=False)
async def _root_health():
    """Pod liveness/readiness target.  Served at the root (no /api
    prefix, which only ``/api/healthz`` has).  Touches no Mongo, Redis
    or any other slow dependency; answers 200 whenever the process
    is up and the loop can schedule this handler."""
    return {"status": "ok"}


# CORS Middleware
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


@app.middleware("http")
async def _hide_hidden_picks(request, call_next):
    response = await call_next(request)
    path = request.url.path
    if (not path.startswith("/api/") or path.startswith(_HIDDEN_PICKS_SKIP)
            or not (response.headers.get("content-type") or "").startswith("application/json")):
        return response
    body = b"".join([chunk async for chunk in response.body_iterator])
    headers = {k: v for k, v in response.headers.items() if k.lower() != "content-length"}
    if b"nder" in body or b"BTTS" in body or b"btts" in body:
        import json
        import hidden_picks
        await hidden_picks.refresh(db)
        if hidden_picks._state["hidden"]:
            try:
                data = json.loads(body)
                cleaned = (await asyncio.to_thread(hidden_picks.scrub, data)
                           if len(body) > 200_000 else hidden_picks.scrub(data))
                body = json.dumps(cleaned).encode("utf-8")
            except ValueError:
                pass
    from fastapi import Response
    return Response(content=body, status_code=response.status_code, headers=headers,
                    media_type="application/json", background=response.background)


_HIDDEN_PICKS_SKIP = ("/api/betway/history", "/api/betway/parlays", "/api/autopilot/history",
                      "/api/admin/hidden-picks", "/api/auth", "/api/billing")


# Iter 107 — Security headers middleware.
# - X-Content-Type-Options nosniff: block MIME-type sniffing attacks.
# - X-Frame-Options DENY: prevent clickjacking via iframe embedding.
# - Strict-Transport-Security: force HTTPS for 1 year (HSTS preload-ready).
# - Referrer-Policy strict-origin-when-cross-origin: don't leak full URLs
#   to third parties on outbound clicks.
# - Permissions-Policy: lock down browser APIs we never use.
# - X-XSS-Protection 0: deprecated header, but explicit "off" is the
#   modern best-practice (CSP is the real defence).
# We deliberately don't ship a CSP header here because the React SPA
# loads from CDN/Cloudfront and uses inline styles + WebSocket; a too-
# strict CSP would break the app.  Production should set CSP via
# Cloudflare Workers when ready.
@app.middleware("http")
async def _security_headers(request, call_next):
    response = await call_next(request)
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("X-Frame-Options", "DENY")
    response.headers.setdefault(
        "Strict-Transport-Security",
        "max-age=31536000; includeSubDomains",
    )
    response.headers.setdefault(
        "Referrer-Policy", "strict-origin-when-cross-origin"
    )
    response.headers.setdefault(
        "Permissions-Policy",
        "geolocation=(), microphone=(), camera=(), payment=()",
    )
    response.headers.setdefault("X-XSS-Protection", "0")
    return response


if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="0.0.0.0", port=8001)
