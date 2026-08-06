"""
Football Prediction Aggregator - Multi-Source Data Collection
Aggregates predictions from multiple trusted external sources
"""

import requests
from bs4 import BeautifulSoup
import re
import logging
from typing import List, Dict, Optional, Any
from datetime import datetime, timezone
import asyncio
from collections import defaultdict

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)


# Iter 115 — Per-source circuit-breaker.  When an external scraper
# (Zulubet, Forebet, etc.) fails N times in a row, we stop calling it
# for COOLDOWN_SECONDS so we don't:
#   • spam the logs with the same timeout error every request
#   • pin event-loop / thread-pool capacity on hosts that are clearly
#     unreachable from the deployment network
#   • waste API-quota / CPU on a known-bad source
#
# Map: source_name -> {"fails": int, "blocked_until": epoch_seconds}.
import time as _time
_CIRCUIT_BREAKERS: Dict[str, Dict[str, float]] = {}
_CB_FAIL_THRESHOLD = 3        # consecutive failures before tripping
_CB_COOLDOWN_SECONDS = 600    # 10 min suspended before next attempt


def _cb_blocked(name: str) -> bool:
    rec = _CIRCUIT_BREAKERS.get(name)
    if not rec:
        return False
    return rec.get("blocked_until", 0) > _time.time()


def _cb_record_failure(name: str) -> None:
    rec = _CIRCUIT_BREAKERS.setdefault(name, {"fails": 0, "blocked_until": 0})
    rec["fails"] = int(rec.get("fails", 0)) + 1
    if rec["fails"] >= _CB_FAIL_THRESHOLD:
        rec["blocked_until"] = _time.time() + _CB_COOLDOWN_SECONDS
        logger.warning(
            f"[circuit-breaker] {name}: tripped after {rec['fails']} "
            f"consecutive failures — suspended for {_CB_COOLDOWN_SECONDS}s"
        )


def _cb_record_success(name: str) -> None:
    rec = _CIRCUIT_BREAKERS.get(name)
    if rec:
        rec["fails"] = 0
        rec["blocked_until"] = 0


class PredictionSource:
    """Base class for prediction sources"""
    
    def __init__(self, name: str, weight: float = 1.0):
        self.name = name
        self.weight = weight
        self.session = requests.Session()
        self.session.headers.update({
            'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36'
        })
    
    async def get_prediction(self, home_team: str, away_team: str, league: str) -> Optional[Dict[str, Any]]:
        """Override this method in subclasses"""
        raise NotImplementedError
    
    def normalize_team_name(self, team_name: str) -> str:
        """Normalize team names for matching"""
        return team_name.lower().strip().replace('-', ' ').replace('_', ' ')
    
    def extract_confidence(self, percentage_str: str) -> float:
        """Extract confidence percentage from string"""
        try:
            match = re.search(r'(\d+(?:\.\d+)?)', str(percentage_str))
            if match:
                return float(match.group(1))
        except Exception:
            pass
        return 50.0


class ForebetScraper(PredictionSource):
    """Scrape predictions from Forebet.com"""
    
    def __init__(self):
        super().__init__("Forebet", weight=1.2)  # Higher weight for reliability
        self.base_url = "https://www.forebet.com"
    
    async def get_prediction(self, home_team: str, away_team: str, league: str) -> Optional[Dict[str, Any]]:
        """Get Forebet prediction for a match"""
        # Iter 115 — circuit-breaker short-circuit (see top of file).
        if _cb_blocked(self.name):
            return None
        try:
            # Forebet has daily predictions page
            url = f"{self.base_url}/en/football-tips-and-predictions-for-today"
            
            response = await asyncio.to_thread(self.session.get, url, timeout=10)
            if response.status_code != 200:
                _cb_record_failure(self.name)
                logger.warning(f"Forebet returned status {response.status_code}")
                return None
            
            soup = BeautifulSoup(response.content, 'html.parser')
            
            # Find the match in the predictions table
            home_normalized = self.normalize_team_name(home_team)
            away_normalized = self.normalize_team_name(away_team)
            
            # Look for match rows
            match_rows = soup.find_all('div', class_='rcnt')
            
            for row in match_rows:
                try:
                    teams_elem = row.find('span', class_='homeTeam') or row.find('span', class_='tnms')
                    if not teams_elem:
                        continue
                    
                    teams_text = teams_elem.get_text(strip=True)
                    
                    if home_normalized in teams_text.lower() and away_normalized in teams_text.lower():
                        # Found our match - extract predictions
                        prediction_data = {
                            "source": self.name,
                            "weight": self.weight,
                            "markets": {}
                        }
                        
                        # Extract score prediction
                        score_elem = row.find('div', class_='ex_sc')
                        if score_elem:
                            score_text = score_elem.get_text(strip=True)
                            prediction_data["predicted_score"] = score_text
                        
                        # Extract 1X2 probabilities
                        prob_divs = row.find_all('span', class_='pr')
                        if len(prob_divs) >= 3:
                            home_prob = self.extract_confidence(prob_divs[0].get_text(strip=True))
                            draw_prob = self.extract_confidence(prob_divs[1].get_text(strip=True))
                            away_prob = self.extract_confidence(prob_divs[2].get_text(strip=True))
                            
                            # Determine prediction
                            max_prob = max(home_prob, draw_prob, away_prob)
                            if max_prob == home_prob:
                                result = "Home Win"
                            elif max_prob == away_prob:
                                result = "Away Win"
                            else:
                                result = "Draw"
                            
                            prediction_data["markets"]["1X2"] = {
                                "prediction": result,
                                "confidence": max_prob,
                                "home_prob": home_prob,
                                "draw_prob": draw_prob,
                                "away_prob": away_prob
                            }
                        
                        # Extract Over/Under prediction
                        ou_elem = row.find('div', class_='uo')
                        if ou_elem:
                            ou_text = ou_elem.get_text(strip=True).lower()
                            if 'over' in ou_text:
                                ou_pred = "Over 2.5"
                                ou_conf = 70
                            elif 'under' in ou_text:
                                ou_pred = "Under 2.5"
                                ou_conf = 70
                            else:
                                ou_pred = "Over 2.5"
                                ou_conf = 60
                            
                            prediction_data["markets"]["Over/Under 2.5"] = {
                                "prediction": ou_pred,
                                "confidence": ou_conf
                            }
                        
                        # Extract BTTS
                        btts_elem = row.find('div', class_='btts')
                        if btts_elem:
                            btts_text = btts_elem.get_text(strip=True).lower()
                            if 'yes' in btts_text:
                                btts_pred = "Yes"
                                btts_conf = 65
                            else:
                                btts_pred = "No"
                                btts_conf = 65
                            
                            prediction_data["markets"]["BTTS"] = {
                                "prediction": btts_pred,
                                "confidence": btts_conf
                            }
                        
                        logger.info(f"Forebet: Found prediction for {home_team} vs {away_team}")
                        return prediction_data
                
                except Exception as e:
                    logger.debug(f"Error parsing row: {e}")
                    continue
            
            logger.info(f"Forebet: No prediction found for {home_team} vs {away_team}")
            return None
            
        except Exception as e:
            # Iter 115 — demote to WARNING + trip circuit breaker.
            _cb_record_failure(self.name)
            logger.warning(f"Forebet scraping error (suppressed if recurring): {e}")
            return None


class PredictZScraper(PredictionSource):
    """Scrape predictions from PredictZ.com"""
    
    def __init__(self):
        super().__init__("PredictZ", weight=1.0)
        self.base_url = "https://www.predictz.com"
    
    async def get_prediction(self, home_team: str, away_team: str, league: str) -> Optional[Dict[str, Any]]:
        """Get PredictZ prediction"""
        if _cb_blocked(self.name):
            return None
        try:
            url = f"{self.base_url}/predictions"
            
            response = await asyncio.to_thread(self.session.get, url, timeout=10)
            if response.status_code != 200:
                _cb_record_failure(self.name)
                return None
            
            soup = BeautifulSoup(response.content, 'html.parser')
            
            home_normalized = self.normalize_team_name(home_team)
            away_normalized = self.normalize_team_name(away_team)
            
            # Find prediction tables
            tables = soup.find_all('table', class_='ptable')
            
            for table in tables:
                rows = table.find_all('tr')
                
                for row in rows:
                    cells = row.find_all('td')
                    if len(cells) < 3:
                        continue
                    
                    # Check if this is our match
                    teams_text = ' '.join([cell.get_text(strip=True) for cell in cells]).lower()
                    
                    if home_normalized in teams_text and away_normalized in teams_text:
                        prediction_data = {
                            "source": self.name,
                            "weight": self.weight,
                            "markets": {}
                        }
                        
                        # Extract prediction from row
                        prediction_cell = cells[2] if len(cells) > 2 else None
                        if prediction_cell:
                            pred_text = prediction_cell.get_text(strip=True)
                            
                            # Parse prediction
                            if '1' in pred_text or 'home' in pred_text.lower():
                                result = "Home Win"
                                confidence = 68
                            elif '2' in pred_text or 'away' in pred_text.lower():
                                result = "Away Win"
                                confidence = 65
                            else:
                                result = "Draw"
                                confidence = 60
                            
                            prediction_data["markets"]["1X2"] = {
                                "prediction": result,
                                "confidence": confidence
                            }
                        
                        logger.info(f"PredictZ: Found prediction for {home_team} vs {away_team}")
                        return prediction_data
            
            return None
            
        except Exception as e:
            _cb_record_failure(self.name)
            logger.warning(f"PredictZ scraping error (suppressed if recurring): {e}")
            return None


class WindrawwinScraper(PredictionSource):
    """Scrape predictions from Windrawwin.com"""
    
    def __init__(self):
        super().__init__("Windrawwin", weight=1.1)
        self.base_url = "https://www.windrawwin.com"
    
    async def get_prediction(self, home_team: str, away_team: str, league: str) -> Optional[Dict[str, Any]]:
        """Get Windrawwin prediction"""
        if _cb_blocked(self.name):
            return None
        try:
            url = f"{self.base_url}/predictions"
            
            response = await asyncio.to_thread(self.session.get, url, timeout=10)
            if response.status_code != 200:
                _cb_record_failure(self.name)
                return None
            
            soup = BeautifulSoup(response.content, 'html.parser')
            
            home_normalized = self.normalize_team_name(home_team)
            away_normalized = self.normalize_team_name(away_team)
            
            # Find prediction rows
            pred_rows = soup.find_all('tr', class_='match-row') or soup.find_all('div', class_='predictions-match')
            
            for row in pred_rows:
                row_text = row.get_text(strip=True).lower()
                
                if home_normalized in row_text and away_normalized in row_text:
                    prediction_data = {
                        "source": self.name,
                        "weight": self.weight,
                        "markets": {}
                    }
                    
                    # Extract predictions
                    pred_cells = row.find_all(['td', 'span', 'div'])
                    
                    for cell in pred_cells:
                        cell_text = cell.get_text(strip=True).lower()
                        
                        # 1X2 prediction
                        if '1' in cell_text or 'home' in cell_text:
                            prediction_data["markets"]["1X2"] = {
                                "prediction": "Home Win",
                                "confidence": 70
                            }
                        elif 'x' in cell_text or 'draw' in cell_text:
                            prediction_data["markets"]["1X2"] = {
                                "prediction": "Draw",
                                "confidence": 65
                            }
                        elif '2' in cell_text or 'away' in cell_text:
                            prediction_data["markets"]["1X2"] = {
                                "prediction": "Away Win",
                                "confidence": 67
                            }
                        
                        # BTTS prediction
                        if 'btts' in cell_text:
                            if 'yes' in cell_text:
                                prediction_data["markets"]["BTTS"] = {
                                    "prediction": "Yes",
                                    "confidence": 68
                                }
                            else:
                                prediction_data["markets"]["BTTS"] = {
                                    "prediction": "No",
                                    "confidence": 68
                                }
                    
                    if prediction_data["markets"]:
                        logger.info(f"Windrawwin: Found prediction for {home_team} vs {away_team}")
                        return prediction_data
            
            return None
            
        except Exception as e:
            _cb_record_failure(self.name)
            logger.warning(f"Windrawwin scraping error (suppressed if recurring): {e}")
            return None


class ZulubetScraper(PredictionSource):
    """Scrape predictions from Zulubet.com"""
    
    def __init__(self):
        super().__init__("Zulubet", weight=0.9)
        self.base_url = "https://www.zulubet.com"
    
    async def get_prediction(self, home_team: str, away_team: str, league: str) -> Optional[Dict[str, Any]]:
        """Get Zulubet prediction"""
        # Iter 115 — short-circuit when the breaker has tripped so we
        # don't keep hammering a known-unreachable host and spamming
        # the production logs with the same timeout 11 times in a row.
        if _cb_blocked(self.name):
            return None
        try:
            url = f"{self.base_url}/tips-1x2.php"

            response = await asyncio.to_thread(self.session.get, url, timeout=10)
            if response.status_code != 200:
                _cb_record_failure(self.name)
                return None
            
            soup = BeautifulSoup(response.content, 'html.parser')
            
            home_normalized = self.normalize_team_name(home_team)
            away_normalized = self.normalize_team_name(away_team)
            
            # Find match rows
            rows = soup.find_all('tr')
            
            for row in rows:
                row_text = row.get_text(strip=True).lower()
                
                if home_normalized in row_text and away_normalized in row_text:
                    prediction_data = {
                        "source": self.name,
                        "weight": self.weight,
                        "markets": {}
                    }
                    
                    cells = row.find_all('td')
                    
                    # Try to find prediction cell
                    for cell in cells:
                        cell_text = cell.get_text(strip=True)
                        
                        # Look for 1, X, or 2 prediction
                        if cell_text in ['1', 'X', '2']:
                            if cell_text == '1':
                                result = "Home Win"
                            elif cell_text == 'X':
                                result = "Draw"
                            else:
                                result = "Away Win"
                            
                            prediction_data["markets"]["1X2"] = {
                                "prediction": result,
                                "confidence": 66
                            }
                            break
                    
                    if prediction_data["markets"]:
                        logger.info(f"Zulubet: Found prediction for {home_team} vs {away_team}")
                        return prediction_data
            
            return None
            
        except Exception as e:
            # Iter 115 — Demote network timeouts from ERROR to WARNING
            # and trip the circuit breaker after 3 in a row.  Most
            # zulubet.com timeouts in production are network egress
            # issues from the deployment subnet, not bugs we can fix.
            _cb_record_failure(self.name)
            logger.warning(f"Zulubet scraping error (suppressed if recurring): {e}")
            return None


class BetensuredScraper(PredictionSource):
    """Scrape predictions from Betensured.com"""
    
    def __init__(self):
        super().__init__("Betensured", weight=1.0)
        self.base_url = "https://www.betensured.com"
    
    async def get_prediction(self, home_team: str, away_team: str, league: str) -> Optional[Dict[str, Any]]:
        """Get Betensured prediction"""
        if _cb_blocked(self.name):
            return None
        try:
            url = f"{self.base_url}/today"
            
            response = await asyncio.to_thread(self.session.get, url, timeout=10)
            if response.status_code != 200:
                _cb_record_failure(self.name)
                return None
            
            soup = BeautifulSoup(response.content, 'html.parser')
            
            home_normalized = self.normalize_team_name(home_team)
            away_normalized = self.normalize_team_name(away_team)
            
            # Find prediction cards or rows
            pred_items = soup.find_all(['div', 'tr'], class_=re.compile('prediction|match|tip'))
            
            for item in pred_items:
                item_text = item.get_text(strip=True).lower()
                
                if home_normalized in item_text and away_normalized in item_text:
                    prediction_data = {
                        "source": self.name,
                        "weight": self.weight,
                        "markets": {}
                    }
                    
                    # Extract prediction details
                    tip_elem = item.find(['span', 'div', 'td'], class_=re.compile('tip|pred'))
                    if tip_elem:
                        tip_text = tip_elem.get_text(strip=True).lower()
                        
                        if 'home' in tip_text or '1' in tip_text:
                            result = "Home Win"
                            conf = 70
                        elif 'away' in tip_text or '2' in tip_text:
                            result = "Away Win"
                            conf = 68
                        elif 'draw' in tip_text or 'x' in tip_text:
                            result = "Draw"
                            conf = 63
                        elif 'over' in tip_text:
                            prediction_data["markets"]["Over/Under 2.5"] = {
                                "prediction": "Over 2.5",
                                "confidence": 69
                            }
                            result = None
                        elif 'under' in tip_text:
                            prediction_data["markets"]["Over/Under 2.5"] = {
                                "prediction": "Under 2.5",
                                "confidence": 69
                            }
                            result = None
                        elif 'btts' in tip_text or 'gg' in tip_text:
                            prediction_data["markets"]["BTTS"] = {
                                "prediction": "Yes",
                                "confidence": 67
                            }
                            result = None
                        else:
                            result = None
                        
                        if result:
                            prediction_data["markets"]["1X2"] = {
                                "prediction": result,
                                "confidence": conf
                            }
                    
                    if prediction_data["markets"]:
                        logger.info(f"Betensured: Found prediction for {home_team} vs {away_team}")
                        return prediction_data
            
            return None
            
        except Exception as e:
            _cb_record_failure(self.name)
            logger.warning(f"Betensured scraping error (suppressed if recurring): {e}")
            return None


class PredictionAggregator:
    """Aggregate predictions from multiple sources"""
    
    def __init__(self):
        self.sources = [
            ForebetScraper(),
            PredictZScraper(),
            WindrawwinScraper(),
            ZulubetScraper(),
            BetensuredScraper()
        ]
    
    async def aggregate_predictions(self, home_team: str, away_team: str, league: str) -> Dict[str, Any]:
        """
        Collect predictions from all sources and build consensus
        """
        logger.info(f"Aggregating predictions for {home_team} vs {away_team}")
        
        # Collect predictions from all sources
        tasks = [
            source.get_prediction(home_team, away_team, league)
            for source in self.sources
        ]
        
        results = await asyncio.gather(*tasks, return_exceptions=True)
        
        # Filter valid results
        valid_predictions = []
        for i, result in enumerate(results):
            if isinstance(result, Exception):
                logger.error(f"Source {self.sources[i].name} failed: {result}")
            elif result is not None:
                valid_predictions.append(result)
        
        logger.info(f"Collected {len(valid_predictions)} predictions from {len(self.sources)} sources")
        
        if not valid_predictions:
            logger.warning(f"No external predictions found for {home_team} vs {away_team}")
            return None
        
        # Build consensus for each market
        consensus = self._build_consensus(valid_predictions)
        
        return consensus
    
    def _build_consensus(self, predictions: List[Dict]) -> Dict[str, Any]:
        """Build consensus from multiple predictions"""
        
        # Aggregate by market type
        market_votes = defaultdict(lambda: defaultdict(list))
        
        for pred in predictions:
            source_name = pred["source"]
            source_weight = pred["weight"]
            
            for market_type, market_data in pred["markets"].items():
                prediction = market_data["prediction"]
                confidence = market_data["confidence"]
                
                # Store weighted vote
                market_votes[market_type][prediction].append({
                    "source": source_name,
                    "weight": source_weight,
                    "confidence": confidence
                })
        
        # Build final consensus
        consensus_markets = {}
        
        for market_type, predictions_dict in market_votes.items():
            # Calculate weighted scores for each prediction
            scores = {}
            
            for prediction, votes in predictions_dict.items():
                # Weighted average: (confidence * weight) for each vote
                total_score = sum(vote["confidence"] * vote["weight"] for vote in votes)
                total_weight = sum(vote["weight"] for vote in votes)
                
                avg_confidence = total_score / total_weight if total_weight > 0 else 0
                vote_count = len(votes)
                
                # Final score combines confidence and number of sources
                scores[prediction] = {
                    "confidence": avg_confidence,
                    "vote_count": vote_count,
                    "sources": [v["source"] for v in votes],
                    "final_score": avg_confidence * (1 + (vote_count * 0.1))  # Bonus for consensus
                }
            
            # Pick winner
            winner = max(scores.items(), key=lambda x: x[1]["final_score"])
            prediction_name = winner[0]
            prediction_data = winner[1]
            
            # Determine risk level
            if prediction_data["confidence"] >= 75 and prediction_data["vote_count"] >= 3:
                risk = "Low"
            elif prediction_data["confidence"] >= 65 and prediction_data["vote_count"] >= 2:
                risk = "Medium"
            else:
                risk = "High"
            
            consensus_markets[market_type] = {
                "prediction": prediction_name,
                "confidence": round(prediction_data["confidence"], 1),
                "risk_level": risk,
                "sources": prediction_data["sources"],
                "vote_count": prediction_data["vote_count"],
                "all_options": {k: v["confidence"] for k, v in scores.items()}
            }
        
        return {
            "markets": consensus_markets,
            "total_sources": len(predictions),
            "sources_used": [p["source"] for p in predictions],
            "aggregated_at": datetime.now(timezone.utc).isoformat()
        }


# Singleton instance
aggregator = PredictionAggregator()


async def get_aggregated_prediction(home_team: str, away_team: str, league: str) -> Optional[Dict[str, Any]]:
    """
    Main entry point for getting aggregated predictions
    """
    return await aggregator.aggregate_predictions(home_team, away_team, league)
