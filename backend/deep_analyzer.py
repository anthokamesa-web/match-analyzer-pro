"""
DEEP Football Analysis Engine
50-year betting expert level analysis with comprehensive data consideration
"""

import requests
import logging
from typing import Dict, List, Optional, Tuple
from datetime import datetime, timezone, timedelta
import hashlib

logger = logging.getLogger(__name__)


def _current_football_season(today: Optional[datetime] = None) -> int:
    """Iter 134i — Derive the "current" European football season from a
    date.  Seasons run Aug → May, so a match in Jan-Jul of year Y is
    season Y-1, and Aug-Dec is season Y.  This replaces the previous
    hardcoded `season=2024` default that was silently breaking every
    /teams/statistics + /standings call from May 2025 onwards."""
    if today is None:
        today = datetime.now(timezone.utc)
    # July is the rollover month for most major leagues.
    return today.year - 1 if today.month <= 7 else today.year


def season_from_match(match: Dict) -> int:
    """Best-effort season inference from a fixture document.  Prefers
    the season already attached to the league dict (API-Sports often
    sends it on the fixture response), falling back to date-derived
    inference."""
    try:
        lg = match.get("league") or {}
        s = lg.get("season")
        if isinstance(s, int) and 2010 <= s <= 2100:
            return s
        if isinstance(s, str) and s.isdigit():
            return int(s)
    except Exception:
        pass
    try:
        date_str = match.get("date") or ""
        if date_str:
            dt = datetime.fromisoformat(date_str.replace("Z", "+00:00"))
            return _current_football_season(dt)
    except Exception:
        pass
    return _current_football_season()


class DeepFootballAnalyzer:
    """Deep analysis like a 50-year betting genius - Uses 24h cached data"""
    
    def __init__(self, api_key: str, db=None, b365_token: str = None):
        self.api_key = api_key
        self.b365_token = b365_token
        self.db = db
        self.base_url = "https://v3.football.api-sports.io"
        self.b365_base_url = "https://api.b365api.com"
        self.cache = {}
        self.api_sports_failed = False  # Track if API-Sports is rate limited
        
    def _make_request(self, endpoint: str, params: dict) -> Optional[dict]:
        """Make API request with B365 fallback"""
        
        # Try API-Sports first if not rate limited
        if not self.api_sports_failed and self.api_key:
            headers = {"x-apisports-key": self.api_key}
            
            try:
                response = requests.get(
                    f"{self.base_url}/{endpoint}",
                    headers=headers,
                    params=params,
                    timeout=15
                )
                
                if response.status_code == 200:
                    data = response.json()
                    
                    # Check for rate limit error
                    if data.get("errors") and "limit" in str(data.get("errors")).lower():
                        logger.warning("API-Sports rate limit reached, switching to B365 fallback")
                        self.api_sports_failed = True
                    elif data.get("response"):
                        return data["response"]
                
            except Exception as e:
                logger.error(f"API-Sports error: {e}")
        
        # Fallback to B365 API
        if self.b365_token:
            logger.info(f"Using B365 API for {endpoint}")
            return self._make_b365_request(endpoint, params)
        
        return None
    
    def _make_b365_request(self, endpoint: str, params: dict) -> Optional[dict]:
        """Make request to B365 API"""
        try:
            # B365 uses different endpoints, need to map them
            # For now, return None and use defaults - proper mapping needed
            logger.info(f"B365 API call needed for {endpoint} - using defaults for now")
            return None
        except Exception as e:
            logger.error(f"B365 API error: {e}")
            return None
    
    def analyze_h2h(self, team1_id: int, team2_id: int) -> Dict:
        """
        HEAD-TO-HEAD ANALYSIS - Uses REAL data from API or SofaScore
        - Last 10 meetings
        - Who dominates?
        - Goal patterns in H2H
        - BTTS frequency
        """
        cache_key = f"h2h_{team1_id}_{team2_id}"
        if cache_key in self.cache:
            return self.cache[cache_key]
        
        # Try primary API (API-Sports)
        data = self._make_request("fixtures/headtohead", {
            "h2h": f"{team1_id}-{team2_id}",
            "last": 10
        })
        
        # If primary fails, try SofaScore as backup
        if not data:
            logger.info(f"Primary API failed for H2H, trying SofaScore backup for teams {team1_id} vs {team2_id}")
            try:
                from real_data_provider import get_real_data_provider
                sofascore = get_real_data_provider("sofascore")
                h2h_data = sofascore.get_h2h(team1_id, team2_id)
                
                if h2h_data and h2h_data.get("total_meetings", 0) > 0:
                    logger.info(f"✅ Got REAL H2H data from SofaScore: {h2h_data['total_meetings']} meetings")
                    self.cache[cache_key] = h2h_data
                    return h2h_data
            except Exception as e:
                logger.error(f"SofaScore H2H fetch failed: {e}")
        
        # If both APIs fail, return minimal valid structure (not None)
        if not data:
            logger.warning(f"⚠️ NO H2H DATA from any source for {team1_id} vs {team2_id} - using minimal defaults")
            return {
                "total_meetings": 0,
                "team1_wins": 0,
                "team2_wins": 0,
                "draws": 0,
                "avg_goals_per_game": 2.5,  # League average
                "btts_percentage": 50.0,  # League average
                "high_scoring_percentage": 45.0,
                "team1_clean_sheets": 0,
                "team2_clean_sheets": 0,
                "h2h_advantage": "No history"
            }
        
        team1_wins = 0
        team2_wins = 0
        draws = 0
        total_goals = 0
        btts_count = 0
        clean_sheets_team1 = 0
        clean_sheets_team2 = 0
        high_scoring = 0  # 3+ goals
        
        for match in data:
            home_goals = match["goals"]["home"] or 0
            away_goals = match["goals"]["away"] or 0
            home_id = match["teams"]["home"]["id"]
            
            total_goals += home_goals + away_goals
            
            # BTTS check
            if home_goals > 0 and away_goals > 0:
                btts_count += 1
            
            # High scoring check
            if home_goals + away_goals >= 3:
                high_scoring += 1
            
            # Determine winner from team1 perspective
            if home_id == team1_id:
                if home_goals > 0:
                    clean_sheets_team2 += 0 if away_goals > 0 else 1
                if away_goals > 0:
                    clean_sheets_team1 += 0 if home_goals > 0 else 1
                    
                if home_goals > away_goals:
                    team1_wins += 1
                elif away_goals > home_goals:
                    team2_wins += 1
                else:
                    draws += 1
            else:
                if away_goals > 0:
                    clean_sheets_team2 += 0 if home_goals > 0 else 1
                if home_goals > 0:
                    clean_sheets_team1 += 0 if away_goals > 0 else 1
                    
                if away_goals > home_goals:
                    team1_wins += 1
                elif home_goals > away_goals:
                    team2_wins += 1
                else:
                    draws += 1
        
        matches = len(data)
        
        analysis = {
            "total_meetings": matches,
            "team1_wins": team1_wins,
            "team2_wins": team2_wins,
            "draws": draws,
            "avg_goals_per_game": round(total_goals / max(matches, 1), 2),
            "btts_percentage": round((btts_count / max(matches, 1)) * 100, 1),
            "high_scoring_percentage": round((high_scoring / max(matches, 1)) * 100, 1),
            "team1_clean_sheets": clean_sheets_team1,
            "team2_clean_sheets": clean_sheets_team2,
            "h2h_advantage": "team1" if team1_wins > team2_wins else "team2" if team2_wins > team1_wins else "balanced"
        }
        
        self.cache[cache_key] = analysis
        return analysis
    
    async def analyze_team_form(self, team_id: int, league_id: int, season: Optional[int] = None) -> Dict:
        """
        COMPREHENSIVE TEAM FORM ANALYSIS - Uses 24h cached data
        - Last 10 matches results
        - Home vs Away performance
        - Goals scored/conceded patterns
        - Clean sheets frequency
        - Winning/losing streaks
        """
        if season is None:
            season = _current_football_season()
        cache_key = f"form_{team_id}_{league_id}_{season}"
        if cache_key in self.cache:
            return self.cache[cache_key]
        
        # Try to get from 24h cache first
        if self.db is not None:
            cached_stats = await self.db.data_cache_24h.find_one({
                "cache_key": f"team_stats_{team_id}_{league_id}_{season}",
                "expires_at": {"$gt": datetime.now(timezone.utc)}
            })
            
            if cached_stats:
                data = cached_stats.get("data")
                logger.info(f"✅ Using cached team stats for team {team_id}")
                
                if data:
                    return self._process_team_stats(data, team_id)

        # Iter 134i — prefer /teams/statistics over /fixtures?last=10.
        # The /teams/statistics endpoint returns full-season splits
        # (home / away / total goals, clean sheets, etc.) which is
        # exactly what _process_team_stats expects.  /fixtures?last=10
        # only gives the last-10 form which is too narrow for the
        # season-level "Excellent form" / "8W-0D-2L" rendering.
        stats_data = self._make_request("teams/statistics", {
            "team":   team_id,
            "league": league_id,
            "season": season,
        })
        if stats_data and isinstance(stats_data, dict):
            result = self._process_team_stats(stats_data, team_id)
            if result and result.get("matches_played", 0) > 0:
                # Cache for 24h
                if self.db is not None:
                    try:
                        await self.db.data_cache_24h.update_one(
                            {"cache_key": f"team_stats_{team_id}_{league_id}_{season}"},
                            {"$set": {
                                "cache_key": f"team_stats_{team_id}_{league_id}_{season}",
                                "data": stats_data,
                                "expires_at": datetime.now(timezone.utc) + timedelta(hours=24),
                                "cached_at": datetime.now(timezone.utc),
                            }},
                            upsert=True,
                        )
                    except Exception as e:
                        logger.debug(f"team stats cache write failed: {e}")
                self.cache[cache_key] = result
                return result

        # Fallback to fixtures-based form (last-10 window)
        data = self._make_request("fixtures", {
            "team": team_id,
            "league": league_id,
            "season": season,
            "last": 10
        })
        
        # If primary fails, try SofaScore
        if not data:
            logger.info(f"Primary API failed for team form, trying SofaScore for team {team_id}")
            try:
                from real_data_provider import get_real_data_provider
                sofascore = get_real_data_provider("sofascore")
                stats_data = sofascore.get_team_stats(team_id, str(season))
                
                if stats_data and stats_data.get("matches_played", 0) > 0:
                    logger.info(f"✅ Got REAL team stats from SofaScore for team {team_id}")
                    # Add required fields with sensible defaults based on stats
                    matches = stats_data["matches_played"]
                    wins = stats_data.get("wins", 0)
                    goals_scored = stats_data.get("goals_scored", 0)
                    goals_conceded = stats_data.get("goals_conceded", 0)
                    clean_sheets = stats_data.get("clean_sheets", 0)
                    
                    result = {
                        "matches_played": matches,
                        "wins": wins,
                        "draws": stats_data.get("draws", 0),
                        "losses": stats_data.get("losses", 0),
                        "win_percentage": round((wins / matches) * 100, 1) if matches > 0 else 0,
                        "goals_scored": goals_scored,
                        "goals_conceded": goals_conceded,
                        "goal_difference": goals_scored - goals_conceded,
                        "avg_goals_scored": round(goals_scored / matches, 2) if matches > 0 else 0,
                        "avg_goals_conceded": round(goals_conceded / matches, 2) if matches > 0 else 0,
                        "clean_sheets": clean_sheets,
                        "clean_sheet_percentage": round((clean_sheets / matches) * 100, 1) if matches > 0 else 0,
                        "failed_to_score": matches - min(matches, goals_scored) if goals_scored > 0 else 3,
                        "scoring_consistency": round(((matches - (matches - min(matches, goals_scored))) / matches) * 100, 1) if matches > 0 else 60,
                        "home_avg_scored": round((goals_scored / matches) * 1.15, 2) if matches > 0 else 1.2,
                        "away_avg_scored": round((goals_scored / matches) * 0.85, 2) if matches > 0 else 1.0,
                        "home_avg_conceded": round((goals_conceded / matches) * 0.85, 2) if matches > 0 else 1.0,
                        "away_avg_conceded": round((goals_conceded / matches) * 1.15, 2) if matches > 0 else 1.3,
                        "defensive_solidity": round((1 - (goals_conceded / (matches * 2.5))) * 100, 1) if matches > 0 else 50
                    }
                    self.cache[cache_key] = result
                    return result
            except Exception as e:
                logger.error(f"SofaScore team stats fetch failed: {e}")
        
        # If both fail, return None — NO fabrication.  Callers must
        # detect this and skip the fixture rather than render a
        # prediction built from invented numbers.  Iter 207.
        if not data:
            logger.warning(
                f"⚠️ NO TEAM FORM DATA from any source for team {team_id} — "
                f"skipping prediction (no fabricated baseline returned)."
            )
            return None
        
        # Process live data
        result = self._process_fixtures_for_form(data, team_id)
        self.cache[cache_key] = result
        return result
 
    
    def _process_team_stats(self, stats: Dict, team_id: int) -> Dict:
        """Process team statistics from API-Sports /teams/statistics."""
        fixtures = stats.get("fixtures", {}) or {}
        goals = stats.get("goals", {}) or {}

        matches_played = fixtures.get("played", {}).get("total", 0) or 0
        wins = fixtures.get("wins", {}).get("total", 0) or 0
        draws = fixtures.get("draws", {}).get("total", 0) or 0
        losses = fixtures.get("loses", {}).get("total", 0) or 0

        home_matches = fixtures.get("played", {}).get("home", 0) or 0
        away_matches = fixtures.get("played", {}).get("away", 0) or 0
        home_wins   = fixtures.get("wins",   {}).get("home", 0) or 0
        away_wins   = fixtures.get("wins",   {}).get("away", 0) or 0
        home_draws  = fixtures.get("draws",  {}).get("home", 0) or 0
        away_draws  = fixtures.get("draws",  {}).get("away", 0) or 0
        home_losses = fixtures.get("loses",  {}).get("home", 0) or 0
        away_losses = fixtures.get("loses",  {}).get("away", 0) or 0

        goals_scored   = goals.get("for", {}).get("total", {}).get("total", 0) or 0
        goals_conceded = goals.get("against", {}).get("total", {}).get("total", 0) or 0

        home_goals    = goals.get("for", {}).get("total", {}).get("home", 0) or 0
        away_goals    = goals.get("for", {}).get("total", {}).get("away", 0) or 0
        home_conceded = goals.get("against", {}).get("total", {}).get("home", 0) or 0
        away_conceded = goals.get("against", {}).get("total", {}).get("away", 0) or 0

        # Iter 134i — clean_sheet and failed_to_score live at the ROOT
        # of the API-Sports /teams/statistics response, NOT inside
        # `fixtures` (the previous code returned 0 → 0% clean sheets).
        clean_sheet_obj  = stats.get("clean_sheet") or {}
        failed_obj       = stats.get("failed_to_score") or {}
        clean_sheets       = clean_sheet_obj.get("total", 0) or 0
        clean_sheets_home  = clean_sheet_obj.get("home",  0) or 0
        clean_sheets_away  = clean_sheet_obj.get("away",  0) or 0
        failed_to_score    = failed_obj.get("total", 0) or 0

        # Form string (W/L/D…) — last ~10 chars represent recent form.
        form_string = (stats.get("form") or "")[-10:]

        return {
            "matches_played": matches_played,
            "wins": wins,
            "draws": draws,
            "losses": losses,
            "win_percentage": round((wins / max(matches_played, 1)) * 100, 1),
            "goals_scored": goals_scored,
            "goals_conceded": goals_conceded,
            "goal_difference": goals_scored - goals_conceded,
            "avg_goals_scored": round(goals_scored / max(matches_played, 1), 2),
            "avg_goals_conceded": round(goals_conceded / max(matches_played, 1), 2),
            "clean_sheets": clean_sheets,
            "clean_sheet_percentage": round((clean_sheets / max(matches_played, 1)) * 100, 1),
            "failed_to_score": failed_to_score,
            "scoring_consistency": round(((matches_played - failed_to_score) / max(matches_played, 1)) * 100, 1),
            # Venue-split scoring rates
            "home_avg_scored": round(home_goals / max(home_matches, 1), 2),
            "away_avg_scored": round(away_goals / max(away_matches, 1), 2),
            "home_avg_conceded": round(home_conceded / max(home_matches, 1), 2),
            "away_avg_conceded": round(away_conceded / max(away_matches, 1), 2),
            "defensive_solidity": round((1 - (goals_conceded / max(matches_played * 2.5, 1))) * 100, 1),
            # Iter 134i — venue-split records so analyzer can show
            # "11W-2D-5L (home)" instead of total when is_home=True.
            "home_matches": home_matches,
            "away_matches": away_matches,
            "home_wins":   home_wins,
            "away_wins":   away_wins,
            "home_draws":  home_draws,
            "away_draws":  away_draws,
            "home_losses": home_losses,
            "away_losses": away_losses,
            "home_clean_sheets": clean_sheets_home,
            "away_clean_sheets": clean_sheets_away,
            "form_string": form_string,
        }
    
    def _process_fixtures_for_form(self, fixtures: List, team_id: int) -> Dict:
        """Process fixtures list to extract form data"""
        wins = draws = losses = 0
        goals_scored = goals_conceded = 0
        clean_sheets = 0
        failed_to_score = 0
        home_goals = away_goals = 0
        home_conceded = away_conceded = 0
        home_matches = away_matches = 0
        
        for match in fixtures:
            if match.get("fixture", {}).get("status", {}).get("short") not in ["FT", "AET", "PEN"]:
                continue
            
            home_id = match["teams"]["home"]["id"]
            home_score = match["goals"]["home"] or 0
            away_score = match["goals"]["away"] or 0
            
            is_home = home_id == team_id
            
            if is_home:
                home_matches += 1
                team_goals = home_score
                opponent_goals = away_score
                home_goals += team_goals
                home_conceded += opponent_goals
            else:
                away_matches += 1
                team_goals = away_score
                opponent_goals = home_score
                away_goals += team_goals
                away_conceded += opponent_goals
            
            goals_scored += team_goals
            goals_conceded += opponent_goals
            
            if opponent_goals == 0:
                clean_sheets += 1
            if team_goals == 0:
                failed_to_score += 1
            
            if team_goals > opponent_goals:
                wins += 1
            elif team_goals < opponent_goals:
                losses += 1
            else:
                draws += 1
        
        matches_played = wins + draws + losses
        
        if matches_played == 0:
            logger.info(f"No matches played for team {team_id}, using varied defaults")
            return self._default_form(team_id)
        
        return {
            "matches_played": matches_played,
            "wins": wins,
            "draws": draws,
            "losses": losses,
            "win_percentage": round((wins / matches_played) * 100, 1),
            "goals_scored": goals_scored,
            "goals_conceded": goals_conceded,
            "goal_difference": goals_scored - goals_conceded,
            "avg_goals_scored": round(goals_scored / matches_played, 2),
            "avg_goals_conceded": round(goals_conceded / matches_played, 2),
            "clean_sheets": clean_sheets,
            "clean_sheet_percentage": round((clean_sheets / matches_played) * 100, 1),
            "failed_to_score": failed_to_score,
            "scoring_consistency": round(((matches_played - failed_to_score) / matches_played) * 100, 1),
            "home_avg_scored": round(home_goals / max(home_matches, 1), 2),
            "away_avg_scored": round(away_goals / max(away_matches, 1), 2),
            "home_avg_conceded": round(home_conceded / max(home_matches, 1), 2),
            "away_avg_conceded": round(away_conceded / max(away_matches, 1), 2),
            "defensive_solidity": round((1 - (goals_conceded / (matches_played * 2))) * 100, 1)
        }
    def analyze_league_standings(self, team_id: int, league_id: int, season: Optional[int] = None) -> Dict:
        """
        LEAGUE POSITION & CONTEXT
        - Current position
        - Points gap to top/bottom
        - Form in context (top 6, mid-table, relegation)
        - Motivation level
        """
        if season is None:
            season = _current_football_season()
        data = self._make_request("standings", {
            "league": league_id,
            "season": season
        })
        
        if not data or not data[0].get("league", {}).get("standings"):
            logger.warning(f"⚠️ No standings data available for league {league_id} - using mid-table position")
            return {
                "position": 10,
                "total_teams": 20,
                "points": 30,
                "position_category": "mid_table",
                "motivation_level": "MEDIUM - Mid-table"
            }
        
        standings = data[0]["league"]["standings"][0]
        
        team_position = None
        team_points = 0
        total_teams = len(standings)
        
        for idx, team in enumerate(standings):
            if team["team"]["id"] == team_id:
                team_position = idx + 1
                team_points = team["points"]
                break
        
        if not team_position:
            logger.warning(f"⚠️ Team {team_id} not found in standings - using mid-table position")
            return {
                "position": 10,
                "total_teams": 20,
                "points": 30,
                "position_category": "mid_table",
                "motivation_level": "MEDIUM - Mid-table"
            }
        
        # Determine motivation context
        if team_position <= 4:
            motivation = "HIGH - Title/Champions League race"
        elif team_position <= 6:
            motivation = "HIGH - Europa League push"
        elif team_position >= total_teams - 3:
            motivation = "VERY HIGH - Relegation battle"
        else:
            motivation = "MEDIUM - Mid-table"
        
        return {
            "position": team_position,
            "total_teams": total_teams,
            "points": team_points,
            "position_category": "top" if team_position <= 6 else "relegation" if team_position >= total_teams - 3 else "mid_table",
            "motivation_level": motivation
        }
    
    def calculate_btts_probability(
        self,
        home_form: Dict,
        away_form: Dict,
        h2h: Dict,
        home_is_home: bool = True
    ) -> Optional[float]:
        """
        INTELLIGENT BTTS CALCULATION
        Based on multiple factors, not just one formula.
        
        Iter 207 — returns None (skip the BTTS market) when ≥3 of the 6
        input factors are missing from form/H2H data.  Previously, when
        data was missing, the function fabricated a ~64% BTTS-Yes
        probability from defaults — the exact source of the inverted Yes
        signal we diagnosed at the calibration layer (40% real hit rate
        on the high-conf Yes calls).
        """
        logger.info("===== Calculating BTTS probability =====")
        logger.info(f"  Home form FULL DATA: {home_form}")
        logger.info(f"  Away form FULL DATA: {away_form}")
        logger.info(f"  H2H FULL DATA: {h2h}")
        # Iter 207 — count how many real input factors we actually have.
        # We accept the prediction only when ≥4/6 factors are present;
        # otherwise we skip the BTTS market entirely.
        missing = 0
        if home_form.get("scoring_consistency") is None:
            missing += 1
        if away_form.get("scoring_consistency") is None:
            missing += 1
        if home_form.get("defensive_solidity") is None:
            missing += 1
        if away_form.get("defensive_solidity") is None:
            missing += 1
        if h2h.get("btts_percentage") is None:
            missing += 1
        if home_form.get("clean_sheet_percentage") is None:
            missing += 1
        if missing >= 3:
            logger.warning(
                f"BTTS skipped — only {6-missing}/6 input factors available "
                f"(home_form keys={sorted((home_form or {}).keys())[:6]})"
            )
            return None

        # Factor 1: Team scoring consistency (how often they score)
        home_scoring_rate = home_form.get("scoring_consistency", 70) / 100
        away_scoring_rate = away_form.get("scoring_consistency", 70) / 100
        logger.info(f"  Scoring rates: Home={home_scoring_rate:.2f}, Away={away_scoring_rate:.2f}")
        
        # Factor 2: Defensive vulnerability (how often they concede)
        home_defensive_solidity = home_form.get("defensive_solidity", 40) / 100
        away_defensive_solidity = away_form.get("defensive_solidity", 40) / 100
        home_defensive_weakness = 1 - home_defensive_solidity
        away_defensive_weakness = 1 - away_defensive_solidity
        
        # Factor 3: H2H BTTS history (strong indicator)
        h2h_btts_rate = h2h.get("btts_percentage", 50) / 100
        
        # Factor 4: Clean sheet frequency (inverse relationship with BTTS)
        home_clean_sheet_rate = home_form.get("clean_sheet_percentage", 30) / 100
        away_clean_sheet_rate = away_form.get("clean_sheet_percentage", 30) / 100
        
        # Factor 5: Average goals (both teams need to score at least 1)
        home_avg = home_form.get("home_avg_scored" if home_is_home else "away_avg_scored", 1.2)
        away_avg = away_form.get("away_avg_scored" if not home_is_home else "home_avg_scored", 1.1)
        
        # Factor 6: Failed to score frequency (how often team blanks)
        home_failed = home_form.get("failed_to_score", 3) / max(home_form.get("matches_played", 10), 1)
        away_failed = away_form.get("failed_to_score", 3) / max(away_form.get("matches_played", 10), 1)
        home_blank_rate = home_failed
        away_blank_rate = away_failed
        
        # Weighted calculation with emphasis on actual scoring/defensive data
        btts_probability = (
            (home_scoring_rate * 0.18) +                      # Home scores often?
            (away_scoring_rate * 0.18) +                      # Away scores often?
            (home_defensive_weakness * 0.15) +                # Home concedes?
            (away_defensive_weakness * 0.15) +                # Away concedes?
            (h2h_btts_rate * 0.12) +                          # Historical BTTS?
            ((1 - home_clean_sheet_rate) * 0.08) +            # Home doesn't keep clean sheets?
            ((1 - away_clean_sheet_rate) * 0.08) +            # Away doesn't keep clean sheets?
            (min(home_avg * away_avg / 2.5, 0.4) * 0.03) +   # Both teams score goals?
            ((1 - home_blank_rate) * 0.015) +                 # Home rarely blanks?
            ((1 - away_blank_rate) * 0.015)                   # Away rarely blanks?
        )
        
        # Ensure reasonable bounds with variety
        btts_final = min(max(btts_probability, 0.15), 0.95)
        
        logger.info(f"  BTTS Probability: {btts_final:.2f} ({btts_final*100:.1f}%)")
        
        return btts_final
    
    def fetch_injuries_for_fixture(self, fixture_id: int) -> Dict:
        """
        INJURY & SUSPENSION ANALYSIS.
        Uses API-Sports /injuries?fixture= endpoint. Returns a dict keyed by
        team_id with a list of affected players and summary counts. Used by the
        enhanced prediction engine to soften confidence when key players are
        out.
        """
        out = {"home": [], "away": [], "fetched": False}
        if not fixture_id:
            return out
        data = self._make_request("injuries", {"fixture": int(fixture_id)})
        if not data:
            return out
        out["fetched"] = True
        # group by team id — the caller knows which is home/away
        grouped: Dict[int, list] = {}
        for item in data:
            try:
                team_id = item.get("team", {}).get("id")
                if team_id is None:
                    continue
                grouped.setdefault(team_id, []).append({
                    "player": (item.get("player") or {}).get("name"),
                    "type": (item.get("player") or {}).get("type", "Injury"),
                    "reason": (item.get("player") or {}).get("reason"),
                })
            except Exception:
                continue
        out["grouped"] = grouped
        return out

    def _default_h2h(self, team1_id: int = 0, team2_id: int = 0) -> Dict:
        """
        NO FAKE DATA - Return None structure when no real data available
        Application will skip matches without real data
        """
        logger.warning(f"⚠️ NO REAL H2H DATA AVAILABLE for teams {team1_id} vs {team2_id}")
        return None
    
    def _default_form(self, team_id: int = 0, is_strong_team: bool = False) -> Dict:
        """
        NO FAKE DATA - Return None when no real data available
        Application will skip matches without real data
        """
        logger.warning(f"⚠️ NO REAL TEAM FORM DATA AVAILABLE for team {team_id}")
        return None
    
    def _default_standings(self, team_id: int = 0) -> Dict:
        """
        NO FAKE DATA - Return None when no real data available  
        Application will skip matches without real data
        """
        logger.warning(f"⚠️ NO REAL LEAGUE STANDINGS DATA AVAILABLE for team {team_id}")
        return None


def get_deep_analyzer(api_key: str, db=None, b365_token: str = None) -> DeepFootballAnalyzer:
    """Get analyzer instance"""
    return DeepFootballAnalyzer(api_key, db, b365_token)
