import json, sys, urllib.request
BASE = sys.argv[1]

def call(method, path, payload=None):
    data = json.dumps(payload).encode() if payload is not None else None
    req = urllib.request.Request(BASE+path, data=data,
        headers={"Content-Type":"application/json"}, method=method)
    with urllib.request.urlopen(req, timeout=10) as r:
        return json.loads(r.read().decode())

call("POST","/sites",{"id":"depot"})
call("POST","/sites",{"id":"outer"})
call("POST","/boundaries",{"id":"edge","site_a":"depot","site_b":"outer",
                           "points":[[0,0],[1000,0]]})
ents = {}
for i,(t,label) in enumerate([("1/4","yard-a"),("1/2","yard-b"),("3/4","yard-c")]):
    did=f"d{i}"
    call("POST","/drafts",{"id":did})
    call("POST",f"/drafts/{did}/ops",{"op":"add_entrance","boundary_id":"edge",
        "view_side":"a","site_id":"depot","segment":0,"t":t,"label":label})
    prev = call("POST",f"/drafts/{did}/preview",{})
    call("POST",f"/drafts/{did}/approvals",
         {"site_id":"depot","content_hash":prev["content_hash"]})
    call("POST",f"/drafts/{did}/publish",{})
m = call("GET","/map")
pub = m["publication"]
for e in m["entrances"]:
    ents[e["label"]] = e["entrance_id"]
print(json.dumps({"publication":pub,"entrances":ents}))
