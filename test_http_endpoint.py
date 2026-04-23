#!/usr/bin/env python3
"""
Test script for VLM Validator Service HTTP endpoints
"""

import requests
import json
import sys

def test_health_check(base_url):
    """Test health check endpoint"""
    print(f"Testing health check at {base_url}/health")
    
    try:
        response = requests.get(f"{base_url}/health")
        
        if response.status_code == 200:
            data = response.json()
            print("✅ Health check passed:")
            print(f"  Status: {data.get('status')}")
            print(f"  Service: {data.get('service')}")
            print(f"  Version: {data.get('version')}")
            return True
        else:
            print(f"❌ Health check failed: {response.status_code}")
            print(f"  Response: {response.text}")
            return False
            
    except Exception as e:
        print(f"❌ Health check error: {e}")
        return False

def test_service_info(base_url):
    """Test service info endpoint"""
    print(f"\nTesting service info at {base_url}/info")
    
    try:
        response = requests.get(f"{base_url}/info")
        
        if response.status_code == 200:
            data = response.json()
            print("✅ Service info passed:")
            print(f"  Name: {data.get('name')}")
            print(f"  Description: {data.get('description')}")
            print(f"  Endpoints: {len(data.get('endpoints', []))}")
            return True
        else:
            print(f"❌ Service info failed: {response.status_code}")
            print(f"  Response: {response.text}")
            return False
            
    except Exception as e:
        print(f"❌ Service info error: {e}")
        return False

def test_vlm_validation(base_url):
    """Test VLM validation endpoint with sample data"""
    print(f"\nTesting VLM validation at {base_url}/validate")
    
    # Sample VLM output data
    sample_vlm_output = {
        "vlm_output": {
            "events": [
                {
                    "type": "player_elimination",
                    "actor": "GodLSmxkieOP",
                    "target": "FNCxRonaK",
                    "video_time": 15.5,
                    "confidence": 0.8,
                    "team": "GodL",
                    "target_team": "FNC"
                },
                {
                    "type": "player_knock",
                    "actor": "DRXSOEZ",
                    "target": "APGDOG",
                    "video_time": 12.3,
                    "confidence": 0.6,
                    "team": "DRX",
                    "target_team": "APG"
                }
            ],
            "views": [
                {
                    "type": "kill_cam",
                    "video_time": 15.5,
                    "description": "Final kill camera view"
                }
            ],
            "metrics": [
                {
                    "type": "damage_dealt",
                    "value": 150,
                    "player": "GodLSmxkieOP"
                }
            ],
            "squads": [
                {
                    "player": "GodLSmxkieOP",
                    "team": "GodL",
                    "status": "alive"
                }
            ]
        },
        "frame_timestamps": [0.0, 1.0, 2.0, 3.0, 4.0, 5.0, 6.0, 7.0, 8.0, 9.0, 10.0, 11.0, 12.0, 13.0, 14.0, 15.0],
        "skills_file": "skills.md"
    }
    
    try:
        response = requests.post(
            f"{base_url}/validate",
            json=sample_vlm_output,
            headers={"Content-Type": "application/json"}
        )
        
        if response.status_code == 200:
            data = response.json()
            print("✅ VLM validation passed:")
            print(f"  Success: {data.get('success')}")
            
            if data.get("success"):
                result = data.get("result", {})
                print(f"  Input events: {result.get('stats', {}).get('input_events', 0)}")
                print(f"  Output events: {result.get('stats', {}).get('output_events', 0)}")
                print(f"  Dropped events: {result.get('stats', {}).get('dropped_events', 0)}")
            else:
                print(f"  Error: {data.get('error')}")
            
            return True
        else:
            print(f"❌ VLM validation failed: {response.status_code}")
            print(f"  Response: {response.text}")
            return False
            
    except Exception as e:
        print(f"❌ VLM validation error: {e}")
        return False

def main():
    """Main test function"""
    # Default to localhost for testing
    if len(sys.argv) > 1:
        base_url = sys.argv[1]
    else:
        base_url = "http://localhost:5000"
    
    print(f"Testing VLM Validator Service at: {base_url}")
    print("=" * 60)
    
    # Run all tests
    tests = [
        ("Health Check", test_health_check),
        ("Service Info", test_service_info),
        ("VLM Validation", test_vlm_validation)
    ]
    
    passed = 0
    total = len(tests)
    
    for test_name, test_func in tests:
        print(f"\n📋 {test_name}")
        print("-" * 40)
        
        if test_func(base_url):
            passed += 1
        else:
            print(f"❌ {test_name} failed")
    
    # Summary
    print("\n" + "=" * 60)
    print(f"📊 Test Summary: {passed}/{total} tests passed")
    
    if passed == total:
        print("🎉 All tests passed! Service is ready for deployment.")
    else:
        print("⚠️  Some tests failed. Please check the service configuration.")
    
    return passed == total

if __name__ == "__main__":
    success = main()
    sys.exit(0 if success else 1)