#!/bin/bash
# Iter290 retest: quick eligibility + 422 + idempotency/409 checks
B=$(grep REACT_APP_BACKEND_URL /app/frontend/.env | cut -d= -f2)
T=$(curl -s -X POST "$B/api/auth/login" -H 'Content-Type: application/json' -d '{"email":"testuser1@ndakubet.com","password":"strongpass123"}' | python3 -c 'import sys,json;d=json.load(sys.stdin);print(d.get("token") or d.get("access_token") or "")')
echo "token len ${#T}"
echo "--- eligibility"
curl -s -X POST "$B/api/betway/eligibility" -H "Authorization: Bearer $T" -H 'Content-Type: application/json' -d '{"selections":[{"match_id":"1","home_team":"TEST_A","away_team":"TEST_B","market_label":"Match Result","pick":"Home","league":"Premier League","country":"England"},{"match_id":"2","home_team":"TEST_C","away_team":"TEST_D","market_label":"Match Result","pick":"Home","league":"Totally Fake League","country":"Nowhere"}]}' | head -c 900; echo
echo "--- 422 require_all_legs"
SID="TEST_retest_$(date +%s)"
curl -s -w '\nHTTP %{http_code}\n' -X POST "$B/api/betway/parlay" -H "Authorization: Bearer $T" -H 'Content-Type: application/json' -d "{\"stake\":1,\"action\":\"place\",\"accepted_disclaimer\":true,\"is_live\":false,\"submission_id\":\"$SID\",\"require_all_legs\":true,\"selections\":[{\"match_id\":\"2\",\"home_team\":\"TEST_C\",\"away_team\":\"TEST_D\",\"market_label\":\"Match Result\",\"pick\":\"Home\",\"league\":\"Totally Fake League\",\"country\":\"Nowhere\"}]}" | head -c 900; echo
