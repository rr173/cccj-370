import sys, time, json
sys.path.insert(0, "/workspace/accessibility-map")
from app.service import MapService
from app.booking import BookingService
from app.fleet import FleetService
from app.service import ConflictError, ValidationError

DAY = "2026-12-10"
fails = []
def check(name, cond, extra=""):
    print(("PASS" if cond else "FAIL"), name, extra)
    if not cond: fails.append(name)

def yard_setup(n_entrances=8):
    svc = MapService()
    svc.create_site({"id": "depot"})
    svc.create_site({"id": "outer"})
    svc.create_boundary({"id": "edge", "site_a": "depot", "site_b": "outer",
                         "points": [[0, 0], [1000, 0]]})
    ents = {}
    for i in range(n_entrances):
        label = f"d{i}"
        t = f"{(i+1) * 11}/{n_entrances*11}"
        svc.create_draft({"id": f"d{i}"})
        svc.add_operation(f"d{i}", {"op": "add_entrance", "boundary_id": "edge",
            "view_side": "a", "site_id": "depot", "segment": 0, "t": t, "label": label})
        prev = svc.preview_draft(f"d{i}")
        svc.approve_draft(f"d{i}", {"site_id": "depot", "content_hash": prev["content_hash"]})
        svc.publish_draft(f"d{i}", {})
    view = svc.read_current_map()
    for e in view["entrances"]:
        ents[e["label"]] = e["entrance_id"]
    return svc, ents, view["publication"]

def make_world(n_entrances=8):
    map_svc, ent, pub = yard_setup(n_entrances)
    booking = BookingService(map_svc)
    fleet = FleetService(booking)
    return booking, fleet, ent, pub

def add_trip(booking, pub, ent, tid, t0, t1, slots=None):
    ids = list(ent.values())
    slots = slots or [{"code":"W1","equipment":"manual"}]
    return booking.register_trip({"id": tid, "operating_day": DAY, "publication": pub,
        "stops": [{"minute": t0, "entrance_id": ids[0]},
                  {"minute": t1, "entrance_id": ids[1 % len(ids)]}],
        "slots": slots})

def add_vehicle(fleet, vid, slots, cap=100, mid=0):
    return fleet.register_vehicle({"id": vid, "operating_day": DAY,
        "slots": [{"code": c, "equipment": e} for c, e in slots.items()],
        "battery_cap": cap, "midnight_charge": mid})

def validate_plan(fleet, booking, plan, label=""):
    day = plan["operating_day"]
    if plan["cleared"]:
        return
    trips = {t["trip_id"]: t for t in plan["trips"]}
    charger_intervals = {}
    for v in plan["vehicles"]:
        vid = v["vehicle_id"]
        veh = fleet.vehicles[day][vid]
        assigned = [tid for tid, t in trips.items() if t["vehicle_id"] == vid]
        assigned.sort(key=lambda tid: booking.trips[tid].stops[0].minute)
        level = veh.midnight_charge
        sessions = sorted(v["charging"], key=lambda s: (s["start_minute"], s["end_minute"]))
        si = 0; prev_return = 0
        for tid in assigned:
            trip = booking.trips[tid]
            dep, ret = trip.stops[0].minute, trip.stops[-1].minute
            gap_s = prev_return
            while si < len(sessions) and sessions[si]["start_minute"] < dep:
                s = sessions[si]
                assert s["start_minute"] >= gap_s, (label, "session before gap", s, gap_s)
                assert s["end_minute"] <= dep, (label, "session crosses departure", s)
                assert 0 <= s["start_minute"] < s["end_minute"] <= 1440
                assert level + (s["end_minute"] - s["start_minute"]) <= veh.battery_cap, (label, "cap")
                level += s["end_minute"] - s["start_minute"]
                cid = s["charger_id"]
                for a, b in charger_intervals.setdefault(cid, []):
                    assert not (s["start_minute"] < b and a < s["end_minute"]), (label, "charger overlap", cid, s, (a,b))
                charger_intervals[cid].append((s["start_minute"], s["end_minute"]))
                for blk in fleet.blocks.values():
                    if blk.active and blk.operating_day == day and blk.charger_id == cid:
                        assert not (s["start_minute"] < blk.end_minute and blk.start_minute < s["end_minute"]), (label, "block", s, blk)
                si += 1
            assert level >= trips[tid]["energy"], (label, "energy", tid, level, trips[tid]["energy"])
            level -= trips[tid]["energy"]
            assert level >= 0
            prev_return = ret
        assert si == len(sessions), (label, "extra sessions")
    for tid, t in trips.items():
        veh = fleet.vehicles[day][t["vehicle_id"]]
        for slot in booking.trips[tid].slots:
            assert veh.slots.get(slot.code) == slot.equipment, (label, "support", tid)

# S1: genuinely overlapping trips -> min vehicles 2; with 2 vehicles both used
b, f, ent, pub = make_world()
add_trip(b, pub, ent, "A", 60, 300)
add_trip(b, pub, ent, "B", 100, 340)   # overlaps A
add_trip(b, pub, ent, "C", 400, 500)   # after both, can share either
add_vehicle(f, "V1", {"W1":"manual"}, cap=200, mid=100)
add_vehicle(f, "V2", {"W1":"manual"}, cap=200, mid=100)
f.register_charger({"id":"C1","operating_day":DAY})
t0=time.time()
p1 = f.submit_plan({"operating_day":DAY,"plan_no":1,"version":0,
    "trips":[{"trip_id":"A","energy":10},{"trip_id":"B","energy":10},{"trip_id":"C","energy":10}]})
check("S1 min vehicles=2", p1["vehicle_count"]==2, str([(v["vehicle_id"], [(s["start_minute"], s["end_minute"]) for s in v["charging"]]) for v in p1["vehicles"]]))
validate_plan(f,b,p1,"S1")
print("  S1 time %.3fs" % (time.time()-t0))

# S2: zero-length gap back-to-back with energy exceeding midnight charge -> infeasible
b, f, ent, pub = make_world()
add_trip(b, pub, ent, "T1", 60, 100)
add_trip(b, pub, ent, "T2", 100, 140)
add_vehicle(f, "V1", {"W1":"manual"}, cap=50, mid=0)
f.register_charger({"id":"C1","operating_day":DAY})
try:
    f.submit_plan({"operating_day":DAY,"plan_no":1,"version":0,
        "trips":[{"trip_id":"T1","energy":40},{"trip_id":"T2","energy":40}]})
    check("S2 zero-gap infeasible rejected", False)
except ValidationError as e:
    check("S2 zero-gap infeasible rejected", "no feasible" in str(e), str(e))

# S3: overcharge early to bridge a fully blocked inter-trip gap
b, f, ent, pub = make_world()
add_trip(b, pub, ent, "T1", 60, 120)
add_trip(b, pub, ent, "T2", 200, 260)
add_vehicle(f, "V1", {"W1":"manual"}, cap=100, mid=0)
f.register_charger({"id":"C1","operating_day":DAY})
f.register_block({"operating_day":DAY,"charger_id":"C1","start_minute":120,"end_minute":200})
try:
    f.submit_plan({"operating_day":DAY,"plan_no":1,"version":0,
        "trips":[{"trip_id":"T1","energy":30},{"trip_id":"T2","energy":40}]})
    check("S3 tight overcharge infeasible", False)
except ValidationError as e:
    check("S3 tight overcharge infeasible", "no feasible" in str(e), str(e))

# S3b: same but early gap allows 70 charge? departure at 80 -> gap 0..80 length80, demand total70, cap100
b, f, ent, pub = make_world()
add_trip(b, pub, ent, "T1", 80, 120)
add_trip(b, pub, ent, "T2", 200, 260)
add_vehicle(f, "V1", {"W1":"manual"}, cap=100, mid=0)
f.register_charger({"id":"C1","operating_day":DAY})
f.register_block({"operating_day":DAY,"charger_id":"C1","start_minute":120,"end_minute":200})
p = f.submit_plan({"operating_day":DAY,"plan_no":1,"version":0,
    "trips":[{"trip_id":"T1","energy":30},{"trip_id":"T2","energy":40}]})
validate_plan(f,b,p,"S3b")
sess = p["vehicles"][0]["charging"]
# total demand 70, midnight 0, only early gap usable (inter-gap blocked):
# one session in [0,80) of exactly 70 minutes is the minimum-charge answer.
check("S3b overcharge early 70 in [0,80)",
      len(sess)==1 and sess[0]["start_minute"]==0 and sess[0]["end_minute"]==70, str(sess))

# S4: one charger contested by two vehicles with pre-trip charging windows
b, f, ent, pub = make_world()
add_trip(b, pub, ent, "A", 100, 200)
add_trip(b, pub, ent, "B", 100, 200)
add_vehicle(f, "V1", {"W1":"manual"}, cap=100, mid=0)
add_vehicle(f, "V2", {"W1":"manual"}, cap=100, mid=0)
f.register_charger({"id":"C1","operating_day":DAY})
p = f.submit_plan({"operating_day":DAY,"plan_no":1,"version":0,
    "trips":[{"trip_id":"A","energy":40},{"trip_id":"B","energy":40}]})
check("S4 two vehicles one charger", p["vehicle_count"]==2)
validate_plan(f,b,p,"S4")
alliv = sorted((s["start_minute"],s["end_minute"],v["vehicle_id"]) for v in p["vehicles"] for s in v["charging"])
print("  S4 sessions:", alliv)
check("S4 charger sessions disjoint and cover 80 total",
      alliv[0][1]<=alliv[1][0] and sum(e-s for s,e,_ in alliv)==80, str(alliv))

# S5: cross-plan isolation: plan1 takes V1 + C1 window; plan2 cannot reuse V1, can use C1 disjoint
b, f, ent, pub = make_world()
add_trip(b, pub, ent, "A", 100, 200)
add_trip(b, pub, ent, "B", 300, 400)
add_vehicle(f, "V1", {"W1":"manual"}, cap=100, mid=0)
add_vehicle(f, "V2", {"W1":"manual"}, cap=100, mid=0)
f.register_charger({"id":"C1","operating_day":DAY})
p1 = f.submit_plan({"operating_day":DAY,"plan_no":1,"version":0,
    "trips":[{"trip_id":"A","energy":40}]})
check("S5 plan1 uses V1", p1["vehicles"][0]["vehicle_id"]=="V1", str(p1["vehicles"]))
# plan2 trip B at 300; V1 blocked (used by plan1), V2 free; C1 free in its pre-gap
p2 = f.submit_plan({"operating_day":DAY,"plan_no":2,"version":0,
    "trips":[{"trip_id":"B","energy":40}]})
check("S5 plan2 uses V2", p2["vehicles"][0]["vehicle_id"]=="V2", str(p2["vehicles"]))
validate_plan(f,b,p1,"S5p1"); validate_plan(f,b,p2,"S5p2")
# trip already in another plan -> 409
try:
    f.submit_plan({"operating_day":DAY,"plan_no":3,"version":0,
        "trips":[{"trip_id":"A","energy":1}]})
    check("S5 duplicate trip rejected", False)
except ConflictError as e:
    check("S5 duplicate trip 409", "already scheduled" in str(e), str(e))
# stale version
try:
    f.submit_plan({"operating_day":DAY,"plan_no":1,"version":99,
        "trips":[{"trip_id":"A","energy":41}]})
    check("S5 stale version rejected", False)
except ConflictError as e:
    check("S5 stale version 409", "version 0" in str(e), str(e))
# correct version replacement reassigns and frees? replace plan1 with A energy 50 -> still V1
p1b = f.submit_plan({"operating_day":DAY,"plan_no":1,"version":0,
    "trips":[{"trip_id":"A","energy":20}]})
check("S5 replace bumps version to 1", p1b["version"]==1)
validate_plan(f,b,p1b,"S5replace")
s1b = p1b["vehicles"][0]["charging"]
check("S5 replacement uses compact [0,20) disjoint from plan2 [40,80)",
      len(s1b)==1 and s1b[0]["start_minute"]==0 and s1b[0]["end_minute"]==20, str(s1b))
validate_plan(f,b,p1b,"S5replace")
# stale now version 0
try:
    f.submit_plan({"operating_day":DAY,"plan_no":1,"version":0,
        "trips":[{"trip_id":"A","energy":1}]})
    check("S5 old version after replace rejected", False)
except ConflictError:
    check("S5 old version after replace 409", True)
# clear plan2 with correct version
p2c = f.submit_plan({"operating_day":DAY,"plan_no":2,"version":0, "trips":[]})
check("S5 clear keeps version 1", p2c["cleared"] and p2c["version"]==1)
# after clearing plan2, B is free and can go into plan1 replacement? plan1 v1 currently has A
p1c = f.submit_plan({"operating_day":DAY,"plan_no":1,"version":1,
    "trips":[{"trip_id":"A","energy":20},{"trip_id":"B","energy":40}]})
check("S5 absorb freed trip into plan1 (1 vehicle)", p1c["version"]==2 and p1c["vehicle_count"]==1, str([(v["vehicle_id"]) for v in p1c["vehicles"]]))
validate_plan(f,b,p1c,"S5final")

# S6: block registration conflicts with active charging -> 409; non-overlap ok
b, f, ent, pub = make_world()
add_trip(b, pub, ent, "A", 100, 200)
add_vehicle(f, "V1", {"W1":"manual"}, cap=100, mid=0)
f.register_charger({"id":"C1","operating_day":DAY})
p = f.submit_plan({"operating_day":DAY,"plan_no":1,"version":0,
    "trips":[{"trip_id":"A","energy":40}]})
s = p["vehicles"][0]["charging"][0]
# charging likely [0,40); register block covering it
try:
    f.register_block({"operating_day":DAY,"charger_id":"C1",
        "start_minute": s["start_minute"], "end_minute": s["end_minute"]})
    check("S6 conflicting block rejected", False)
except ConflictError as e:
    check("S6 conflicting block 409", "overlaps active charging" in str(e), str(e))
# disjoint block ok
blk = f.register_block({"operating_day":DAY,"charger_id":"C1","start_minute":700,"end_minute":800})
check("S6 disjoint block accepted", blk["status"]=="active")
f.revoke_block(blk["block_id"])
check("S6 revoke idempotent", f.revoke_block(blk["block_id"])["status"]=="revoked")

# S7: worst-case scale stress: 6 vehicles, 12 trips, large gaps, tight charger
b, f, ent, pub = make_world(n_entrances=12)
ids = list(ent.values())
trip_defs = []
# 12 trips across the day with overlapping clusters to force many vehicles
times = [(100,160),(120,180),(140,200),(160,220),   # cluster 1 overlaps
         (300,360),(320,380),(340,400),(360,420),   # cluster 2
         (500,560),(520,580),(540,600),(560,620)]   # cluster 3
for i,(t0,t1) in enumerate(times):
    tid=f"ST{i}"
    b.register_trip({"id":tid,"operating_day":DAY,"publication":pub,
        "stops":[{"minute":t0,"entrance_id":ids[i % len(ids)]},
                 {"minute":t1,"entrance_id":ids[(i+1) % len(ids)]}],
        "slots":[{"code":"W1","equipment":"manual"}]})
    trip_defs.append((tid, 20))
for i in range(6):
    add_vehicle(f, f"V{i}", {"W1":"manual"}, cap=200, mid=50)
for c in range(3):
    f.register_charger({"id":f"C{c}","operating_day":DAY})
t0=time.time()
p = f.submit_plan({"operating_day":DAY,"plan_no":1,"version":0,
    "trips":[{"trip_id":tid,"energy":e} for tid,e in trip_defs]})
dt=time.time()-t0
validate_plan(f,b,p,"S7")
check("S7 6v/12t solved quickly", dt < 5.0,
      f"vehicles={p['vehicle_count']} time={dt:.3f}s")
print("  S7 time %.3fs vehicles=%d" % (dt, p["vehicle_count"]))

# S8: infeasible stress: huge energy demands that no charging can cover
b, f, ent, pub = make_world()
add_trip(b, pub, ent, "X1", 1400, 1430)
add_vehicle(f, "V1", {"W1":"manual"}, cap=100, mid=0)
f.register_charger({"id":"C1","operating_day":DAY})
t0=time.time()
try:
    f.submit_plan({"operating_day":DAY,"plan_no":1,"version":0,
        "trips":[{"trip_id":"X1","energy":100000}]})
    check("S8 impossible energy rejected", False)
except ValidationError:
    check("S8 impossible energy rejected", True)
print("  S8 time %.3fs" % (time.time()-t0))

print()
print("FAILURES:", fails)
sys.exit(1 if fails else 0)
