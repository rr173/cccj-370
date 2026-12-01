import sys
sys.path.insert(0, "/workspace/accessibility-map")
exec(open("/workspace/scratch-fleet/verify.py").read().split("# S1:")[0])
b, f, ent, pub = make_world()
add_trip(b, pub, ent, "A", 100, 200)
add_trip(b, pub, ent, "B", 300, 400)
add_vehicle(f, "V1", {"W1":"manual"}, cap=100, mid=0)
add_vehicle(f, "V2", {"W1":"manual"}, cap=100, mid=0)
f.register_charger({"id":"C1","operating_day":DAY})
p1 = f.submit_plan({"operating_day":DAY,"plan_no":1,"version":0,
    "trips":[{"trip_id":"A","energy":40}]})
p2 = f.submit_plan({"operating_day":DAY,"plan_no":2,"version":0,
    "trips":[{"trip_id":"B","energy":40}]})
print("p1", p1["vehicles"])
print("p2", p2["vehicles"])
# Now replace p1 with energy 50
try:
    p1b = f.submit_plan({"operating_day":DAY,"plan_no":1,"version":0,
        "trips":[{"trip_id":"A","energy":50}]})
    print("p1b", p1b["vehicles"])
except Exception as e:
    print("ERR", type(e).__name__, e)
    # direct solver probe
    from app.fleet import _PlanSolver
    other = f._other_plan_usage(DAY, 1)
    print("other usage", other)
    avail = {vid: v for vid, v in f.vehicles[DAY].items() if vid not in other["vehicles"]}
    print("avail", list(avail))
    solver = _PlanSolver(b, avail, f.chargers[DAY], f._active_blocks(DAY),
                         other["charger_windows"], {"A": 50})
    print("compat", solver.compatible)
    sol = solver.solve()
    print("sol", sol)

# Probe charging search directly
from app.fleet import _ChargingSearch, _Window
v1 = f.vehicles[DAY]["V1"]
info = {"A": (100, 200, {"W1":"manual"})}
search = _ChargingSearch(
    tasks=[(v1, ["A"])], charger_ids=["C1"], blocks=[],
    external_busy=[{"charger_id":"C1","start_minute":40,"end_minute":80}],
    trip_info=info, trip_energies={"A":50})
print("steps", search.steps)
cands = search._candidate_windows(search.steps[0], 0)
print("candidates count", len(cands))
print(cands[:8])
print("runs", search._free_runs("C1", 0, 100))
print("run result", search.run())
