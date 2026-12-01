import sys, time, random
sys.path.insert(0, "/workspace/accessibility-map")
from app.service import MapService
from app.booking import BookingService
from app.fleet import FleetService
from app.service import ValidationError, ConflictError

DAY="D"
def yard(n=12):
    svc=MapService(); svc.create_site({"id":"depot"}); svc.create_site({"id":"outer"})
    svc.create_boundary({"id":"e","site_a":"depot","site_b":"outer","points":[[0,0],[1000,0]]})
    ents={}
    for i in range(n):
        lab=f"d{i}"; t=f"{(i+1)*7}/{n*7}"
        svc.create_draft({"id":f"d{i}"})
        svc.add_operation(f"d{i}",{"op":"add_entrance","boundary_id":"e","view_side":"a","site_id":"depot","segment":0,"t":t,"label":lab})
        pv=svc.preview_draft(f"d{i}"); svc.approve_draft(f"d{i}",{"site_id":"depot","content_hash":pv["content_hash"]}); svc.publish_draft(f"d{i}",{})
    for e in svc.read_current_map()["entrances"]: ents[e["label"]]=e["entrance_id"]
    return svc,ents,svc.read_current_map()["publication"]

rng = random.Random(42)
worst = 0.0; worst_case=None
results={"feasible":0,"infeasible":0,"errors":0}
for case in range(60):
    ms,ent,pub = yard(12)
    bk = BookingService(ms); fl = FleetService(bk)
    nv = rng.randint(1,6); nc = rng.randint(1,4); nt = rng.randint(1,12)
    for v in range(nv):
        cap=rng.choice([20,50,100,200,500]); mid=rng.randint(0,cap)
        fl.register_vehicle({"id":f"V{v}","operating_day":DAY,
            "slots":[{"code":"W1","equipment":"manual"}], "battery_cap":cap,"midnight_charge":mid})
    for c in range(nc):
        fl.register_charger({"id":f"C{c}","operating_day":DAY})
    ids=list(ent.values())
    trips=[]
    for t in range(nt):
        t0=rng.randint(0,1300); dur=rng.randint(10,120); t1=min(1440,t0+dur)
        tid=f"T{t}"
        bk.register_trip({"id":tid,"operating_day":DAY,"publication":pub,
            "stops":[{"minute":t0,"entrance_id":ids[t%len(ids)]},
                     {"minute":t1,"entrance_id":ids[(t+1)%len(ids)]}],
            "slots":[{"code":"W1","equipment":"manual"}]})
        energy=rng.choice([0,1,5,20,50,100,300,1000])
        trips.append({"trip_id":tid,"energy":energy})
    # random blocks
    for _ in range(rng.randint(0,3)):
        cid=f"C{rng.randrange(nc)}"; s=rng.randint(0,1400); e=min(1440,s+rng.randint(10,200))
        try: fl.register_block({"operating_day":DAY,"charger_id":cid,"start_minute":s,"end_minute":e})
        except ConflictError: pass
    t0=time.time()
    try:
        p=fl.submit_plan({"operating_day":DAY,"plan_no":1,"version":0,"trips":trips})
        dt=time.time()-t0
        results["feasible"]+=1
        # validate invariants cheaply via stored plan
        assert p["vehicle_count"]<=nv
    except ValidationError as e:
        dt=time.time()-t0
        if "no feasible" in str(e): results["infeasible"]+=1
        else: results["errors"]+=1; print("UNEXPECTED", case, e)
    except Exception as e:
        results["errors"]+=1; print("CRASH case",case,type(e).__name__,e)
        raise
    if dt>worst: worst=dt; worst_case=case
print("results",results,"worst %.3fs case %s"%(worst,worst_case))
