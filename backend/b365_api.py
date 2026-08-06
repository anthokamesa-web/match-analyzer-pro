"""
B365 API Integration - Real Football Statistics
Fetches actual team data, statistics, and odds from BetsAPI (B365)
"""

import requests
import logging
from typing import Dict, List, Optional
from datetime import datetime, timezone

logger = logging.getLogger(__name__)


class B365APIClient:
    """Client for B365/BetsAPI - Real football statistics"""
    
    def __init__(self, api_token: str):
        self.api_token = api_token
        self.base_url = "https://api.b365api.com"
        self.cache = {}
        
    def _make_request(self, endpoint: str, params: dict = None) -> Optional[dict]:
        """Make API request to B365"""
        if params is None:
            params = {}
        
        params['token'] = self.api_token
        
        try:
            url = f"{self.base_url}/{endpoint}"
            response = requests.get(url, params=params, timeout=15)
            
            if response.status_code == 200:
                data = response.json()
                if data.get('success') == 1:
                    return data
                else:
                    logger.debug(f"B365 API error: {data.get('error', 'Unknown')}")
                    return None
            else:
                logger.debug(f"B365 API request failed: {response.status_code}")
                return None
                
        except Exception as e:
            logger.error(f"B365 API request exception: {e}")
            return None
    
    def get_upcoming_events(self, sport_id: str = "1", days: int = 1) -> Optional[List]:
        """Get upcoming events for football"""
        data = self._make_request(f"v3/events/upcoming", {
            "sport_id": sport_id,
            "day": days,
            "page": 1
        })
        
        if data and data.get('results'):
            return data['results']
        
        return []
    
    def find_event_by_teams(self, home_team: str, away_team: str) -> Optional[Dict]:
        """Find event by team names from upcoming events"""
        events = self.get_upcoming_events(days=2)
        
        if not events:
            return None
        
        # Normalize team names for matching
        home_normalized = home_team.lower().replace('-', ' ').replace('_', ' ')
        away_normalized = away_team.lower().replace('-', ' ').replace('_', ' ')
        
        for event in events:
            event_home = event.get('home', {}).get('name', '').lower()
            event_away = event.get('away', {}).get('name', '').lower()
            
            # Check for match (allowing partial matches)
            if (home_normalized in event_home or event_home in home_normalized) and \
               (away_normalized in event_away or event_away in event_away):
                return event
        
        return None
    
    def get_team_stats_from_event_history(self, team_name: str, events: List) -> Optional[Dict]:
        """Calculate team stats from event history"""
        wins = 0
        draws = 0
        losses = 0
        goals_for = 0
        goals_against = 0
        matches = 0
        
        team_normalized = team_name.lower()
        
        for event in events[:10]:  # Last 10 matches
            if event.get('time_status') != '3':  # Only finished matches
                continue
            
            home_name = event.get('home', {}).get('name', '').lower()
            away_name = event.get('away', {}).get('name', '').lower()
            
            is_home = team_normalized in home_name or home_name in team_normalized
            is_away = team_normalized in away_name or away_name in team_normalized
            
            if not (is_home or is_away):
                continue
            
            ss = event.get('ss', '')
            if '-' not in ss:
                continue
            
            try:
                scores = ss.split('-')
                home_score = int(scores[0])
                away_score = int(scores[1])
                
                matches += 1
                
                if is_home:
                    goals_for += home_score
                    goals_against += away_score
                    if home_score > away_score:
                        wins += 1
                    elif home_score == away_score:
                        draws += 1
                    else:
                        losses += 1
                else:
                    goals_for += away_score
                    goals_against += home_score
                    if away_score > home_score:
                        wins += 1
                    elif away_score == home_score:
                        draws += 1
                    else:
                        losses += 1
            except (ValueError, IndexError):
                continue
        
        if matches == 0:
            return None
        
        return {
            "team_name": team_name,
            "matches_played": matches,
            "wins": wins,
            "draws": draws,
            "losses": losses,
            "goals_for": goals_for,
            "goals_against": goals_against,
            "goal_difference": goals_for - goals_against,
            "avg_goals_for": round(goals_for / matches, 2),
            "avg_goals_against": round(goals_against / matches, 2),
            "win_rate": round(wins / matches, 3),
            "form_score": (wins * 3 + draws) / (matches * 3)
        }


# Global instance
b365_client = None


def get_b365_client(api_token: str) -> B365APIClient:
    """Get or create B365 API client"""
    global b365_client
    if b365_client is None:
        b365_client = B365APIClient(api_token)
    return b365_client
