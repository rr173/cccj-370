import sys
sys.path.insert(0, "/workspace/accessibility-map")
from app.service import MapService
from app.booking import BookingService
from app.fleet import FleetService
import json

def yard_map(ts=("1/4", "1/2", "3/4")):
    svc = MapService()
    svc.create_site({"id": "depot"})
    svc.create_site({"id": "outer"})
    svc.create_boundary({"id": "edge", "site_a": "depot", "site_b": "outer",
                         "points": [[0, 0], [10, 0]]})
    ents = {}
    for i, t in enumerate(ts):
        label = f"d{i}"
        svc.create_draft({"id": f"d{i}"})
        svc.add_operation(f"d{i}", {"op": "add_entrance", "boundary_id": "edge",
            "view_side": "a", "site_id": "depot", "segment": 0, "t": t, "label": label})
        prev = svc.preview_draft(f"d{i}")
        svc.approve_draft(f"d{i}", {"site_id": "depot", "content_hash": prev["content_hash"]})
        svc.publish_draft(f"d{i}", {})
    view = svc.read_current_map()
    for e in view["entrances"]:
        ents[e["label"]] = e["entrance_id"]
    return svc, ents, view["publication"]

map_svc, ent, pub = yard_map()
booking = BookingService(map_svc)
fleet = FleetService(booking)
DAY = "2026-12-10"
e1, e2, e3 = ent["d0"], ent["d1"], ent["d2"]

booking.register_trip({"id": "T1", "operating_day": DAY, "publication": pub,
    "stops": [{"minute": 60, "entrance_id": e1}, {"minute": 120, "entrance_id": e2}],
    "slots": [{"code": "W1", "equipment": "manual"}]})
booking.register_trip({"id": "T2", "operating_day": DAY, "publication": pub,
    "stops": [{"minute": 180, "entrance_id": e2}, {"minute": 240, "entrance_id": e3}],
    "slots": [{"code": "W1", "equipment": "manual"}]})
fleet.register_vehicle({"id": "V1", "operating_day": DAY,
    "slots": [{"code": "W1", "equipment": "manual"}],
    "battery_cap": 100, "midnight_charge": 0})
fleet.register_charger({"id": "C1", "operating_day": DAY})
plan = fleet.submit_plan({"operating_day": DAY, "plan_no": 1, "version": 0,
    "trips": [{"trip_id": "T1", "energy": 30}, {"trip_id": "T2", "energy": 30}]})
print(json.dumps(plan, ensure_ascii=False, indent=1))
