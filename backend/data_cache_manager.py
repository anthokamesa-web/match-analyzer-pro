"""
Data Cache Manager - Downloads and caches football data for 24 hours
Prevents excessive API requests by pre-fetching all required data
"""

import requests
import logging
from datetime import datetime, timezone, timedelta
from typing import Dict, List, Optional
import asyncio

logger = logging.getLogger(__name__)


class DataCacheManager:
    """Manages 24-hour data cache for predictions"""
    
    def __init__(self, db, api_key: str):
        self.db = db
        self.api_key = api_key
        self.base_url = "https://v3.football.api-sports.io"
        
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
    
    async def download_24h_data(self, max_games: int = 100, season: int = 2025):
        """
        Download all required data for next 24 hours
        Stores in MongoDB with 24h expiry
        """
        logger.info("🔽 Starting 24-hour data download...")
        
        # Get today and tomorrow dates
        today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        tomorrow = (datetime.now(timezone.utc) + timedelta(days=1)).strftime("%Y-%m-%d")
        
        # Step 1: Get all fixtures for today and tomorrow
        fixtures_today = self._make_api_request("fixtures", {"date": today, "timezone": "UTC"})
        fixtures_tomorrow = self._make_api_request("fixtures", {"date": tomorrow, "timezone": "UTC"})
        
        all_fixtures = []
        if fixtures_today:
            all_fixtures.extend(fixtures_today[:max_games//2])
        if fixtures_tomorrow:
            all_fixtures.extend(fixtures_tomorrow[:max_games//2])
        
        logger.info(f"📊 Found {len(all_fixtures)} fixtures to process")
        
        # Track unique teams and leagues
        teams_to_fetch = set()
        leagues_to_fetch = set()
        h2h_pairs = []
        
        for fixture in all_fixtures:
            home_id = fixture["teams"]["home"]["id"]
            away_id = fixture["teams"]["away"]["id"]
            league_id = fixture["league"]["id"]
            
            teams_to_fetch.add((home_id, league_id))
            teams_to_fetch.add((away_id, league_id))
            leagues_to_fetch.add(league_id)
            h2h_pairs.append((home_id, away_id))
        
        logger.info(f"📥 Need to fetch: {len(teams_to_fetch)} team stats, {len(h2h_pairs)} H2H records, {len(leagues_to_fetch)} league standings")
        
        # Step 2: Download team statistics (batched with delays)
        stats_downloaded = 0
        for team_id, league_id in list(teams_to_fetch)[:100]:  # Limit to 100 teams
            cache_key = f"team_stats_{team_id}_{league_id}_{season}"
            
            # Check if already cached
            existing = await self.db.data_cache_24h.find_one({"cache_key": cache_key})
            if existing and existing.get("expires_at") > datetime.now(timezone.utc):
                continue
            
            # Fetch from API
            stats = self._make_api_request("teams/statistics", {
                "team": team_id,
                "league": league_id,
                "season": season
            })
            
            if stats:
                # API-Sports /teams/statistics returns 'response' as a dict, not a list.
                stat_obj = stats if isinstance(stats, dict) else (stats[0] if len(stats) > 0 else None)
                if not stat_obj:
                    continue
                # Store in cache with 24h expiry
                await self.db.data_cache_24h.update_one(
                    {"cache_key": cache_key},
                    {
                        "$set": {
                            "cache_key": cache_key,
                            "data_type": "team_statistics",
                            "team_id": team_id,
                            "league_id": league_id,
                            "data": stat_obj,
                            "cached_at": datetime.now(timezone.utc).isoformat(),
                            "expires_at": datetime.now(timezone.utc) + timedelta(hours=24)
                        }
                    },
                    upsert=True
                )
                stats_downloaded += 1
                
                # Small delay to avoid rate limiting
                await asyncio.sleep(0.1)
        
        logger.info(f"✅ Downloaded {stats_downloaded} team statistics")
        
        # Step 3: Download H2H data (batched)
        h2h_downloaded = 0
        for home_id, away_id in h2h_pairs[:50]:  # Limit to 50 H2H records
            cache_key = f"h2h_{home_id}_{away_id}"
            
            # Check if already cached
            existing = await self.db.data_cache_24h.find_one({"cache_key": cache_key})
            if existing and existing.get("expires_at") > datetime.now(timezone.utc):
                continue
            
            # Fetch from API
            h2h_data = self._make_api_request("fixtures/headtohead", {
                "h2h": f"{home_id}-{away_id}",
                "last": 10
            })
            
            if h2h_data:
                await self.db.data_cache_24h.update_one(
                    {"cache_key": cache_key},
                    {
                        "$set": {
                            "cache_key": cache_key,
                            "data_type": "h2h",
                            "team1_id": home_id,
                            "team2_id": away_id,
                            "data": h2h_data,
                            "cached_at": datetime.now(timezone.utc).isoformat(),
                            "expires_at": datetime.now(timezone.utc) + timedelta(hours=24)
                        }
                    },
                    upsert=True
                )
                h2h_downloaded += 1
                
                await asyncio.sleep(0.1)
        
        logger.info(f"✅ Downloaded {h2h_downloaded} H2H records")
        
        # Step 4: Download league standings
        standings_downloaded = 0
        for league_id in list(leagues_to_fetch)[:30]:  # Limit to 30 leagues
            cache_key = f"standings_{league_id}_{season}"
            
            # Check if already cached
            existing = await self.db.data_cache_24h.find_one({"cache_key": cache_key})
            if existing and existing.get("expires_at") > datetime.now(timezone.utc):
                continue
            
            # Fetch from API
            standings = self._make_api_request("standings", {
                "league": league_id,
                "season": season
            })
            
            if standings:
                await self.db.data_cache_24h.update_one(
                    {"cache_key": cache_key},
                    {
                        "$set": {
                            "cache_key": cache_key,
                            "data_type": "standings",
                            "league_id": league_id,
                            "data": standings,
                            "cached_at": datetime.now(timezone.utc).isoformat(),
                            "expires_at": datetime.now(timezone.utc) + timedelta(hours=24)
                        }
                    },
                    upsert=True
                )
                standings_downloaded += 1
                
                await asyncio.sleep(0.1)
        
        logger.info(f"✅ Downloaded {standings_downloaded} league standings")
        
        # Summary
        total_downloaded = stats_downloaded + h2h_downloaded + standings_downloaded
        logger.info(f"🎉 24-hour data cache complete! Downloaded {total_downloaded} records")
        
        return {
            "success": True,
            "total_records": total_downloaded,
            "team_stats": stats_downloaded,
            "h2h_records": h2h_downloaded,
            "standings": standings_downloaded,
            "expires_at": (datetime.now(timezone.utc) + timedelta(hours=24)).isoformat()
        }
    
    async def get_cached_team_stats(self, team_id: int, league_id: int, season: int = 2025) -> Optional[Dict]:
        """Get team statistics from 24h cache"""
        cache_key = f"team_stats_{team_id}_{league_id}_{season}"
        
        cached = await self.db.data_cache_24h.find_one({
            "cache_key": cache_key,
            "expires_at": {"$gt": datetime.now(timezone.utc)}
        })
        
        if cached:
            return cached.get("data")
        
        return None
    
    async def get_cached_h2h(self, team1_id: int, team2_id: int) -> Optional[List]:
        """Get H2H data from 24h cache"""
        cache_key = f"h2h_{team1_id}_{team2_id}"
        
        cached = await self.db.data_cache_24h.find_one({
            "cache_key": cache_key,
            "expires_at": {"$gt": datetime.now(timezone.utc)}
        })
        
        if cached:
            return cached.get("data")
        
        return None
    
    async def get_cached_standings(self, league_id: int, season: int = 2025) -> Optional[Dict]:
        """Get league standings from 24h cache"""
        cache_key = f"standings_{league_id}_{season}"
        
        cached = await self.db.data_cache_24h.find_one({
            "cache_key": cache_key,
            "expires_at": {"$gt": datetime.now(timezone.utc)}
        })
        
        if cached:
            return cached.get("data")
        
        return None
    
    async def clear_expired_cache(self):
        """Remove expired cache entries"""
        result = await self.db.data_cache_24h.delete_many({
            "expires_at": {"$lt": datetime.now(timezone.utc)}
        })
        
        logger.info(f"🗑️ Cleared {result.deleted_count} expired cache entries")
        return result.deleted_count


# Global instance
cache_manager = None

def get_cache_manager(db, api_key: str) -> DataCacheManager:
    """Get or create cache manager instance"""
    global cache_manager
    if cache_manager is None:
        cache_manager = DataCacheManager(db, api_key)
    return cache_manager
