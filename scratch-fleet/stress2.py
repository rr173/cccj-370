import sys, time, random, signal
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

rng = random.Random(7)
worst=0.0; wc=None
counts={"feasible":0,"infeasible":0,"errors":0}
slow=[]
for case in range(120):
    ms,ent,pub = yard(12)
    bk = BookingService(ms); fl = FleetService(bk)
    nv=rng.randint(1,6); nc=rng.randint(1,4); nt=rng.randint(1,12)
    for v in range(nv):
        cap=rng.choice([10,20,50,100,200,500,1440]); mid=rng.randint(0,cap)
        fl.register_vehicle({"id":f"V{v}","operating_day":DAY,
            "slots":[{"code":"W1","equipment":"manual"}],"battery_cap":cap,"midnight_charge":mid})
    for c in range(nc): fl.register_charger({"id":f"C{c}","operating_day":DAY})
    ids=list(ent.values()); trips=[]
    for t in range(nt):
        t0=rng.randint(0,1300); t1=min(1440,t0+rng.randint(5,140)); tid=f"T{t}"
        bk.register_trip({"id":tid,"operating_day":DAY,"publication":pub,
            "stops":[{"minute":t0,"entrance_id":ids[t%len(ids)]},
                     {"minute":t1,"entrance_id":ids[(t+1)%len(ids)]}],
            "slots":[{"code":"W1","equipment":"manual"}]})
        trips.append({"trip_id":tid,"energy":rng.choice([0,1,3,10,30,80,200,1000,5000])})
    for _ in range(rng.randint(0,4)):
        cid=f"C{rng.randrange(nc)}"; s=rng.randint(0,1430); e=min(1440,s+rng.randint(5,250))
        try: fl.register_block({"operating_day":DAY,"charger_id":cid,"start_minute":s,"end_minute":e})
        except ConflictError: pass
    t0=time.time()
    try:
        p=fl.submit_plan({"operating_day":DAY,"plan_no":1,"version":0,"trips":trips})
        counts["feasible"]+=1
        # full invariant validation (inline)
        trips_v={t["trip_id"]:t for t in p["trips"]}
        civ={}
        for v in p["vehicles"]:
            vid=v["vehicle_id"]; veh=fl.vehicles[DAY][vid]
            assigned=sorted([tid for tid,t in trips_v.items() if t["vehicle_id"]==vid],
                            key=lambda tid: bk.trips[tid].stops[0].minute)
            lvl=veh.midnight_charge; ss=sorted(v["charging"],key=lambda s:(s["start_minute"],s["end_minute"]))
            si=0; prev=0
            for tid in assigned:
                tr=bk.trips[tid]; dep,ret=tr.stops[0].minute,tr.stops[-1].minute
                while si<len(ss) and ss[si]["start_minute"]<dep:
                    s=ss[si]; assert s["start_minute"]>=prev and s["end_minute"]<=dep
                    assert lvl+s["end_minute"]-s["start_minute"]<=veh.battery_cap
                    lvl+=s["end_minute"]-s["start_minute"]
                    for a,b in civ.setdefault(s["charger_id"],[]):
                        assert not (s["start_minute"]<b and a<s["end_minute"])
                    civ[s["charger_id"]].append((s["start_minute"],s["end_minute"]))
                    for blk in fl.blocks.values():
                        if blk.active and blk.operating_day==DAY and blk.charger_id==s["charger_id"]:
                            assert not (s["start_minute"]<blk.end_minute and blk.start_minute<s["end_minute"])
                    si+=1
                assert lvl>=trips_v[tid]["energy"], (case,tid,lvl,trips_v[tid]["energy"])
                lvl-=trips_v[tid]["energy"]; prev=ret
            assert si==len(ss)
    except ValidationError as e:
        if "no feasible" in str(e): counts["infeasible"]+=1
        elif "time budget" in str(e): counts["errors"]+=1; print("TIMEOUT case",case)
        else: counts["errors"]+=1; print("UNEXPECTED",case,e)
    except Exception as e:
        counts["errors"]+=1; print("CRASH",case,type(e).__name__,e); raise
    dt=time.time()-t0
    if dt>worst: worst=dt; wc=case
    if dt>0.5: slow.append((case,round(dt,3),nv,nc,nt))
print("counts",counts,"worst %.3fs case %s"%(worst,wc),"slow(>0.5s)",slow[:10])
