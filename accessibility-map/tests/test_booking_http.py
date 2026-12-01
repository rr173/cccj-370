"""End-to-end HTTP tests for wheelchair shuttle booking endpoints."""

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
from tests.test_booking import DAY, three_site_map, two_site_map


class BookingHttpHarness:
    def __init__(self, journal_path=None):
        self.service = MapService()
        self.booking = BookingService(self.service, journal_path=journal_path)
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
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)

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
            with urllib.request.urlopen(req, timeout=10) as response:
                return response.status, json.loads(response.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            return exc.code, json.loads(exc.read().decode("utf-8"))


class BookingHttpTests(unittest.TestCase):
    def setUp(self):
        self.harness = BookingHttpHarness()
        self.harness.__enter__()
        self.addCleanup(self.harness.__exit__, None, None, None)
        self.req = self.harness.request
        # Rebuild the standard map directly inside the wired MapService so
        # the HTTP server sees the same publication and entrances.
        self.map_svc = self.harness.service
        _map_svc, self.ent, self.pub = two_site_map()
        for name, value in vars(_map_svc).items():
            setattr(self.map_svc, name, value)

    def _register_trip(self, trip_id="T1"):
        status, body = self.req(
            "POST",
            "/trips",
            {
                "id": trip_id,
                "operating_day": DAY,
                "publication": self.pub,
                "stops": [
                    {"minute": 60, "entrance_id": self.ent["park"]},
                    {"minute": 120, "entrance_id": self.ent["hall"]},
                ],
                "slots": [
                    {"code": "W1", "equipment": "manual"},
                    {"code": "W2", "equipment": "power"},
                ],
            },
        )
        self.assertEqual(status, 200, body)
        return body

    def _order(self, order_id, equipment="manual"):
        return {
            "order_id": order_id,
            "operating_day": DAY,
            "origin_site": "park",
            "destination_site": "hall",
            "equipment": equipment,
            "candidates": [
                {"segments": [
                    {"trip_id": "T1", "boarding": 0, "alighting": 1}]}
            ],
        }

    def test_trip_registration_and_readback(self):
        body = self._register_trip()
        self.assertEqual(body["trip_id"], "T1")
        self.assertEqual(body["stops"][0]["position"], {"x": "1", "y": "0"})
        status, listing = self.req("GET", "/trips")
        self.assertEqual(status, 200)
        self.assertEqual([t["trip_id"] for t in listing["trips"]], ["T1"])
        status, single = self.req("GET", "/trips/T1")
        self.assertEqual(status, 200)
        self.assertEqual(single["slots"][0]["code"], "W1")

    def test_order_confirmation_retry_conflict_and_cancel(self):
        self._register_trip()
        status, body = self.req("POST", "/orders", self._order("o1"))
        self.assertEqual(status, 200, body)
        self.assertEqual(body["status"], "confirmed")
        self.assertEqual(body["allocation"][0]["slot_code"], "W1")

        # Identical retry returns the same order.
        status, retry = self.req("POST", "/orders", self._order("o1"))
        self.assertEqual(status, 200)
        self.assertTrue(retry["reused"])

        # Same order id with a different request is a conflict.
        different = self._order("o1", equipment="power")
        status, conflict = self.req("POST", "/orders", different)
        self.assertEqual(status, 409)
        self.assertEqual(conflict["error"]["code"], "conflict")

        # Query by order id, then cancel.
        status, fetched = self.req("GET", "/orders/o1")
        self.assertEqual(status, 200)
        self.assertEqual(fetched["order_id"], "o1")
        status, cancelled = self.req("POST", "/orders/o1/cancel")
        self.assertEqual(status, 200)
        self.assertEqual(cancelled["status"], "cancelled")
        status, after = self.req("GET", "/orders/o1")
        self.assertEqual(after["status"], "cancelled")

    def test_manifest_reflects_bookings_and_closure_changes(self):
        self._register_trip()
        self.req("POST", "/orders", self._order("o1"))
        status, manifest = self.req("GET", "/trips/T1/manifest")
        self.assertEqual(status, 200)
        self.assertEqual(len(manifest["bookings"]), 1)
        self.assertEqual(manifest["bookings"][0]["order_id"], "o1")
        self.assertEqual(
            manifest["pickup_sequence"][0]["boarding_stop"]["entrance_id"],
            self.ent["park"],
        )

        status, closure = self.req(
            "POST",
            "/closures",
            {
                "operating_day": DAY,
                "entrance_id": self.ent["park"],
                "start_minute": 60,
                "end_minute": 61,
            },
        )
        self.assertEqual(status, 200, closure)
        self.assertEqual(
            [r["order_id"] for r in closure["results"]], ["o1"]
        )
        status, manifest = self.req("GET", "/trips/T1/manifest")
        self.assertEqual(status, 200)
        self.assertEqual(manifest["bookings"], [])
        self.assertEqual(
            [o["order_id"] for o in manifest["waitlisted_orders"]], ["o1"]
        )
        self.assertEqual(
            manifest["blocked_stops"][0]["entrance_id"], self.ent["park"]
        )

        # Revoke the closure; the waitlisted passenger is refilled.
        closure_id = closure["closure_id"]
        status, revoke = self.req("DELETE", f"/closures/{closure_id}")
        self.assertEqual(status, 200)
        self.assertEqual([r["order_id"] for r in revoke["filled"]], ["o1"])
        status, order = self.req("GET", "/orders/o1")
        self.assertEqual(order["status"], "confirmed")

    def test_validation_and_not_found_mapping(self):
        self._register_trip()
        bad = self._order("bad")
        bad["candidates"][0]["segments"][0]["alighting"] = 0  # board == alight
        status, body = self.req("POST", "/orders", bad)
        self.assertEqual(status, 422)
        self.assertEqual(body["error"]["code"], "invalid_request")

        status, body = self.req("GET", "/orders/missing")
        self.assertEqual(status, 404)
        status, body = self.req("GET", "/trips/missing/manifest")
        self.assertEqual(status, 404)
        status, body = self.req("DELETE", "/closures/missing")
        self.assertEqual(status, 404)

        # Unknown publication when registering a trip.
        status, body = self.req(
            "POST",
            "/trips",
            {"id": "TX", "operating_day": DAY, "publication": 999,
             "stops": [{"minute": 1, "entrance_id": self.ent["park"]}],
             "slots": [{"code": "W1", "equipment": "manual"}]},
        )
        self.assertEqual(status, 404)

    def test_closure_listing_filters(self):
        self._register_trip()
        payload = {
            "operating_day": DAY,
            "entrance_id": self.ent["park"],
            "start_minute": 10,
            "end_minute": 20,
        }
        status, first = self.req("POST", "/closures", payload)
        self.assertEqual(status, 200)
        second_payload = dict(payload, id="c-fixed", start_minute=30, end_minute=40)
        status, second = self.req("POST", "/closures", second_payload)
        self.assertEqual(status, 200)
        status, listing = self.req(
            "GET", f"/closures?entrance_id={self.ent['park']}"
        )
        self.assertEqual(status, 200)
        self.assertEqual(len(listing["closures"]), 2)
        status, one = self.req("GET", "/closures/c-fixed")
        self.assertEqual(status, 200)
        self.assertEqual(one["status"], "active")

    def test_orders_filter_by_status_and_day(self):
        self._register_trip()
        # Two manual orders would compete; give only one manual slot by
        # re-registering is impossible, so use equipment mismatch to waitlist.
        self.req("POST", "/orders", self._order("o1", equipment="manual"))
        waiting = self._order("o2", equipment="bariatric")
        status, body = self.req("POST", "/orders", waiting)
        self.assertEqual(body["status"], "waitlisted")
        status, listing = self.req("GET", "/orders?status=waitlisted")
        self.assertEqual(status, 200)
        self.assertEqual([o["order_id"] for o in listing["orders"]], ["o2"])
        status, listing = self.req("GET", f"/orders?operating_day={DAY}")
        self.assertEqual(len(listing["orders"]), 2)


class BookingHttpTransferTests(unittest.TestCase):
    def test_two_segment_transfer_end_to_end(self):
        harness = BookingHttpHarness()
        harness.__enter__()
        self.addCleanup(harness.__exit__, None, None, None)
        req = harness.request
        source, ent, pub = three_site_map()
        for name, value in vars(source).items():
            setattr(harness.service, name, value)
        req(
            "POST",
            "/trips",
            {
                "id": "T1", "operating_day": DAY, "publication": pub,
                "stops": [
                    {"minute": 60, "entrance_id": ent["park"]},
                    {"minute": 90, "entrance_id": ent["plaza"]},
                ],
                "slots": [{"code": "A", "equipment": "manual"}],
            },
        )
        req(
            "POST",
            "/trips",
            {
                "id": "T2", "operating_day": DAY, "publication": pub,
                "stops": [
                    {"minute": 100, "entrance_id": ent["plaza"]},
                    {"minute": 140, "entrance_id": ent["hall"]},
                ],
                "slots": [{"code": "B", "equipment": "manual"}],
            },
        )
        status, body = req(
            "POST",
            "/orders",
            {
                "order_id": "x1",
                "operating_day": DAY,
                "origin_site": "park",
                "destination_site": "hall",
                "equipment": "manual",
                "candidates": [
                    {"segments": [
                        {"trip_id": "T1", "boarding": 0, "alighting": 1},
                        {"trip_id": "T2", "boarding": 0, "alighting": 1},
                    ]}
                ],
            },
        )
        self.assertEqual(status, 200, body)
        self.assertEqual(body["status"], "confirmed")
        self.assertEqual([a["slot_code"] for a in body["allocation"]], ["A", "B"])
        status, manifest = req("GET", "/trips/T2/manifest")
        self.assertEqual(manifest["bookings"][0]["order_id"], "x1")


class BookingJournalRestartTests(unittest.TestCase):
    def test_state_survives_server_restart_with_journal(self):
        handle = tempfile.NamedTemporaryFile(delete=False, suffix=".jsonl")
        handle.close()
        journal_path = handle.name
        self.addCleanup(os.unlink, journal_path)

        first = BookingHttpHarness(journal_path=journal_path)
        first.__enter__()
        source, ent, pub = two_site_map()
        for name, value in vars(source).items():
            setattr(first.service, name, value)
        req = first.request
        req(
            "POST",
            "/trips",
            {
                "id": "T1", "operating_day": DAY, "publication": pub,
                "stops": [
                    {"minute": 60, "entrance_id": ent["park"]},
                    {"minute": 120, "entrance_id": ent["hall"]},
                ],
                "slots": [{"code": "W1", "equipment": "manual"}],
            },
        )
        status, order = req(
            "POST",
            "/orders",
            {
                "order_id": "o1",
                "operating_day": DAY,
                "origin_site": "park",
                "destination_site": "hall",
                "equipment": "manual",
                "candidates": [
                    {"segments": [
                        {"trip_id": "T1", "boarding": 0, "alighting": 1}]}
                ],
            },
        )
        self.assertEqual(order["status"], "confirmed")
        first.__exit__(None, None, None)

        second = BookingHttpHarness(journal_path=journal_path)
        second.__enter__()
        self.addCleanup(second.__exit__, None, None, None)
        status, restarted_order = second.request("GET", "/orders/o1")
        self.assertEqual(status, 200)
        self.assertEqual(restarted_order["status"], "confirmed")
        self.assertEqual(
            restarted_order["allocation"][0]["slot_code"], "W1"
        )
        status, manifest = second.request("GET", "/trips/T1/manifest")
        self.assertEqual(len(manifest["bookings"]), 1)


if __name__ == "__main__":
    unittest.main(verbosity=2)
