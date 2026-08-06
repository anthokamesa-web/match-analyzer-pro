#!/usr/bin/env python3
"""
Test day parameter functionality by checking database filtering and basic endpoint behavior
"""

import asyncio
import os
import sys
from motor.motor_asyncio import AsyncIOMotorClient
from dotenv import load_dotenv
import requests
import time
import signal

# Load environment
sys.path.append('/app/backend')
load_dotenv('/app/backend/.env')

BACKEND_URL = "https://match-analyzer-pro-30.preview.emergentagent.com/api"
mongo_url = os.environ['MONGO_URL']
db_name = os.environ['DB_NAME']

class TimeoutException(Exception):
    pass

def timeout_handler(signum, frame):
    raise TimeoutException("Request timed out")

async def test_database_filtering():
    """Test database filtering for day parameter"""
    print("🧪 Testing database filtering...")
    
    client = AsyncIOMotorClient(mongo_url)
    db = client[db_name]
    
    try:
        # Test today filter
        today_matches = await db.matches.find({"match_day": "today"}, {"_id": 0}).to_list(10)
        print(f"✅ Today filter: Found {len(today_matches)} matches (showing first 10)")
        
        if today_matches:
            sample = today_matches[0]
            print(f"   Sample: {sample.get('home_team', {}).get('name')} vs {sample.get('away_team', {}).get('name')}")
            print(f"   Date: {sample.get('date')}")
            print(f"   Match day: {sample.get('match_day')}")
            
            # Verify all are today
            all_today = all(m.get('match_day') == 'today' for m in today_matches)
            print(f"   All matches are 'today': {all_today}")
        
        # Test tomorrow filter
        tomorrow_matches = await db.matches.find({"match_day": "tomorrow"}, {"_id": 0}).to_list(10)
        print(f"✅ Tomorrow filter: Found {len(tomorrow_matches)} matches (showing first 10)")
        
        if tomorrow_matches:
            sample = tomorrow_matches[0]
            print(f"   Sample: {sample.get('home_team', {}).get('name')} vs {sample.get('away_team', {}).get('name')}")
            print(f"   Date: {sample.get('date')}")
            print(f"   Match day: {sample.get('match_day')}")
            
            # Verify all are tomorrow
            all_tomorrow = all(m.get('match_day') == 'tomorrow' for m in tomorrow_matches)
            print(f"   All matches are 'tomorrow': {all_tomorrow}")
        
        # Test date verification
        today_dates = set(m.get('date', '')[:10] for m in today_matches)
        tomorrow_dates = set(m.get('date', '')[:10] for m in tomorrow_matches)
        
        print(f"✅ Date verification:")
        print(f"   Today dates: {today_dates}")
        print(f"   Tomorrow dates: {tomorrow_dates}")
        
        # Expected dates
        expected_today = "2025-11-03"
        expected_tomorrow = "2025-11-04"
        
        today_correct = all(d.startswith(expected_today) for d in today_dates if d)
        tomorrow_correct = all(d.startswith(expected_tomorrow) for d in tomorrow_dates if d)
        
        print(f"   Today dates correct (2025-11-03): {today_correct}")
        print(f"   Tomorrow dates correct (2025-11-04): {tomorrow_correct}")
        
        return {
            'today_count': len(today_matches),
            'tomorrow_count': len(tomorrow_matches),
            'today_dates_correct': today_correct,
            'tomorrow_dates_correct': tomorrow_correct
        }
        
    except Exception as e:
        print(f"❌ Database test error: {e}")
        return None
    finally:
        client.close()

def test_endpoint_with_timeout(url, test_name, timeout_seconds=15):
    """Test endpoint with timeout"""
    print(f"\n🧪 Testing: {test_name}")
    print(f"URL: {url}")
    print(f"Timeout: {timeout_seconds}s")
    
    # Set up timeout
    signal.signal(signal.SIGALRM, timeout_handler)
    signal.alarm(timeout_seconds)
    
    try:
        start_time = time.time()
        response = requests.get(url, timeout=timeout_seconds)
        response_time = time.time() - start_time
        signal.alarm(0)  # Cancel timeout
        
        print(f"✅ Response received in {response_time:.2f}s")
        print(f"Status: {response.status_code}")
        
        if response.status_code == 200:
            try:
                data = response.json()
                if isinstance(data, list):
                    print(f"Predictions count: {len(data)}")
                    
                    if data:
                        # Quick analysis of first few predictions
                        match_days = []
                        dates = []
                        
                        for pred in data[:5]:  # Check first 5
                            match = pred.get('match', {})
                            match_days.append(match.get('match_day'))
                            dates.append(match.get('date', '')[:10])
                        
                        print(f"Sample match days: {match_days}")
                        print(f"Sample dates: {dates}")
                        
                        # Check consistency
                        unique_match_days = set(match_days)
                        unique_dates = set(dates)
                        
                        return {
                            'success': True,
                            'count': len(data),
                            'response_time': response_time,
                            'match_days': list(unique_match_days),
                            'dates': list(unique_dates),
                            'sample_match_day': match_days[0] if match_days else None
                        }
                    else:
                        print("Empty response")
                        return {'success': False, 'error': 'Empty response'}
                else:
                    print(f"Non-list response: {type(data)}")
                    return {'success': True, 'response': data}
            except Exception as e:
                print(f"JSON parsing error: {e}")
                return {'success': False, 'error': f'JSON error: {e}'}
        else:
            print(f"HTTP error: {response.status_code}")
            return {'success': False, 'error': f'HTTP {response.status_code}'}
            
    except TimeoutException:
        signal.alarm(0)
        print(f"❌ Timeout after {timeout_seconds}s")
        return {'success': False, 'error': 'Timeout'}
    except Exception as e:
        signal.alarm(0)
        print(f"❌ Error: {e}")
        return {'success': False, 'error': str(e)}

def test_api_health():
    """Quick API health check"""
    print("🧪 Testing API health...")
    
    try:
        response = requests.get(f"{BACKEND_URL}/", timeout=5)
        if response.status_code == 200:
            data = response.json()
            print(f"✅ API healthy: {data.get('message')}")
            return True
        else:
            print(f"❌ API unhealthy: {response.status_code}")
            return False
    except Exception as e:
        print(f"❌ API error: {e}")
        return False

async def main():
    """Run day parameter tests"""
    print("🏈 Day Parameter Functionality Test")
    print("=" * 50)
    
    # Test 1: Database filtering
    print("\n1. DATABASE FILTERING TEST")
    print("-" * 30)
    db_result = await test_database_filtering()
    
    if not db_result:
        print("❌ Database test failed, cannot continue")
        return
    
    # Test 2: API Health
    print("\n2. API HEALTH CHECK")
    print("-" * 30)
    api_healthy = test_api_health()
    
    if not api_healthy:
        print("❌ API unhealthy, skipping endpoint tests")
        return
    
    # Test 3: Endpoint tests with short timeouts
    print("\n3. ENDPOINT TESTS (Short Timeouts)")
    print("-" * 30)
    
    endpoint_tests = [
        (f"{BACKEND_URL}/predictions/top15?day=today", "Today Predictions", 20),
        (f"{BACKEND_URL}/predictions/top15?day=tomorrow", "Tomorrow Predictions", 20),
        (f"{BACKEND_URL}/predictions/top15", "Default Behavior", 20),
        (f"{BACKEND_URL}/predictions/top15?day=invalid", "Invalid Parameter", 15),
    ]
    
    endpoint_results = []
    
    for url, test_name, timeout in endpoint_tests:
        result = test_endpoint_with_timeout(url, test_name, timeout)
        endpoint_results.append({
            'test': test_name,
            'result': result
        })
        time.sleep(2)  # Brief pause between tests
    
    # Summary
    print("\n" + "=" * 50)
    print("📊 TEST SUMMARY")
    print("=" * 50)
    
    print("DATABASE FILTERING:")
    print(f"✅ Today matches in DB: {db_result['today_count']}")
    print(f"✅ Tomorrow matches in DB: {db_result['tomorrow_count']}")
    print(f"✅ Today dates correct: {db_result['today_dates_correct']}")
    print(f"✅ Tomorrow dates correct: {db_result['tomorrow_dates_correct']}")
    
    print("\nENDPOINT TESTS:")
    successful_endpoints = 0
    
    for test_result in endpoint_results:
        test_name = test_result['test']
        result = test_result['result']
        
        if result.get('success'):
            successful_endpoints += 1
            sample_day = result.get('sample_match_day', 'N/A')
            count = result.get('count', 0)
            response_time = result.get('response_time', 0)
            
            print(f"✅ {test_name}: {count} predictions, match_day='{sample_day}', {response_time:.1f}s")
        else:
            error = result.get('error', 'Unknown')
            print(f"❌ {test_name}: {error}")
    
    print(f"\nEndpoint Success Rate: {successful_endpoints}/{len(endpoint_tests)}")
    
    # Analysis
    print("\n🔍 DAY PARAMETER ANALYSIS:")
    
    # Check if day parameters work as expected
    today_test = next((t for t in endpoint_results if 'Today' in t['test']), None)
    tomorrow_test = next((t for t in endpoint_results if 'Tomorrow' in t['test']), None)
    default_test = next((t for t in endpoint_results if 'Default' in t['test']), None)
    invalid_test = next((t for t in endpoint_results if 'Invalid' in t['test']), None)
    
    if today_test and today_test['result'].get('success'):
        sample_day = today_test['result'].get('sample_match_day')
        if sample_day == 'today':
            print("✅ Today parameter works correctly")
        else:
            print(f"❌ Today parameter returns match_day='{sample_day}' instead of 'today'")
    
    if tomorrow_test and tomorrow_test['result'].get('success'):
        sample_day = tomorrow_test['result'].get('sample_match_day')
        if sample_day == 'tomorrow':
            print("✅ Tomorrow parameter works correctly")
        else:
            print(f"❌ Tomorrow parameter returns match_day='{sample_day}' instead of 'tomorrow'")
    
    if default_test and default_test['result'].get('success'):
        sample_day = default_test['result'].get('sample_match_day')
        if sample_day == 'tomorrow':
            print("✅ Default behavior correctly defaults to tomorrow")
        else:
            print(f"❌ Default behavior returns match_day='{sample_day}' instead of 'tomorrow'")
    
    if invalid_test and invalid_test['result'].get('success'):
        sample_day = invalid_test['result'].get('sample_match_day')
        if sample_day == 'tomorrow':
            print("✅ Invalid parameter correctly defaults to tomorrow")
        else:
            print(f"❌ Invalid parameter returns match_day='{sample_day}' instead of 'tomorrow'")
    
    # Overall assessment
    print("\n🎯 OVERALL ASSESSMENT:")
    
    db_working = all([
        db_result['today_count'] > 0,
        db_result['tomorrow_count'] > 0,
        db_result['today_dates_correct'],
        db_result['tomorrow_dates_correct']
    ])
    
    if db_working:
        print("✅ Database filtering works correctly")
    else:
        print("❌ Database filtering has issues")
    
    if successful_endpoints >= len(endpoint_tests) * 0.75:
        print("✅ Most endpoints working (may have performance issues)")
    elif successful_endpoints > 0:
        print("⚠️ Some endpoints working, others timing out")
    else:
        print("❌ All endpoints timing out - performance issues")

if __name__ == "__main__":
    asyncio.run(main())