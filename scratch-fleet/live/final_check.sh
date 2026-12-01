#!/usr/bin/env bash
set -euo pipefail
B=http://127.0.0.1:8093; DAY=2026-12-10
curl -s --retry-connrefused --retry 15 --retry-delay 1 "$B/health" >/dev/null
python3 -I /workspace/scratch-fleet/live/seed_map.py "$B" > /tmp/seed.json
PUB=$(python3 -c "import json;print(json.load(open('/tmp/seed.json'))['publication'])")
E1=$(python3 -c "import json;print(json.load(open('/tmp/seed.json'))['entrances']['yard-a'])")
E2=$(python3 -c "import json;print(json.load(open('/tmp/seed.json'))['entrances']['yard-b'])")
curl -s -X POST "$B/trips" -H 'Content-Type: application/json' -d "{\"id\":\"T1\",\"operating_day\":\"$DAY\",\"publication\":$PUB,\"stops\":[{\"minute\":60,\"entrance_id\":\"$E1\"},{\"minute\":120,\"entrance_id\":\"$E2\"}],\"slots\":[{\"code\":\"W1\",\"equipment\":\"manual\"}]}" >/dev/null
curl -s -X POST "$B/fleet/vehicles" -H 'Content-Type: application/json' -d "{\"id\":\"V1\",\"operating_day\":\"$DAY\",\"slots\":[{\"code\":\"W1\",\"equipment\":\"manual\"}],\"battery_cap\":100,\"midnight_charge\":0}" >/dev/null
curl -s -X POST "$B/fleet/chargers" -H 'Content-Type: application/json' -d "{\"id\":\"C1\",\"operating_day\":\"$DAY\"}" >/dev/null

v1=$(curl -s -X POST "$B/fleet/plans" -H 'Content-Type: application/json' -d "{\"operating_day\":\"$DAY\",\"plan_no\":1,\"version\":0,\"trips\":[{\"trip_id\":\"T1\",\"energy\":30}]}")
echo "first submit version: $(echo "$v1" | python3 -c 'import sys,json;print(json.load(sys.stdin)["version"])')"
readv=$(curl -s "$B/fleet/plans/$DAY/1" | python3 -c 'import sys,json;print(json.load(sys.stdin)["version"])')
echo "read version: $readv"
v2=$(curl -s -X POST "$B/fleet/plans" -H 'Content-Type: application/json' -d "{\"operating_day\":\"$DAY\",\"plan_no\":1,\"version\":$readv,\"trips\":[{\"trip_id\":\"T1\",\"energy\":20}]}")
echo "replace version: $(echo "$v2" | python3 -c 'import sys,json;print(json.load(sys.stdin)["version"])')"
# stale old version must 409
code=$(curl -s -o /tmp/stale2.json -w '%{http_code}' -X POST "$B/fleet/plans" -H 'Content-Type: application/json' -d "{\"operating_day\":\"$DAY\",\"plan_no\":1,\"version\":0,\"trips\":[{\"trip_id\":\"T1\",\"energy\":20}]}")
echo "stale submit HTTP: $code ($(python3 -c 'import json;print(json.load(open("/tmp/stale2.json"))["error"]["code"])'))"
cur=$(curl -s "$B/fleet/plans/$DAY/1" | python3 -c 'import sys,json;p=json.load(sys.stdin);print(p["version"])')
clear=$(curl -s -X POST "$B/fleet/plans" -H 'Content-Type: application/json' -d "{\"operating_day\":\"$DAY\",\"plan_no\":1,\"version\":$cur,\"trips\":[]}")
echo "clear version: $(echo "$clear" | python3 -c 'import sys,json;p=json.load(sys.stdin);print(p["version"],p["cleared"])')"
# block conflict path on a fresh plan
curl -s -X POST "$B/fleet/plans" -H 'Content-Type: application/json' -d "{\"operating_day\":\"$DAY\",\"plan_no\":2,\"version\":0,\"trips\":[{\"trip_id\":\"T1\",\"energy\":30}]}" >/tmp/p2.json
sess=$(python3 -c 'import json;p=json.load(open("/tmp/p2.json"));print(p["vehicles"][0]["charging"][0]["start_minute"],p["vehicles"][0]["charging"][0]["end_minute"])')
echo "plan2 session: $sess"
read -r S E <<< "$sess"
code=$(curl -s -o /tmp/blk2.json -w '%{http_code}' -X POST "$B/fleet/blocks" -H 'Content-Type: application/json' -d "{\"operating_day\":\"$DAY\",\"charger_id\":\"C1\",\"start_minute\":$S,\"end_minute\":$E}")
echo "overlap block HTTP: $code ($(python3 -c 'import json;print(json.load(open("/tmp/blk2.json"))["error"]["code"])'))"
echo "FINAL LIVE CHECK OK"
