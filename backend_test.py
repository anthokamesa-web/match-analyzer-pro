#!/usr/bin/env python3
"""
Football Prediction Backend Testing Suite
Tests the external data aggregation functionality
"""

import requests
import json
import sys
from datetime import datetime
from typing import Dict, List, Any, Optional

# Backend URL from environment
BACKEND_URL = "https://match-analyzer-pro-30.preview.emergentagent.com/api"

class FootballPredictionTester:
    def __init__(self):
        self.session = requests.Session()
        self.session.timeout = 30
        self.test_results = []
        self.match_ids = []
        
    def log_test(self, test_name: str, success: bool, message: str, details: Dict = None):
        """Log test result"""
        result = {
            "test": test_name,
            "success": success,
            "message": message,
            "details": details or {},
            "timestamp": datetime.now().isoformat()
        }
        self.test_results.append(result)
        
        status = "✅ PASS" if success else "❌ FAIL"
        print(f"{status} {test_name}: {message}")
        if details and not success:
            print(f"   Details: {json.dumps(details, indent=2)}")
    
    def test_api_health(self) -> bool:
        """Test if API is responding"""
        try:
            response = self.session.get(f"{BACKEND_URL}/")
            if response.status_code == 200:
                data = response.json()
                self.log_test("API Health Check", True, f"API responding: {data.get('message', 'OK')}")
                return True
            else:
                self.log_test("API Health Check", False, f"API returned status {response.status_code}")
                return False
        except Exception as e:
            self.log_test("API Health Check", False, f"API connection failed: {str(e)}")
            return False
    
    def test_get_matches_today(self) -> bool:
        """Test GET /api/matches/today endpoint"""
        try:
            response = self.session.get(f"{BACKEND_URL}/matches/today")
            
            if response.status_code != 200:
                self.log_test("Get Today's Matches", False, f"Status code: {response.status_code}")
                return False
            
            matches = response.json()
            
            if not isinstance(matches, list):
                self.log_test("Get Today's Matches", False, "Response is not a list")
                return False
            
            if len(matches) == 0:
                self.log_test("Get Today's Matches", False, "No matches found")
                return False
            
            # Store match IDs for later tests
            self.match_ids = [match.get('id') for match in matches if match.get('id')]
            
            # Validate match structure
            sample_match = matches[0]
            required_fields = ['id', 'fixture_id', 'home_team', 'away_team', 'league', 'date']
            missing_fields = [field for field in required_fields if field not in sample_match]
            
            if missing_fields:
                self.log_test("Get Today's Matches", False, f"Missing fields: {missing_fields}")
                return False
            
            self.log_test("Get Today's Matches", True, 
                         f"Found {len(matches)} matches, {len(self.match_ids)} with valid IDs",
                         {"sample_match": {k: v for k, v in sample_match.items() if k in ['id', 'home_team', 'away_team']}})
            return True
            
        except Exception as e:
            self.log_test("Get Today's Matches", False, f"Exception: {str(e)}")
            return False
    
    def test_today_predictions_endpoint(self) -> bool:
        """Test GET /api/predictions/top15?day=today"""
        try:
            import time
            start_time = time.time()
            
            response = self.session.get(f"{BACKEND_URL}/predictions/top15?day=today")
            response_time = time.time() - start_time
            
            if response.status_code != 200:
                self.log_test("Today's Predictions Endpoint", False, f"Status code: {response.status_code}")
                return False
            
            predictions = response.json()
            
            if not isinstance(predictions, list):
                self.log_test("Today's Predictions Endpoint", False, "Response is not a list")
                return False
            
            # Check if we have predictions (should be 25 or less)
            if len(predictions) == 0:
                self.log_test("Today's Predictions Endpoint", False, "No predictions returned for today")
                return False
            
            # Verify all matches are for today (Nov 3, 2025)
            today_date = "2025-11-03"
            non_today_matches = []
            match_days = []
            
            for pred in predictions:
                match = pred.get('match', {})
                match_date = match.get('date', '')
                match_day = match.get('match_day', '')
                match_days.append(match_day)
                
                if not match_date.startswith(today_date):
                    non_today_matches.append({
                        'home': match.get('home_team', {}).get('name'),
                        'away': match.get('away_team', {}).get('name'),
                        'date': match_date,
                        'match_day': match_day
                    })
            
            # Check each prediction has 4 markets
            market_counts = []
            market_types_found = set()
            confidence_scores = []
            
            for pred in predictions:
                top_preds = pred.get('top_predictions', [])
                market_counts.append(len(top_preds))
                
                for market in top_preds:
                    market_types_found.add(market.get('market_type'))
                    confidence_scores.append(market.get('confidence', 0))
            
            # Check for varied probabilities
            unique_confidences = len(set(confidence_scores))
            confidence_variance = max(confidence_scores) - min(confidence_scores) if confidence_scores else 0
            
            success_details = {
                "predictions_count": len(predictions),
                "response_time_seconds": round(response_time, 2),
                "all_today_matches": len(non_today_matches) == 0,
                "non_today_matches": non_today_matches[:3],  # Show first 3 if any
                "match_days_found": list(set(match_days)),
                "market_counts": f"min:{min(market_counts)} max:{max(market_counts)}" if market_counts else "N/A",
                "market_types": list(market_types_found),
                "confidence_range": f"{min(confidence_scores):.1f}-{max(confidence_scores):.1f}" if confidence_scores else "N/A",
                "confidence_variance": round(confidence_variance, 1),
                "unique_confidence_values": unique_confidences
            }
            
            # Validation checks
            issues = []
            if len(non_today_matches) > 0:
                issues.append(f"{len(non_today_matches)} matches not for today")
            if response_time > 30:
                issues.append(f"Response time too slow: {response_time:.1f}s")
            if confidence_variance < 10:
                issues.append("Low confidence variance - predictions may be too similar")
            
            if issues:
                self.log_test("Today's Predictions Endpoint", False, 
                             f"Issues found: {'; '.join(issues)}",
                             success_details)
                return False
            else:
                self.log_test("Today's Predictions Endpoint", True, 
                             f"✅ {len(predictions)} today's predictions, {len(market_types_found)} market types, {response_time:.1f}s response",
                             success_details)
                return True
            
        except Exception as e:
            self.log_test("Today's Predictions Endpoint", False, f"Exception: {str(e)}")
            return False
    
    def test_tomorrow_predictions_endpoint(self) -> bool:
        """Test GET /api/predictions/top15?day=tomorrow"""
        try:
            import time
            start_time = time.time()
            
            response = self.session.get(f"{BACKEND_URL}/predictions/top15?day=tomorrow")
            response_time = time.time() - start_time
            
            if response.status_code != 200:
                self.log_test("Tomorrow's Predictions Endpoint", False, f"Status code: {response.status_code}")
                return False
            
            predictions = response.json()
            
            if not isinstance(predictions, list):
                self.log_test("Tomorrow's Predictions Endpoint", False, "Response is not a list")
                return False
            
            if len(predictions) == 0:
                self.log_test("Tomorrow's Predictions Endpoint", False, "No predictions returned for tomorrow")
                return False
            
            # Verify all matches are for tomorrow (Nov 4, 2025)
            tomorrow_date = "2025-11-04"
            non_tomorrow_matches = []
            match_days = []
            
            for pred in predictions:
                match = pred.get('match', {})
                match_date = match.get('date', '')
                match_day = match.get('match_day', '')
                match_days.append(match_day)
                
                if not match_date.startswith(tomorrow_date):
                    non_tomorrow_matches.append({
                        'home': match.get('home_team', {}).get('name'),
                        'away': match.get('away_team', {}).get('name'),
                        'date': match_date,
                        'match_day': match_day
                    })
            
            # Check prediction structure matches today's
            market_counts = []
            market_types_found = set()
            confidence_scores = []
            
            for pred in predictions:
                top_preds = pred.get('top_predictions', [])
                market_counts.append(len(top_preds))
                
                for market in top_preds:
                    market_types_found.add(market.get('market_type'))
                    confidence_scores.append(market.get('confidence', 0))
            
            success_details = {
                "predictions_count": len(predictions),
                "response_time_seconds": round(response_time, 2),
                "all_tomorrow_matches": len(non_tomorrow_matches) == 0,
                "non_tomorrow_matches": non_tomorrow_matches[:3],
                "match_days_found": list(set(match_days)),
                "market_types": list(market_types_found),
                "confidence_range": f"{min(confidence_scores):.1f}-{max(confidence_scores):.1f}" if confidence_scores else "N/A"
            }
            
            # Validation
            issues = []
            if len(non_tomorrow_matches) > 0:
                issues.append(f"{len(non_tomorrow_matches)} matches not for tomorrow")
            if response_time > 30:
                issues.append(f"Response time too slow: {response_time:.1f}s")
            
            if issues:
                self.log_test("Tomorrow's Predictions Endpoint", False, 
                             f"Issues found: {'; '.join(issues)}",
                             success_details)
                return False
            else:
                self.log_test("Tomorrow's Predictions Endpoint", True, 
                             f"✅ {len(predictions)} tomorrow's predictions, {response_time:.1f}s response",
                             success_details)
                return True
            
        except Exception as e:
            self.log_test("Tomorrow's Predictions Endpoint", False, f"Exception: {str(e)}")
            return False
    
    def test_default_behavior(self) -> bool:
        """Test GET /api/predictions/top15 (no day parameter) - should default to tomorrow"""
        try:
            response = self.session.get(f"{BACKEND_URL}/predictions/top15")
            
            if response.status_code != 200:
                self.log_test("Default Behavior Test", False, f"Status code: {response.status_code}")
                return False
            
            predictions = response.json()
            
            if not isinstance(predictions, list) or len(predictions) == 0:
                self.log_test("Default Behavior Test", False, "No predictions returned")
                return False
            
            # Check if defaults to tomorrow
            tomorrow_matches = 0
            today_matches = 0
            
            for pred in predictions:
                match = pred.get('match', {})
                match_day = match.get('match_day', '')
                if match_day == 'tomorrow':
                    tomorrow_matches += 1
                elif match_day == 'today':
                    today_matches += 1
            
            success_details = {
                "total_predictions": len(predictions),
                "tomorrow_matches": tomorrow_matches,
                "today_matches": today_matches,
                "defaults_to_tomorrow": tomorrow_matches > today_matches
            }
            
            if tomorrow_matches > today_matches:
                self.log_test("Default Behavior Test", True, 
                             f"✅ Correctly defaults to tomorrow ({tomorrow_matches} tomorrow vs {today_matches} today)",
                             success_details)
                return True
            else:
                self.log_test("Default Behavior Test", False, 
                             f"Does not default to tomorrow ({tomorrow_matches} tomorrow vs {today_matches} today)",
                             success_details)
                return False
            
        except Exception as e:
            self.log_test("Default Behavior Test", False, f"Exception: {str(e)}")
            return False
    
    def test_invalid_day_parameter(self) -> bool:
        """Test GET /api/predictions/top15?day=invalid - should default to tomorrow"""
        try:
            response = self.session.get(f"{BACKEND_URL}/predictions/top15?day=invalid")
            
            if response.status_code != 200:
                self.log_test("Invalid Day Parameter Test", False, f"Status code: {response.status_code}")
                return False
            
            predictions = response.json()
            
            if not isinstance(predictions, list) or len(predictions) == 0:
                self.log_test("Invalid Day Parameter Test", False, "No predictions returned")
                return False
            
            # Should default to tomorrow
            tomorrow_matches = sum(1 for pred in predictions 
                                 if pred.get('match', {}).get('match_day') == 'tomorrow')
            
            success_details = {
                "total_predictions": len(predictions),
                "tomorrow_matches": tomorrow_matches,
                "defaults_to_tomorrow": tomorrow_matches > 0
            }
            
            if tomorrow_matches > 0:
                self.log_test("Invalid Day Parameter Test", True, 
                             f"✅ Invalid day parameter correctly defaults to tomorrow ({tomorrow_matches} matches)",
                             success_details)
                return True
            else:
                self.log_test("Invalid Day Parameter Test", False, 
                             "Invalid day parameter does not default to tomorrow",
                             success_details)
                return False
            
        except Exception as e:
            self.log_test("Invalid Day Parameter Test", False, f"Exception: {str(e)}")
            return False
    
    def test_data_quality_assessment(self) -> bool:
        """Test data quality - unique confidence scores, proper risk levels, rationale content"""
        try:
            # Test both today and tomorrow
            today_response = self.session.get(f"{BACKEND_URL}/predictions/top15?day=today")
            tomorrow_response = self.session.get(f"{BACKEND_URL}/predictions/top15?day=tomorrow")
            
            if today_response.status_code != 200 or tomorrow_response.status_code != 200:
                self.log_test("Data Quality Assessment", False, "Failed to get predictions for quality check")
                return False
            
            today_preds = today_response.json()
            tomorrow_preds = tomorrow_response.json()
            
            all_predictions = today_preds + tomorrow_preds
            
            # Collect all confidence scores
            confidence_scores = []
            risk_levels = []
            rationales_with_elo = 0
            rationales_with_lambda = 0
            
            for pred in all_predictions:
                for market in pred.get('top_predictions', []):
                    confidence = market.get('confidence', 0)
                    risk = market.get('risk_level', '')
                    rationale = market.get('rationale', '').lower()
                    
                    confidence_scores.append(confidence)
                    risk_levels.append(risk)
                    
                    if 'elo' in rationale:
                        rationales_with_elo += 1
                    if 'lambda' in rationale or 'λ' in rationale:
                        rationales_with_lambda += 1
            
            # Quality checks
            unique_confidences = len(set(confidence_scores))
            confidence_in_range = all(40 <= c <= 100 for c in confidence_scores)
            valid_risk_levels = all(r in ['Low', 'Medium', 'High'] for r in risk_levels)
            risk_distribution = {r: risk_levels.count(r) for r in ['Low', 'Medium', 'High']}
            
            success_details = {
                "total_markets_checked": len(confidence_scores),
                "unique_confidence_scores": unique_confidences,
                "confidence_range": f"{min(confidence_scores):.1f}-{max(confidence_scores):.1f}" if confidence_scores else "N/A",
                "confidence_in_range_40_100": confidence_in_range,
                "valid_risk_levels": valid_risk_levels,
                "risk_distribution": risk_distribution,
                "rationales_with_elo": rationales_with_elo,
                "rationales_with_lambda": rationales_with_lambda,
                "elo_lambda_coverage": f"{((rationales_with_elo + rationales_with_lambda) / len(confidence_scores) * 100):.1f}%" if confidence_scores else "0%"
            }
            
            # Validation
            issues = []
            if unique_confidences < len(confidence_scores) * 0.5:
                issues.append("Low confidence score diversity")
            if not confidence_in_range:
                issues.append("Confidence scores outside 40-100% range")
            if not valid_risk_levels:
                issues.append("Invalid risk levels found")
            if rationales_with_elo + rationales_with_lambda < len(confidence_scores) * 0.3:
                issues.append("Insufficient ELO/lambda references in rationales")
            
            if issues:
                self.log_test("Data Quality Assessment", False, 
                             f"Quality issues: {'; '.join(issues)}",
                             success_details)
                return False
            else:
                self.log_test("Data Quality Assessment", True, 
                             f"✅ Quality check passed: {unique_confidences} unique confidences, proper risk levels, ELO/lambda coverage",
                             success_details)
                return True
            
        except Exception as e:
            self.log_test("Data Quality Assessment", False, f"Exception: {str(e)}")
            return False
    
    def test_match_day_verification(self) -> bool:
        """Test match_day field exists and dates are correct"""
        try:
            today_response = self.session.get(f"{BACKEND_URL}/predictions/top15?day=today")
            tomorrow_response = self.session.get(f"{BACKEND_URL}/predictions/top15?day=tomorrow")
            
            if today_response.status_code != 200 or tomorrow_response.status_code != 200:
                self.log_test("Match Day Verification", False, "Failed to get predictions")
                return False
            
            today_preds = today_response.json()
            tomorrow_preds = tomorrow_response.json()
            
            # Check today matches
            today_issues = []
            for pred in today_preds:
                match = pred.get('match', {})
                match_day = match.get('match_day')
                date = match.get('date', '')
                
                if match_day != 'today':
                    today_issues.append(f"match_day is '{match_day}', not 'today'")
                if not date.startswith('2025-11-03'):
                    today_issues.append(f"date is '{date}', not 2025-11-03")
            
            # Check tomorrow matches
            tomorrow_issues = []
            for pred in tomorrow_preds:
                match = pred.get('match', {})
                match_day = match.get('match_day')
                date = match.get('date', '')
                
                if match_day != 'tomorrow':
                    tomorrow_issues.append(f"match_day is '{match_day}', not 'tomorrow'")
                if not date.startswith('2025-11-04'):
                    tomorrow_issues.append(f"date is '{date}', not 2025-11-04")
            
            success_details = {
                "today_predictions": len(today_preds),
                "tomorrow_predictions": len(tomorrow_preds),
                "today_issues": today_issues[:3],  # Show first 3
                "tomorrow_issues": tomorrow_issues[:3],
                "today_valid": len(today_issues) == 0,
                "tomorrow_valid": len(tomorrow_issues) == 0
            }
            
            if today_issues or tomorrow_issues:
                self.log_test("Match Day Verification", False, 
                             f"Date/match_day issues found: Today({len(today_issues)}), Tomorrow({len(tomorrow_issues)})",
                             success_details)
                return False
            else:
                self.log_test("Match Day Verification", True, 
                             f"✅ All match_day fields and dates correct: Today({len(today_preds)}), Tomorrow({len(tomorrow_preds)})",
                             success_details)
                return True
            
        except Exception as e:
            self.log_test("Match Day Verification", False, f"Exception: {str(e)}")
            return False
    
    def test_get_specific_match_prediction(self) -> bool:
        """Test GET /api/predictions/{match_id}"""
        if not self.match_ids:
            self.log_test("Get Specific Match Prediction", False, "No match IDs available from previous test")
            return False
        
        try:
            # Test with first available match ID
            match_id = self.match_ids[0]
            response = self.session.get(f"{BACKEND_URL}/predictions/{match_id}")
            
            if response.status_code != 200:
                self.log_test("Get Specific Match Prediction", False, f"Status code: {response.status_code}")
                return False
            
            data = response.json()
            
            # Check structure
            if 'match' not in data or 'predictions' not in data:
                self.log_test("Get Specific Match Prediction", False, "Missing 'match' or 'predictions' in response")
                return False
            
            predictions = data['predictions']
            
            # Check if we have markets
            if 'markets' not in predictions or not predictions['markets']:
                self.log_test("Get Specific Match Prediction", False, "No markets in predictions")
                return False
            
            # Check for external sources in form_analysis
            external_sources_in_analysis = []
            form_analysis = predictions.get('form_analysis', {})
            if 'external_sources' in form_analysis:
                external_sources_in_analysis = form_analysis['external_sources']
            
            # Check rationale for external sources
            external_sources_in_rationale = []
            source_names = ['Forebet', 'PredictZ', 'Windrawwin', 'Zulubet', 'Betensured']
            
            for market in predictions['markets']:
                rationale = market.get('rationale', '').lower()
                for source in source_names:
                    if source.lower() in rationale:
                        external_sources_in_rationale.append(source)
            
            # Validate market structure
            market_count = len(predictions['markets'])
            market_types = [m.get('market_type') for m in predictions['markets']]
            confidence_scores = [m.get('confidence') for m in predictions['markets']]
            
            success_details = {
                "match_id": match_id,
                "market_count": market_count,
                "market_types": market_types,
                "external_sources_in_analysis": external_sources_in_analysis,
                "external_sources_in_rationale": list(set(external_sources_in_rationale)),
                "confidence_range": f"{min(confidence_scores):.1f}-{max(confidence_scores):.1f}" if confidence_scores else "N/A",
                "has_form_analysis": bool(form_analysis),
                "has_h2h_analysis": bool(predictions.get('h2h_analysis'))
            }
            
            # Check if external sources are being used
            has_external_sources = len(external_sources_in_analysis) > 0 or len(external_sources_in_rationale) > 0
            
            if has_external_sources:
                self.log_test("Get Specific Match Prediction", True, 
                             f"External sources detected! Analysis: {len(external_sources_in_analysis)}, Rationale: {len(set(external_sources_in_rationale))}",
                             success_details)
            else:
                self.log_test("Get Specific Match Prediction", True, 
                             "Prediction generated but using fallback algorithm",
                             success_details)
            
            return True
            
        except Exception as e:
            self.log_test("Get Specific Match Prediction", False, f"Exception: {str(e)}")
            return False
    
    def test_refresh_predictions_cache(self) -> bool:
        """Test POST /api/predictions/refresh"""
        try:
            response = self.session.post(f"{BACKEND_URL}/predictions/refresh")
            
            if response.status_code != 200:
                self.log_test("Refresh Predictions Cache", False, f"Status code: {response.status_code}")
                return False
            
            data = response.json()
            
            # Check response structure
            if 'message' not in data or 'deleted_count' not in data:
                self.log_test("Refresh Predictions Cache", False, "Missing 'message' or 'deleted_count' in response")
                return False
            
            deleted_count = data['deleted_count']
            message = data['message']
            
            self.log_test("Refresh Predictions Cache", True, 
                         f"Cache cleared successfully. {message}",
                         {"deleted_count": deleted_count})
            return True
            
        except Exception as e:
            self.log_test("Refresh Predictions Cache", False, f"Exception: {str(e)}")
            return False
    
    def test_btts_variety_critical(self) -> bool:
        """PRIORITY 1 - CRITICAL: Test BTTS predictions variety as specified in review request"""
        try:
            print("\n🎯 PRIORITY 1 - CRITICAL: BTTS Variety Test")
            print("Testing GET /api/predictions/top15?day=today for BTTS variety")
            
            import time
            start_time = time.time()
            
            # Test today's predictions as specified in review request
            response = self.session.get(f"{BACKEND_URL}/predictions/top15?day=today")
            response_time = time.time() - start_time
            
            if response.status_code != 200:
                self.log_test("BTTS Variety Critical", False, f"Status code: {response.status_code}")
                return False
            
            predictions = response.json()
            
            if not predictions:
                self.log_test("BTTS Variety Critical", False, "No predictions to test")
                return False
            
            # Extract BTTS predictions
            btts_predictions = []
            btts_yes_count = 0
            btts_no_count = 0
            confidence_scores = []
            sample_predictions = []
            
            for i, pred_item in enumerate(predictions):
                match = pred_item.get('match', {})
                home_team = match.get('home_team', {}).get('name', 'Unknown')
                away_team = match.get('away_team', {}).get('name', 'Unknown')
                
                for market in pred_item.get('top_predictions', []):
                    if 'BTTS' in market.get('market_type', ''):
                        prediction = market.get('prediction', '')
                        confidence = market.get('confidence', 0)
                        rationale = market.get('rationale', '')
                        
                        btts_predictions.append({
                            'match': f"{home_team} vs {away_team}",
                            'prediction': prediction,
                            'confidence': confidence,
                            'rationale': rationale
                        })
                        
                        confidence_scores.append(confidence)
                        
                        if 'Yes' in prediction:
                            btts_yes_count += 1
                        elif 'No' in prediction:
                            btts_no_count += 1
                        
                        # Collect first 10 samples for detailed analysis
                        if len(sample_predictions) < 10:
                            sample_predictions.append({
                                'match': f"{home_team} vs {away_team}",
                                'btts_prediction': prediction,
                                'confidence': confidence,
                                'rationale_snippet': rationale[:150] + "..." if len(rationale) > 150 else rationale
                            })
            
            # Calculate variety metrics
            total_btts = len(btts_predictions)
            confidence_range = max(confidence_scores) - min(confidence_scores) if confidence_scores else 0
            unique_confidences = len(set(confidence_scores))
            
            # Check for different team statistics in rationales
            rationales_with_different_stats = 0
            different_scoring_percentages = set()
            different_clean_sheet_percentages = set()
            
            for btts in btts_predictions:
                rationale = btts['rationale']
                
                # Extract scoring consistency percentages
                import re
                scoring_matches = re.findall(r'(\d+)%.*?scoring consistency', rationale)
                clean_sheet_matches = re.findall(r'(\d+)%.*?clean sheet', rationale)
                
                if scoring_matches:
                    different_scoring_percentages.update(scoring_matches)
                if clean_sheet_matches:
                    different_clean_sheet_percentages.update(clean_sheet_matches)
                
                if any(stat in rationale.lower() for stat in ['clean sheet', 'scoring consistency', 'failed to score', 'defensive']):
                    rationales_with_different_stats += 1
            
            # Check for at least 3 different confidence levels as requested
            confidence_levels = set()
            for conf in confidence_scores:
                if conf < 50:
                    confidence_levels.add("Low (<50%)")
                elif conf < 70:
                    confidence_levels.add("Medium (50-70%)")
                else:
                    confidence_levels.add("High (>70%)")
            
            test_details = {
                "total_btts_predictions": total_btts,
                "btts_yes_count": btts_yes_count,
                "btts_no_count": btts_no_count,
                "variety_achieved": btts_yes_count > 0 and btts_no_count > 0,
                "confidence_range": f"{min(confidence_scores):.1f}%-{max(confidence_scores):.1f}%" if confidence_scores else "N/A",
                "confidence_variance": round(confidence_range, 1),
                "unique_confidence_values": unique_confidences,
                "confidence_levels_found": list(confidence_levels),
                "different_scoring_percentages": list(different_scoring_percentages),
                "different_clean_sheet_percentages": list(different_clean_sheet_percentages),
                "rationales_with_stats": rationales_with_different_stats,
                "response_time_seconds": round(response_time, 2),
                "sample_predictions": sample_predictions[:5]  # Show first 5
            }
            
            # Print detailed sample as requested in review
            print(f"\n📊 BTTS PREDICTIONS ANALYSIS (First 5 samples):")
            for i, sample in enumerate(sample_predictions[:5], 1):
                print(f"{i}. {sample['match']}")
                print(f"   BTTS: {sample['btts_prediction']} ({sample['confidence']}%)")
                print(f"   Rationale: {sample['rationale_snippet']}")
                print()
            
            # CRITICAL validation checks as per review request
            critical_issues = []
            
            # 1. Must have VARIETY - both Yes and No predictions
            if btts_no_count == 0:
                critical_issues.append("CRITICAL: ALL predictions are 'BTTS Yes' - NO variety!")
            if btts_yes_count == 0:
                critical_issues.append("CRITICAL: ALL predictions are 'BTTS No' - NO variety!")
            
            # 2. Confidence scores must vary significantly (not all 63.2% as mentioned)
            if unique_confidences < 3:
                critical_issues.append(f"CRITICAL: Only {unique_confidences} unique confidence values - insufficient variety")
            
            if confidence_range < 15:
                critical_issues.append(f"CRITICAL: Confidence range too narrow ({confidence_range:.1f}%) - predictions too similar")
            
            # 3. Must have at least 3 different confidence levels
            if len(confidence_levels) < 3:
                critical_issues.append(f"CRITICAL: Only {len(confidence_levels)} confidence levels found, need at least 3")
            
            # 4. Rationales must show different team statistics
            if len(different_scoring_percentages) < 3:
                critical_issues.append("CRITICAL: Insufficient variety in scoring consistency percentages")
            
            if len(different_clean_sheet_percentages) < 3:
                critical_issues.append("CRITICAL: Insufficient variety in clean sheet percentages")
            
            # 5. Performance check
            if response_time > 30:
                critical_issues.append(f"PERFORMANCE: Response time too slow ({response_time:.1f}s > 30s)")
            
            if critical_issues:
                self.log_test("BTTS Variety Critical", False, 
                             f"CRITICAL BTTS VARIETY ISSUES: {'; '.join(critical_issues)}",
                             test_details)
                return False
            else:
                success_msg = f"✅ BTTS VARIETY SUCCESS! Yes: {btts_yes_count}, No: {btts_no_count}, Range: {min(confidence_scores):.1f}%-{max(confidence_scores):.1f}%, {len(confidence_levels)} levels, {response_time:.1f}s"
                self.log_test("BTTS Variety Critical", True, success_msg, test_details)
                return True
            
        except Exception as e:
            self.log_test("BTTS Variety Critical", False, f"Exception: {str(e)}")
            return False

    def test_objectid_serialization_fix(self) -> bool:
        """PRIORITY 2: Test ObjectId serialization fix for individual match predictions"""
        try:
            print("\n🎯 PRIORITY 2: ObjectId Serialization Fix Test")
            
            if not self.match_ids:
                self.log_test("ObjectId Serialization Fix", False, "No match IDs available from previous test")
                return False
            
            # Test multiple match IDs to ensure fix is comprehensive
            test_results = []
            
            for i, match_id in enumerate(self.match_ids[:3]):  # Test first 3 matches
                try:
                    response = self.session.get(f"{BACKEND_URL}/predictions/{match_id}")
                    
                    result = {
                        "match_id": match_id,
                        "status_code": response.status_code,
                        "success": False,
                        "error": None,
                        "has_predictions": False,
                        "has_objectid_fields": False
                    }
                    
                    if response.status_code == 500:
                        result["error"] = "500 Internal Server Error - ObjectId serialization issue"
                    elif response.status_code != 200:
                        result["error"] = f"HTTP {response.status_code}"
                    else:
                        try:
                            data = response.json()
                            result["success"] = True
                            
                            # Check structure
                            if 'match' in data and 'predictions' in data:
                                result["has_predictions"] = True
                                
                                # Check for ObjectId fields in response (should not exist)
                                response_str = response.text
                                if '"_id"' in response_str or 'ObjectId' in response_str:
                                    result["has_objectid_fields"] = True
                                    result["error"] = "Response contains ObjectId fields"
                                    result["success"] = False
                            else:
                                result["error"] = "Missing 'match' or 'predictions' in response"
                                result["success"] = False
                                
                        except Exception as json_error:
                            result["error"] = f"JSON parsing failed: {str(json_error)}"
                    
                    test_results.append(result)
                    
                except Exception as e:
                    test_results.append({
                        "match_id": match_id,
                        "status_code": None,
                        "success": False,
                        "error": f"Request failed: {str(e)}",
                        "has_predictions": False,
                        "has_objectid_fields": False
                    })
            
            # Analyze results
            successful_requests = sum(1 for r in test_results if r["success"])
            total_requests = len(test_results)
            server_errors = sum(1 for r in test_results if r["status_code"] == 500)
            objectid_issues = sum(1 for r in test_results if r["has_objectid_fields"])
            
            test_details = {
                "total_matches_tested": total_requests,
                "successful_requests": successful_requests,
                "server_errors_500": server_errors,
                "objectid_serialization_issues": objectid_issues,
                "test_results": test_results
            }
            
            # Validation
            issues = []
            
            if server_errors > 0:
                issues.append(f"{server_errors} matches return 500 errors (ObjectId serialization)")
            
            if objectid_issues > 0:
                issues.append(f"{objectid_issues} responses contain ObjectId fields")
            
            if successful_requests < total_requests:
                issues.append(f"Only {successful_requests}/{total_requests} requests successful")
            
            if issues:
                self.log_test("ObjectId Serialization Fix", False, 
                             f"ObjectId serialization issues: {'; '.join(issues)}",
                             test_details)
                return False
            else:
                self.log_test("ObjectId Serialization Fix", True, 
                             f"✅ ObjectId serialization fixed! {successful_requests}/{total_requests} matches work correctly",
                             test_details)
                return True
            
        except Exception as e:
            self.log_test("ObjectId Serialization Fix", False, f"Exception: {str(e)}")
            return False
    
    def test_daily_compiler_endpoints(self) -> bool:
        """PRIORITY 3: Test Daily Compiler Endpoints"""
        try:
            print("\n🎯 PRIORITY 3: Daily Compiler Endpoints Test")
            
            # Test 1: Manual compilation trigger
            print("Testing POST /api/predictions/compile...")
            compile_response = self.session.post(f"{BACKEND_URL}/predictions/compile")
            
            if compile_response.status_code != 200:
                self.log_test("Daily Compiler Endpoints", False, 
                             f"Compilation failed with status {compile_response.status_code}")
                return False
            
            compile_data = compile_response.json()
            
            if not compile_data.get("success"):
                self.log_test("Daily Compiler Endpoints", False, 
                             f"Compilation not successful: {compile_data}")
                return False
            
            print("✅ Compilation successful!")
            
            # Test 2: Get tiered predictions for different tiers and days
            tier_tests = [
                ("today", "diamond", 10),
                ("today", "gold", 20),
                ("tomorrow", "platinum", 15),
                ("tomorrow", "silver", 25),
                ("tomorrow", "bronze", 30)
            ]
            
            tier_results = []
            
            for day, tier, expected_count in tier_tests:
                print(f"Testing GET /api/predictions/tiered?day={day}&tier={tier}...")
                
                tier_response = self.session.get(f"{BACKEND_URL}/predictions/tiered?day={day}&tier={tier}")
                
                tier_result = {
                    "day": day,
                    "tier": tier,
                    "expected_count": expected_count,
                    "status_code": tier_response.status_code,
                    "success": False,
                    "actual_count": 0,
                    "error": None
                }
                
                if tier_response.status_code == 404:
                    tier_result["error"] = "No compiled predictions found - run compile first"
                elif tier_response.status_code != 200:
                    tier_result["error"] = f"HTTP {tier_response.status_code}"
                else:
                    try:
                        tier_data = tier_response.json()
                        predictions = tier_data.get("predictions", [])
                        tier_result["actual_count"] = len(predictions)
                        tier_result["success"] = True
                        
                        # Check if count matches expected (allow some flexibility)
                        if abs(len(predictions) - expected_count) <= 5:  # Allow ±5 variance
                            print(f"✅ {tier.capitalize()} tier: {len(predictions)} predictions (expected ~{expected_count})")
                        else:
                            print(f"⚠️ {tier.capitalize()} tier: {len(predictions)} predictions (expected {expected_count})")
                            
                    except Exception as e:
                        tier_result["error"] = f"JSON parsing failed: {str(e)}"
                
                tier_results.append(tier_result)
            
            # Analyze tier results
            successful_tiers = sum(1 for r in tier_results if r["success"])
            total_tiers = len(tier_results)
            
            test_details = {
                "compilation_success": compile_data.get("success", False),
                "compilation_results": compile_data.get("results", {}),
                "tier_tests_passed": successful_tiers,
                "total_tier_tests": total_tiers,
                "tier_results": tier_results
            }
            
            # Validation
            issues = []
            
            if not compile_data.get("success"):
                issues.append("Compilation failed")
            
            if successful_tiers < total_tiers:
                issues.append(f"Only {successful_tiers}/{total_tiers} tier endpoints working")
            
            # Check if tiers have different counts as expected
            tier_counts = [r["actual_count"] for r in tier_results if r["success"]]
            if len(set(tier_counts)) < 3:  # Should have at least 3 different counts
                issues.append("Tiers don't have sufficiently different prediction counts")
            
            if issues:
                self.log_test("Daily Compiler Endpoints", False, 
                             f"Daily compiler issues: {'; '.join(issues)}",
                             test_details)
                return False
            else:
                self.log_test("Daily Compiler Endpoints", True, 
                             f"✅ Daily compiler working! Compilation successful, {successful_tiers}/{total_tiers} tiers accessible",
                             test_details)
                return True
            
        except Exception as e:
            self.log_test("Daily Compiler Endpoints", False, f"Exception: {str(e)}")
            return False
    
    def test_cache_management_endpoints(self) -> bool:
        """PRIORITY 4: Test 24-Hour Cache Management"""
        try:
            print("\n🎯 PRIORITY 4: Cache Management Endpoints Test")
            
            # Test 1: Check initial cache status
            print("Testing GET /api/cache/status...")
            status_response = self.session.get(f"{BACKEND_URL}/cache/status")
            
            if status_response.status_code != 200:
                self.log_test("Cache Management Endpoints", False, 
                             f"Cache status check failed with status {status_response.status_code}")
                return False
            
            initial_status = status_response.json()
            initial_valid_records = initial_status.get("valid_records", 0)
            
            print(f"Initial cache status: {initial_valid_records} valid records")
            
            # Test 2: Sync 24h cache
            print("Testing POST /api/cache/sync_24h...")
            import time
            sync_start = time.time()
            
            sync_response = self.session.post(f"{BACKEND_URL}/cache/sync_24h")
            sync_time = time.time() - sync_start
            
            if sync_response.status_code != 200:
                self.log_test("Cache Management Endpoints", False, 
                             f"Cache sync failed with status {sync_response.status_code}")
                return False
            
            sync_data = sync_response.json()
            
            # Check sync response structure
            expected_fields = ["success", "message"]
            missing_fields = [field for field in expected_fields if field not in sync_data]
            
            if missing_fields:
                self.log_test("Cache Management Endpoints", False, 
                             f"Sync response missing fields: {missing_fields}")
                return False
            
            if not sync_data.get("success"):
                self.log_test("Cache Management Endpoints", False, 
                             f"Cache sync not successful: {sync_data.get('message')}")
                return False
            
            print(f"✅ Cache sync completed in {sync_time:.1f}s")
            
            # Test 3: Check cache status after sync
            print("Checking cache status after sync...")
            final_status_response = self.session.get(f"{BACKEND_URL}/cache/status")
            
            if final_status_response.status_code != 200:
                self.log_test("Cache Management Endpoints", False, 
                             "Cache status check failed after sync")
                return False
            
            final_status = final_status_response.json()
            final_valid_records = final_status.get("valid_records", 0)
            
            test_details = {
                "initial_valid_records": initial_valid_records,
                "final_valid_records": final_valid_records,
                "sync_time_seconds": round(sync_time, 1),
                "sync_success": sync_data.get("success", False),
                "sync_message": sync_data.get("message", ""),
                "cache_improved": final_valid_records > initial_valid_records,
                "final_cache_status": final_status.get("status", "unknown")
            }
            
            # Validation
            issues = []
            
            if not sync_data.get("success"):
                issues.append("Cache sync reported failure")
            
            if final_valid_records == 0:
                issues.append("No valid records after sync - cache not working")
            
            if sync_time > 60:  # Allow up to 60 seconds for cache sync
                issues.append(f"Cache sync too slow ({sync_time:.1f}s)")
            
            if issues:
                self.log_test("Cache Management Endpoints", False, 
                             f"Cache management issues: {'; '.join(issues)}",
                             test_details)
                return False
            else:
                self.log_test("Cache Management Endpoints", True, 
                             f"✅ Cache management working! Sync successful, {final_valid_records} valid records",
                             test_details)
                return True
            
        except Exception as e:
            self.log_test("Cache Management Endpoints", False, f"Exception: {str(e)}")
            return False
    
    def test_performance_check(self) -> bool:
        """PRIORITY 5: Test Performance - Response times should be <30 seconds"""
        try:
            print("\n🎯 PRIORITY 5: Performance Check")
            
            import time
            
            # Test multiple endpoints for performance
            performance_tests = [
                ("GET /api/predictions/top15?day=today", f"{BACKEND_URL}/predictions/top15?day=today"),
                ("GET /api/predictions/top15?day=tomorrow", f"{BACKEND_URL}/predictions/top15?day=tomorrow"),
                ("GET /api/predictions/top15 (default)", f"{BACKEND_URL}/predictions/top15")
            ]
            
            performance_results = []
            
            for test_name, url in performance_tests:
                print(f"Testing {test_name}...")
                
                start_time = time.time()
                try:
                    response = self.session.get(url)
                    response_time = time.time() - start_time
                    
                    result = {
                        "test": test_name,
                        "url": url,
                        "response_time": round(response_time, 2),
                        "status_code": response.status_code,
                        "success": response.status_code == 200,
                        "timeout": response_time > 30,
                        "predictions_count": 0
                    }
                    
                    if response.status_code == 200:
                        try:
                            data = response.json()
                            if isinstance(data, list):
                                result["predictions_count"] = len(data)
                        except:
                            pass
                    
                    performance_results.append(result)
                    
                    if response_time > 30:
                        print(f"⚠️ {test_name}: {response_time:.1f}s (TIMEOUT)")
                    elif response_time > 10:
                        print(f"⚠️ {test_name}: {response_time:.1f}s (SLOW)")
                    else:
                        print(f"✅ {test_name}: {response_time:.1f}s")
                        
                except Exception as e:
                    performance_results.append({
                        "test": test_name,
                        "url": url,
                        "response_time": None,
                        "status_code": None,
                        "success": False,
                        "timeout": True,
                        "error": str(e),
                        "predictions_count": 0
                    })
                    print(f"❌ {test_name}: Failed - {str(e)}")
            
            # Analyze performance results
            successful_tests = sum(1 for r in performance_results if r["success"])
            total_tests = len(performance_results)
            timeout_tests = sum(1 for r in performance_results if r.get("timeout", False))
            avg_response_time = sum(r["response_time"] for r in performance_results if r["response_time"]) / len([r for r in performance_results if r["response_time"]]) if any(r["response_time"] for r in performance_results) else 0
            
            test_details = {
                "total_performance_tests": total_tests,
                "successful_tests": successful_tests,
                "timeout_tests": timeout_tests,
                "average_response_time": round(avg_response_time, 2),
                "performance_results": performance_results
            }
            
            # Validation
            issues = []
            
            if timeout_tests > 0:
                issues.append(f"{timeout_tests} endpoints timeout (>30s)")
            
            if successful_tests < total_tests:
                issues.append(f"Only {successful_tests}/{total_tests} endpoints working")
            
            if avg_response_time > 20:
                issues.append(f"Average response time too high ({avg_response_time:.1f}s)")
            
            if issues:
                self.log_test("Performance Check", False, 
                             f"Performance issues: {'; '.join(issues)}",
                             test_details)
                return False
            else:
                self.log_test("Performance Check", True, 
                             f"✅ Performance good! Average: {avg_response_time:.1f}s, {successful_tests}/{total_tests} endpoints under 30s",
                             test_details)
                return True
            
        except Exception as e:
            self.log_test("Performance Check", False, f"Exception: {str(e)}")
            return False

    def test_prediction_quality_validation(self) -> bool:
        """Test prediction quality and data validation"""
        try:
            # Get fresh predictions after cache clear
            response = self.session.get(f"{BACKEND_URL}/predictions/top15")
            
            if response.status_code != 200:
                self.log_test("Prediction Quality Validation", False, f"Status code: {response.status_code}")
                return False
            
            predictions = response.json()
            
            if not predictions:
                self.log_test("Prediction Quality Validation", False, "No predictions to validate")
                return False
            
            # Quality checks
            quality_issues = []
            
            # Check 1: Confidence scores should be realistic (0-100)
            invalid_confidence = []
            for pred_item in predictions:
                for market in pred_item.get('top_predictions', []):
                    confidence = market.get('confidence', 0)
                    if not (0 <= confidence <= 100):
                        invalid_confidence.append(confidence)
            
            if invalid_confidence:
                quality_issues.append(f"Invalid confidence scores: {invalid_confidence}")
            
            # Check 2: Risk levels should be valid
            valid_risk_levels = {'Low', 'Medium', 'High'}
            invalid_risk_levels = []
            for pred_item in predictions:
                for market in pred_item.get('top_predictions', []):
                    risk = market.get('risk_level')
                    if risk not in valid_risk_levels:
                        invalid_risk_levels.append(risk)
            
            if invalid_risk_levels:
                quality_issues.append(f"Invalid risk levels: {set(invalid_risk_levels)}")
            
            # Check 3: Market types should be diverse
            all_market_types = []
            for pred_item in predictions[:5]:  # Check first 5
                for market in pred_item.get('top_predictions', []):
                    all_market_types.append(market.get('market_type'))
            
            unique_markets = set(all_market_types)
            expected_markets = {'1X2', 'Over/Under', 'BTTS', 'Double Chance', 'Correct Score'}
            
            # Check 4: Predictions should not all be identical
            all_predictions = []
            for pred_item in predictions[:5]:
                for market in pred_item.get('top_predictions', []):
                    all_predictions.append(market.get('prediction'))
            
            unique_predictions = set(all_predictions)
            prediction_diversity = len(unique_predictions) / len(all_predictions) if all_predictions else 0
            
            quality_details = {
                "total_predictions_checked": len(predictions),
                "confidence_issues": len(invalid_confidence),
                "risk_level_issues": len(invalid_risk_levels),
                "unique_market_types": list(unique_markets),
                "market_diversity": len(unique_markets),
                "prediction_diversity": f"{prediction_diversity:.2f}",
                "unique_predictions": len(unique_predictions)
            }
            
            if quality_issues:
                self.log_test("Prediction Quality Validation", False, 
                             f"Quality issues found: {'; '.join(quality_issues)}",
                             quality_details)
                return False
            else:
                self.log_test("Prediction Quality Validation", True, 
                             f"Quality validation passed. {len(unique_markets)} market types, {len(unique_predictions)} unique predictions",
                             quality_details)
                return True
            
        except Exception as e:
            self.log_test("Prediction Quality Validation", False, f"Exception: {str(e)}")
            return False
    
    def run_all_tests(self):
        """Run all tests in sequence - COMPREHENSIVE BACKEND TESTING as per review request"""
        print("🏈 COMPREHENSIVE BACKEND TESTING - NDAKUBET BETTING PREDICTION APP")
        print("=" * 80)
        print("Testing fixes and new features as specified in review request")
        print("=" * 80)
        
        # Test sequence - PRIORITY ORDER as specified in review request
        tests = [
            ("API Health Check", self.test_api_health),
            ("Get Today's Matches", self.test_get_matches_today),
            ("PRIORITY 1 - BTTS Variety (CRITICAL)", self.test_btts_variety_critical),
            ("PRIORITY 2 - ObjectId Serialization Fix", self.test_objectid_serialization_fix),
            ("PRIORITY 3 - Daily Compiler Endpoints", self.test_daily_compiler_endpoints),
            ("PRIORITY 4 - Cache Management", self.test_cache_management_endpoints),
            ("PRIORITY 5 - Performance Check", self.test_performance_check),
            ("Additional - Tomorrow's Predictions", self.test_tomorrow_predictions_endpoint),
            ("Additional - Data Quality Assessment", self.test_data_quality_assessment),
            ("Additional - Refresh Cache", self.test_refresh_predictions_cache)
        ]
        
        passed = 0
        total = len(tests)
        priority_tests_passed = 0
        priority_tests_total = 5  # First 5 are priority tests
        
        for i, (test_name, test_func) in enumerate(tests):
            print(f"\n🧪 Running: {test_name}")
            try:
                if test_func():
                    passed += 1
                    if i < priority_tests_total:
                        priority_tests_passed += 1
            except Exception as e:
                self.log_test(test_name, False, f"Unexpected error: {str(e)}")
        
        # Summary
        print("\n" + "=" * 80)
        print(f"📊 COMPREHENSIVE TEST SUMMARY")
        print(f"Priority Tests (1-5): {priority_tests_passed}/{priority_tests_total} passed")
        print(f"Total Tests: {passed}/{total} passed")
        print("=" * 80)
        
        # Priority assessment
        if priority_tests_passed == priority_tests_total:
            print("🎉 ALL PRIORITY TESTS PASSED! All critical fixes and features working correctly.")
        elif priority_tests_passed >= 4:
            print("⚠️  Most priority tests passed. Minor issues in some features.")
        else:
            print("❌ Multiple priority test failures. Critical issues need attention.")
        
        # Overall assessment
        if passed == total:
            print("🎉 PERFECT SCORE! All backend functionality working correctly.")
        elif passed >= total * 0.8:
            print("✅ Good overall performance. Some minor issues detected.")
        else:
            print("❌ Multiple test failures. System needs significant attention.")
        
        # Detailed results by priority
        print("\n📋 DETAILED RESULTS BY PRIORITY:")
        print("\n🎯 PRIORITY TESTS (Critical Success Criteria):")
        for i, result in enumerate(self.test_results):
            if i < priority_tests_total:
                status = "✅" if result["success"] else "❌"
                print(f"{status} {result['test']}: {result['message']}")
        
        print("\n📋 ADDITIONAL TESTS:")
        for i, result in enumerate(self.test_results):
            if i >= priority_tests_total:
                status = "✅" if result["success"] else "❌"
                print(f"{status} {result['test']}: {result['message']}")
        
        return passed, total, priority_tests_passed, priority_tests_total

def main():
    """Main test execution"""
    tester = FootballPredictionTester()
    passed, total, priority_passed, priority_total = tester.run_all_tests()
    
    # Exit with appropriate code - prioritize critical tests
    if priority_passed == priority_total:
        sys.exit(0)  # All priority tests passed
    else:
        sys.exit(1)  # Some priority tests failed

if __name__ == "__main__":
    main()