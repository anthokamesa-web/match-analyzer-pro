#!/usr/bin/env python3
"""
Quick test for same-day predictions feature - focuses on day parameter functionality
"""

import requests
import json
import time
from datetime import datetime

BACKEND_URL = "https://match-analyzer-pro-30.preview.emergentagent.com/api"

def test_matches_endpoint():
    """Test matches endpoint to verify data exists"""
    print("🧪 Testing matches endpoint...")
    
    try:
        response = requests.get(f"{BACKEND_URL}/matches/today", timeout=10)
        if response.status_code == 200:
            matches = response.json()
            print(f"✅ Found {len(matches)} matches")
            
            if matches:
                # Check match_day distribution
                today_count = sum(1 for m in matches if m.get('match_day') == 'today')
                tomorrow_count = sum(1 for m in matches if m.get('match_day') == 'tomorrow')
                
                print(f"   Today matches: {today_count}")
                print(f"   Tomorrow matches: {tomorrow_count}")
                
                # Check dates
                sample_today = next((m for m in matches if m.get('match_day') == 'today'), None)
                sample_tomorrow = next((m for m in matches if m.get('match_day') == 'tomorrow'), None)
                
                if sample_today:
                    print(f"   Sample today match: {sample_today.get('date')}")
                if sample_tomorrow:
                    print(f"   Sample tomorrow match: {sample_tomorrow.get('date')}")
                
                return True, {'today': today_count, 'tomorrow': tomorrow_count}
            else:
                print("❌ No matches found")
                return False, {}
        else:
            print(f"❌ Status: {response.status_code}")
            return False, {}
    except Exception as e:
        print(f"❌ Error: {e}")
        return False, {}

def test_prediction_endpoint_quick(day_param, test_name, timeout=30):
    """Test prediction endpoint with shorter timeout"""
    print(f"\n🧪 Testing: {test_name}")
    
    url = f"{BACKEND_URL}/predictions/top15"
    if day_param:
        url += f"?day={day_param}"
    
    print(f"URL: {url}")
    
    try:
        start_time = time.time()
        response = requests.get(url, timeout=timeout)
        response_time = time.time() - start_time
        
        print(f"Status: {response.status_code}")
        print(f"Response time: {response_time:.2f}s")
        
        if response.status_code == 200:
            # Try to parse response
            try:
                data = response.json()
                if isinstance(data, list):
                    print(f"✅ Got {len(data)} predictions")
                    
                    if data:
                        # Quick analysis
                        match_days = [pred.get('match', {}).get('match_day') for pred in data]
                        match_day_counts = {}
                        for md in match_days:
                            match_day_counts[md] = match_day_counts.get(md, 0) + 1
                        
                        print(f"   Match day distribution: {match_day_counts}")
                        
                        # Check first prediction structure
                        first_pred = data[0]
                        if 'match' in first_pred and 'top_predictions' in first_pred:
                            match = first_pred['match']
                            markets = first_pred['top_predictions']
                            
                            print(f"   Sample: {match.get('home_team', {}).get('name')} vs {match.get('away_team', {}).get('name')}")
                            print(f"   Date: {match.get('date')}")
                            print(f"   Markets: {len(markets)}")
                            
                            return True, {
                                'count': len(data),
                                'match_day_distribution': match_day_counts,
                                'response_time': response_time,
                                'sample_date': match.get('date'),
                                'sample_match_day': match.get('match_day')
                            }
                        else:
                            print("❌ Invalid prediction structure")
                            return False, {'error': 'Invalid structure'}
                    else:
                        print("❌ Empty predictions")
                        return False, {'error': 'Empty response'}
                else:
                    print(f"❌ Unexpected response type: {type(data)}")
                    return False, {'error': 'Wrong type'}
            except json.JSONDecodeError as e:
                print(f"❌ JSON decode error: {e}")
                return False, {'error': 'JSON decode failed'}
        else:
            print(f"❌ HTTP {response.status_code}")
            return False, {'status_code': response.status_code}
            
    except requests.Timeout:
        print(f"❌ Timeout after {timeout}s")
        return False, {'error': 'Timeout'}
    except Exception as e:
        print(f"❌ Exception: {e}")
        return False, {'error': str(e)}

def main():
    """Run quick day-specific tests"""
    print("🏈 Quick Same-Day Predictions Test")
    print("=" * 50)
    
    # First check if we have matches
    matches_success, matches_data = test_matches_endpoint()
    
    if not matches_success:
        print("❌ Cannot proceed without matches data")
        return
    
    # Test prediction endpoints with shorter timeouts
    tests = [
        ("today", "Today's Predictions", 45),
        ("tomorrow", "Tomorrow's Predictions", 45),
        (None, "Default Behavior", 45),
        ("invalid", "Invalid Day Parameter", 30),
    ]
    
    results = []
    
    for day_param, test_name, timeout in tests:
        success, details = test_prediction_endpoint_quick(day_param, test_name, timeout)
        results.append({
            'test': test_name,
            'day_param': day_param,
            'success': success,
            'details': details
        })
        
        # Delay between tests
        time.sleep(3)
    
    # Summary
    print("\n" + "=" * 50)
    print("📊 QUICK TEST SUMMARY")
    print("=" * 50)
    
    passed = sum(1 for r in results if r['success'])
    total = len(results)
    
    for result in results:
        status = "✅" if result['success'] else "❌"
        print(f"{status} {result['test']} (day={result['day_param']})")
        
        if result['success'] and 'sample_match_day' in result['details']:
            sample_day = result['details']['sample_match_day']
            count = result['details']['count']
            response_time = result['details']['response_time']
            print(f"   → {count} predictions, match_day='{sample_day}', {response_time:.1f}s")
        elif not result['success']:
            error = result['details'].get('error', 'Unknown error')
            print(f"   → Error: {error}")
    
    print(f"\nOverall: {passed}/{total} tests passed")
    
    # Analysis
    print("\n🔍 DAY PARAMETER ANALYSIS:")
    
    # Check if day parameters work correctly
    today_result = next((r for r in results if r['day_param'] == 'today'), None)
    tomorrow_result = next((r for r in results if r['day_param'] == 'tomorrow'), None)
    default_result = next((r for r in results if r['day_param'] is None), None)
    invalid_result = next((r for r in results if r['day_param'] == 'invalid'), None)
    
    if today_result and today_result['success']:
        today_match_day = today_result['details'].get('sample_match_day')
        print(f"✅ Today parameter: Returns match_day='{today_match_day}'")
        
        if today_match_day == 'today':
            print("   ✅ Correctly filtered for today")
        else:
            print("   ❌ Not filtering for today correctly")
    
    if tomorrow_result and tomorrow_result['success']:
        tomorrow_match_day = tomorrow_result['details'].get('sample_match_day')
        print(f"✅ Tomorrow parameter: Returns match_day='{tomorrow_match_day}'")
        
        if tomorrow_match_day == 'tomorrow':
            print("   ✅ Correctly filtered for tomorrow")
        else:
            print("   ❌ Not filtering for tomorrow correctly")
    
    if default_result and default_result['success']:
        default_match_day = default_result['details'].get('sample_match_day')
        print(f"✅ Default behavior: Returns match_day='{default_match_day}'")
        
        if default_match_day == 'tomorrow':
            print("   ✅ Correctly defaults to tomorrow")
        else:
            print("   ❌ Does not default to tomorrow")
    
    if invalid_result and invalid_result['success']:
        invalid_match_day = invalid_result['details'].get('sample_match_day')
        print(f"✅ Invalid parameter: Returns match_day='{invalid_match_day}'")
        
        if invalid_match_day == 'tomorrow':
            print("   ✅ Correctly defaults invalid to tomorrow")
        else:
            print("   ❌ Does not handle invalid parameter correctly")
    
    # Performance check
    print("\n⏱️ PERFORMANCE ANALYSIS:")
    for result in results:
        if result['success'] and 'response_time' in result['details']:
            rt = result['details']['response_time']
            status = "✅" if rt < 30 else "⚠️" if rt < 60 else "❌"
            print(f"{status} {result['test']}: {rt:.1f}s")

if __name__ == "__main__":
    main()