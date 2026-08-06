"""
Big Leagues Data Collector
Fetches and caches data for major European leagues and competitions
Data is stored for 7 days and used exclusively for premium predictions
"""

import requests
import logging
from datetime import datetime, timezone, timedelta
from typing import Dict, List, Optional
import json
import os

logger = logging.getLogger(__name__)

# Major leagues that users care most about
BIG_LEAGUES = {
    "UEFA Champions League": {"id": 2, "name": "UEFA Champions League", "country": "World"},
    "Premier League": {"id": 39, "name": "Premier League", "country": "England"},
    "La Liga": {"id": 140, "name": "La Liga", "country": "Spain"},
    "Serie A": {"id": 135, "name": "Serie A", "country": "Italy"},
    "Bundesliga": {"id": 78, "name": "Bundesliga", "country": "Germany"},
    "Ligue 1": {"id": 61, "name": "Ligue 1", "country": "France"},
    "UEFA Europa League": {"id": 3, "name": "UEFA Europa League", "country": "World"}
}


class BigLeaguesDataCollector:
    """Collects and stores data for major leagues only"""
    
    def __init__(self, db, api_key: str):
        self.db = db
        self.api_key = api_key
        self.base_url = "https://v3.football.api-sports.io"
        # Auto-detect current season based on month
        current_year = datetime.now().year
        current_month = datetime.now().month
        # Football season: Aug-May is current year, June-July is next year
        if current_month >= 8:
            self.season = current_year
        else:
            self.season = current_year - 1
    
    def _make_api_request(self, endpoint: str, params: dict = None) -> Optional[dict]:
        """Make API request to API-Sports"""
        if not self.api_key:
            return None
        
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
                if data.get("response"):
                    return data["response"]
                elif data.get("errors"):
                    logger.error(f"API Error: {data['errors']}")
            
            return None
        except Exception as e:
            logger.error(f"API request failed: {e}")
            return None
    
    async def collect_week_data(self) -> Dict:
        """
        Collect 7 days of fixtures and statistics for big leagues
        This is the main function to call before deployment
        """
        logger.info("=" * 80)
        logger.info("🏆 COLLECTING BIG LEAGUES DATA FOR 7 DAYS")
        logger.info("=" * 80)
        
        stats = {
            "total_fixtures": 0,
            "total_teams": 0,
            "total_h2h": 0,
            "total_team_stats": 0,
            "leagues_processed": [],
            "start_time": datetime.now(timezone.utc).isoformat()
        }
        
        # Get fixtures for next 7 days
        fixtures_collected = 0
        teams_to_fetch = set()
        h2h_pairs = []
        
        for i in range(7):
            date = (datetime.now(timezone.utc) + timedelta(days=i)).strftime("%Y-%m-%d")
            logger.info(f"\n📅 Fetching fixtures for {date}")
            
            for league_name, league_info in BIG_LEAGUES.items():
                league_id = league_info["id"]
                
                # Fetch fixtures for this league on this date
                # Use "next" parameter instead of date to get upcoming fixtures
                fixtures = self._make_api_request("fixtures", {
                    "league": league_id,
                    "next": 10  # Get next 10 fixtures for this league
                })
                
                if fixtures:
                    logger.info(f"  ✅ {league_name}: {len(fixtures)} fixtures")
                    
                    for fixture in fixtures:
                        # Store fixture
                        fixture_data = {
                            "fixture_id": fixture["fixture"]["id"],
                            "league_id": league_id,
                            "league_name": league_name,
                            "date": fixture["fixture"]["date"],
                            "home_team": {
                                "id": fixture["teams"]["home"]["id"],
                                "name": fixture["teams"]["home"]["name"],
                                "logo": fixture["teams"]["home"]["logo"]
                            },
                            "away_team": {
                                "id": fixture["teams"]["away"]["id"],
                                "name": fixture["teams"]["away"]["name"],
                                "logo": fixture["teams"]["away"]["logo"]
                            },
                            "venue": fixture["fixture"]["venue"]["name"],
                            "cached_at": datetime.now(timezone.utc).isoformat(),
                            "expires_at": datetime.now(timezone.utc) + timedelta(days=7),
                            "data_source": "API-Sports (Big Leagues Premium)"
                        }
                        
                        # Store in big_leagues_fixtures collection
                        await self.db.big_leagues_fixtures.update_one(
                            {"fixture_id": fixture["fixture"]["id"]},
                            {"$set": fixture_data},
                            upsert=True
                        )
                        
                        fixtures_collected += 1
                        
                        # Track teams for stats collection
                        teams_to_fetch.add((fixture["teams"]["home"]["id"], league_id))
                        teams_to_fetch.add((fixture["teams"]["away"]["id"], league_id))
                        
                        # Track H2H pairs
                        h2h_pairs.append((
                            fixture["teams"]["home"]["id"],
                            fixture["teams"]["away"]["id"]
                        ))
                    
                    if league_name not in stats["leagues_processed"]:
                        stats["leagues_processed"].append(league_name)
        
        stats["total_fixtures"] = fixtures_collected
        logger.info(f"\n✅ Collected {fixtures_collected} fixtures from {len(stats['leagues_processed'])} leagues")
        
        # Now collect team statistics for all teams
        logger.info(f"\n📊 Collecting team statistics for {len(teams_to_fetch)} teams...")
        stats_collected = 0
        
        for team_id, league_id in list(teams_to_fetch):
            team_stats = self._make_api_request("teams/statistics", {
                "team": team_id,
                "league": league_id,
                "season": self.season
            })
            
            if team_stats and len(team_stats) > 0:
                stats_data = team_stats[0]
                
                # Store team statistics
                cache_data = {
                    "team_id": team_id,
                    "league_id": league_id,
                    "season": self.season,
                    "statistics": stats_data,
                    "cached_at": datetime.now(timezone.utc).isoformat(),
                    "expires_at": datetime.now(timezone.utc) + timedelta(days=7),
                    "data_source": "API-Sports (Big Leagues Premium)"
                }
                
                await self.db.big_leagues_team_stats.update_one(
                    {"team_id": team_id, "league_id": league_id, "season": self.season},
                    {"$set": cache_data},
                    upsert=True
                )
                
                stats_collected += 1
                
                if stats_collected % 10 == 0:
                    logger.info(f"  Progress: {stats_collected}/{len(teams_to_fetch)} team stats collected")
        
        stats["total_teams"] = len(teams_to_fetch)
        stats["total_team_stats"] = stats_collected
        logger.info(f"✅ Collected statistics for {stats_collected} teams")
        
        # Collect H2H data (limit to avoid too many requests)
        logger.info(f"\n🔄 Collecting H2H data for {min(len(h2h_pairs), 50)} match pairs...")
        h2h_collected = 0
        
        for home_id, away_id in h2h_pairs[:50]:  # Limit to 50 to save API calls
            h2h_data = self._make_api_request("fixtures/headtohead", {
                "h2h": f"{home_id}-{away_id}",
                "last": 10
            })
            
            if h2h_data:
                # Store H2H data
                cache_data = {
                    "team1_id": home_id,
                    "team2_id": away_id,
                    "h2h_matches": h2h_data,
                    "cached_at": datetime.now(timezone.utc).isoformat(),
                    "expires_at": datetime.now(timezone.utc) + timedelta(days=7),
                    "data_source": "API-Sports (Big Leagues Premium)"
                }
                
                await self.db.big_leagues_h2h.update_one(
                    {"team1_id": home_id, "team2_id": away_id},
                    {"$set": cache_data},
                    upsert=True
                )
                
                h2h_collected += 1
        
        stats["total_h2h"] = h2h_collected
        logger.info(f"✅ Collected {h2h_collected} H2H records")
        
        # Store collection summary
        stats["end_time"] = datetime.now(timezone.utc).isoformat()
        stats["status"] = "completed"
        
        await self.db.big_leagues_metadata.update_one(
            {"collection_type": "weekly_data"},
            {"$set": stats},
            upsert=True
        )
        
        logger.info("\n" + "=" * 80)
        logger.info("🎉 BIG LEAGUES DATA COLLECTION COMPLETE!")
        logger.info("=" * 80)
        logger.info(f"Summary:")
        logger.info(f"  - Fixtures: {stats['total_fixtures']}")
        logger.info(f"  - Teams: {stats['total_teams']}")
        logger.info(f"  - Team Stats: {stats['total_team_stats']}")
        logger.info(f"  - H2H Records: {stats['total_h2h']}")
        logger.info(f"  - Leagues: {', '.join(stats['leagues_processed'])}")
        logger.info("=" * 80)
        
        return stats
    
    async def get_cached_fixture(self, fixture_id: int) -> Optional[Dict]:
        """Get cached fixture from big leagues collection"""
        fixture = await self.db.big_leagues_fixtures.find_one({
            "fixture_id": fixture_id,
            "expires_at": {"$gt": datetime.now(timezone.utc)}
        }, {"_id": 0})
        
        return fixture
    
    async def get_cached_team_stats(self, team_id: int, league_id: int) -> Optional[Dict]:
        """Get cached team statistics"""
        stats = await self.db.big_leagues_team_stats.find_one({
            "team_id": team_id,
            "league_id": league_id,
            "expires_at": {"$gt": datetime.now(timezone.utc)}
        }, {"_id": 0})
        
        return stats
    
    async def get_cached_h2h(self, team1_id: int, team2_id: int) -> Optional[Dict]:
        """Get cached H2H data"""
        h2h = await self.db.big_leagues_h2h.find_one({
            "team1_id": team1_id,
            "team2_id": team2_id,
            "expires_at": {"$gt": datetime.now(timezone.utc)}
        }, {"_id": 0})
        
        return h2h
    
    async def get_all_big_league_fixtures(self, days_ahead: int = 7) -> List[Dict]:
        """Get all big league fixtures for next N days"""
        end_date = datetime.now(timezone.utc) + timedelta(days=days_ahead)
        
        fixtures = await self.db.big_leagues_fixtures.find({
            "expires_at": {"$gt": datetime.now(timezone.utc)},
            "date": {"$lte": end_date.isoformat()}
        }, {"_id": 0}).sort("date", 1).to_list(1000)
        
        return fixtures
    
    async def get_collection_status(self) -> Dict:
        """Get status of big leagues data collection"""
        metadata = await self.db.big_leagues_metadata.find_one(
            {"collection_type": "weekly_data"},
            {"_id": 0}
        )
        
        if not metadata:
            return {
                "status": "not_collected",
                "message": "No data collected yet. Run collection first."
            }
        
        # Check if data is expired
        if metadata.get("end_time"):
            end_time = datetime.fromisoformat(metadata["end_time"])
            if datetime.now(timezone.utc) > end_time + timedelta(days=7):
                return {
                    "status": "expired",
                    "message": "Data is older than 7 days. Need to re-collect.",
                    "last_collected": metadata.get("end_time")
                }
        
        return {
            "status": "active",
            "data": metadata
        }


def get_big_leagues_collector(db, api_key: str) -> BigLeaguesDataCollector:
    """Get big leagues collector instance"""
    return BigLeaguesDataCollector(db, api_key)
