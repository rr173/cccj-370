#!/usr/bin/env bash
set -euo pipefail
B=http://127.0.0.1:8091
DAY=2026-12-10
j() { python3 -c 'import sys,json; print(json.dumps(json.load(sys.stdin),ensure_ascii=False,indent=2))'; }
post() { local path="$1" body="$2"; echo "### POST $path"; curl -s -X POST "$B$path" -H 'Content-Type: application/json' -d "$body" | j; echo; }
get() { echo "### GET $1"; curl -s "$B$1" | j; echo; }

# 1) Register two yard shuttle trips (>=2 stops, depart/return depot)
post /trips '{"id":"T1","operating_day":"'$DAY'","publication":6,
  "stops":[{"minute":60,"entrance_id":"e-1"},{"minute":120,"entrance_id":"e-2"}],
  "slots":[{"code":"W1","equipment":"manual"}]}'
post /trips '{"id":"T2","operating_day":"'$DAY'","publication":6,
  "stops":[{"minute":180,"entrance_id":"e-2"},{"minute":240,"entrance_id":"e-3"}],
  "slots":[{"code":"W1","equipment":"manual"}]}'

# 2) Register vehicles (wheelchair slot support + battery) and chargers
post /fleet/vehicles '{"id":"V1","operating_day":"'$DAY'",
  "slots":[{"code":"W1","equipment":"manual"}],"battery_cap":100,"midnight_charge":0}'
post /fleet/vehicles '{"id":"V2","operating_day":"'$DAY'",
  "slots":[{"code":"W1","equipment":"manual"}],"battery_cap":100,"midnight_charge":0}'
post /fleet/chargers '{"id":"C1","operating_day":"'$DAY'"}'
post /fleet/chargers '{"id":"C2","operating_day":"'$DAY'"}'

# 3) First plan, version 0
post /fleet/plans '{"operating_day":"'$DAY'","plan_no":1,"version":0,
  "trips":[{"trip_id":"T1","energy":30},{"trip_id":"T2","energy":30}]}'

# 4) Read current arrangement
get "/fleet/plans/$DAY/1"

# 5) Dispatcher registers a charger downtime that does not hit the plan session
post /fleet/blocks '{"operating_day":"'$DAY'","charger_id":"C1",
  "start_minute":120,"end_minute":200}'

# 6) Stale version rejected (version 0 is current; pretend seen version 9)
echo "### stale version (expect 409)"; curl -s -o /tmp/stale.json -w "HTTP %{http_code}\n" -X POST "$B/fleet/plans" -H 'Content-Type: application/json' -d '{"operating_day":"'$DAY'","plan_no":1,"version":9,"trips":[{"trip_id":"T1","energy":30}]}'; j < /tmp/stale.json; echo

# 7) Correct replacement v0 -> v1 with new energy
post /fleet/plans '{"operating_day":"'$DAY'","plan_no":1,"version":0,
  "trips":[{"trip_id":"T1","energy":35},{"trip_id":"T2","energy":35}]}'

# 8) Block conflicting with the (new) charging window -> 409
echo "### overlapping block (expect 409)"; curl -s -o /tmp/blk.json -w "HTTP %{http_code}\n" -X POST "$B/fleet/blocks" -H 'Content-Type: application/json' -d '{"operating_day":"'$DAY'","charger_id":"C1","start_minute":0,"end_minute":60}'; j < /tmp/blk.json; echo

# 9) Lists
get "/fleet/plans?operating_day=$DAY"
get "/fleet/vehicles?operating_day=$DAY"
