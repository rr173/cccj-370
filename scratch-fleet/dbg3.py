import sys
sys.path.insert(0, "/workspace/accessibility-map")
from app.fleet import _ChargingSearch
from app.booking import BookingService
from app.service import MapService
from tests.test_booking import two_site_map
ms, ent, pub = two_site_map()
bk = BookingService(ms)
DAY="D"
bk.register_trip({"id":"A","operating_day":DAY,"publication":pub,
  "stops":[{"minute":100,"entrance_id":ent["park"]},{"minute":200,"entrance_id":ent["hall"]}],
  "slots":[{"code":"W1","equipment":"manual"}]})
from app.fleet import Vehicle
v1 = Vehicle(id="V1", operating_day=DAY, slots={"W1":"manual"}, battery_cap=100, midnight_charge=0)
info = {"A": (100,200,{"W1":"manual"})}
busy = [{"charger_id":"C1","start_minute":40,"end_minute":80}]
cs = _ChargingSearch(tasks=[(v1,["A"])], charger_ids=["C1"], blocks=[],
    external_busy=busy, trip_info=info, trip_energies={"A":50})
print("steps", cs.steps)
cands = cs._candidate_windows(cs.steps[0], 0)
target = [c for c in cands if c[0].start==80 and c[0].end==100]
print("target cand", target)
print("energy feasible from 1:", cs._energy_feasible_from(1, {"V1": 50}))
# manual single-step search trace
print("run:", cs.run())
print("windows:", cs.windows)

# Instrument the search manually by replicating with tracing
orig = cs._search
def traced(step_index, energy, charged):
    print(f"  enter step={step_index} energy={energy} charged={charged} best={getattr(cs,'_best_cost',None)}")
    r = orig(step_index, energy, charged)
    print(f"  exit step={step_index} -> {r}")
    return r
cs._search = traced
print("traced run:", cs.run())
