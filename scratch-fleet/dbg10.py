import sys
sys.path.insert(0, "/workspace/accessibility-map")
exec(open("/workspace/scratch-fleet/verify.py").read().split("# S1:")[0])
b, f, ent, pub = make_world()
add_trip(b, pub, ent, "T1", 80, 120)
add_trip(b, pub, ent, "T2", 200, 260)
add_vehicle(f, "V1", {"W1":"manual"}, cap=100, mid=0)
f.register_charger({"id":"C1","operating_day":DAY})
f.register_block({"operating_day":DAY,"charger_id":"C1","start_minute":120,"end_minute":200})
from app.fleet import _ChargingPlanner
v1=f.vehicles[DAY]["V1"]
info={"T1":(80,120,{}),"T2":(200,260,{})}
p=_ChargingPlanner(tasks=[(v1,["T1","T2"])],charger_ids=["C1"],blocks=f._active_blocks(DAY),external_busy=[],trip_info=info,trip_energies={"T1":30,"T2":40})
p._build_energy_options()
print("opts", p.length_options)
for i in range(2):
    cw=p._candidate_windows(i)
    print("step",i,"ncand",len(cw),"first",cw[:3],"last",cw[-3:])
# Trace DFS
orig=p._place_dfs
depth=0
def traced(pending):
    global depth
    print("  "*depth, "DFS pending", pending, "busy", p.busy)
    depth+=1
    r=orig(pending)
    depth-=1
    print("  "*depth, "->", r, "placed", p.placed)
    return r
p._place_dfs=traced
print("RESULT", p._place_sessions())
