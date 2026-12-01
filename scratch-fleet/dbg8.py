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
from app.fleet import _ChargingPlanner
v1=f.vehicles[DAY]["V1"]; v2=f.vehicles[DAY]["V2"]
info={"A":(60,300,{"W1":"manual"}),"B":(100,340,{"W1":"manual"}),"C":(400,500,{"W1":"manual"})}
ener={"A":10,"B":10,"C":10}
# assignment A->V1, B->V2, C->V1 (the expected min-2 layout)
p=_ChargingPlanner(tasks=[(v1,["A","C"]),(v2,["B"])],charger_ids=["C1"],blocks=[],external_busy=[],trip_info=info,trip_energies=ener)
print("options", p._build_energy_options(), p.length_options)
print("place", p._place_sessions(), p.placed)
print("run", p.run())
