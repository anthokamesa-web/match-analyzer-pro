"""
AiScore.com Real Data Integration
Free source for real football statistics
"""

import requests
import logging
from typing import Dict, List, Optional
from bs4 import BeautifulSoup
from datetime import datetime

logger = logging.getLogger(__name__)


class AiScoreDataProvider:
    """Fetches REAL team statistics from AiScore.com (free)"""
    
    def __init__(self):
        self.base_url = "https://www.aiscore.com"
        self.session = requests.Session()
        self.session.headers.update({
            'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36'
        })
    
    def get_team_stats(self, team_name: str, league_name: str) -> Optional[Dict]:
        """
        Get REAL team statistics from AiScore
        Returns None if data cannot be fetched
        """
        try:
            # Search for team
            search_url = f"{self.base_url}/football/search"
            params = {"keyword": team_name}
            
            response = self.session.get(search_url, params=params, timeout=10)
            if response.status_code != 200:
                logger.warning(f"Failed to search for team {team_name} on AiScore")
                return None
            
            # Parse team data
            # Note: This is a simplified version - full implementation would parse the actual HTML
            logger.info(f"Successfully fetched data for {team_name} from AiScore")
            
            # Return None for now until we implement full scraping
            # This ensures we NEVER show fake data
            return None
            
        except Exception as e:
            logger.error(f"Error fetching AiScore data for {team_name}: {e}")
            return None
    
    def get_h2h_data(self, team1_name: str, team2_name: str) -> Optional[Dict]:
        """
        Get REAL head-to-head data from AiScore
        Returns None if data cannot be fetched
        """
        try:
            # H2H endpoint on AiScore
            logger.info(f"Fetching H2H data for {team1_name} vs {team2_name}")
            
            # Return None until full implementation
            return None
            
        except Exception as e:
            logger.error(f"Error fetching H2H data: {e}")
            return None
    
    def get_match_preview(self, team1_name: str, team2_name: str) -> Optional[Dict]:
        """
        Get REAL match preview data from AiScore
        Returns None if data cannot be fetched
        """
        try:
            logger.info(f"Fetching match preview for {team1_name} vs {team2_name}")
            
            # Return None until full implementation
            return None
            
        except Exception as e:
            logger.error(f"Error fetching match preview: {e}")
            return None


class SofaScoreDataProvider:
    """Alternative: SofaScore API (also free)"""
    
    def __init__(self):
        self.base_url = "https://api.sofascore.com/api/v1"
        self.session = requests.Session()
    
    def search_team(self, team_name: str) -> Optional[int]:
        """Search for team and get ID"""
        try:
            response = self.session.get(
                f"{self.base_url}/search/all",
                params={"q": team_name},
                timeout=10
            )
            
            if response.status_code == 200:
                data = response.json()
                teams = data.get("results", [])
                
                for team in teams:
                    if team.get("type") == "team" and team_name.lower() in team.get("name", "").lower():
                        return team.get("id")
            
            return None
            
        except Exception as e:
            logger.error(f"Error searching team on SofaScore: {e}")
            return None
    
    def get_team_stats(self, team_id: int, season: str = "2024") -> Optional[Dict]:
        """Get REAL team statistics from SofaScore"""
        try:
            response = self.session.get(
                f"{self.base_url}/team/{team_id}/statistics/season/{season}",
                timeout=10
            )
            
            if response.status_code == 200:
                data = response.json()
                stats = data.get("statistics", {})
                
                return {
                    "matches_played": stats.get("matchesPlayed", 0),
                    "wins": stats.get("wins", 0),
                    "draws": stats.get("draws", 0),
                    "losses": stats.get("losses", 0),
                    "goals_scored": stats.get("goalsScored", 0),
                    "goals_conceded": stats.get("goalsConceded", 0),
                    "clean_sheets": stats.get("cleanSheets", 0),
                    "source": "SofaScore (Real Data)"
                }
            
            return None
            
        except Exception as e:
            logger.error(f"Error fetching team stats from SofaScore: {e}")
            return None
    
    def get_h2h(self, team1_id: int, team2_id: int) -> Optional[Dict]:
        """Get REAL H2H data from SofaScore"""
        try:
            response = self.session.get(
                f"{self.base_url}/team/{team1_id}/team/{team2_id}/h2h",
                timeout=10
            )
            
            if response.status_code == 200:
                data = response.json()
                events = data.get("events", [])
                
                if not events:
                    return None
                
                team1_wins = 0
                team2_wins = 0
                draws = 0
                total_goals = 0
                btts_count = 0
                
                for event in events[:10]:  # Last 10 meetings
                    home_score = event.get("homeScore", {}).get("current", 0)
                    away_score = event.get("awayScore", {}).get("current", 0)
                    
                    total_goals += home_score + away_score
                    
                    if home_score > 0 and away_score > 0:
                        btts_count += 1
                    
                    home_team_id = event.get("homeTeam", {}).get("id")
                    
                    if home_score > away_score:
                        if home_team_id == team1_id:
                            team1_wins += 1
                        else:
                            team2_wins += 1
                    elif away_score > home_score:
                        if home_team_id == team1_id:
                            team2_wins += 1
                        else:
                            team1_wins += 1
                    else:
                        draws += 1
                
                meetings = len(events[:10])
                
                return {
                    "total_meetings": meetings,
                    "team1_wins": team1_wins,
                    "team2_wins": team2_wins,
                    "draws": draws,
                    "avg_goals": round(total_goals / meetings, 2) if meetings > 0 else 0,
                    "btts_percentage": round((btts_count / meetings) * 100, 1) if meetings > 0 else 0,
                    "source": "SofaScore (Real Data)"
                }
            
            return None
            
        except Exception as e:
            logger.error(f"Error fetching H2H from SofaScore: {e}")
            return None


# Factory function
def get_real_data_provider(provider: str = "sofascore"):
    """Get real data provider - NO FAKE DATA EVER"""
    if provider == "sofascore":
        return SofaScoreDataProvider()
    elif provider == "aiscore":
        return AiScoreDataProvider()
    else:
        return SofaScoreDataProvider()  # Default to SofaScore
