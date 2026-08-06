#!/usr/bin/env python3
"""
Simple test for same-day predictions feature
"""

import requests
import json
import time
from datetime import datetime

BACKEND_URL = "https://match-analyzer-pro-30.preview.emergentagent.com/api"

def test_endpoint(url, test_name, timeout=30):
    """Test a single endpoint"""
    print(f"\n🧪 Testing: {test_name}")
    print(f"URL: {url}")
    
    try:
        start_time = time.time()
        response = requests.get(url, timeout=timeout)
        response_time = time.time() - start_time
        
        print(f"Status: {response.status_code}")
        print(f"Response time: {response_time:.2f}s")
        
        if response.status_code == 200:
            data = response.json()
            if isinstance(data, list):
                print(f"Results count: {len(data)}")
                
                if len(data) > 0:
                    # Check first item structure
                    first_item = data[0]
                    if 'match' in first_item:
                        match = first_item['match']
                        match_day = match.get('match_day', 'N/A')
                        date = match.get('date', 'N/A')
                        home_team = match.get('home_team', {}).get('name', 'N/A')
                        away_team = match.get('away_team', {}).get('name', 'N/A')
                        
                        print(f"Sample match: {home_team} vs {away_team}")
                        print(f"Match day: {match_day}")
                        print(f"Date: {date}")
                        
                        # Check predictions
                        if 'top_predictions' in first_item:
                            markets = first_item['top_predictions']
                            print(f"Markets count: {len(markets)}")
                            
                            if len(markets) > 0:
                                sample_market = markets[0]
                                print(f"Sample market: {sample_market.get('market_type')} - {sample_market.get('prediction')} ({sample_market.get('confidence')}%)")
                        
                        return True, {
                            'count': len(data),
                            'match_day': match_day,
                            'date': date,
                            'response_time': response_time
                        }
                    else:
                        print("No match data in response")
                        return False, {'error': 'No match data'}
                else:
                    print("Empty response")
                    return False, {'error': 'Empty response'}
            else:
                print(f"Response type: {type(data)}")
                print(f"Response: {data}")
                return True, {'response': data}
        else:
            print(f"Error: {response.status_code}")
            return False, {'status_code': response.status_code}
            
    except Exception as e:
        print(f"Exception: {str(e)}")
        return False, {'exception': str(e)}

def main():
    """Run simple day-specific tests"""
    print("🏈 Simple Same-Day Predictions Test")
    print("=" * 50)
    
    tests = [
        (f"{BACKEND_URL}/", "API Health Check"),
        (f"{BACKEND_URL}/predictions/top15?day=today", "Today's Predictions"),
        (f"{BACKEND_URL}/predictions/top15?day=tomorrow", "Tomorrow's Predictions"),
        (f"{BACKEND_URL}/predictions/top15", "Default Behavior (should be tomorrow)"),
        (f"{BACKEND_URL}/predictions/top15?day=invalid", "Invalid Day Parameter"),
    ]
    
    results = []
    
    for url, test_name in tests:
        success, details = test_endpoint(url, test_name)
        results.append({
            'test': test_name,
            'success': success,
            'details': details
        })
        
        # Small delay between tests
        time.sleep(2)
    
    # Summary
    print("\n" + "=" * 50)
    print("📊 TEST SUMMARY")
    print("=" * 50)
    
    passed = sum(1 for r in results if r['success'])
    total = len(results)
    
    for result in results:
        status = "✅" if result['success'] else "❌"
        print(f"{status} {result['test']}")
        if result['details']:
            for key, value in result['details'].items():
                print(f"   {key}: {value}")
    
    print(f"\nOverall: {passed}/{total} tests passed")
    
    # Specific checks for day functionality
    print("\n🔍 DAY-SPECIFIC ANALYSIS:")
    
    today_result = next((r for r in results if 'Today' in r['test']), None)
    tomorrow_result = next((r for r in results if 'Tomorrow' in r['test']), None)
    default_result = next((r for r in results if 'Default' in r['test']), None)
    
    if today_result and today_result['success']:
        today_match_day = today_result['details'].get('match_day')
        print(f"✅ Today endpoint: match_day = '{today_match_day}'")
    
    if tomorrow_result and tomorrow_result['success']:
        tomorrow_match_day = tomorrow_result['details'].get('match_day')
        print(f"✅ Tomorrow endpoint: match_day = '{tomorrow_match_day}'")
    
    if default_result and default_result['success']:
        default_match_day = default_result['details'].get('match_day')
        print(f"✅ Default endpoint: match_day = '{default_match_day}' (should be 'tomorrow')")

if __name__ == "__main__":
    main()