import sys, time
sys.path.insert(0, "/workspace/accessibility-map")
exec(open("/workspace/scratch-fleet/verify.py").read().split("# S1:")[0])
b, f, ent, pub = make_world()
add_trip(b, pub, ent, "A", 100, 200)
add_trip(b, pub, ent, "B", 300, 400)
add_vehicle(f, "V1", {"W1":"manual"}, cap=100, mid=0)
add_vehicle(f, "V2", {"W1":"manual"}, cap=100, mid=0)
f.register_charger({"id":"C1","operating_day":DAY})
f.submit_plan({"operating_day":DAY,"plan_no":1,"version":0,
    "trips":[{"trip_id":"A","energy":40}]})
f.submit_plan({"operating_day":DAY,"plan_no":2,"version":0,
    "trips":[{"trip_id":"B","energy":40}]})
other = f._other_plan_usage(DAY, 1)
avail = {vid: v for vid, v in f.vehicles[DAY].items() if vid not in other["vehicles"]}
from app.fleet import _PlanSolver, _ChargingSearch
solver = _PlanSolver(b, avail, f.chargers[DAY], f._active_blocks(DAY),
                     other["charger_windows"], {"A": 50})
# replicate _schedule_charging for assignment {"A":"V1"}
t0=time.time()
cs = _ChargingSearch(tasks=[(avail["V1"], ["A"])], charger_ids=["C1"],
    blocks=[], external_busy=other["charger_windows"],
    trip_info=solver.trip_info, trip_energies={"A":50})
cands = cs._candidate_windows(cs.steps[0], 0)
print("candidates:", len(cands), "elapsed cand %.3f" % (time.time()-t0))
t0=time.time()
res = cs.run()
print("run result:", res, "time %.3f" % (time.time()-t0))
