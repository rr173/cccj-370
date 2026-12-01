"""End-to-end HTTP tests for the electric fleet scheduling endpoints.

Runs the real :class:`~http.server.ThreadingHTTPServer` on an ephemeral port
with the full handler wiring (map + booking + settlement + fleet), including
a journal-restart case and a concurrent submission case.
"""

from __future__ import annotations

import json
import os
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer

from app.booking import BookingService
from app.fleet import FleetService
from app.http_app import Handler
from app.service import MapService
from app.settlement import SettlementService
from tests.test_fleet import DAY, yard_map


class FleetHttpHarness:
    def __init__(self, journal_path=None):
        self.map_svc, self.ent, self.pub = yard_map()
        self.service = self.map_svc
        self.booking = BookingService(self.map_svc, journal_path=journal_path)
        self.settlement = SettlementService(
            self.booking, journal_path=journal_path
        )
        self.fleet = FleetService(self.booking, journal_path=journal_path)
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        Handler.service = self.service
        Handler.booking = self.booking
        Handler.settlement = self.settlement
        Handler.fleet = self.fleet
        self.base = f"http://127.0.0.1:{self.server.server_address[1]}"
        self.thread = threading.Thread(
            target=self.server.serve_forever, daemon=True
        )

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *exc):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5)

    def request(self, method, path, payload=None):
        data = None
        headers = {"Content-Type": "application/json"}
        if payload is not None:
            data = json.dumps(payload).encode("utf-8")
        req = urllib.request.Request(
            self.base + path, data=data, headers=headers, method=method
        )
        try:
            with urllib.request.urlopen(req, timeout=15) as response:
                return response.status, json.loads(response.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            return exc.code, json.loads(exc.read().decode("utf-8"))

    # -- convenience builders over HTTP ---------------------------------
    def register_trip(self, trip_id, t0, t1, slots=None):
        ids = list(self.ent.values())
        slots = slots or [{"code": "W1", "equipment": "manual"}]
        status, body = self.request(
            "POST",
            "/trips",
            {
                "id": trip_id,
                "operating_day": DAY,
                "publication": self.pub,
                "stops": [
                    {"minute": t0, "entrance_id": ids[0]},
                    {"minute": t1, "entrance_id": ids[1 % len(ids)]},
                ],
                "slots": slots,
            },
        )
        assert status == 200, body
        return body

    def register_vehicle(self, vehicle_id, slots=None, cap=100, midnight=0):
        if slots is None:
            slot_payload = [{"code": "W1", "equipment": "manual"}]
        elif isinstance(slots, dict):
            slot_payload = [
                {"code": code, "equipment": equipment}
                for code, equipment in slots.items()
            ]
        else:
            slot_payload = slots
        status, body = self.request(
            "POST",
            "/fleet/vehicles",
            {
                "id": vehicle_id,
                "operating_day": DAY,
                "slots": slot_payload,
                "battery_cap": cap,
                "midnight_charge": midnight,
            },
        )
        assert status == 200, body
        return body

    def register_charger(self, charger_id="C1"):
        status, body = self.request(
            "POST",
            "/fleet/chargers",
            {"id": charger_id, "operating_day": DAY},
        )
        assert status == 200, body
        return body

    def submit_plan(self, plan_no, trips, version=0):
        return self.request(
            "POST",
            "/fleet/plans",
            {
                "operating_day": DAY,
                "plan_no": plan_no,
                "version": version,
                "trips": trips,
            },
        )


class FleetHttpTests(unittest.TestCase):
    def setUp(self):
        self.harness = FleetHttpHarness()
        self.harness.__enter__()
        self.addCleanup(self.harness.__exit__, None, None, None)
        self.req = self.harness.request
        self.h = self.harness

    def test_registry_endpoints_and_readback(self):
        status, body = self.req(
            "POST",
            "/fleet/vehicles",
            {
                "id": "V1", "operating_day": DAY,
                "slots": [{"code": "W1", "equipment": "manual"}],
                "battery_cap": 80, "midnight_charge": 20,
            },
        )
        self.assertEqual(status, 200, body)
        self.assertEqual(body["vehicle_id"], "V1")
        status, listing = self.req("GET", f"/fleet/vehicles?operating_day={DAY}")
        self.assertEqual(status, 200)
        self.assertEqual(listing["vehicles"][0]["midnight_charge"], 20)
        status, body = self.req(
            "POST", "/fleet/chargers", {"id": "C1", "operating_day": DAY}
        )
        self.assertEqual(status, 200, body)
        status, listing = self.req(
            "GET", f"/fleet/chargers?operating_day={DAY}"
        )
        self.assertEqual(status, 200)
        self.assertEqual(listing["chargers"][0]["blocks"], [])
        # Missing day query is a 422.
        status, body = self.req("GET", "/fleet/vehicles")
        self.assertEqual(status, 422)
        self.assertEqual(body["error"]["code"], "invalid_request")

    def test_full_plan_submit_read_replace_clear_flow(self):
        self.h.register_trip("T1", 60, 120)
        self.h.register_vehicle("V1", cap=100, midnight=0)
        self.h.register_charger("C1")

        status, plan = self.h.submit_plan(1, [{"trip_id": "T1", "energy": 30}])
        self.assertEqual(status, 200, plan)
        # First request uses base version 0; the stored arrangement is v1.
        self.assertEqual(plan["version"], 1)
        self.assertEqual(plan["vehicle_count"], 1)
        self.assertEqual(plan["trips"][0]["vehicle_id"], "V1")
        self.assertEqual(
            plan["vehicles"][0]["charging"][0],
            {
                "charger_id": "C1",
                "start_minute": 0,
                "end_minute": 30,
                "duration_minutes": 30,
            },
        )

        status, fetched = self.req("GET", f"/fleet/plans/{DAY}/1")
        self.assertEqual(status, 200)
        self.assertEqual(fetched["version"], 1)
        status, listing = self.req("GET", f"/fleet/plans?operating_day={DAY}")
        self.assertEqual(status, 200)
        self.assertEqual(len(listing["plans"]), 1)

        # Stale version -> 409 and the arrangement is unchanged.
        status, conflict = self.h.submit_plan(
            1, [{"trip_id": "T1", "energy": 30}], version=5
        )
        self.assertEqual(status, 409)
        self.assertEqual(conflict["error"]["code"], "conflict")

        # Replace with the read version 1 and a different energy -> v2.
        status, replaced = self.h.submit_plan(
            1, [{"trip_id": "T1", "energy": 20}], version=1
        )
        self.assertEqual(status, 200, replaced)
        self.assertEqual(replaced["version"], 2)
        self.assertEqual(
            replaced["vehicles"][0]["charging"][0]["end_minute"], 20
        )

        # Older versions are now stale.
        status, _ = self.h.submit_plan(
            1, [{"trip_id": "T1", "energy": 20}], version=1
        )
        self.assertEqual(status, 409)

        # Clear with the current version 2; version still advances to 3.
        status, cleared = self.h.submit_plan(1, [], version=2)
        self.assertEqual(status, 200, cleared)
        self.assertTrue(cleared["cleared"])
        self.assertEqual(cleared["version"], 3)
        status, fetched = self.req("GET", f"/fleet/plans/{DAY}/1")
        self.assertEqual(fetched["cleared"], True)
        self.assertEqual(fetched["version"], 3)

        # Unknown plan -> 404; bad plan number -> 404.
        status, _ = self.req("GET", f"/fleet/plans/{DAY}/99")
        self.assertEqual(status, 404)
        status, _ = self.req("GET", f"/fleet/plans/{DAY}/abc")
        self.assertEqual(status, 404)

    def test_infeasible_plan_returns_422_and_keeps_previous(self):
        self.h.register_trip("T1", 60, 120)
        self.h.register_vehicle("V1", cap=50, midnight=0)
        self.h.register_charger("C1")
        status, plan = self.h.submit_plan(1, [{"trip_id": "T1", "energy": 20}])
        self.assertEqual(status, 200, plan)
        # Impossible energy even with the full pre-trip gap; use the read v1.
        status, body = self.h.submit_plan(
            1, [{"trip_id": "T1", "energy": 999}], version=1
        )
        self.assertEqual(status, 422)
        self.assertIn("no feasible", body["error"]["message"])
        status, current = self.req("GET", f"/fleet/plans/{DAY}/1")
        self.assertEqual(status, 200)
        self.assertEqual(current["version"], 1)
        self.assertEqual(current["trips"][0]["energy"], 20)

    def test_validation_and_unknown_resources_mapping(self):
        # Plan references an unregistered trip.
        self.h.register_vehicle("V1")
        self.h.register_charger("C1")
        status, body = self.h.submit_plan(1, [{"trip_id": "GHOST", "energy": 1}])
        self.assertEqual(status, 422)
        self.assertEqual(body["error"]["code"], "invalid_request")

        # Duplicate vehicle registration -> 422.
        status, body = self.req(
            "POST",
            "/fleet/vehicles",
            {"id": "V1", "operating_day": DAY,
             "slots": [{"code": "W1", "equipment": "manual"}],
             "battery_cap": 10, "midnight_charge": 0},
        )
        self.assertEqual(status, 422)

        # Block on an unknown charger -> 422.
        status, body = self.req(
            "POST",
            "/fleet/blocks",
            {"operating_day": DAY, "charger_id": "NOPE",
             "start_minute": 0, "end_minute": 10},
        )
        self.assertEqual(status, 422)

        # Unknown block read/delete -> 404.
        status, _ = self.req("GET", "/fleet/blocks/missing")
        self.assertEqual(status, 404)
        status, _ = self.req("DELETE", "/fleet/blocks/missing")
        self.assertEqual(status, 404)

        # Unknown route -> 404.
        status, _ = self.req("GET", "/fleet/nonsense")
        self.assertEqual(status, 404)
        status, _ = self.req("POST", "/fleet/nonsense", {})
        self.assertEqual(status, 404)

    def test_charger_block_lifecycle_and_conflict(self):
        self.h.register_trip("T1", 100, 200)
        self.h.register_vehicle("V1", cap=100, midnight=0)
        self.h.register_charger("C1")
        status, plan = self.h.submit_plan(1, [{"trip_id": "T1", "energy": 40}])
        self.assertEqual(status, 200, plan)
        session = plan["vehicles"][0]["charging"][0]

        # Block overlapping the active session -> 409.
        status, conflict = self.req(
            "POST",
            "/fleet/blocks",
            {"operating_day": DAY, "charger_id": "C1",
             "start_minute": session["start_minute"],
             "end_minute": session["end_minute"]},
        )
        self.assertEqual(status, 409)
        self.assertEqual(conflict["error"]["code"], "conflict")

        # Disjoint block accepted and listed.
        status, block = self.req(
            "POST",
            "/fleet/blocks",
            {"operating_day": DAY, "charger_id": "C1",
             "start_minute": 700, "end_minute": 800},
        )
        self.assertEqual(status, 200, block)
        block_id = block["block_id"]
        status, listing = self.req(
            "GET", f"/fleet/blocks?operating_day={DAY}&charger_id=C1"
        )
        self.assertEqual(status, 200)
        self.assertEqual([b["block_id"] for b in listing["blocks"]], [block_id])

        # Revoke over HTTP (idempotent).
        status, revoked = self.req("DELETE", f"/fleet/blocks/{block_id}")
        self.assertEqual(status, 200)
        self.assertEqual(revoked["status"], "revoked")
        status, revoked_again = self.req("DELETE", f"/fleet/blocks/{block_id}")
        self.assertEqual(status, 200)
        self.assertEqual(revoked_again["status"], "revoked")
        status, fetched = self.req("GET", f"/fleet/blocks/{block_id}")
        self.assertEqual(fetched["status"], "revoked")
        # Active listing no longer contains it.
        status, listing = self.req("GET", f"/fleet/blocks?operating_day={DAY}")
        self.assertEqual(listing["blocks"], [])

    def test_multiple_plans_isolation_over_http(self):
        self.h.register_trip("A", 100, 200)
        self.h.register_trip("B", 300, 400)
        self.h.register_vehicle("V1", cap=100, midnight=0)
        self.h.register_vehicle("V2", cap=100, midnight=0)
        self.h.register_charger("C1")
        status, p1 = self.h.submit_plan(1, [{"trip_id": "A", "energy": 40}])
        self.assertEqual(status, 200, p1)
        status, p2 = self.h.submit_plan(2, [{"trip_id": "B", "energy": 40}])
        self.assertEqual(status, 200, p2)
        self.assertEqual(p1["vehicles"][0]["vehicle_id"], "V1")
        self.assertEqual(p2["vehicles"][0]["vehicle_id"], "V2")

        # Same trip in another active plan -> 409.
        status, conflict = self.h.submit_plan(3, [{"trip_id": "A", "energy": 1}])
        self.assertEqual(status, 409)

        # Vehicles registry view still lists both; plans list has two.
        status, listing = self.req("GET", f"/fleet/plans?operating_day={DAY}")
        self.assertEqual(len(listing["plans"]), 2)

    def test_concurrent_plan_submissions(self):
        for g in range(6):
            self.h.register_trip(f"TG{g}", 100 + g * 200, 160 + g * 200)
            self.h.register_vehicle(f"VG{g}", cap=100, midnight=100)
            self.h.register_charger(f"CG{g}")
        results = []
        lock = threading.Lock()

        def worker(g):
            status, body = self.h.submit_plan(
                200 + g, [{"trip_id": f"TG{g}", "energy": 10}]
            )
            with lock:
                results.append((g, status, body))

        threads = [threading.Thread(target=worker, args=(g,)) for g in range(6)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=30)
        self.assertEqual(len(results), 6)
        for g, status, body in results:
            self.assertEqual(status, 200, body)
            self.assertEqual(body["vehicle_count"], 1)
        status, listing = self.req("GET", f"/fleet/plans?operating_day={DAY}")
        self.assertEqual(status, 200)
        self.assertEqual(len(listing["plans"]), 6)


    def test_schedules_route_alias_and_aliased_payload(self):
        self.h.register_trip("T1", 60, 120)
        self.h.register_vehicle("V1", cap=100, midnight=100)
        self.h.register_charger("C1")
        status, body = self.req(
            "POST",
            "/fleet/schedules",
            {
                "operating_day": DAY,
                "schedule_no": 7,
                "seen_version": 0,
                "trips": [{"trip_id": "T1", "energy": 10}],
            },
        )
        self.assertEqual(status, 200, body)
        self.assertEqual(body["plan_no"], 7)
        self.assertEqual(body["version"], 1)
        status, fetched = self.req("GET", f"/fleet/schedules/{DAY}/7")
        self.assertEqual(status, 200)
        self.assertEqual(fetched["plan_no"], 7)
        status, listing = self.req(
            "GET", f"/fleet/schedules?operating_day={DAY}"
        )
        self.assertEqual(status, 200)
        self.assertEqual([p["plan_no"] for p in listing["plans"]], [7])


class FleetHttpJournalRestartTests(unittest.TestCase):
    def test_fleet_state_survives_http_server_restart(self):
        handle = tempfile.NamedTemporaryFile(delete=False, suffix=".jsonl")
        handle.close()
        journal_path = handle.name
        self.addCleanup(os.unlink, journal_path)

        first = FleetHttpHarness(journal_path=journal_path)
        first.__enter__()
        self.addCleanup(first.__exit__, None, None, None)
        first.register_trip("T1", 60, 120)
        first.register_vehicle("V1", cap=100, midnight=0)
        first.register_charger("C1")
        status, plan = first.submit_plan(1, [{"trip_id": "T1", "energy": 30}])
        self.assertEqual(status, 200, plan)
        status, block = first.request(
            "POST",
            "/fleet/blocks",
            {"operating_day": DAY, "charger_id": "C1",
             "start_minute": 700, "end_minute": 800},
        )
        self.assertEqual(status, 200, block)
        block_id = block["block_id"]
        first.request("DELETE", f"/fleet/blocks/{block_id}")
        # Replace to version 2 using the read version 1.
        status, replaced = first.submit_plan(
            1, [{"trip_id": "T1", "energy": 25}], version=plan["version"]
        )
        self.assertEqual(status, 200, replaced)
        self.assertEqual(replaced["version"], 2)
        first.__exit__(None, None, None)

        second = FleetHttpHarness(journal_path=journal_path)
        second.__enter__()
        self.addCleanup(second.__exit__, None, None, None)
        status, restarted = second.request("GET", f"/fleet/plans/{DAY}/1")
        self.assertEqual(status, 200)
        self.assertEqual(restarted["version"], 2)
        self.assertEqual(restarted["trips"][0]["energy"], 25)
        self.assertEqual(restarted["trips"][0]["vehicle_id"], "V1")
        self.assertEqual(
            restarted["vehicles"][0]["charging"][0],
            {"charger_id": "C1", "start_minute": 0, "end_minute": 25,
             "duration_minutes": 25},
        )
        status, vehicles = second.request(
            "GET", f"/fleet/vehicles?operating_day={DAY}"
        )
        self.assertEqual([v["vehicle_id"] for v in vehicles["vehicles"]], ["V1"])
        status, blocks = second.request(
            "GET", f"/fleet/blocks?operating_day={DAY}"
        )
        self.assertEqual(blocks["blocks"], [])
        status, stored_block = second.request("GET", f"/fleet/blocks/{block_id}")
        self.assertEqual(status, 200)
        self.assertEqual(stored_block["status"], "revoked")
        # The replayed plan still blocks re-submitting its trip elsewhere.
        status, conflict = second.submit_plan(
            2, [{"trip_id": "T1", "energy": 1}]
        )
        self.assertEqual(status, 409)


if __name__ == "__main__":
    unittest.main(verbosity=2)
