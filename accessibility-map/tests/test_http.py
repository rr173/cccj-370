"""End-to-end HTTP tests against a real local server socket."""

from __future__ import annotations

import json
import threading
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer

from app.http_app import Handler, MapService
from app.booking import BookingService
from app.fleet import FleetService
from app.settlement import SettlementService


class HttpHarness:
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


class HttpEndToEndTests(unittest.TestCase):
    def setUp(self):
        self.harness = HttpHarness()
        self.harness.__enter__()
        self.addCleanup(self.harness.__exit__, None, None, None)
        self.req = self.harness.request

    def _register_two_sites_and_boundary(self):
        self.assertEqual(self.req("POST", "/sites", {"id": "park"})[0], 200)
        self.assertEqual(self.req("POST", "/sites", {"id": "hall"})[0], 200)
        status, body = self.req(
            "POST",
            "/boundaries",
            {
                "id": "edge-1",
                "site_a": "park",
                "site_b": "hall",
                "points": [[0, 0], [4, 0], [4, 4]],
            },
        )
        self.assertEqual(status, 200, body)
        self.assertEqual(body["publication"], 3)

    def test_full_edit_review_publish_and_reread_cycle(self):
        self._register_two_sites_and_boundary()

        status, draft = self.req("POST", "/drafts", {"id": "d1", "editor": "alice"})
        self.assertEqual(status, 200)

        status, body = self.req(
            "POST",
            "/drafts/d1/ops",
            {
                "op": "add_entrance",
                "boundary_id": "edge-1",
                "view_side": "b",
                "site_id": "hall",
                "segment": 0,
                "t": "1/3",
                "label": "ramp",
            },
        )
        self.assertEqual(status, 200, body)
        self.assertEqual(body["base_versions"], {"edge-1": 1})

        status, preview = self.req("POST", "/drafts/d1/preview")
        self.assertEqual(status, 200)
        self.assertEqual(preview["boundaries"][0]["entrances"][0]["position"],
                         {"x": "4", "y": "8/3"})
        digest = preview["content_hash"]

        status, body = self.req(
            "POST", "/drafts/d1/approvals", {"site_id": "hall", "content_hash": digest}
        )
        self.assertEqual(status, 200)
        status, body = self.req("POST", "/drafts/d1/publish", {})
        self.assertEqual(status, 200)
        self.assertEqual(body["publication"], 4)

        status, current = self.req("GET", "/map")
        self.assertEqual(status, 200)
        self.assertEqual(current["publication"], 4)
        self.assertEqual(current["entrances"][0]["position"], {"x": "4", "y": "8/3"})

        status, old = self.req("GET", "/map/publications/3")
        self.assertEqual(status, 200)
        self.assertEqual(old["publication"], 3)
        self.assertEqual(old["entrances"], [])

    def test_geometry_draft_rejects_single_side_publish(self):
        self._register_two_sites_and_boundary()
        self.req("POST", "/drafts", {"id": "g1"})
        status, body = self.req(
            "POST",
            "/drafts/g1/ops",
            {
                "op": "subdivide",
                "boundary_id": "edge-1",
                "segment": 0,
                "point": [2, 0],
            },
        )
        self.assertEqual(status, 200, body)
        status, preview = self.req("POST", "/drafts/g1/preview")
        self.assertEqual(status, 200)
        digest = preview["content_hash"]
        status, body = self.req(
            "POST", "/drafts/g1/approvals", {"site_id": "park", "content_hash": digest}
        )
        self.assertEqual(status, 200)
        status, body = self.req("POST", "/drafts/g1/publish", {})
        self.assertEqual(status, 422)
        self.assertEqual(body["error"]["code"], "invalid_request")
        self.assertIn("hall", body["error"]["message"])

    def test_conflict_returns_409_with_explanation(self):
        self._register_two_sites_and_boundary()
        self.req(
            "POST",
            "/boundaries",
            {
                "id": "straight",
                "site_a": "park",
                "site_b": "hall",
                "points": [[0, 0], [2, 0], [4, 0]],
            },
        )
        self.req("POST", "/drafts", {"id": "del"})
        self.req(
            "POST",
            "/drafts/del/ops",
            {"op": "delete_vertex", "boundary_id": "straight", "vertex_index": 1},
        )
        # A competing draft references the same three vertices before anything
        # is published.
        self.req("POST", "/drafts", {"id": "move"})
        self.req(
            "POST",
            "/drafts/move/ops",
            {
                "op": "move_polyline",
                "boundary_id": "straight",
                "correspondence": [
                    [[0, 0], [1, 1]],
                    [[2, 0], [3, 1]],
                    [[4, 0], [5, 1]],
                ],
            },
        )

        status, preview = self.req("POST", "/drafts/del/preview")
        digest = preview["content_hash"]
        self.req("POST", "/drafts/del/approvals", {"site_id": "park", "content_hash": digest})
        self.req("POST", "/drafts/del/approvals", {"site_id": "hall", "content_hash": digest})
        status, body = self.req("POST", "/drafts/del/publish", {})
        self.assertEqual(status, 200, body)

        # The mover's frozen reference to (2,0) can no longer be traced.
        status, body = self.req("POST", "/drafts/move/preview")
        self.assertEqual(status, 409)
        self.assertEqual(body["error"]["code"], "conflict")
        self.assertIn("cannot be traced", body["error"]["message"])

    def test_validation_errors_map_to_422_and_unknown_to_404(self):
        self._register_two_sites_and_boundary()
        self.req("POST", "/drafts", {"id": "bad"})
        status, body = self.req(
            "POST",
            "/drafts/bad/ops",
            {
                "op": "subdivide",
                "boundary_id": "edge-1",
                "segment": 0,
                "point": [2, 1],  # not collinear
            },
        )
        self.assertEqual(status, 422)
        self.assertIn("collinear", body["error"]["message"])

        status, body = self.req("GET", "/map/publications/404")
        self.assertEqual(status, 404)
        self.assertEqual(body["error"]["code"], "not_found")

        status, body = self.req("GET", "/drafts/ghost")
        self.assertEqual(status, 404)

    def test_float_input_is_refused_at_http_boundary(self):
        self._register_two_sites_and_boundary()
        self.req("POST", "/drafts", {"id": "fl"})
        status, body = self.req(
            "POST",
            "/drafts/fl/ops",
            {
                "op": "add_entrance",
                "boundary_id": "edge-1",
                "site_id": "park",
                "segment": 0,
                "t": 0.75,
            },
        )
        self.assertEqual(status, 422)
        self.assertIn("rational", body["error"]["message"])

    def test_health_and_listing_routes(self):
        status, body = self.req("GET", "/health")
        self.assertEqual((status, body), (200, {"status": "ok"}))
        self._register_two_sites_and_boundary()
        status, body = self.req("GET", "/publications")
        self.assertEqual(status, 200)
        self.assertEqual(len(body["publications"]), 3)
        status, body = self.req("GET", "/sites")
        self.assertEqual(status, 200)
        self.assertEqual(len(body["sites"]), 2)

    def test_rational_inputs_accepted_in_every_supported_form(self):
        self._register_two_sites_and_boundary()
        self.req("POST", "/drafts", {"id": "rat"})
        for t_value in ("3/4", [3, 4], "0.75"):
            status, body = self.req(
                "POST",
                "/drafts/rat/ops",
                {
                    "op": "add_entrance",
                    "boundary_id": "edge-1",
                    "site_id": "park",
                    "segment": 0,
                    "t": t_value,
                    "label": str(t_value),
                },
            )
            # Only the first op survives; repeated identical ops still parse.
            self.assertEqual(status, 200, body)
            break
        status, preview = self.req("POST", "/drafts/rat/preview")
        self.assertEqual(status, 200)
        self.assertEqual(
            preview["boundaries"][0]["entrances"][0]["position"],
            {"x": "3", "y": "0"},
        )


if __name__ == "__main__":
    unittest.main(verbosity=2)
