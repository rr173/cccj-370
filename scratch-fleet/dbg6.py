import sys
sys.path.insert(0, "/workspace/accessibility-map")
from app.fleet import _ChargingPlanner, Vehicle
v1=Vehicle(id="V1",operating_day="D",slots={"W1":"manual"},battery_cap=100,midnight_charge=0)
p=_ChargingPlanner(tasks=[(v1,["T1","T2"])],charger_ids=["C1"],blocks=[],external_busy=[],
  trip_info={"T1":(80,120,{}),"T2":(200,260,{})},trip_energies={"T1":30,"T2":40})
p.steps=[{"vehicle":v1,"vehicle_id":"V1","trip_id":"T1","gap_start":0,"gap_end":80},
         {"vehicle":v1,"vehicle_id":"V1","trip_id":"T2","gap_start":120,"gap_end":200}]
# replicate DP with traces
cap=100; indices=[0,1]
dp={0:0}; tables=[]
for si in indices:
    step=p.steps[si]; gap_len=step["gap_end"]-step["gap_start"]; need=p.trip_energies[step["trip_id"]]
    nc={}; par={}
    for level,cost in dp.items():
        for length in range(0,min(gap_len,cap-level)+1):
            charged=min(cap,level+length)
            if charged<need: continue
            aft=charged-need; nc2=cost+length
            if aft not in nc or nc2<nc[aft]:
                nc[aft]=nc2; par[aft]=(level,length)
    print("step",si,"need",need,"gap",gap_len,"next states",nc)
    print("  parents",par)
    tables.append(par); dp=nc
final=min(dp,key=lambda lv:(dp[lv],-lv))
print("final",final,"cost",dp[final])
level=final
for pos in range(1,-1,-1):
    pre,length=tables[pos][level]
    print("back pos",pos,"key",level,"-> pre",pre,"len",length)
    level=pre
