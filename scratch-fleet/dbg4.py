import sys
sys.path.insert(0, "/workspace/accessibility-map")
from app.fleet import _ChargingSearch, _Window
from app.fleet import Vehicle
v1 = Vehicle(id="V1", operating_day="D", slots={"W1":"manual"}, battery_cap=100, midnight_charge=0)
cs = _ChargingSearch(tasks=[(v1,["A"])], charger_ids=["C1"], blocks=[],
    external_busy=[{"charger_id":"C1","start_minute":40,"end_minute":80}],
    trip_info={"A":(100,200,{})}, trip_energies={"A":50})
step = cs.steps[0]
cands = cs._candidate_windows(step, 0)
# manually walk only the target candidate
w, length = [c for c in cands if c[0].start==80 and c[0].end==100][0]
print("trying", w, length)
cs.busy[w.charger_id].append((w.start,w.end)); cs.busy[w.charger_id].sort()
cs.windows["V1"].append(w)
level_after = min(100, 0+length)
need=50
print("level_after", level_after, "covers?", level_after>=need)
ne = {"V1": level_after-need}
print("later ok?", cs._energy_feasible_from(1, ne))
print("recurse:", cs._search(1, ne, length))
print("windows now", cs.windows)
