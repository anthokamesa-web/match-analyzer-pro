#!/usr/bin/env python3
"""
BTTS Prediction Variety Testing Suite
Tests the enhanced BTTS (Both Teams to Score) predictions for variety across different matches
"""

import requests
import json
import sys
from datetime import datetime
from typing import Dict, List, Any, Optional
from collections import defaultdict

# Backend URL from environment
BACKEND_URL = "https://match-analyzer-pro-30.preview.emergentagent.com/api"

class BTTSVarietyTester:
    def __init__(self):
        self.session = requests.Session()
        self.session.timeout = 60  # Longer timeout for prediction generation
        self.test_results = []
        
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
    
    def test_btts_prediction_variety(self) -> bool:
        """Test BTTS predictions for variety across different matches"""
        try:
            print("🔍 Fetching predictions to analyze BTTS variety...")
            
            # Get tomorrow's predictions (25 matches)
            response = self.session.get(f"{BACKEND_URL}/predictions/top15?day=tomorrow")
            
            if response.status_code != 200:
                self.log_test("BTTS Prediction Variety", False, f"API returned status {response.status_code}")
                return False
            
            predictions = response.json()
            
            if not predictions:
                self.log_test("BTTS Prediction Variety", False, "No predictions returned")
                return False
            
            print(f"📊 Analyzing BTTS predictions from {len(predictions)} matches...")
            
            # Extract BTTS predictions
            btts_predictions = []
            btts_yes_count = 0
            btts_no_count = 0
            confidence_scores = []
            rationales = []
            
            for i, pred_item in enumerate(predictions):
                match = pred_item.get('match', {})
                home_team = match.get('home_team', {}).get('name', 'Unknown')
                away_team = match.get('away_team', {}).get('name', 'Unknown')
                
                # Find BTTS market
                btts_market = None
                for market in pred_item.get('top_predictions', []):
                    market_type = market.get('market_type', '').upper()
                    if 'BTTS' in market_type or 'BOTH TEAMS' in market_type:
                        btts_market = market
                        break
                
                if btts_market:
                    prediction = btts_market.get('prediction', '')
                    confidence = btts_market.get('confidence', 0)
                    rationale = btts_market.get('rationale', '')
                    
                    btts_predictions.append({
                        'match_index': i + 1,
                        'home_team': home_team,
                        'away_team': away_team,
                        'prediction': prediction,
                        'confidence': confidence,
                        'rationale': rationale
                    })
                    
                    confidence_scores.append(confidence)
                    rationales.append(rationale)
                    
                    if 'YES' in prediction.upper():
                        btts_yes_count += 1
                    elif 'NO' in prediction.upper():
                        btts_no_count += 1
            
            # Analyze variety
            total_btts = len(btts_predictions)
            unique_confidences = len(set(confidence_scores))
            confidence_range = max(confidence_scores) - min(confidence_scores) if confidence_scores else 0
            
            # Check for specific statistics in rationales
            rationale_stats = {
                'h2h_percentage': 0,
                'clean_sheets': 0,
                'goals_scored': 0,
                'avg_goals': 0,
                'scoring_consistently': 0,
                'defensive_vulnerability': 0
            }
            
            for rationale in rationales:
                rationale_lower = rationale.lower()
                if 'h2h' in rationale_lower and '%' in rationale_lower:
                    rationale_stats['h2h_percentage'] += 1
                if 'clean sheet' in rationale_lower:
                    rationale_stats['clean_sheets'] += 1
                if 'goals scored' in rationale_lower or 'avg' in rationale_lower:
                    rationale_stats['goals_scored'] += 1
                if 'avg' in rationale_lower and 'goal' in rationale_lower:
                    rationale_stats['avg_goals'] += 1
                if 'scoring' in rationale_lower and ('consistent' in rationale_lower or 'tendency' in rationale_lower):
                    rationale_stats['scoring_consistently'] += 1
                if 'defensive' in rationale_lower or 'vulnerab' in rationale_lower:
                    rationale_stats['defensive_vulnerability'] += 1
            
            # Detailed analysis
            analysis_details = {
                "total_matches_analyzed": len(predictions),
                "btts_predictions_found": total_btts,
                "btts_yes_predictions": btts_yes_count,
                "btts_no_predictions": btts_no_count,
                "yes_no_ratio": f"{btts_yes_count}:{btts_no_count}",
                "unique_confidence_scores": unique_confidences,
                "confidence_range": f"{min(confidence_scores):.1f}% - {max(confidence_scores):.1f}%",
                "confidence_variance": round(confidence_range, 1),
                "rationale_statistics": rationale_stats,
                "sample_predictions": btts_predictions[:5]  # First 5 for review
            }
            
            # Print detailed BTTS analysis
            print(f"\n📈 BTTS PREDICTION ANALYSIS:")
            print(f"   Total matches: {len(predictions)}")
            print(f"   BTTS predictions found: {total_btts}")
            print(f"   BTTS Yes: {btts_yes_count} | BTTS No: {btts_no_count}")
            print(f"   Confidence range: {min(confidence_scores):.1f}% - {max(confidence_scores):.1f}%")
            print(f"   Unique confidence values: {unique_confidences}")
            print(f"   Rationale with H2H stats: {rationale_stats['h2h_percentage']}")
            print(f"   Rationale with clean sheets: {rationale_stats['clean_sheets']}")
            
            # Show sample predictions
            print(f"\n🎯 SAMPLE BTTS PREDICTIONS:")
            for i, pred in enumerate(btts_predictions[:8]):  # Show first 8
                print(f"   {i+1}. {pred['home_team']} vs {pred['away_team']}")
                print(f"      Prediction: {pred['prediction']} ({pred['confidence']:.1f}%)")
                print(f"      Rationale: {pred['rationale'][:100]}...")
                print()
            
            # Validation criteria
            issues = []
            
            # 1. Check for variety in Yes/No predictions
            if btts_yes_count == 0 or btts_no_count == 0:
                issues.append(f"No variety in BTTS predictions - all are {'Yes' if btts_yes_count > 0 else 'No'}")
            
            # 2. Check confidence variety
            if unique_confidences < total_btts * 0.5:
                issues.append(f"Low confidence variety - only {unique_confidences} unique values from {total_btts} predictions")
            
            # 3. Check confidence range
            if confidence_range < 15:
                issues.append(f"Confidence range too narrow - only {confidence_range:.1f}% spread")
            
            # 4. Check for statistical rationales
            if rationale_stats['h2h_percentage'] < total_btts * 0.3:
                issues.append(f"Insufficient H2H statistics in rationales - only {rationale_stats['h2h_percentage']} out of {total_btts}")
            
            # 5. Check for team-specific stats
            team_stats_count = rationale_stats['goals_scored'] + rationale_stats['clean_sheets']
            if team_stats_count < total_btts * 0.5:
                issues.append(f"Insufficient team-specific statistics - only {team_stats_count} out of {total_btts}")
            
            if issues:
                self.log_test("BTTS Prediction Variety", False, 
                             f"BTTS variety issues found: {'; '.join(issues)}",
                             analysis_details)
                return False
            else:
                self.log_test("BTTS Prediction Variety", True, 
                             f"✅ BTTS predictions show good variety: {btts_yes_count} Yes, {btts_no_count} No, {unique_confidences} unique confidences, {confidence_range:.1f}% range",
                             analysis_details)
                return True
            
        except Exception as e:
            self.log_test("BTTS Prediction Variety", False, f"Exception: {str(e)}")
            return False
    
    def test_btts_rationale_quality(self) -> bool:
        """Test quality and variety of BTTS rationales"""
        try:
            print("🔍 Testing BTTS rationale quality and statistics...")
            
            response = self.session.get(f"{BACKEND_URL}/predictions/top15?day=tomorrow")
            
            if response.status_code != 200:
                self.log_test("BTTS Rationale Quality", False, f"API returned status {response.status_code}")
                return False
            
            predictions = response.json()
            
            # Extract BTTS rationales
            btts_rationales = []
            for pred_item in predictions:
                for market in pred_item.get('top_predictions', []):
                    if 'BTTS' in market.get('market_type', '').upper():
                        rationale = market.get('rationale', '')
                        prediction = market.get('prediction', '')
                        confidence = market.get('confidence', 0)
                        
                        match = pred_item.get('match', {})
                        home_team = match.get('home_team', {}).get('name', 'Unknown')
                        away_team = match.get('away_team', {}).get('name', 'Unknown')
                        
                        btts_rationales.append({
                            'teams': f"{home_team} vs {away_team}",
                            'prediction': prediction,
                            'confidence': confidence,
                            'rationale': rationale
                        })
            
            # Analyze rationale content
            quality_metrics = {
                'contains_percentages': 0,
                'contains_h2h_data': 0,
                'contains_team_stats': 0,
                'contains_clean_sheet_data': 0,
                'contains_scoring_data': 0,
                'contains_specific_numbers': 0,
                'unique_rationales': 0
            }
            
            unique_rationales = set()
            
            for item in btts_rationales:
                rationale = item['rationale'].lower()
                unique_rationales.add(item['rationale'])
                
                if '%' in rationale:
                    quality_metrics['contains_percentages'] += 1
                if 'h2h' in rationale or 'head' in rationale:
                    quality_metrics['contains_h2h_data'] += 1
                if 'home' in rationale and 'away' in rationale and ('avg' in rationale or 'goal' in rationale):
                    quality_metrics['contains_team_stats'] += 1
                if 'clean sheet' in rationale:
                    quality_metrics['contains_clean_sheet_data'] += 1
                if 'scor' in rationale and ('avg' in rationale or 'goal' in rationale):
                    quality_metrics['contains_scoring_data'] += 1
                
                # Check for specific numbers (goals, percentages, etc.)
                import re
                if re.search(r'\d+\.?\d*', rationale):
                    quality_metrics['contains_specific_numbers'] += 1
            
            quality_metrics['unique_rationales'] = len(unique_rationales)
            
            total_rationales = len(btts_rationales)
            
            quality_details = {
                "total_btts_rationales": total_rationales,
                "quality_metrics": quality_metrics,
                "quality_percentages": {
                    "with_percentages": f"{(quality_metrics['contains_percentages']/total_rationales*100):.1f}%" if total_rationales > 0 else "0%",
                    "with_h2h_data": f"{(quality_metrics['contains_h2h_data']/total_rationales*100):.1f}%" if total_rationales > 0 else "0%",
                    "with_team_stats": f"{(quality_metrics['contains_team_stats']/total_rationales*100):.1f}%" if total_rationales > 0 else "0%",
                    "with_clean_sheets": f"{(quality_metrics['contains_clean_sheet_data']/total_rationales*100):.1f}%" if total_rationales > 0 else "0%",
                    "unique_rationales": f"{(quality_metrics['unique_rationales']/total_rationales*100):.1f}%" if total_rationales > 0 else "0%"
                },
                "sample_rationales": [item['rationale'] for item in btts_rationales[:3]]
            }
            
            print(f"\n📊 BTTS RATIONALE QUALITY ANALYSIS:")
            print(f"   Total BTTS rationales: {total_rationales}")
            print(f"   With percentages: {quality_metrics['contains_percentages']} ({(quality_metrics['contains_percentages']/total_rationales*100):.1f}%)")
            print(f"   With H2H data: {quality_metrics['contains_h2h_data']} ({(quality_metrics['contains_h2h_data']/total_rationales*100):.1f}%)")
            print(f"   With team stats: {quality_metrics['contains_team_stats']} ({(quality_metrics['contains_team_stats']/total_rationales*100):.1f}%)")
            print(f"   With clean sheet data: {quality_metrics['contains_clean_sheet_data']} ({(quality_metrics['contains_clean_sheet_data']/total_rationales*100):.1f}%)")
            print(f"   Unique rationales: {quality_metrics['unique_rationales']} ({(quality_metrics['unique_rationales']/total_rationales*100):.1f}%)")
            
            # Validation
            issues = []
            
            if quality_metrics['contains_percentages'] < total_rationales * 0.5:
                issues.append("Less than 50% of rationales contain percentage statistics")
            
            if quality_metrics['contains_h2h_data'] < total_rationales * 0.3:
                issues.append("Less than 30% of rationales contain H2H data")
            
            if quality_metrics['unique_rationales'] < total_rationales * 0.7:
                issues.append("Less than 70% of rationales are unique")
            
            if quality_metrics['contains_team_stats'] < total_rationales * 0.4:
                issues.append("Less than 40% of rationales contain team-specific statistics")
            
            if issues:
                self.log_test("BTTS Rationale Quality", False, 
                             f"Rationale quality issues: {'; '.join(issues)}",
                             quality_details)
                return False
            else:
                self.log_test("BTTS Rationale Quality", True, 
                             f"✅ BTTS rationales show good quality and variety",
                             quality_details)
                return True
            
        except Exception as e:
            self.log_test("BTTS Rationale Quality", False, f"Exception: {str(e)}")
            return False
    
    def test_btts_confidence_distribution(self) -> bool:
        """Test BTTS confidence score distribution for variety"""
        try:
            print("🔍 Testing BTTS confidence score distribution...")
            
            response = self.session.get(f"{BACKEND_URL}/predictions/top15?day=tomorrow")
            
            if response.status_code != 200:
                self.log_test("BTTS Confidence Distribution", False, f"API returned status {response.status_code}")
                return False
            
            predictions = response.json()
            
            # Extract BTTS confidence scores
            btts_confidences = []
            btts_predictions_by_confidence = defaultdict(list)
            
            for pred_item in predictions:
                match = pred_item.get('match', {})
                home_team = match.get('home_team', {}).get('name', 'Unknown')
                away_team = match.get('away_team', {}).get('name', 'Unknown')
                
                for market in pred_item.get('top_predictions', []):
                    if 'BTTS' in market.get('market_type', '').upper():
                        confidence = market.get('confidence', 0)
                        prediction = market.get('prediction', '')
                        
                        btts_confidences.append(confidence)
                        btts_predictions_by_confidence[prediction].append(confidence)
            
            if not btts_confidences:
                self.log_test("BTTS Confidence Distribution", False, "No BTTS predictions found")
                return False
            
            # Analyze distribution
            min_conf = min(btts_confidences)
            max_conf = max(btts_confidences)
            avg_conf = sum(btts_confidences) / len(btts_confidences)
            unique_conf = len(set(btts_confidences))
            
            # Create confidence ranges
            ranges = {
                '50-60%': [c for c in btts_confidences if 50 <= c < 60],
                '60-70%': [c for c in btts_confidences if 60 <= c < 70],
                '70-80%': [c for c in btts_confidences if 70 <= c < 80],
                '80-90%': [c for c in btts_confidences if 80 <= c < 90],
                '90-100%': [c for c in btts_confidences if 90 <= c <= 100]
            }
            
            distribution_details = {
                "total_btts_predictions": len(btts_confidences),
                "confidence_range": f"{min_conf:.1f}% - {max_conf:.1f}%",
                "average_confidence": f"{avg_conf:.1f}%",
                "unique_confidence_scores": unique_conf,
                "confidence_distribution": {k: len(v) for k, v in ranges.items()},
                "predictions_by_type": {k: f"{len(v)} predictions, avg {sum(v)/len(v):.1f}%" if v else "0 predictions" 
                                      for k, v in btts_predictions_by_confidence.items()},
                "variance": round(max_conf - min_conf, 1)
            }
            
            print(f"\n📊 BTTS CONFIDENCE DISTRIBUTION:")
            print(f"   Total BTTS predictions: {len(btts_confidences)}")
            print(f"   Confidence range: {min_conf:.1f}% - {max_conf:.1f}%")
            print(f"   Average confidence: {avg_conf:.1f}%")
            print(f"   Unique confidence scores: {unique_conf}")
            print(f"   Distribution by ranges:")
            for range_name, values in ranges.items():
                if values:
                    print(f"     {range_name}: {len(values)} predictions")
            
            # Validation
            issues = []
            
            # Check for sufficient variety
            if unique_conf < len(btts_confidences) * 0.5:
                issues.append(f"Low confidence variety - only {unique_conf} unique values from {len(btts_confidences)} predictions")
            
            # Check for reasonable range
            if (max_conf - min_conf) < 15:
                issues.append(f"Confidence range too narrow - only {max_conf - min_conf:.1f}% spread")
            
            # Check distribution across ranges
            populated_ranges = sum(1 for v in ranges.values() if v)
            if populated_ranges < 3:
                issues.append(f"Poor distribution - only {populated_ranges} confidence ranges populated")
            
            # Check for extreme clustering
            largest_range = max(len(v) for v in ranges.values())
            if largest_range > len(btts_confidences) * 0.8:
                issues.append("Over 80% of predictions clustered in single confidence range")
            
            if issues:
                self.log_test("BTTS Confidence Distribution", False, 
                             f"Confidence distribution issues: {'; '.join(issues)}",
                             distribution_details)
                return False
            else:
                self.log_test("BTTS Confidence Distribution", True, 
                             f"✅ Good BTTS confidence distribution: {unique_conf} unique scores, {max_conf - min_conf:.1f}% range",
                             distribution_details)
                return True
            
        except Exception as e:
            self.log_test("BTTS Confidence Distribution", False, f"Exception: {str(e)}")
            return False
    
    def test_cached_vs_fresh_predictions(self) -> bool:
        """Test if predictions are using cached data (should return quickly if cached)"""
        try:
            print("🔍 Testing cached vs fresh prediction performance...")
            
            import time
            
            # First call - might be slow (generating predictions)
            start_time = time.time()
            response1 = self.session.get(f"{BACKEND_URL}/predictions/top15?day=tomorrow")
            first_call_time = time.time() - start_time
            
            if response1.status_code != 200:
                self.log_test("Cached vs Fresh Predictions", False, f"First API call failed: {response1.status_code}")
                return False
            
            # Second call - should be fast (cached)
            start_time = time.time()
            response2 = self.session.get(f"{BACKEND_URL}/predictions/top15?day=tomorrow")
            second_call_time = time.time() - start_time
            
            if response2.status_code != 200:
                self.log_test("Cached vs Fresh Predictions", False, f"Second API call failed: {response2.status_code}")
                return False
            
            # Compare responses
            pred1 = response1.json()
            pred2 = response2.json()
            
            cache_details = {
                "first_call_time": round(first_call_time, 2),
                "second_call_time": round(second_call_time, 2),
                "speed_improvement": f"{round((first_call_time - second_call_time) / first_call_time * 100, 1)}%" if first_call_time > 0 else "0%",
                "predictions_count_match": len(pred1) == len(pred2),
                "predictions_identical": pred1 == pred2,
                "first_call_predictions": len(pred1),
                "second_call_predictions": len(pred2)
            }
            
            print(f"\n⏱️ CACHING PERFORMANCE:")
            print(f"   First call: {first_call_time:.2f}s ({len(pred1)} predictions)")
            print(f"   Second call: {second_call_time:.2f}s ({len(pred2)} predictions)")
            print(f"   Speed improvement: {cache_details['speed_improvement']}")
            print(f"   Predictions identical: {pred1 == pred2}")
            
            # Validation
            issues = []
            
            if not cache_details['predictions_count_match']:
                issues.append("Prediction count differs between calls")
            
            if not cache_details['predictions_identical']:
                issues.append("Predictions are not identical between calls")
            
            # If second call is not significantly faster, caching might not be working
            if second_call_time >= first_call_time * 0.8:
                issues.append("Second call not significantly faster - caching may not be working")
            
            if issues:
                self.log_test("Cached vs Fresh Predictions", False, 
                             f"Caching issues: {'; '.join(issues)}",
                             cache_details)
                return False
            else:
                self.log_test("Cached vs Fresh Predictions", True, 
                             f"✅ Caching working correctly: {cache_details['speed_improvement']} speed improvement",
                             cache_details)
                return True
            
        except Exception as e:
            self.log_test("Cached vs Fresh Predictions", False, f"Exception: {str(e)}")
            return False
    
    def run_all_tests(self):
        """Run all BTTS variety tests"""
        print("🎯 Starting BTTS Prediction Variety Testing")
        print("=" * 60)
        
        tests = [
            ("BTTS Prediction Variety", self.test_btts_prediction_variety),
            ("BTTS Rationale Quality", self.test_btts_rationale_quality),
            ("BTTS Confidence Distribution", self.test_btts_confidence_distribution),
            ("Cached vs Fresh Predictions", self.test_cached_vs_fresh_predictions)
        ]
        
        passed = 0
        total = len(tests)
        
        for test_name, test_func in tests:
            print(f"\n🧪 Running: {test_name}")
            try:
                if test_func():
                    passed += 1
            except Exception as e:
                self.log_test(test_name, False, f"Unexpected error: {str(e)}")
        
        # Summary
        print("\n" + "=" * 60)
        print(f"📊 BTTS VARIETY TEST SUMMARY: {passed}/{total} tests passed")
        
        if passed == total:
            print("🎉 All BTTS variety tests passed! Enhanced BTTS predictions are working correctly.")
        elif passed >= total * 0.75:
            print("⚠️  Most BTTS tests passed. Some minor issues detected.")
        else:
            print("❌ Multiple BTTS test failures. BTTS variety needs attention.")
        
        # Detailed results
        print("\n📋 DETAILED RESULTS:")
        for result in self.test_results:
            status = "✅" if result["success"] else "❌"
            print(f"{status} {result['test']}: {result['message']}")
        
        return passed, total

def main():
    """Main test execution"""
    tester = BTTSVarietyTester()
    passed, total = tester.run_all_tests()
    
    # Exit with appropriate code
    sys.exit(0 if passed == total else 1)

if __name__ == "__main__":
    main()