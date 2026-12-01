import sys
sys.path.insert(0, "/workspace/accessibility-map")
exec(open("/workspace/scratch-fleet/verify.py").read().split("# S1:")[0])
b, f, ent, pub = make_world()
add_trip(b, pub, ent, "A", 60, 300)
add_trip(b, pub, ent, "B", 100, 340)
add_trip(b, pub, ent, "C", 400, 500)
add_vehicle(f, "V1", {"W1":"manual"}, cap=200, mid=100)
add_vehicle(f, "V2", {"W1":"manual"}, cap=200, mid=100)
f.register_charger({"id":"C1","operating_day":DAY})
from app.fleet import _PlanSolver
solver = _PlanSolver(b, f.vehicles[DAY], f.chargers[DAY], [], [],
                     {"A":10,"B":10,"C":10})
print("compat", solver.compatible)
sol = solver.solve()
print("sol", sol)
if sol:
    print("charging", sol.charging)
