"""Domain tests for wheelchair shuttle booking, allocation and closures."""

from __future__ import annotations

import os
import tempfile
import threading
import unittest

from app.booking import BookingService, Slot
from app.service import ConflictError, MapService, NotFoundError, ValidationError

DAY = "2026-12-10"


# ---------------------------------------------------------------------------
# Fixture builders
# ---------------------------------------------------------------------------


def two_site_map():
    """Final publication (5) with entrances e-1 (park) and e-2 (hall)."""
    svc = MapService()
    svc.create_site({"id": "park"})
    svc.create_site({"id": "hall"})
    svc.create_boundary(
        {
            "id": "edge",
            "site_a": "park",
            "site_b": "hall",
            "points": [[0, 0], [4, 0]],
        }
    )
    for site, side, t in (("park", "a", "1/4"), ("hall", "b", "1/4")):
        svc.create_draft({"id": f"d-{site}"})
        svc.add_operation(
            f"d-{site}",
            {
                "op": "add_entrance",
                "boundary_id": "edge",
                "view_side": side,
                "site_id": site,
                "segment": 0,
                "t": t,
                "label": site,
            },
        )
        preview = svc.preview_draft(f"d-{site}")
        svc.approve_draft(
            f"d-{site}",
            {"site_id": site, "content_hash": preview["content_hash"]},
        )
        svc.publish_draft(f"d-{site}", {})
    map_view = svc.read_current_map()
    entrances = {e["site_id"]: e["entrance_id"] for e in map_view["entrances"]}
    return svc, entrances, map_view["publication"]


def three_site_map():
    """Two boundaries, three sites, entrances e-1..e-3 on the final publication."""
    svc = MapService()
    for site_id in ("park", "plaza", "hall"):
        svc.create_site({"id": site_id})
    svc.create_boundary(
        {"id": "edge-p", "site_a": "park", "site_b": "plaza",
         "points": [[0, 0], [4, 0]]}
    )
    svc.create_boundary(
        {"id": "edge-h", "site_a": "plaza", "site_b": "hall",
         "points": [[4, 0], [8, 0]]}
    )
    for draft_id, site, side, bid in (
        ("d1", "park", "a", "edge-p"),
        ("d2", "plaza", "a", "edge-p"),
        ("d3", "plaza", "a", "edge-h"),
        ("d4", "hall", "b", "edge-h"),
    ):
        svc.create_draft({"id": draft_id})
        svc.add_operation(
            draft_id,
            {
                "op": "add_entrance",
                "boundary_id": bid,
                "view_side": side,
                "site_id": site,
                "segment": 0,
                "t": "1/2",
                "label": site,
            },
        )
        preview = svc.preview_draft(draft_id)
        svc.approve_draft(draft_id, {"site_id": site,
                                     "content_hash": preview["content_hash"]})
        svc.publish_draft(draft_id, {})
    map_view = svc.read_current_map()
    by_site = {e["site_id"]: e["entrance_id"] for e in map_view["entrances"]}
    return svc, by_site, map_view["publication"]


class BookingTestBase(unittest.TestCase):
    def setUp(self):
        self.map_svc, self.ent, self.pub = two_site_map()
        self.booking = BookingService(self.map_svc)

    def register_trip(self, trip_id="T1", slots=None, stops=None, day=DAY,
                      publication=None):
        slots = slots or [{"code": "W1", "equipment": "manual"},
                          {"code": "W2", "equipment": "power"}]
        stops = stops or [
            {"minute": 60, "entrance_id": self.ent["park"]},
            {"minute": 120, "entrance_id": self.ent["hall"]},
        ]
        return self.booking.register_trip(
            {
                "id": trip_id,
                "operating_day": day,
                "publication": publication or self.pub,
                "stops": stops,
                "slots": slots,
            }
        )

    def order_payload(self, order_id, equipment="manual", candidates=None,
                      origin=None, destination=None, day=DAY,
                      infer_sites=True):
        candidates = candidates or [
            {"segments": [{"trip_id": "T1", "boarding": 0, "alighting": 1}]}
        ]
        if infer_sites and (origin is None or destination is None):
            first = candidates[0]["segments"][0]
            last = candidates[0]["segments"][-1]
            trip = self.booking.trips[first["trip_id"]]
            origin = origin or trip.stop(first["boarding"]).site_id
            destination = destination or trip.stop(last["alighting"]).site_id
        return {
            "order_id": order_id,
            "operating_day": day,
            "origin_site": origin,
            "destination_site": destination,
            "equipment": equipment,
            "candidates": candidates,
        }


# ---------------------------------------------------------------------------
# Trip registration
# ---------------------------------------------------------------------------


class TripRegistrationTests(BookingTestBase):
    def test_trip_snapshots_entrance_position_at_publication(self):
        view = self.register_trip()
        self.assertEqual(view["publication"], self.pub)
        self.assertEqual(view["stops"][0]["entrance_id"], self.ent["park"])
        self.assertEqual(view["stops"][0]["position"], {"x": "1", "y": "0"})
        self.assertEqual(view["stops"][0]["site_id"], "park")

    def test_republishing_map_does_not_move_registered_stops(self):
        self.register_trip()
        # A new geometry publication changes the boundary; the trip keeps its
        # frozen stop positions.
        before = self.booking.render_trip("T1")["stops"]
        self.map_svc.create_draft({"id": "move"})
        self.map_svc.add_operation(
            "move",
            {
                "op": "move_polyline",
                "boundary_id": "edge",
                "correspondence": [
                    [[0, 0], [0, 10]],
                    [[4, 0], [4, 10]],
                ],
            },
        )
        preview = self.map_svc.preview_draft("move")
        for site in ("park", "hall"):
            self.map_svc.approve_draft(
                "move", {"site_id": site, "content_hash": preview["content_hash"]}
            )
        self.map_svc.publish_draft("move", {})
        after = self.booking.render_trip("T1")["stops"]
        self.assertEqual(before, after)
        self.assertNotEqual(
            self.map_svc.read_current_map()["entrances"][0]["position"],
            after[0]["position"],
        )

    def test_strictly_increasing_minutes_enforced(self):
        with self.assertRaises(ValidationError):
            self.register_trip(
                stops=[
                    {"minute": 100, "entrance_id": self.ent["park"]},
                    {"minute": 100, "entrance_id": self.ent["hall"]},
                ]
            )

    def test_unknown_publication_and_entrance_rejected(self):
        with self.assertRaises(NotFoundError):
            self.register_trip(publication=999)
        with self.assertRaises(ValidationError):
            self.register_trip(
                stops=[{"minute": 1, "entrance_id": "nope"},
                       {"minute": 2, "entrance_id": self.ent["hall"]}]
            )

    def test_duplicate_trip_id_and_slot_code_rejected(self):
        self.register_trip()
        with self.assertRaises(ValidationError):
            self.register_trip()
        with self.assertRaises(ValidationError):
            self.register_trip(
                trip_id="T2",
                slots=[{"code": "W1", "equipment": "manual"},
                       {"code": "W1", "equipment": "power"}],
            )


# ---------------------------------------------------------------------------
# Order validation
# ---------------------------------------------------------------------------


class OrderValidationTests(BookingTestBase):
    def setUp(self):
        super().setUp()
        self.register_trip()

    def test_direct_order_confirmed_with_matching_slot(self):
        result = self.booking.place_order(self.order_payload("o1"))
        self.assertEqual(result["status"], "confirmed")
        self.assertEqual(result["allocation"][0]["slot_code"], "W1")

    def test_unknown_trip_and_bad_day_rejected(self):
        payload = self.order_payload(
            "o1",
            candidates=[{"segments": [
                {"trip_id": "ghost", "boarding": 0, "alighting": 1}]}],
            infer_sites=False, origin="park", destination="hall",
        )
        with self.assertRaises(ValidationError):
            self.booking.place_order(payload)
        payload = self.order_payload("o1", day="2020-01-01")
        with self.assertRaises(ValidationError):
            self.booking.place_order(payload)

    def test_boarding_must_precede_alighting(self):
        payload = self.order_payload(
            "o1",
            candidates=[{"segments": [
                {"trip_id": "T1", "boarding": 1, "alighting": 1}]}],
        )
        with self.assertRaises(ValidationError):
            self.booking.place_order(payload)

    def test_origin_and_destination_must_match_stops(self):
        payload = self.order_payload("o1", origin="hall", destination="park")
        with self.assertRaises(ValidationError):
            self.booking.place_order(payload)

    def test_equipment_must_have_a_matching_slot(self):
        payload = self.order_payload("o1", equipment="bariatric")
        result = self.booking.place_order(payload)
        self.assertEqual(result["status"], "waitlisted")

    def test_same_order_id_different_request_conflicts(self):
        self.booking.place_order(self.order_payload("o1", equipment="manual"))
        with self.assertRaises(ConflictError):
            self.booking.place_order(self.order_payload("o1", equipment="power"))

    def test_identical_retry_returns_existing_order(self):
        payload = self.order_payload("o1")
        first = self.booking.place_order(payload)
        second = self.booking.place_order(dict(payload))
        self.assertTrue(second["reused"])
        self.assertEqual(second["order_id"], first["order_id"])
        self.assertEqual(second["allocation"], first["allocation"])
        self.assertEqual(len(self.booking.list_orders()["orders"]), 1)


class TransferValidationTests(unittest.TestCase):
    def setUp(self):
        self.map_svc, self.ent, self.pub = three_site_map()
        self.booking = BookingService(self.map_svc)
        # T1 park -> plaza (stops 0,1); T2 plaza -> hall (stops 0,1).
        self.booking.register_trip(
            {
                "id": "T1", "operating_day": DAY, "publication": self.pub,
                "stops": [
                    {"minute": 60, "entrance_id": self.ent["park"]},
                    {"minute": 90, "entrance_id": self.ent["plaza"]},
                ],
                "slots": [{"code": "A", "equipment": "manual"}],
            }
        )
        self.booking.register_trip(
            {
                "id": "T2", "operating_day": DAY, "publication": self.pub,
                "stops": [
                    {"minute": 100, "entrance_id": self.ent["plaza"]},
                    {"minute": 140, "entrance_id": self.ent["hall"]},
                ],
                "slots": [{"code": "B", "equipment": "manual"}],
            }
        )

    def _transfer_payload(self, gap_ok=True, same_trip=False, order_id="x1"):
        second = "T1" if same_trip else "T2"
        return {
            "order_id": order_id,
            "operating_day": DAY,
            "origin_site": "park",
            "destination_site": "hall",
            "equipment": "manual",
            "candidates": [
                {"segments": [
                    {"trip_id": "T1", "boarding": 0, "alighting": 1},
                    {"trip_id": second, "boarding": 0, "alighting": 1},
                ]}
            ],
        }

    def test_two_segment_transfer_confirmed(self):
        result = self.booking.place_order(self._transfer_payload())
        self.assertEqual(result["status"], "confirmed")
        codes = [a["slot_code"] for a in result["allocation"]]
        self.assertEqual(codes, ["A", "B"])

    def test_two_segment_slot_tuple_is_lexicographically_smallest(self):
        # Rename the existing slots to A1/B1, then add slots A0/B0 which sort
        # earlier despite being registered later.
        for trip_id, old, new in (("T1", "A", "A1"), ("T2", "B", "B1")):
            trip = self.booking.trips[trip_id]
            trip.slots[0] = Slot(code=new, equipment="manual")
            trip.occupancy[new] = trip.occupancy.pop(old)
        self.booking.trips["T1"].slots.append(Slot(code="A0", equipment="manual"))
        self.booking.trips["T1"].occupancy["A0"] = []
        self.booking.trips["T2"].slots.append(Slot(code="B0", equipment="manual"))
        self.booking.trips["T2"].occupancy["B0"] = []
        result = self.booking.place_order(
            self._transfer_payload(order_id="lex")
        )
        self.assertEqual(
            [a["slot_code"] for a in result["allocation"]], ["A0", "B0"]
        )

    def test_order_against_a_currently_closed_stop_goes_to_waitlist(self):
        self.booking.register_closure(
            {
                "operating_day": DAY,
                "entrance_id": self.ent["park"],
                "start_minute": 60,
                "end_minute": 61,
            }
        )
        result = self.booking.place_order(self._transfer_payload())
        self.assertEqual(result["status"], "waitlisted")
        self.assertEqual(result["allocation"], [])
        # Reopening the entrance lets the same waitlisted order get filled.
        closure_id = self.booking.list_closures()["closures"][0]["closure_id"]
        response = self.booking.revoke_closure(closure_id)
        self.assertEqual(
            [r["order_id"] for r in response["filled"]], ["x1"]
        )
        self.assertEqual(
            self.booking.get_order("x1")["status"], "confirmed"
        )

    def test_transfer_requires_distinct_trips(self):
        with self.assertRaises(ValidationError):
            self.booking.place_order(self._transfer_payload(same_trip=True))

    def test_transfer_requires_five_minute_gap(self):
        # Replace T2 with a tight connection (alight 90, board 93).
        self.booking.register_trip(
            {
                "id": "T3", "operating_day": DAY, "publication": self.pub,
                "stops": [
                    {"minute": 93, "entrance_id": self.ent["plaza"]},
                    {"minute": 140, "entrance_id": self.ent["hall"]},
                ],
                "slots": [{"code": "C", "equipment": "manual"}],
            }
        )
        payload = {
            "order_id": "x2",
            "operating_day": DAY,
            "origin_site": "park",
            "destination_site": "hall",
            "equipment": "manual",
            "candidates": [
                {"segments": [
                    {"trip_id": "T1", "boarding": 0, "alighting": 1},
                    {"trip_id": "T3", "boarding": 0, "alighting": 1},
                ]}
            ],
        }
        with self.assertRaises(ValidationError):
            self.booking.place_order(payload)

    def test_transfer_requires_same_entrance(self):
        # T4 boards at the hall entrance instead of the plaza entrance.
        self.booking.register_trip(
            {
                "id": "T4", "operating_day": DAY, "publication": self.pub,
                "stops": [
                    {"minute": 100, "entrance_id": self.ent["hall"]},
                    {"minute": 140, "entrance_id": self.ent["plaza"]},
                ],
                "slots": [{"code": "D", "equipment": "manual"}],
            }
        )
        payload = {
            "order_id": "x3",
            "operating_day": DAY,
            "origin_site": "park",
            "destination_site": "hall",
            "equipment": "manual",
            "candidates": [
                {"segments": [
                    {"trip_id": "T1", "boarding": 0, "alighting": 1},
                    {"trip_id": "T4", "boarding": 0, "alighting": 1},
                ]}
            ],
        }
        with self.assertRaises(ValidationError):
            self.booking.place_order(payload)


# ---------------------------------------------------------------------------
# Allocation semantics
# ---------------------------------------------------------------------------


class AllOrNothingTransferTests(unittest.TestCase):
    def setUp(self):
        self.map_svc, self.ent, self.pub = three_site_map()
        self.booking = BookingService(self.map_svc)
        self.booking.register_trip(
            {
                "id": "T1", "operating_day": DAY, "publication": self.pub,
                "stops": [
                    {"minute": 60, "entrance_id": self.ent["park"]},
                    {"minute": 90, "entrance_id": self.ent["plaza"]},
                ],
                "slots": [{"code": "A1", "equipment": "manual"}],
            }
        )
        self.booking.register_trip(
            {
                "id": "T2", "operating_day": DAY, "publication": self.pub,
                "stops": [
                    {"minute": 100, "entrance_id": self.ent["plaza"]},
                    {"minute": 140, "entrance_id": self.ent["hall"]},
                ],
                "slots": [{"code": "B1", "equipment": "manual"}],
            }
        )

    def test_when_second_leg_is_full_nothing_is_held_on_first_leg(self):
        # Block the only slot of T2 for the whole ride.
        self.booking.place_order(
            {
                "order_id": "blocker",
                "operating_day": DAY,
                "origin_site": "plaza",
                "destination_site": "hall",
                "equipment": "manual",
                "candidates": [
                    {"segments": [
                        {"trip_id": "T2", "boarding": 0, "alighting": 1}]}
                ],
            }
        )
        result = self.booking.place_order(
            {
                "order_id": "hop",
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
            }
        )
        self.assertEqual(result["status"], "waitlisted")
        # T1 must not carry a phantom reservation for the failed order.
        self.assertEqual(self.booking.get_manifest("T1")["bookings"], [])
        self.assertEqual(
            [b["order_id"] for b in self.booking.get_manifest("T2")["bookings"]],
            ["blocker"],
        )


class AllocationTests(unittest.TestCase):
    def setUp(self):
        self.map_svc, self.ent, self.pub = three_site_map()
        self.booking = BookingService(self.map_svc)
        # Three stops park -> plaza -> hall, two manual slots with codes
        # chosen to prove lexicographic ordering regardless of registration.
        self.booking.register_trip(
            {
                "id": "T1", "operating_day": DAY, "publication": self.pub,
                "stops": [
                    {"minute": 60, "entrance_id": self.ent["park"]},
                    {"minute": 120, "entrance_id": self.ent["plaza"]},
                    {"minute": 180, "entrance_id": self.ent["hall"]},
                ],
                "slots": [
                    {"code": "S2", "equipment": "manual"},
                    {"code": "S1", "equipment": "manual"},
                    {"code": "P1", "equipment": "power"},
                ],
            }
        )

    def _payload(self, order_id, boarding, alighting, equipment="manual",
                 candidates=None):
        candidates = candidates or [
            {"segments": [
                {"trip_id": "T1", "boarding": boarding, "alighting": alighting}]}
        ]
        trip = self.booking.trips["T1"]
        return {
            "order_id": order_id,
            "operating_day": DAY,
            "origin_site": trip.stop(boarding).site_id,
            "destination_site": trip.stop(alighting).site_id,
            "equipment": equipment,
            "candidates": candidates,
        }

    def _seg(self, boarding, alighting):
        return {"segments": [
            {"trip_id": "T1", "boarding": boarding, "alighting": alighting}]}

    def test_first_feasible_candidate_is_chosen(self):
        # Both candidates share the required origin/destination; the first
        # one in the preference list wins even though the second also fits.
        self.booking.register_trip(
            {
                "id": "T2", "operating_day": DAY, "publication": self.pub,
                "stops": [
                    {"minute": 70, "entrance_id": self.ent["park"]},
                    {"minute": 190, "entrance_id": self.ent["hall"]},
                ],
                "slots": [{"code": "Q1", "equipment": "manual"}],
            }
        )
        payload = self._payload(
            "o1", 0, 2,
            candidates=[self._seg(0, 2), self._seg(0, 2)],
        )
        payload["candidates"][1] = {"segments": [
            {"trip_id": "T2", "boarding": 0, "alighting": 1}]}
        result = self.booking.place_order(payload)
        self.assertEqual(result["allocation"][0]["trip_id"], "T1")
        self.assertEqual(result["allocation"][0]["alighting"], 2)

    def test_lexicographically_smallest_slot_combination(self):
        result = self.booking.place_order(self._payload("o1", 0, 1))
        # S1 < S2 even though S2 was registered first.
        self.assertEqual(result["allocation"][0]["slot_code"], "S1")

    def test_slot_released_at_alighting_can_be_reused(self):
        self.booking.place_order(self._payload("o1", 0, 1))
        reuse = self.booking.place_order(self._payload("o2", 1, 2))
        self.assertEqual(reuse["status"], "confirmed")
        self.assertEqual(reuse["allocation"][0]["slot_code"], "S1")

    def test_overlapping_rides_cannot_share_a_slot(self):
        self.booking.place_order(self._payload("o1", 0, 2))  # holds S1 [0,2)
        second = self.booking.place_order(self._payload("o2", 0, 1))
        self.assertEqual(second["status"], "confirmed")
        self.assertEqual(second["allocation"][0]["slot_code"], "S2")
        third = self.booking.place_order(self._payload("o3", 0, 1))
        self.assertEqual(third["status"], "waitlisted")

    def test_candidate_preference_skips_until_fitting(self):
        # Occupy S1 and S2 for the [0,1) ride; a second park->plaza order can
        # no longer use its preferred candidate and must fall through to its
        # second (two-leg-style) feasible option.  Build a parallel trip T2
        # serving the same park -> plaza pair with its own free slot.
        self.booking.place_order(self._payload("a", 0, 1))
        self.booking.place_order(self._payload("b", 0, 1))
        self.booking.register_trip(
            {
                "id": "T2", "operating_day": DAY, "publication": self.pub,
                "stops": [
                    {"minute": 65, "entrance_id": self.ent["park"]},
                    {"minute": 125, "entrance_id": self.ent["plaza"]},
                ],
                "slots": [{"code": "R1", "equipment": "manual"}],
            }
        )
        payload = self._payload("c", 0, 1)
        payload["candidates"] = [
            self._seg(0, 1),
            {"segments": [
                {"trip_id": "T2", "boarding": 0, "alighting": 1}]},
        ]
        result = self.booking.place_order(payload)
        self.assertEqual(result["status"], "confirmed")
        self.assertEqual(result["history"][-1]["candidate_index"], 1)
        self.assertEqual(result["allocation"][0]["trip_id"], "T2")


class WaitlistOrderingTests(BookingTestBase):
    def test_waitlist_filled_in_original_booking_sequence(self):
        self.register_trip(
            slots=[{"code": "W1", "equipment": "manual"}],
            stops=[
                {"minute": 60, "entrance_id": self.ent["park"]},
                {"minute": 120, "entrance_id": self.ent["hall"]},
            ],
        )
        self.booking.place_order(self.order_payload("holder"))
        first_wait = self.booking.place_order(self.order_payload("w1"))
        second_wait = self.booking.place_order(self.order_payload("w2"))
        self.assertEqual([first_wait["status"], second_wait["status"]],
                         ["waitlisted", "waitlisted"])
        response = self.booking.cancel_order("holder")
        filled = [item["order_id"] for item in response["filled"]]
        self.assertEqual(filled, ["w1"])
        self.assertEqual(self.booking.get_order("w1")["status"], "confirmed")
        self.assertEqual(self.booking.get_order("w2")["status"], "waitlisted")

    def test_cancel_is_idempotent_and_unknown_order_404(self):
        self.register_trip()
        self.booking.place_order(self.order_payload("o1"))
        first = self.booking.cancel_order("o1")
        second = self.booking.cancel_order("o1")
        self.assertEqual(second["status"], "cancelled")
        self.assertEqual(second["filled"], [])
        self.assertEqual(first["status"], "cancelled")
        with self.assertRaises(NotFoundError):
            self.booking.cancel_order("ghost")

    def test_cancelling_waitlisted_order_changes_nothing(self):
        self.register_trip(
            slots=[{"code": "W1", "equipment": "manual"}],
        )
        self.booking.place_order(self.order_payload("holder"))
        waiting = self.booking.place_order(self.order_payload("w1"))
        self.assertEqual(waiting["status"], "waitlisted")
        response = self.booking.cancel_order("w1")
        self.assertEqual(response["filled"], [])
        self.assertEqual(self.booking.get_order("holder")["status"], "confirmed")


# ---------------------------------------------------------------------------
# Closures
# ---------------------------------------------------------------------------


class ClosureTests(BookingTestBase):
    def setUp(self):
        super().setUp()
        self.register_trip(
            trip_id="T1",
            slots=[{"code": "W1", "equipment": "manual"},
                   {"code": "W2", "equipment": "manual"},
                   {"code": "W3", "equipment": "manual"}],
            stops=[
                {"minute": 60, "entrance_id": self.ent["park"]},
                {"minute": 120, "entrance_id": self.ent["hall"]},
                {"minute": 180, "entrance_id": self.ent["park"]},
            ],
        )
        self.park = self.ent["park"]
        self.hall = self.ent["hall"]

    def _ride(self, order_id, boarding=0, alighting=1):
        return self.booking.place_order(
            self.order_payload(
                order_id,
                candidates=[{"segments": [
                    {"trip_id": "T1", "boarding": boarding, "alighting": alighting}]}],
            )
        )

    def test_closure_blocks_boarding_and_alighting_but_passthrough_survives(self):
        hit = self._ride("hit", 0, 1)       # boards park@60
        through = self._ride("through", 1, 2)  # hall@120 -> park@180
        self.assertEqual(hit["status"], "confirmed")
        response = self.booking.register_closure(
            {"operating_day": DAY, "entrance_id": self.park,
             "start_minute": 50, "end_minute": 70}
        )
        changed = {r["order_id"]: r["result"] for r in response["results"]}
        self.assertEqual(changed.get("hit"), "waitlisted")
        self.assertNotIn("through", changed)
        self.assertEqual(self.booking.get_order("through")["status"], "confirmed")
        manifest = self.booking.get_manifest("T1")
        self.assertEqual({b["order_id"] for b in manifest["bookings"]}, {"through"})
        self.assertEqual(manifest["blocked_stops"][0]["entrance_id"], self.park)

    def test_closure_window_is_half_open(self):
        self._ride("o1", 0, 1)  # park@60
        # Window ending exactly at minute 60 does not cover minute 60.
        response = self.booking.register_closure(
            {"operating_day": DAY, "entrance_id": self.park,
             "start_minute": 30, "end_minute": 60}
        )
        self.assertEqual(response["results"], [])
        self.assertEqual(self.booking.get_order("o1")["status"], "confirmed")

    def test_overlapping_closures_both_restrict(self):
        self._ride("o1")
        # First window already covers the park stop at minute 60.
        first = self.booking.register_closure(
            {"id": "c1", "operating_day": DAY, "entrance_id": self.park,
             "start_minute": 0, "end_minute": 61}
        )
        self.assertEqual(
            [r["order_id"] for r in first["results"]], ["o1"]
        )
        # An overlapping second window keeps the entrance restricted; o1 has
        # no alternative candidate and stays on the waitlist.
        second = self.booking.register_closure(
            {"id": "c2", "operating_day": DAY, "entrance_id": self.park,
             "start_minute": 55, "end_minute": 65}
        )
        self.assertEqual(second["results"], [])
        self.assertEqual(self.booking.get_order("o1")["status"], "waitlisted")
        listing = self.booking.list_closures(entrance_id=self.park)["closures"]
        self.assertEqual([c["closure_id"] for c in listing], ["c1", "c2"])

    def test_displaced_orders_rebook_alongside_waitlist_in_booking_order(self):
        # Three manual slots.  early, later and waiting hold W1/W2/W3 on the
        # same [0,1) ride, and a fourth overlapping order joins the waitlist.
        early = self._ride("early", 0, 1)
        later = self._ride("later", 0, 1)
        seated = self._ride("seated", 0, 1)
        waiting = self._ride("waiting", 0, 1)
        self.assertEqual(
            [early["allocation"][0]["slot_code"],
             later["allocation"][0]["slot_code"],
             seated["allocation"][0]["slot_code"]],
            ["W1", "W2", "W3"],
        )
        self.assertEqual(waiting["status"], "waitlisted")

        # Closing the park entrance at minute 60 invalidates the three
        # confirmed rides (they board there); none has an alternative
        # candidate, so the displaced trio and the existing waitlist all stay
        # queued in original booking sequence.
        response = self.booking.register_closure(
            {"operating_day": DAY, "entrance_id": self.park,
             "start_minute": 55, "end_minute": 65}
        )
        results = {r["order_id"]: r["result"] for r in response["results"]}
        self.assertEqual(results.get("early"), "waitlisted")
        self.assertEqual(results.get("later"), "waitlisted")
        self.assertEqual(results.get("seated"), "waitlisted")
        self.assertNotIn("waiting", results)
        for order_id in ("early", "later", "seated", "waiting"):
            self.assertEqual(
                self.booking.get_order(order_id)["status"], "waitlisted"
            )

        # Reopen: three slots are handed out in original booking order, so the
        # pre-existing waitlist entry is fourth and remains queued.
        revoke = self.booking.revoke_closure(response["closure_id"])
        filled = [r["order_id"] for r in revoke["filled"]]
        self.assertEqual(filled, ["early", "later", "seated"])
        for order_id in ("early", "later", "seated"):
            self.assertEqual(
                self.booking.get_order(order_id)["status"], "confirmed"
            )
        self.assertEqual(self.booking.get_order("waiting")["status"], "waitlisted")
        self.assertEqual(
            self.booking.get_order("early")["allocation"][0]["slot_code"], "W1"
        )

    def test_displaced_order_can_rebook_onto_alternative_candidate(self):
        # T1 and T2 both run park -> hall; closing T1's park stop pushes the
        # passenger onto the second trip via their second candidate.
        self.booking.register_trip(
            {
                "id": "T2",
                "operating_day": DAY,
                "publication": self.pub,
                "slots": [{"code": "X1", "equipment": "manual"}],
                "stops": [
                    {"minute": 70, "entrance_id": self.ent["park"]},
                    {"minute": 130, "entrance_id": self.ent["hall"]},
                ],
            }
        )
        payload = self.order_payload(
            "flex",
            candidates=[
                {"segments": [
                    {"trip_id": "T1", "boarding": 0, "alighting": 1}]},
                {"segments": [
                    {"trip_id": "T2", "boarding": 0, "alighting": 1}]},
            ],
        )
        self.booking.place_order(payload)
        response = self.booking.register_closure(
            {"operating_day": DAY, "entrance_id": self.park,
             "start_minute": 60, "end_minute": 61}
        )
        results = {r["order_id"]: r["result"] for r in response["results"]}
        self.assertEqual(results.get("flex"), "rebooked")
        order = self.booking.get_order("flex")
        self.assertEqual(order["allocation"][0]["trip_id"], "T2")
        self.assertEqual(order["allocation"][0]["slot_code"], "X1")

    def test_revoking_unknown_closure_raises_not_found(self):
        with self.assertRaises(NotFoundError):
            self.booking.revoke_closure("missing")

    def test_revoked_closure_no_longer_blocks(self):
        self._ride("o1")
        response = self.booking.register_closure(
            {"operating_day": DAY, "entrance_id": self.park,
             "start_minute": 60, "end_minute": 61}
        )
        self.assertEqual(self.booking.get_order("o1")["status"], "waitlisted")
        self.booking.revoke_closure(response["closure_id"])
        self.assertEqual(
            self.booking.get_closure(response["closure_id"])["status"], "revoked"
        )
        self.assertEqual(self.booking.get_order("o1")["status"], "confirmed")

    def test_confirmed_orders_keep_their_slots_when_other_orders_move(self):
        survivor = self._ride("survivor", 1, 2)
        slot_before = survivor["allocation"][0]["slot_code"]
        self._ride("victim", 0, 1)
        self.booking.register_closure(
            {"operating_day": DAY, "entrance_id": self.park,
             "start_minute": 60, "end_minute": 61}
        )
        after = self.booking.get_order("survivor")
        self.assertEqual(after["allocation"][0]["slot_code"], slot_before)


# ---------------------------------------------------------------------------
# Manifest
# ---------------------------------------------------------------------------


class ManifestTests(BookingTestBase):
    def test_manifest_lists_bookings_with_stops_and_slots(self):
        self.register_trip(
            slots=[{"code": "W1", "equipment": "manual"}],
            stops=[
                {"minute": 60, "entrance_id": self.ent["park"]},
                {"minute": 120, "entrance_id": self.ent["hall"]},
            ],
        )
        self.booking.place_order(self.order_payload("o1"))
        manifest = self.booking.get_manifest("T1")
        self.assertEqual(len(manifest["bookings"]), 1)
        booking = manifest["bookings"][0]
        self.assertEqual(booking["order_id"], "o1")
        self.assertEqual(booking["slot_code"], "W1")
        self.assertEqual(booking["boarding_stop"]["sequence"], 0)
        self.assertEqual(booking["boarding_stop"]["entrance_id"], self.ent["park"])
        self.assertEqual(booking["alighting_stop"]["sequence"], 1)
        self.assertEqual(booking["alighting_stop"]["entrance_id"], self.ent["hall"])
        # The pickup sequence is the driver-facing ordered list.
        self.assertEqual(
            [b["order_id"] for b in manifest["pickup_sequence"]], ["o1"]
        )

    def test_manifest_unknown_trip_raises(self):
        with self.assertRaises(NotFoundError):
            self.booking.get_manifest("nope")


# ---------------------------------------------------------------------------
# Durability and concurrency
# ---------------------------------------------------------------------------


class PersistenceTests(BookingTestBase):
    def _journal_path(self):
        handle = tempfile.NamedTemporaryFile(delete=False, suffix=".jsonl")
        handle.close()
        self.addCleanup(os.unlink, handle.name)
        return handle.name

    def test_restart_reproduces_orders_allocations_and_manifest(self):
        path = self._journal_path()
        booking = BookingService(self.map_svc, journal_path=path)
        booking.register_trip(
            {
                "id": "T1", "operating_day": DAY, "publication": self.pub,
                "stops": [
                    {"minute": 60, "entrance_id": self.ent["park"]},
                    {"minute": 120, "entrance_id": self.ent["hall"]},
                ],
                "slots": [{"code": "W1", "equipment": "manual"},
                          {"code": "W2", "equipment": "manual"}],
            }
        )
        def payload(order_id):
            return {
                "order_id": order_id,
                "operating_day": DAY,
                "origin_site": "park",
                "destination_site": "hall",
                "equipment": "manual",
                "candidates": [
                    {"segments": [
                        {"trip_id": "T1", "boarding": 0, "alighting": 1}]}
                ],
            }

        booking.place_order(payload("o1"))
        booking.place_order(payload("o2"))
        closure_response = booking.register_closure(
            {"operating_day": DAY, "entrance_id": self.ent["park"],
             "start_minute": 60, "end_minute": 61}
        )
        booking.revoke_closure(closure_response["closure_id"])

        restarted = BookingService(self.map_svc, journal_path=path)
        for order_id in ("o1", "o2"):
            before = booking.get_order(order_id)
            after = restarted.get_order(order_id)
            self.assertEqual(after["status"], before["status"])
            self.assertEqual(after["allocation"], before["allocation"])
            self.assertEqual(after["booking_sequence"], before["booking_sequence"])
        self.assertEqual(
            restarted.get_manifest("T1")["bookings"],
            booking.get_manifest("T1")["bookings"],
        )
        self.assertEqual(
            [c["closure_id"] for c in restarted.list_closures()["closures"]],
            [closure_response["closure_id"]],
        )

    def test_torn_tail_line_is_ignored_on_replay(self):
        path = self._journal_path()
        booking = BookingService(self.map_svc, journal_path=path)
        self.register_trip_with(booking)
        with open(path, "a", encoding="utf-8") as handle:
            handle.write('{"type": "order_placed", "partial":')
        restarted = BookingService(self.map_svc, journal_path=path)
        self.assertIn("T1", restarted.trips)

    def register_trip_with(self, booking):
        booking.register_trip(
            {
                "id": "T1", "operating_day": DAY, "publication": self.pub,
                "stops": [
                    {"minute": 60, "entrance_id": self.ent["park"]},
                    {"minute": 120, "entrance_id": self.ent["hall"]},
                ],
                "slots": [{"code": "W1", "equipment": "manual"}],
            }
        )


class ConcurrencyTests(BookingTestBase):
    def test_concurrent_orders_never_oversell_a_slot(self):
        self.register_trip(
            slots=[{"code": "W1", "equipment": "manual"}],
            stops=[
                {"minute": 60, "entrance_id": self.ent["park"]},
                {"minute": 120, "entrance_id": self.ent["hall"]},
            ],
        )
        errors = []

        def place(index):
            try:
                self.booking.place_order(self.order_payload(f"o{index}"))
            except Exception as exc:  # pragma: no cover - surfaced via assertion
                errors.append(exc)

        threads = [threading.Thread(target=place, args=(i,)) for i in range(20)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual(errors, [])
        orders = self.booking.list_orders()["orders"]
        confirmed = [o for o in orders if o["status"] == "confirmed"]
        waitlisted = [o for o in orders if o["status"] == "waitlisted"]
        self.assertEqual(len(confirmed), 1)
        self.assertEqual(len(waitlisted), 19)
        occupancy = self.booking.trips["T1"].occupancy["W1"]
        self.assertEqual(len(occupancy), 1)


if __name__ == "__main__":
    unittest.main(verbosity=2)
