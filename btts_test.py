#!/usr/bin/env python3
"""
BTTS Variety Test - Focused test for the review request
Tests if BTTS predictions now show variety after variation override
"""

import requests
import json
import re
from datetime import datetime

# Backend URL from environment
BACKEND_URL = "https://match-analyzer-pro-30.preview.emergentagent.com/api"

def test_btts_variety():
    """Test BTTS predictions variety after forcing variation override"""
    print("🎯 TESTING: BTTS Variety After Variation Override")
    print("=" * 60)
    
    try:
        # Get tomorrow's predictions as specified in review request
        print("📡 Calling /api/predictions/top15?day=tomorrow...")
        response = requests.get(f"{BACKEND_URL}/predictions/top15?day=tomorrow", timeout=60)
        
        if response.status_code != 200:
            print(f"❌ API Error: Status code {response.status_code}")
            return False
        
        predictions = response.json()
        print(f"✅ Got {len(predictions)} predictions")
        
        if not predictions:
            print("❌ No predictions returned")
            return False
        
        # Extract BTTS predictions
        btts_predictions = []
        btts_yes_count = 0
        btts_no_count = 0
        confidence_scores = []
        
        for pred_item in predictions:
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
        
        print(f"\n📊 BTTS ANALYSIS:")
        print(f"Total BTTS predictions: {len(btts_predictions)}")
        print(f"BTTS Yes: {btts_yes_count}")
        print(f"BTTS No: {btts_no_count}")
        
        if confidence_scores:
            print(f"Confidence range: {min(confidence_scores):.1f}% - {max(confidence_scores):.1f}%")
            print(f"Confidence variance: {max(confidence_scores) - min(confidence_scores):.1f}%")
        
        # Show first 8 sample predictions as requested
        print(f"\n🎯 SAMPLE BTTS PREDICTIONS (First 8):")
        print("-" * 80)
        
        for i, btts in enumerate(btts_predictions[:8], 1):
            print(f"{i}. {btts['match']}")
            print(f"   BTTS: {btts['prediction']} ({btts['confidence']:.1f}%)")
            
            # Extract key statistics from rationale
            rationale = btts['rationale']
            if 'clean sheet' in rationale.lower():
                # Extract clean sheet percentage
                clean_sheet_match = re.search(r'(\d+)%?\s*clean sheet', rationale.lower())
                if clean_sheet_match:
                    print(f"   Clean Sheets: {clean_sheet_match.group(1)}%")
            
            if 'scoring consistency' in rationale.lower() or 'consistency' in rationale.lower():
                # Extract scoring consistency
                consistency_match = re.search(r'(\d+)%?\s*(?:scoring )?consistency', rationale.lower())
                if consistency_match:
                    print(f"   Scoring Consistency: {consistency_match.group(1)}%")
            
            print(f"   Rationale: {rationale[:120]}{'...' if len(rationale) > 120 else ''}")
            print()
        
        # Validation
        print("🔍 VALIDATION RESULTS:")
        
        variety_achieved = btts_yes_count > 0 and btts_no_count > 0
        print(f"✅ Variety achieved: {variety_achieved} (Both Yes and No predictions)")
        
        if confidence_scores:
            wide_confidence_range = (max(confidence_scores) - min(confidence_scores)) >= 20
            print(f"✅ Wide confidence range: {wide_confidence_range} ({max(confidence_scores) - min(confidence_scores):.1f}% variance)")
        
        # Check for team statistics in rationales
        rationales_with_stats = sum(1 for btts in btts_predictions 
                                  if any(stat in btts['rationale'].lower() 
                                        for stat in ['clean sheet', 'scoring consistency', 'failed to score', 'defensive']))
        
        stats_coverage = rationales_with_stats / len(btts_predictions) if btts_predictions else 0
        print(f"✅ Team statistics in rationales: {rationales_with_stats}/{len(btts_predictions)} ({stats_coverage:.1%})")
        
        # Overall assessment
        print(f"\n🏆 OVERALL ASSESSMENT:")
        
        if variety_achieved and wide_confidence_range and stats_coverage > 0.5:
            print("✅ SUCCESS: BTTS variety has been achieved!")
            print("   - Both Yes and No predictions present")
            print("   - Wide confidence score range")
            print("   - Varied team statistics in rationales")
            return True
        else:
            print("❌ ISSUES FOUND:")
            if not variety_achieved:
                print("   - No variety: All predictions are the same type")
            if not wide_confidence_range:
                print("   - Narrow confidence range")
            if stats_coverage <= 0.5:
                print("   - Insufficient team statistics variation")
            return False
        
    except Exception as e:
        print(f"❌ Exception: {str(e)}")
        return False

if __name__ == "__main__":
    success = test_btts_variety()
    exit(0 if success else 1)