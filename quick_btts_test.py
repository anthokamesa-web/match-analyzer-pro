#!/usr/bin/env python3
"""
Quick BTTS test with shorter timeout
"""

import requests
import json

BACKEND_URL = "https://match-analyzer-pro-30.preview.emergentagent.com/api"

def quick_btts_test():
    """Quick test with shorter timeout"""
    try:
        print("🎯 Quick BTTS Test (30s timeout)")
        response = requests.get(f"{BACKEND_URL}/predictions/top15?day=tomorrow", timeout=30)
        
        if response.status_code != 200:
            print(f"❌ Status: {response.status_code}")
            return False
        
        predictions = response.json()
        print(f"✅ Got {len(predictions)} predictions")
        
        # Quick BTTS analysis
        btts_yes = 0
        btts_no = 0
        confidences = []
        
        for pred in predictions[:5]:  # Check first 5 only
            for market in pred.get('top_predictions', []):
                if 'BTTS' in market.get('market_type', ''):
                    prediction = market.get('prediction', '')
                    confidence = market.get('confidence', 0)
                    confidences.append(confidence)
                    
                    if 'Yes' in prediction:
                        btts_yes += 1
                    elif 'No' in prediction:
                        btts_no += 1
                    
                    # Show sample
                    match = pred.get('match', {})
                    home = match.get('home_team', {}).get('name', 'Unknown')
                    away = match.get('away_team', {}).get('name', 'Unknown')
                    print(f"  {home} vs {away}: {prediction} ({confidence}%)")
        
        print(f"\nQuick Results: Yes={btts_yes}, No={btts_no}")
        if confidences:
            print(f"Confidence range: {min(confidences):.1f}%-{max(confidences):.1f}%")
        
        return btts_yes > 0 and btts_no > 0
        
    except Exception as e:
        print(f"❌ Error: {e}")
        return False

if __name__ == "__main__":
    quick_btts_test()