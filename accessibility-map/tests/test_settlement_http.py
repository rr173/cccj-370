"""End-to-end HTTP tests for handover, driver reports and finance batches."""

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


class SettlementHttpHarness:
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


class SettlementHttpTests(unittest.TestCase):
    def setUp(self):
        self.harness = SettlementHttpHarness()
        self.harness.__enter__()
        self.addCleanup(self.harness.__exit__, None, None, None)
        self.req = self.harness.request
        source, ent, pub = two_site_map()
        for name, value in vars(source).items():
            setattr(self.harness.service, name, value)
        self.ent = ent
        self.pub = pub
        status, body = self.req(
            "POST",
            "/trips",
            {
                "id": "T1", "operating_day": DAY, "publication": self.pub,
                "stops": [
                    {"minute": 60, "entrance_id": ent["park"]},
                    {"minute": 120, "entrance_id": ent["hall"]},
                ],
                "slots": [{"code": "W1", "equipment": "manual"}],
            },
        )
        self.assertEqual(status, 200, body)
        self.assertEqual(
            self.req(
                "POST",
                "/orders",
                {
                    "order_id": "o1", "operating_day": DAY,
                    "origin_site": "park", "destination_site": "hall",
                    "equipment": "manual",
                    "candidates": [{"segments": [
                        {"trip_id": "T1", "boarding": 0, "alighting": 1}]}],
                },
            )[0],
            200,
        )

    def _handover(self):
        return self.req(
            "POST",
            "/handovers",
            {
                "operating_day": DAY,
                "trips": {
                    "T1": {"carrier": "carrier-A", "base_fare_fen": 1000,
                           "completion_bonus_fen": 500},
                },
            },
        )

    def _segment(self):
        return {"order_id": "o1", "trip_id": "T1", "boarding": 0, "alighting": 1}

    def test_handover_roster_report_and_close_cycle(self):
        status, handover = self._handover()
        self.assertEqual(status, 200, handover)
        self.assertEqual(handover["segments"][0]["order_id"], "o1")
        self.assertEqual(handover["segments"][0]["report"]["version"], 0)

        status, roster = self.req("GET", f"/handovers/{DAY}/roster")
        self.assertEqual(status, 200)
        self.assertEqual(roster["segments"][0]["carrier"], "carrier-A")

        status, report = self.req(
            "POST",
            f"/handovers/{DAY}/reports",
            {**self._segment(), "delivered": True, "seen_version": 0},
        )
        self.assertEqual(status, 200, report)
        self.assertEqual(report["report"]["version"], 1)

        status, bill = self.req(
            "POST", f"/handovers/{DAY}/batches", {"batch_id": "B1"}
        )
        self.assertEqual(status, 200, bill)
        self.assertEqual(bill["total_fen"], 1000)
        self.assertEqual(bill["subtotals"], [{"carrier": "carrier-A",
                                              "amount_fen": 1000}])

        status, reread = self.req("GET", f"/handovers/{DAY}/batches/B1")
        self.assertEqual(status, 200)
        self.assertEqual(reread, bill)

        status, listing = self.req("GET", f"/handovers/{DAY}/batches")
        self.assertEqual(status, 200)
        self.assertEqual([b["batch_id"] for b in listing["batches"]], ["B1"])

    def test_stale_report_version_is_409_and_reread_router(self):
        self._handover()
        self.req(
            "POST",
            f"/handovers/{DAY}/reports",
            {**self._segment(), "delivered": True, "seen_version": 0},
        )
        status, body = self.req(
            "POST",
            f"/handovers/{DAY}/reports",
            {**self._segment(), "delivered": False, "seen_version": 0},
        )
        self.assertEqual(status, 409, body)
        self.assertEqual(body["error"]["code"], "conflict")
        query = (
            f"/handovers/{DAY}/segment?order_id=o1&trip_id=T1"
            "&boarding=0&alighting=1"
        )
        status, current = self.req("GET", query)
        self.assertEqual(status, 200, current)
        self.assertEqual(current["report"]["version"], 1)
        self.assertTrue(current["report"]["delivered"])

    def test_report_outside_roster_is_422(self):
        self._handover()
        status, body = self.req(
            "POST",
            f"/handovers/{DAY}/reports",
            {"order_id": "o1", "trip_id": "T1", "boarding": 1, "alighting": 2,
             "delivered": True, "seen_version": 0},
        )
        self.assertEqual(status, 422, body)

    def test_double_handover_is_409_and_unknown_day_is_404(self):
        self._handover()
        status, body = self._handover()
        self.assertEqual(status, 409, body)
        self.assertEqual(
            self.req("GET", "/handovers/2026-01-01/roster")[0], 404
        )
        self.assertEqual(
            self.req("GET", "/handovers/2026-01-01")[0], 404
        )

    def test_close_repeated_and_unknown_batch_routes(self):
        self._handover()
        self.req(
            "POST",
            f"/handovers/{DAY}/reports",
            {**self._segment(), "delivered": True, "seen_version": 0},
        )
        first = self.req(
            "POST", f"/handovers/{DAY}/batches", {"batch_id": "B1"}
        )[1]
        again = self.req(
            "POST", f"/handovers/{DAY}/batches", {"batch_id": "B1"}
        )[1]
        self.assertEqual(first, again)
        self.assertEqual(
            self.req("GET", f"/handovers/{DAY}/batches/B-missing")[0], 404
        )
        status, body = self.req(
            "POST", f"/handovers/{DAY}/batches", {"batch_id": ""}
        )
        self.assertEqual(status, 422)

    def test_alternate_route_aliases_and_fields(self):
        status, handover = self.req(
            "POST",
            "/handovers",
            {
                "day": DAY,
                "terms": {
                    "T1": {"carrier": "carrier-A", "base_fare": 1000,
                           "completion_bonus": 500},
                },
            },
        )
        self.assertEqual(status, 200, handover)
        status, roster = self.req("GET", f"/handovers/{DAY}/segments")
        self.assertEqual(status, 200, roster)
        status, body = self.req(
            "POST",
            f"/handovers/{DAY}/reports",
            {"order": "o1", "trip": "T1", "boarding_stop": 0,
             "alighting_stop": 1, "status": "delivered",
             "report_version": 0},
        )
        self.assertEqual(status, 200, body)
        status, bill = self.req(
            "POST", f"/handovers/{DAY}/close", {"batch_no": "B1"}
        )
        self.assertEqual(status, 200, bill)
        self.assertEqual(bill["total_fen"], 1000)
        status, reread = self.req("GET", f"/handovers/{DAY}/bills/B1")
        self.assertEqual(status, 200)
        self.assertEqual(reread, bill)

    def test_canonical_segment_key_and_terms_list_are_accepted(self):
        status, handover = self.req(
            "POST",
            "/handovers",
            {
                "operating_day": DAY,
                "trips": [
                    {"trip_id": "T1", "carrier": "carrier-A",
                     "base_fare_fen": 1000, "completion_bonus_fen": 500},
                ],
            },
        )
        self.assertEqual(status, 200, handover)
        segment_key = handover["segments"][0]["segment_key"]
        status, report = self.req(
            "POST",
            f"/handovers/{DAY}/reports",
            {"segment_key": segment_key, "delivered": True, "seen_version": 0},
        )
        self.assertEqual(status, 200, report)
        self.assertEqual(report["order_id"], "o1")

    def test_restart_preserves_handover_reports_and_bills(self):
        handle = tempfile.NamedTemporaryFile(delete=False, suffix=".jsonl")
        handle.close()
        path = handle.name
        self.addCleanup(os.unlink, path)

        first = SettlementHttpHarness(journal_path=path)
        first.__enter__()
        source, ent, pub = two_site_map()
        for name, value in vars(source).items():
            setattr(first.service, name, value)
        first.request(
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
        first.request(
            "POST",
            "/orders",
            {
                "order_id": "o1", "operating_day": DAY,
                "origin_site": "park", "destination_site": "hall",
                "equipment": "manual",
                "candidates": [{"segments": [
                    {"trip_id": "T1", "boarding": 0, "alighting": 1}]}],
            },
        )
        first.request(
            "POST",
            "/handovers",
            {"operating_day": DAY,
             "trips": {"T1": {"carrier": "carrier-A", "base_fare_fen": 1000,
                              "completion_bonus_fen": 500}}},
        )
        first.request(
            "POST", f"/handovers/{DAY}/reports",
            {**self._segment(), "delivered": True, "seen_version": 0},
        )
        status, original = first.request(
            "POST", f"/handovers/{DAY}/batches", {"batch_id": "B1"}
        )
        self.assertEqual(status, 200, original)
        first.__exit__(None, None, None)

        second = SettlementHttpHarness(journal_path=path)
        second.__enter__()
        self.addCleanup(second.__exit__, None, None, None)
        status, restarted = second.request(
            "GET", f"/handovers/{DAY}/batches/B1"
        )
        self.assertEqual(status, 200)
        self.assertEqual(restarted, original)
        status, roster = second.request("GET", f"/handovers/{DAY}/roster")
        self.assertEqual(status, 200)
        self.assertEqual(roster["segments"][0]["report"]["version"], 1)
        # Continue reporting and closing after the restart.
        status, corrected = second.request(
            "POST", f"/handovers/{DAY}/reports",
            {**self._segment(), "delivered": False, "seen_version": 1},
        )
        self.assertEqual(status, 200)
        status, next_bill = second.request(
            "POST", f"/handovers/{DAY}/batches", {"batch_id": "B2"}
        )
        self.assertEqual(status, 200)
        self.assertEqual(next_bill["total_fen"], -1000)


class TransferSettlementHttpTests(unittest.TestCase):
    def test_two_leg_settlement_and_negative_correction_over_http(self):
        harness = SettlementHttpHarness()
        harness.__enter__()
        self.addCleanup(harness.__exit__, None, None, None)
        req = harness.request
        source, ent, pub = three_site_map()
        for name, value in vars(source).items():
            setattr(harness.service, name, value)
        req("POST", "/trips", {
            "id": "T1", "operating_day": DAY, "publication": pub,
            "stops": [
                {"minute": 60, "entrance_id": ent["park"]},
                {"minute": 90, "entrance_id": ent["plaza"]},
            ],
            "slots": [{"code": "A", "equipment": "manual"}],
        })
        req("POST", "/trips", {
            "id": "T2", "operating_day": DAY, "publication": pub,
            "stops": [
                {"minute": 100, "entrance_id": ent["plaza"]},
                {"minute": 140, "entrance_id": ent["hall"]},
            ],
            "slots": [{"code": "B", "equipment": "manual"}],
        })
        req("POST", "/orders", {
            "order_id": "hop", "operating_day": DAY,
            "origin_site": "park", "destination_site": "hall",
            "equipment": "manual",
            "candidates": [{"segments": [
                {"trip_id": "T1", "boarding": 0, "alighting": 1},
                {"trip_id": "T2", "boarding": 0, "alighting": 1},
            ]}],
        })
        status, _ = req("POST", "/handovers", {
            "operating_day": DAY,
            "trips": {
                "T1": {"carrier": "alpha", "base_fare_fen": 700,
                       "completion_bonus_fen": 300},
                "T2": {"carrier": "beta", "base_fare_fen": 900,
                       "completion_bonus_fen": 400},
            },
        })
        self.assertEqual(status, 200)
        for trip_id in ("T1", "T2"):
            status, _ = req("POST", f"/handovers/{DAY}/reports", {
                "order_id": "hop", "trip_id": trip_id,
                "boarding": 0, "alighting": 1,
                "delivered": True, "seen_version": 0,
            })
            self.assertEqual(status, 200)
        status, bill = req("POST", f"/handovers/{DAY}/batches",
                           {"batch_id": "B1"})
        self.assertEqual(status, 200)
        self.assertEqual(bill["total_fen"], 2000)
        self.assertEqual(
            {s["carrier"]: s["amount_fen"] for s in bill["subtotals"]},
            {"alpha": 700, "beta": 1300},
        )
        # Another carrier's driver corrects its leg after the close.
        status, _ = req("POST", f"/handovers/{DAY}/reports", {
            "order_id": "hop", "trip_id": "T2",
            "boarding": 0, "alighting": 1,
            "delivered": False, "seen_version": 1,
        })
        self.assertEqual(status, 200)
        status, correction = req(
            "POST", f"/handovers/{DAY}/batches", {"batch_id": "B2"}
        )
        self.assertEqual(status, 200)
        self.assertEqual(correction["total_fen"], -1300)
        self.assertTrue(
            all(item["amount_fen"] < 0 for item in correction["items"])
        )


if __name__ == "__main__":
    unittest.main(verbosity=2)
